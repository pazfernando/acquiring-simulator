package com.acquiring.simulator.adapter.aws;

import com.acquiring.simulator.channel.*;
import com.acquiring.simulator.channel.C3ResponseBuilder.*;
import com.acquiring.simulator.config.*;
import com.acquiring.simulator.domain.*;
import com.acquiring.simulator.domain.event.*;
import com.acquiring.simulator.domain.model.*;
import com.acquiring.simulator.domain.port.ResultGateway;
import com.acquiring.simulator.protocol.iso8583.*;
import java.net.http.*;
import java.nio.charset.StandardCharsets;
import java.time.*;
import java.util.*;
import software.amazon.awssdk.services.dynamodb.model.Put;
import software.amazon.awssdk.services.dynamodb.model.TransactWriteItem;
import static com.acquiring.simulator.adapter.aws.TestMandates.check;
import static com.acquiring.simulator.adapter.aws.AwsRuntime.*;

/** One invocation, one possible send. Only a verified, persisted receipt can confirm it. */
final class TestPurchase {
    private final AtomicConfig config = AtomicConfig.fromEnvironment();
    private final String journal = env("JOURNAL_TABLE");
    private final String registry = env("REGISTRY_TABLE");
    private final Clock clock;
    private final DynamoAuthorizationRepository internalRecords = new DynamoAuthorizationRepository(db(), journal);
    private final DynamoOriginalInstructionReader originals = new DynamoOriginalInstructionReader(db(), journal);
    private DynamoEventStore store(java.util.function.Supplier<List<TransactWriteItem>> guards) {
        return new DynamoEventStore(db(), config.eventTable(), OperationAManifest.manifest(),
                new EventValidator(), clock, CriticalWriteComposer.NONE, request.binding().context(), guards);
    }
    private final TestRest.Request request;
    private boolean dispatched;
    private boolean submissionDenied;
    private String refusedInitialKey;
    private Evidence.PossibleSendStoreUnavailable possible;
    private RejectionReason rejection;
    private ProcessorEvidenceReceipt receipt;

    record Dispatch(String reference, String digest, SimulatedDecisionRequest decision) {}
    record Carrier(String evidence, String body) {}
    record ProofRef(String principal, String evidenceId, String headerHash, String attestationHash) {}

    TestPurchase(TestRest.Request request, Clock clock) {
        this.clock = clock;
        this.request = request;
        check("test".equals(config.environment()));
    }

    static TestRest.Reply authorize(TestRest.Request request) {
        return new TestPurchase(request, Clock.systemUTC()).submit(ChannelRequestValidator.validate(request.body()));
    }

    static TestRest.Reply process(TestRest.Request request) {
        return new TestPurchase(request, Clock.systemUTC()).receive();
    }

    TestRest.Reply submit(ChannelAuthorizationRequest c) {
        try {
            return evaluate(c);
        } catch (SecurityException denied) {
            throw denied;
        } catch (RuntimeException unavailable) {
            recheckSubmission();
            return json(new Facts(Denial.NONE, null, false, possible != null ? possible :
                    new Evidence.UnreadableStore(InvocationIdentifiers.none(c.correlationId())), Origin.SUBMISSION,
                    new AttemptIdentifiers(null, c.correlationId()), clock.instant()));
        }
    }

    // Gateways may translate a failed read into UNKNOWN. Never resume a denied submission.
    private void recheckSubmission() {
        check(!submissionDenied);
        try {
            checkDelegatedDeadline();
            request.recheck().run();
            checkDelegatedDeadline();
        } catch (RuntimeException failure) {
            submissionDenied = true;
            throw failure;
        }
    }

    private byte[] delegatedOriginal(String id) {
        recheckSubmission();
        return new DynamoOriginalInstructionReader(guardedDb(), journal).readPersistedOriginal0100(id).orElseThrow();
    }

    private TestRest.Reply evaluate(ChannelAuthorizationRequest c) {
        TestMandates.match(request.binding(), c, request.body());
        var profile = HostedDemoMandates.profile();
        var props = new SimulatorProperties(new SimulatorProperties.Authorization(Duration.ofHours(24),
                ResponseTimeoutConfig.APPROVED_DEFAULT_RESPONSE_TIMEOUT), profile);
        var m = request.binding().context();
        var caller = new AuthorizedContext(m.acquirerRef(), m.merchantRef(), env("CONSOLE_SUBJECT"),
                m.terminalRef(), Set.of(Route.DOMESTIC));
        // Keep the internal receipt repositories independent of presenter authorization.
        var records = new DynamoAuthorizationRepository(guardedDb(), journal, this::recheckSubmission);
        var store = new DynamoEventStore(guardedDb(), config.eventTable(), OperationAManifest.manifest(),
                new EventValidator(), clock, CriticalWriteComposer.NONE, m, submission -> {
            var checks = TestMandates.conditions(registry, request.binding());
            if (submission.journalVersion() == ClaimCriticalComposer.CLAIM_JOURNAL_VERSION) {
                var item = new HashMap<>(DynamoAuthorizationRepository.key(
                        "AUTH#" + submission.event().operationId(), "C1"));
                item.put("assertion", DynamoAuthorizationRepository.text(assertionDigest(request.binding())));
                checks.add(TransactWriteItem.builder().put(Put.builder().tableName(journal).item(item)
                        .conditionExpression("attribute_not_exists(pk)").build()).build());
            }
            recheckSubmission();
            return checks;
        }, request.binding().validUntil(), this::recheckSubmission);
        var claims = new DynamoClaimGateway(store, records, journal,
                "test", config.instanceId());
        var intents = new DynamoDispatchIntentGateway(store, records, journal,
                "test", config.instanceId(), new SyntheticInstructionMaterializer());
        var service = new AuthorizationService(records, this::send, props, clock,
                (row, correlation, at) -> {
                    recheckSubmission();
                    var claim = claims.claim(row, correlation, at);
                    if (claim.status() == com.acquiring.simulator.domain.port.ClaimGateway.Status.NOT_COMMITTED
                            && row.generation() == 1 && c.priorAuthorizationId() == null) {
                        refusedInitialKey = row.businessKey();
                    }
                    return claim;
                }, (row, correlation, at) -> {
                    recheckSubmission();
                    var intent = intents.dispatchIntent(row, correlation, at);
                    if (intent.permitsSend()) {
                        possible = new Evidence.PossibleSendStoreUnavailable(intent.evidence().committedJournalVersion(),
                                new Identifiers(row.id(), row.channelPaymentRef(),
                                        SyntheticInstructionMaterializer.attemptId(row.id(), correlation),
                                        c.correlationId(), correlation));
                    }
                    return intent;
                }, this::confirmed, null, null, IdentifierSource.randomHex(), reason -> rejection = reason);
        var result = service.authorizePriorFirst(caller, new PurchaseRequest(c.merchantRef(), c.terminalRef(), c.paymentRef(),
                c.amount(), c.currency(), c.credentialFixtureRef(), c.entryMode(), c.cvm(), c.cryptogramPresent(),
                c.risk(), c.priorAuthorizationId()));
        if (result.reference() == null) {
            // H21 needs positive no-send evidence. Ambiguous writes and unreadable heads
            // must still follow the unavailable path; a concurrent winner takes precedence.
            if (refusedInitialKey != null && result.outcome() == Outcome.NOT_CONFIRMED
                    && !records.hasBusinessHead(refusedInitialKey)) {
                recheckSubmission();
                return json(new Facts(Denial.NONE, null, false,
                        new Evidence.NoClaimUnsent(UnsentCause.ADMISSION_UNAVAILABLE), Origin.SUBMISSION,
                        new AttemptIdentifiers(null, c.correlationId()), clock.instant()));
            }
            var failure = switch (rejection) {
                case PAYMENT_DATA_CONFLICT -> PreAdmissionFailure.PAYLOAD_CONFLICT;
                case INVALID_PRIOR_REFERENCE, FOREIGN_PRIOR_REFERENCE, INCOMPATIBLE_LINKED_RETRY ->
                        PreAdmissionFailure.INVALID_REFERENCE;
                case null -> null;
                default -> PreAdmissionFailure.INVALID_INPUT;
            };
            recheckSubmission();
            return json(new Facts(Denial.NONE, failure, false,
                    new Evidence.UnreadableStore(InvocationIdentifiers.none(c.correlationId())), Origin.SUBMISSION,
                    new AttemptIdentifiers(null, c.correlationId()), clock.instant()));
        }
        var row = records.findById(result.reference()).orElseThrow();
        check(row.acquirerRef().equals(c.acquirerRef()) && row.merchantRef().equals(c.merchantRef())
                && row.terminalRef().equals(c.terminalRef()) && row.channelPaymentRef().equals(c.paymentRef()));
        var versions = records.readVersionEvidence(row.id());
        long version = versions.committedJournalVersion();
        if (possible == null && versions.agreesWith(0, 1) && row.state() == AuthorizationState.AWAITING
                && row.decisionSource() == DecisionSource.NONE && row.dispatchedAt() == null
                && row.dispatchCorrelationId() == null && row.outcomeDeterminedAt() == null) {
            String original = records.claimCorrelation(row.id());
            check(row.equals(records.findById(row.id()).orElseThrow()));
            recheckSubmission();
            return TestRest.Reply.json(503, new C3ResponseEnvelope("1", row.id(), row.channelPaymentRef(),
                    "ATT-" + row.id(), c.correlationId(), original, null, C3ResponseEnvelope.Disposition.NOT_DISPATCHED,
                    version, clock.instant(), C3ResponseEnvelope.Observation.PARTIAL,
                    C3ResponseEnvelope.ServerFreshness.CURRENT, C3ResponseEnvelope.ErrorCode.RESERVED_UNSENT).toCanonicalJson());
        }
        check(row.equals(records.findById(row.id()).orElseThrow()));
        var original = delegatedOriginal(row.id());
        var fields = validate(original, clock.instant(), Iso8583AdmissionMode.AUTHORIZED_HISTORICAL_REPLAY);
        String attempt = dispatched ? fields.value("att") : UUID.randomUUID().toString();
        var ids = new Identifiers(row.id(), fields.value("tid"), attempt, c.correlationId(), row.dispatchCorrelationId());
        // No observed delivery failure on this path. Configuration is not evidence of client delivery.
        var health = "false".equals(System.getenv("ENABLE_LIVE_TRACE"))
                ? AsyncHealth.healthy().withoutLiveNotifications() : AsyncHealth.healthy();
        var now = clock.instant();
        Evidence evidence = switch (row.state()) {
            case APPROVED, DECLINED -> {
                verifyCommitted(records, row, version, fields.value("tid"), original, receipt);
                yield new Evidence.ConfirmedAuthorization(row.state(), version, ids, health);
            }
            case NETWORK_REJECTED -> throw new IllegalStateException("signed network disposition unavailable");
            case AWAITING, NOT_CONFIRMED -> new Evidence.ReadablePossibleSend(version, ids,
                    now.isBefore(row.dispatchedAt().plus(props.authorization().responseTimeout()))
                            ? Evidence.Progress.ACTIVE : Evidence.Progress.DEADLINE, health);
        };
        recheckSubmission();
        return json(new Facts(Denial.NONE, null, false, evidence, dispatched ? Origin.SUBMISSION : Origin.DUPLICATE,
                new AttemptIdentifiers(attempt, c.correlationId()), now));
    }

    // TestIssuerHandler.issue uses the original authorization ID as its evidence ID.
    // The registry header binding is transport-only: it may never be written after
    // a successful atomic admission. Recovery needs no dispatch or secondary index.
    static void verifyCommitted(DynamoAuthorizationRepository records, AuthorizationRecord row, long version,
            String transaction, byte[] instruction, ProcessorEvidenceReceipt observed) {
        var proof = records.readEvidenceReceipt("test", TestIssuerHandler.ISSUER, row.id()).orElseThrow();
        check("test".equals(proof.environmentId()) && TestIssuerHandler.ISSUER.equals(proof.attestingPrincipal())
                && row.id().equals(proof.evidenceId()) && row.id().equals(proof.authorizationId())
                && row.decisionSource() == DecisionSource.ISSUER && proof.journalVersion() == version
                && proof.stateAfter().equals(row.state().name()) && proof.acquirerRef().equals(row.acquirerRef())
                && proof.transactionId().equals(transaction) && proof.instructionSha256().equals(TestMandates.hash(instruction))
                && (observed == null || proof.equals(observed)));
    }

    private static TestRest.Reply json(Facts facts) {
        var response = C3ResponseBuilder.build(facts);
        return TestRest.Reply.json(response.httpStatus().code(), response.envelope().toCanonicalJson());
    }

    private DownstreamReply send(SimulatedDecisionRequest decision) {
        check(!dispatched);
        dispatched = true;
        try {
            var body = delegatedOriginal(decision.authorizationId());
            var client = TestAclTransport.from(System::getenv, env("OIDC_ISSUER_URL"), clock, true);
            var post = client.post(body, Map.of("Content-Type", HttpApiV2RequestDecoder.MEDIA_TYPE,
                    "Accept", HttpApiV2RequestDecoder.MEDIA_TYPE, "X-Simulator-Profile", HttpApiV2RequestDecoder.PROFILE,
                    TestMandates.HEADER, request.binding().mandateRef()));
            recheckSubmission();
            TestMandates.create(guardedDb(), registry, "C2#" + decision.authorizationId(),
                    new Dispatch(request.binding().mandateRef(), TestMandates.hash(body), decision));
            recheckSubmission();
            check(clock.instant().isBefore(decision.dispatchedAt().plus(decision.responseTimeout())));
            var response = client.acl().send(post, HttpResponse.BodyHandlers.ofInputStream());
            try (var stream = response.body()) {
                var bytes = stream.readNBytes(C4CarrierParser.MAX_BODY_BYTES + 1);
                var headers = response.headers();
                var values = headers.allValues(C4CarrierParser.HEADER_NAME);
                check(response.statusCode() == 200 && values.size() == 1
                        && headers.allValues("Content-Type").equals(List.of(HttpApiV2RequestDecoder.MEDIA_TYPE))
                        && bytes.length > 0 && bytes.length <= C4CarrierParser.MAX_BODY_BYTES);
                // HTTPS authenticates the processor, not NETWORK-SIM. Compare exact carriage
                // with the processor's immutable pointer to the verified atomic receipt.
                var proof = proof(decision.authorizationId(), body, values.getFirst());
                check(proof.responseSha256().equals(TestMandates.hash(bytes)));
                receipt = proof;
                return new DownstreamReply(decision.correlationId(), IssuerDecision.valueOf(proof.stateAfter()),
                        proof.evidenceAvailableAt());
            }
        } catch (InterruptedException interrupted) {
            Thread.currentThread().interrupt();
        } catch (Exception unavailable) {
            // A transport or receipt failure is not evidence of rejection or permission to resend.
        }
        return LambdaDownstream.unknown(decision);
    }

    private ProcessorEvidenceReceipt proof(String id, byte[] instruction, String header) {
        var item = TestMandates.hosted().read().apply("ENV#test#PROOF#" + id, "BINDING");
        var ref = WireJson.read(item.get("payload").s(), ProofRef.class);
        check(ref.headerHash().equals(TestMandates.hash(header.getBytes(StandardCharsets.UTF_8))));
        var proof = internalRecords.readEvidenceReceipt("test", ref.principal(), ref.evidenceId()).orElseThrow();
        check(id.equals(proof.authorizationId()) && "test".equals(proof.environmentId())
                && proof.attestingPrincipal().equals(ref.principal()) && proof.evidenceId().equals(ref.evidenceId())
                && proof.canonicalAttestationSha256().equals(ref.attestationHash())
                && proof.instructionSha256().equals(TestMandates.hash(instruction)));
        return proof;
    }

    private ResultGateway.Decision confirmed(AuthorizationRecord intent, DownstreamReply reply) {
        var version = internalRecords.readVersionEvidence(intent.id());
        var row = internalRecords.findById(intent.id()).orElseThrow();
        check(receipt != null && receipt.authorizationId().equals(intent.id())
                && receipt.journalVersion() == version.committedJournalVersion()
                && receipt.stateAfter().equals(row.state().name()) && reply.decision().name().equals(row.state().name()));
        return new ResultGateway.Decision(ResultGateway.Status.REPLAY, row.state(), version, null);
    }

    static Iso8583De48Request validate(byte[] bytes, Instant now, Iso8583AdmissionMode mode) {
        String ascii = new String(bytes, StandardCharsets.US_ASCII);
        check(Arrays.equals(bytes, ascii.getBytes(StandardCharsets.US_ASCII)));
        return Iso8583RequestValidationPipeline.evaluate(ascii, now, mode).extension();
    }

    static String assertionDigest(TestMandates.Binding binding) {
        return TestMandates.hash(WireJson.write(binding).getBytes(StandardCharsets.UTF_8));
    }

    static void bind(TestRest.Request request, Dispatch dispatch, AuthorizationRecord row,
            byte[] original, Instant now, String claimedAssertion) {
        check(assertionDigest(request.binding()).equals(claimedAssertion));
        var fields = validate(request.body(), now, Iso8583AdmissionMode.NEW_FIRST_DISPATCH);
        var m = request.binding().context();
        var d = dispatch.decision();
        check(ResponseTimeoutConfig.APPROVED_DEFAULT_RESPONSE_TIMEOUT.equals(d.responseTimeout())
                && TestMandates.purchase(request.binding().correlationId(), row.channelPaymentRef(),
                        row.amountMinor(), row.currency(), row.credentialRef(), row.entryMode(), row.cvmIndicator(),
                        row.cryptogramPresent(), row.riskIndicator(), null).equals(request.binding().purchaseSha256()));
        check(dispatch.reference().equals(request.binding().mandateRef())
                && dispatch.digest().equals(TestMandates.hash(request.body()))
                && Arrays.equals(request.body(), original)
                && row.id().equals(fields.value("aid")) && row.id().equals(d.authorizationId())
                && row.state() == AuthorizationState.AWAITING && row.dispatchCorrelationId().equals(d.correlationId())
                && row.dispatchedAt().equals(d.dispatchedAt()) && row.route() == d.route()
                && !d.dispatchedAt().isBefore(request.binding().verifiedAt())
                && !now.isBefore(d.dispatchedAt()) && now.isBefore(d.dispatchedAt().plus(d.responseTimeout()))
                && m.acquirerRef().equals(row.acquirerRef()) && m.merchantRef().equals(row.merchantRef())
                && m.terminalRef().equals(row.terminalRef())
                && Arrays.equals(original, new SyntheticInstructionMaterializer()
                        .materialize(row, d.correlationId(), d.dispatchedAt())));
    }

    private void checkDelegatedDeadline() {
        check(clock.instant().isBefore(request.binding().validUntil()));
    }

    TestRest.Reply receive() {
        String id = validate(request.body(), clock.instant(), Iso8583AdmissionMode.NEW_FIRST_DISPATCH).value("aid");
        // No implicit retries across the presenter deadline. Receipt processing remains independent.
        var delegated = guardedDb();
        var mandates = TestMandates.hosted();
        // Each blocking read can outlive the current mandate, even before expiry.
        recheckSubmission();
        var item = mandates.read().apply("ENV#test#C2#" + id, "BINDING");
        var dispatch = WireJson.read(item.get("payload").s(), Dispatch.class);
        recheckSubmission();
        var claimed = delegated.getItem(b -> b.tableName(journal).consistentRead(true)
                .key(DynamoAuthorizationRepository.key("AUTH#" + id, "C1"))).item().get("assertion");
        check(claimed != null);
        recheckSubmission();
        var row = new DynamoAuthorizationRepository(delegated, journal).findById(id).orElseThrow();
        var original = delegatedOriginal(id);
        bind(request, dispatch, row, original, clock.instant(), claimed.s());
        var deadline = dispatch.decision().dispatchedAt().plus(dispatch.decision().responseTimeout());
        var instruction = new TestIssuerHandler.Instruction(
                dispatch.decision(), Base64.getEncoder().encodeToString(request.body()));
        request.recheck().run();
        // A lost/ambiguous invoke cannot be resumed by replaying the same REST request.
        checkDelegatedDeadline();
        TestMandates.create(delegated, registry, "SEND#" + id, dispatch.digest());
        request.recheck().run();
        checkDelegatedDeadline();
        TestMandates.create(delegated, registry, "SEND#C1#" + dispatch.reference(), id);
        request.recheck().run();
        var now = clock.instant();
        check(now.isBefore(deadline) && !now.isBefore(request.binding().verifiedAt())
                && now.isBefore(request.binding().validUntil()));
        var returned = TestNetworkHandler.invoke("MASTERCARD_FUNCTION", instruction);
        var arrival = clock.instant();
        var carrier = returned.carrier();
        if (carrier == null) throw new IllegalStateException("no issuer response");
        byte[] bytes = Base64.getDecoder().decode(carrier.body());
        check(Base64.getEncoder().encodeToString(bytes).equals(carrier.body()));
        var headers = Map.of("Content-Type", HttpApiV2RequestDecoder.MEDIA_TYPE,
                C4CarrierParser.HEADER_NAME, carrier.evidence());
        var candidate = networkEvidence(dispatch, carrier.evidence(), bytes);
        var signed = candidate.envelope().attestation();
        var peer = new C4AuthenticatedTransportContext("test", C4RelayAttestation.PRINCIPAL);

        check(!Instant.parse(signed.availableAt()).isAfter(arrival)
                && !Instant.parse(signed.availableAt()).isBefore(dispatch.decision().dispatchedAt()));
        ProcessorEvidenceReceipt recorded;
        var store = store(() -> List.of(relayAudit(journal, id, returned, arrival, signed.canonicalSha256())));
        if (Instant.parse(signed.availableAt()).isAfter(deadline)) {
            var late = new LateSignedEvidenceReceiptGateway(store, internalRecords, originals, ctx -> check(peer.equals(ctx)),
                    journal, "test", config.instanceId());
            var result = late.admitTestNetwork(candidate, signed, peer, TestPurchase::key, bytes, deadline, arrival, returned.requestId());
            check(result.recorded());
            recorded = result.receipt();
        } else {
            var admission = new SignedEvidenceReceiptGateway(store, internalRecords, originals, ctx -> check(peer.equals(ctx)),
                    journal, "test", config.instanceId());
            var result = admission.admitTestNetwork(candidate, signed, peer, TestPurchase::key, bytes);
            check(result.recorded());
            recorded = result.receipt();
        }
        TestMandates.create(db(), registry, "PROOF#" + id, new ProofRef(signed.signingPrincipal(),
                signed.evidenceId(), TestMandates.hash(carrier.evidence().getBytes(StandardCharsets.UTF_8)),
                recorded.canonicalAttestationSha256()));
        return new TestRest.Reply(200, headers, Base64.getEncoder().encodeToString(bytes), true);
    }

    static TransactWriteItem relayAudit(String journal, String id, TestNetworkHandler.Return returned,
            Instant arrival, String attestationHash) {
        var item = new HashMap<>(EvidenceReceiptCriticalComposer.receiptKey("test", TestIssuerHandler.ISSUER, id));
        item.put("sk", DynamoAuthorizationRepository.text("NETWORK_RETURN"));
        item.put("payload", DynamoAuthorizationRepository.text(WireJson.write(Map.of(
                "peer", C4RelayAttestation.PRINCIPAL, "requestId", returned.requestId(),
                "executedVersion", returned.version(), "receivedAt", arrival,
                "canonicalAttestationSha256", attestationHash))));
        return TransactWriteItem.builder().put(Put.builder().tableName(journal).item(item)
                .conditionExpression("attribute_not_exists(pk)").build()).build();
    }

    static Optional<C4TrustedPrincipalKey> key(String environment, String principal, String kid) {
        var key = TestIssuerKey.hosted();
        check("test".equals(environment) && TestIssuerHandler.ISSUER.equals(principal) && key.id().equals(kid));
        return Optional.of(new C4TrustedPrincipalKey(environment, principal, kid, C4PrincipalRole.ISSUER_SIM,
                Set.of("ACQ-SIM-001"), key.publicKey()));
    }

    static C4CarrierCandidate parseCarrier(String sender, String evidence, byte[] bytes) {
        var headers = Map.of("Content-Type", List.of(HttpApiV2RequestDecoder.MEDIA_TYPE),
                C4CarrierParser.HEADER_NAME, List.of(evidence));
        int total = headers.entrySet().stream().mapToInt(e -> e.getValue().stream()
                .mapToInt(v -> e.getKey().length() + v.length() + 4).sum()).sum();
        var transport = new C4TransportResponse(200, headers, bytes, sender, total);
        return C4RelayAttestation.PRINCIPAL.equals(sender) ? C4CarrierParser.parseTestNetwork(transport)
                : C4CarrierParser.parse(transport);
    }

    static C4CarrierCandidate networkEvidence(Dispatch dispatch, String evidence, byte[] bytes) {
        var candidate = parseCarrier(C4RelayAttestation.PRINCIPAL, evidence, bytes);
        var signed = candidate.envelope().attestation();
        var decision = dispatch.decision();
        check(candidate.envelope().mode() == C4CarrierEnvelope.Mode.DIRECT
                && decision.authorizationId().equals(signed.evidenceId())
                && decision.correlationId().equals(signed.correlationId())
                && decision.authorizationId().equals(signed.authorizationId())
                && signed.instructionSha256().equals(dispatch.digest())
                && TestIssuerHandler.ISSUER.equals(signed.signingPrincipal()));
        return candidate;
    }
}
