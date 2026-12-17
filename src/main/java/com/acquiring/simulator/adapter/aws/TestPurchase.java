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
import java.security.KeyFactory;
import java.security.spec.X509EncodedKeySpec;
import java.time.*;
import java.util.*;
import static com.acquiring.simulator.adapter.aws.TestMandates.check;
import static com.acquiring.simulator.adapter.aws.AwsRuntime.*;

/** One invocation, one possible send. Only a verified, persisted receipt can confirm it. */
final class TestPurchase {
    private final AtomicConfig config = AtomicConfig.fromEnvironment();
    private final String journal = env("JOURNAL_TABLE");
    private final String registry = env("REGISTRY_TABLE");
    private final Clock clock = Clock.systemUTC();
    private final DynamoAuthorizationRepository records = new DynamoAuthorizationRepository(db(), journal);
    private final DynamoOriginalInstructionReader originals = new DynamoOriginalInstructionReader(db(), journal);
    private final DynamoEventStore store = new DynamoEventStore(db(), config.eventTable(),
            OperationAManifest.manifest(config.capacity()), new EventValidator(), clock, CriticalWriteComposer.NONE);
    private final TestRest.Request request;
    private boolean dispatched;
    private ProcessorEvidenceReceipt receipt;

    record Dispatch(String reference, String digest, SimulatedDecisionRequest decision) {}
    record Carrier(String evidence, String body) {}
    record ProofRef(String principal, String evidenceId, String headerHash, String attestationHash) {}

    private TestPurchase(TestRest.Request request) {
        this.request = request;
        check("test".equals(config.environment()));
    }

    static TestRest.Reply authorize(TestRest.Request request) {
        return new TestPurchase(request).submit(ChannelRequestValidator.validate(request.body()));
    }

    static TestRest.Reply process(TestRest.Request request) {
        return new TestPurchase(request).receive();
    }

    private TestRest.Reply submit(ChannelAuthorizationRequest c) {
        var profile = registry(db(), "CONFIG#ACTIVE", SimulatorProperties.Profile.class);
        var props = new SimulatorProperties(new SimulatorProperties.Authorization(Duration.ofHours(24),
                ResponseTimeoutConfig.APPROVED_DEFAULT_RESPONSE_TIMEOUT), profile);
        var m = request.binding().context();
        var caller = caller("svc-console");
        check(m.acquirerRef().equals(caller.acquirerRef()) && m.merchantRef().equals(caller.merchantRef())
                && m.terminalRef().equals(caller.terminalRef()) && env("CONSOLE_SUBJECT").equals(caller.callerId()));
        var service = new AuthorizationService(records, this::send, props, clock,
                new DynamoClaimGateway(store, records, journal, config.eventTable(), config.capacity(),
                        "test", config.instanceId()),
                new DynamoDispatchIntentGateway(store, records, journal, config.eventTable(), config.capacity(),
                        "test", config.instanceId(), new SyntheticInstructionMaterializer()),
                this::confirmed, IdentifierSource.randomHex());
        request.recheck().run();
        var result = service.authorize(caller, new PurchaseRequest(c.merchantRef(), c.terminalRef(), c.paymentRef(),
                c.amount(), c.currency(), c.credentialFixtureRef(), c.entryMode(), c.cvm(), c.cryptogramPresent(),
                c.risk(), c.priorAuthorizationId()));
        if (result.reference() == null) {
            var failure = result.outcome() == Outcome.PROCESSOR_REJECTED ? PreAdmissionFailure.INVALID_INPUT : null;
            return json(new Facts(Denial.NONE, failure, false,
                    new Evidence.UnreadableStore(InvocationIdentifiers.none(c.correlationId())), Origin.SUBMISSION,
                    new AttemptIdentifiers(null, c.correlationId()), clock.instant()));
        }
        request.recheck().run();
        var row = records.findById(result.reference()).orElseThrow();
        check(row.acquirerRef().equals(c.acquirerRef()) && row.merchantRef().equals(c.merchantRef())
                && row.terminalRef().equals(c.terminalRef()) && row.channelPaymentRef().equals(c.paymentRef()));
        long version = records.readVersionEvidence(row.id()).committedJournalVersion();
        check(row.equals(records.findById(row.id()).orElseThrow()));
        var original = originals.readPersistedOriginal0100(row.id()).orElseThrow();
        var fields = validate(original, clock.instant(), Iso8583AdmissionMode.AUTHORIZED_HISTORICAL_REPLAY);
        String attempt = dispatched ? fields.value("att") : UUID.randomUUID().toString();
        var ids = new Identifiers(row.id(), fields.value("tid"), attempt, c.correlationId(), row.dispatchCorrelationId());
        var health = AsyncHealth.healthy().withoutLiveNotifications();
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
        request.recheck().run();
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
            var body = originals.readPersistedOriginal0100(decision.authorizationId()).orElseThrow();
            var client = TestAclTransport.from(System::getenv, env("OIDC_ISSUER_URL"), clock, true);
            var post = client.post("svc-acl", "sim.iso87a.authorize")
                    .header("Content-Type", HttpApiV2RequestDecoder.MEDIA_TYPE)
                    .header("Accept", HttpApiV2RequestDecoder.MEDIA_TYPE)
                    .header("X-Simulator-Profile", HttpApiV2RequestDecoder.PROFILE)
                    .header(TestMandates.HEADER, request.binding().mandateRef())
                    .POST(HttpRequest.BodyPublishers.ofByteArray(body)).build();
            request.recheck().run();
            TestMandates.create(db(), registry, "C2#" + decision.authorizationId(),
                    new Dispatch(request.binding().mandateRef(), TestMandates.hash(body), decision));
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
        var proof = records.readEvidenceReceipt("test", ref.principal(), ref.evidenceId()).orElseThrow();
        check(id.equals(proof.authorizationId()) && "test".equals(proof.environmentId())
                && proof.attestingPrincipal().equals(ref.principal()) && proof.evidenceId().equals(ref.evidenceId())
                && proof.canonicalAttestationSha256().equals(ref.attestationHash())
                && proof.instructionSha256().equals(TestMandates.hash(instruction)));
        return proof;
    }

    private ResultGateway.Decision confirmed(AuthorizationRecord intent, DownstreamReply reply) {
        var version = records.readVersionEvidence(intent.id());
        var row = records.findById(intent.id()).orElseThrow();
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

    static void bind(TestRest.Request request, Dispatch dispatch, AuthorizationRecord row,
            byte[] original, Instant now) {
        var fields = validate(request.body(), now, Iso8583AdmissionMode.NEW_FIRST_DISPATCH);
        var m = request.binding().context();
        var d = dispatch.decision();
        check(dispatch.reference().equals(request.binding().mandateRef())
                && dispatch.digest().equals(TestMandates.hash(request.body()))
                && Arrays.equals(request.body(), original)
                && row.id().equals(fields.value("aid")) && row.id().equals(d.authorizationId())
                && row.state() == AuthorizationState.AWAITING && row.dispatchCorrelationId().equals(d.correlationId())
                && row.dispatchedAt().equals(d.dispatchedAt()) && row.route() == d.route()
                && now.isBefore(d.dispatchedAt().plus(d.responseTimeout()))
                && m.acquirerRef().equals(row.acquirerRef()) && m.merchantRef().equals(row.merchantRef())
                && m.terminalRef().equals(row.terminalRef())
                && Arrays.equals(original, new SyntheticInstructionMaterializer()
                        .materialize(row, d.correlationId(), d.dispatchedAt())));
    }

    private TestRest.Reply receive() {
        String id = validate(request.body(), clock.instant(), Iso8583AdmissionMode.NEW_FIRST_DISPATCH).value("aid");
        var item = TestMandates.hosted().read().apply("ENV#test#C2#" + id, "BINDING");
        var dispatch = WireJson.read(item.get("payload").s(), Dispatch.class);
        bind(request, dispatch, records.findById(id).orElseThrow(),
                originals.readPersistedOriginal0100(id).orElseThrow(), clock.instant());
        request.recheck().run();
        // A lost/ambiguous invoke cannot be resumed by replaying the same REST request.
        TestMandates.create(db(), registry, "SEND#" + id, dispatch.digest());
        request.recheck().run();
        var carrier = TestNetworkHandler.invoke("MASTERCARD_FUNCTION", new TestIssuerHandler.Instruction(
                dispatch.decision(), Base64.getEncoder().encodeToString(request.body())));
        var arrival = clock.instant();
        if (carrier == null) throw new IllegalStateException("no issuer response");
        byte[] bytes = Base64.getDecoder().decode(carrier.body());
        check(Base64.getEncoder().encodeToString(bytes).equals(carrier.body()));
        var headers = Map.of("Content-Type", HttpApiV2RequestDecoder.MEDIA_TYPE,
                C4CarrierParser.HEADER_NAME, carrier.evidence());
        var candidate = networkEvidence(dispatch, carrier.evidence(), bytes);
        var signed = candidate.envelope().attestation();
        var peer = new C4AuthenticatedTransportContext("test", C4RelayAttestation.PRINCIPAL);
        var relay = candidate.envelope().relay();
        var deadline = dispatch.decision().dispatchedAt().plus(dispatch.decision().responseTimeout());
        check(!Instant.parse(relay.deliveredAt()).isAfter(arrival)
                && !Instant.parse(relay.deliveredAt()).isBefore(Instant.parse(signed.availableAt()))
                && !Instant.parse(signed.availableAt()).isBefore(dispatch.decision().dispatchedAt()));
        ProcessorEvidenceReceipt recorded;
        if (Instant.parse(signed.availableAt()).isAfter(deadline)) {
            var late = new LateSignedEvidenceReceiptGateway(store, records, originals, ctx -> check(peer.equals(ctx)),
                    journal, config.eventTable(), config.capacity(), "test", config.instanceId());
            var result = late.admit(candidate, signed, peer, TestPurchase::key, bytes, deadline, arrival, relay.receiptId());
            check(result.recorded());
            recorded = result.receipt();
        } else {
            var admission = new SignedEvidenceReceiptGateway(store, records, originals, ctx -> check(peer.equals(ctx)),
                    journal, config.eventTable(), config.capacity(), "test", config.instanceId());
            var result = admission.admit(candidate, signed, peer, TestPurchase::key, bytes);
            check(result.recorded());
            recorded = result.receipt();
        }
        TestMandates.create(db(), registry, "PROOF#" + id, new ProofRef(signed.signingPrincipal(),
                signed.evidenceId(), TestMandates.hash(carrier.evidence().getBytes(StandardCharsets.UTF_8)),
                recorded.canonicalAttestationSha256()));
        return new TestRest.Reply(200, headers, Base64.getEncoder().encodeToString(bytes), true);
    }

    static Optional<C4TrustedPrincipalKey> key(String environment, String principal, String kid) {
        check("test".equals(environment));
        var item = db().getItem(b -> b.tableName(env("REGISTRY_TABLE")).consistentRead(true)
                .key(DynamoAuthorizationRepository.key("ENV#test#EVIDENCE#" + principal, kid))).item();
        check("ACTIVE".equals(item.get("status").s()) && principal.equals(item.get("principal").s())
                && kid.equals(item.get("keyId").s()));
        try {
            var encoded = Base64.getDecoder().decode(item.get("publicKey").s());
            return Optional.of(new C4TrustedPrincipalKey(environment, principal, kid,
                    C4PrincipalRole.valueOf(item.get("role").s()), Set.of(item.get("acquirerRef").s()),
                    KeyFactory.getInstance("Ed25519").generatePublic(new X509EncodedKeySpec(encoded))));
        } catch (java.security.GeneralSecurityException refused) {
            return Optional.empty();
        }
    }

    static C4CarrierCandidate parseCarrier(String sender, String evidence, byte[] bytes) {
        var headers = Map.of("Content-Type", List.of(HttpApiV2RequestDecoder.MEDIA_TYPE),
                C4CarrierParser.HEADER_NAME, List.of(evidence));
        int total = headers.entrySet().stream().mapToInt(e -> e.getValue().stream()
                .mapToInt(v -> e.getKey().length() + v.length() + 4).sum()).sum();
        return C4CarrierParser.parse(new C4TransportResponse(200, headers, bytes, sender, total));
    }

    static C4CarrierCandidate networkEvidence(Dispatch dispatch, String evidence, byte[] bytes) {
        var candidate = parseCarrier(C4RelayAttestation.PRINCIPAL, evidence, bytes);
        var signed = candidate.envelope().attestation();
        var decision = dispatch.decision();
        check(candidate.envelope().mode() == C4CarrierEnvelope.Mode.RELAY
                && decision.correlationId().equals(signed.correlationId())
                && decision.authorizationId().equals(signed.authorizationId())
                && signed.instructionSha256().equals(dispatch.digest())
                && TestIssuerHandler.ISSUER.equals(signed.signingPrincipal()));
        return candidate;
    }
}
