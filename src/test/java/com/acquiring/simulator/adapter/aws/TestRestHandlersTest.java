package com.acquiring.simulator.adapter.aws;

import com.acquiring.simulator.channel.*;
import com.acquiring.simulator.console.*;
import com.acquiring.simulator.domain.model.*;
import com.amazonaws.services.lambda.runtime.RequestStreamHandler;
import java.io.*;
import java.nio.charset.StandardCharsets;
import java.time.*;
import java.util.*;
import java.util.concurrent.atomic.AtomicInteger;
import org.junit.jupiter.api.Test;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;
import static com.acquiring.simulator.adapter.aws.DynamoAuthorizationRepository.text;
import static org.junit.jupiter.api.Assertions.*;

class TestRestHandlersTest {
    private static final Instant NOW = Instant.parse("2026-12-17T12:00:00Z");
    private static final Clock CLOCK = Clock.fixed(NOW, ZoneOffset.UTC);
    private static final String ISSUER = "https://auth.test.invalid/realms/acq-test";
    private static final String C1 = """
            {"contractVersion":"1","operation":"A","correlationId":"CORR-CONSOLE-1",
             "acquirerRef":"ACQ-SIM-001","merchantRef":"MERCH-SIM-001","terminalRef":"TERM-SIM-001",
             "paymentRef":"PURCHASE-1","credentialFixtureRef":"SIM-APP-001","amount":"10.00","currency":"USD",
             "entryMode":"simulated-contact","cvm":"simulated-verified","cryptogramPresent":true}""";
    private final byte[] bytes = C1.getBytes(StandardCharsets.UTF_8);
    private final ChannelAuthorizationRequest c = ChannelRequestValidator.validate(bytes);
    private final TestMandates.Binding binding = TestMandates.issue(
            new ConsolePrincipal(ISSUER,"demo","console-demo","acq-test-console",Set.of("console.demo"),NOW.plusSeconds(30)),
            new ConsoleHistoryMandateRegistry.Mandate("demo",1,c.acquirerRef(),c.merchantRef(),c.terminalRef()),
            c, bytes, NOW);
    private final Map<String,AttributeValue> current = new HashMap<>(Map.of(
            "status", text("ACTIVE"), "registryVersion", AttributeValue.fromN("1"), "mandateId",text("demo"),
            "acquirerRef", text(c.acquirerRef()), "merchantRef",text(c.merchantRef()), "terminalRef",text(c.terminalRef())));
    private static final String CONSOLE_SUB = "e8b294a4-10e7-4f01-a181-e9dba58fdc13";
    private static final String ACL_SUB = "f0f28991-039f-411d-8764-ce016c97a3bb";
    private final TestMandates grants = new TestMandates(ISSUER,"demo",CONSOLE_SUB,ACL_SUB,(pk,sk) -> {
        if (pk.equals("ENV#test#MANDATE#"+binding.mandateRef())) return Map.of("payload",text(WireJson.write(binding)));
        if (pk.equals("ENV#test#DEMO")) return current;
        var grant = new HashMap<>(current);
        String client = pk.substring(pk.lastIndexOf('#')+1);
        if (!Set.of("svc-console","svc-acl").contains(client)) return Map.of();
        boolean console = client.equals("svc-console");
        grant.put("subject",text(console ? CONSOLE_SUB : ACL_SUB));
        grant.put("clientId",text(client));
        grant.put("scope",text(console ? "console.dispatch" : "sim.iso87a.authorize"));
        return grant;
    });
    private final AtomicInteger sends = new AtomicInteger();
    private final com.acquiring.simulator.console.jwt.SyntheticServiceTokens tokens =
            new com.acquiring.simulator.console.jwt.SyntheticServiceTokens(ISSUER,CLOCK,CONSOLE_SUB,ACL_SUB);

    private int invoke(boolean processor, String body, String token, String ref, boolean revoke) throws IOException {
        String client = processor ? "svc-acl" : "svc-console";
        String domain = processor ? "processor.test.invalid" : "acl.test.invalid";
        var headers = new HashMap<>(Map.of("Content-Type",processor ? "application/octet-stream" : "application/json",
                "Authorization",token,TestMandates.HEADER,ref));
        if (processor) headers.put("X-Simulator-Profile",HttpApiV2RequestDecoder.PROFILE);
        var event = Map.of("path",processor ? HttpApiV2RequestDecoder.INTERNAL_PATH : ConsoleAuthorizationRoute.PATH,
                "requestContext",Map.of("domainName",domain,"stage","v1","authorizer",Map.of("principalId",client)),
                "httpMethod","POST","body",body,"isBase64Encoded",processor,"headers",headers);
        var verifier = tokens.verifier(processor);
        var rest = new TestRest(processor, grants,
                e -> MtlsAuthorizerHandler.verify(e,domain,client,
                        processor ? "sim.iso87a.authorize" : "console.dispatch", CLOCK,verifier,
                        ignored -> grants.read().apply("ENV#test#SERVICE#"+client,"CLIENT")),
                request -> {
                    if (processor) TestPurchase.bind(request, dispatch(), row(), original(), NOW);
                    request.recheck().run();
                    sends.incrementAndGet();
                    if (revoke) current.put("status",text("REVOKED"));
                    return TestRest.Reply.json(200,"{}");
                },CLOCK,domain,"");
        RequestStreamHandler handler = processor ? new TestProcessorHandler(rest) : new TestAclHandler(rest);
        var out = new ByteArrayOutputStream();
        handler.handleRequest(new ByteArrayInputStream(WireJson.write(event).getBytes(StandardCharsets.UTF_8)),out,null);
        return WireJson.tree(out.toString(StandardCharsets.UTF_8)).get("statusCode").asInt();
    }

    private AuthorizationRecord row() {
        return row(c.credentialFixtureRef(), NOW);
    }

    private AuthorizationRecord row(String fixture, Instant dispatched) {
        return new AuthorizationRecord("AUTH-1","key",c.acquirerRef(),c.merchantRef(),c.paymentRef(),c.amountMinor(),
                c.currency(),fixture,c.terminalRef(),c.entryMode(),c.cvm(),true,RiskIndicator.PASS,
                Route.DOMESTIC,"fingerprint",1,AuthorizationState.AWAITING,DecisionSource.NONE,null,"CORR-1",NOW,dispatched,
                null,NOW.plusSeconds(86400));
    }

    private byte[] original() {
        return new SyntheticInstructionMaterializer().materialize(row(),"CORR-1",NOW);
    }

    private TestPurchase.Dispatch dispatch() {
        return new TestPurchase.Dispatch(binding.mandateRef(),TestMandates.hash(original()),
                new SimulatedDecisionRequest("AUTH-1","CORR-1",CredentialDecision.APPROVE,Route.DOMESTIC,NOW,
                        Duration.ofSeconds(30)));
    }

    @Test void aclBindsExactBytesAndChecksAgainBeforeDisclosure() throws IOException {
        String token = tokens.bearer(false,Map.of(),false), ref = binding.mandateRef();
        assertEquals(200,invoke(false,C1,token,ref,false));
        assertEquals(403,invoke(false,C1+" ",token,ref,false));
        assertEquals(403,invoke(false,C1,tokens.bearer(true,Map.of(),false),ref,false));
        assertEquals(403,invoke(false,C1,tokens.bearer(false,Map.of(),true),ref,false));
        for (var invalid : List.<Map<String,Object>>of(Map.of("iss","https://foreign.invalid"),
                Map.of("sub",ACL_SUB),Map.of("sub","svc-console"),Map.of("azp","svc-acl"),
                Map.of("sub","foreign"),Map.of("typ","ID"),Map.of("scope","console.dispatch ws.observe"),
                Map.of("exp",NOW.minusSeconds(1).getEpochSecond()))) {
            assertEquals(403,invoke(false,C1,tokens.bearer(false,invalid,false),ref,false));
        }
        assertNotEquals(200,invoke(false,C1,token,UUID.randomUUID().toString(),false));
        assertEquals(403,invoke(false,C1,token,ref,true));
        assertEquals(403,invoke(false,C1,token,ref,false));
        assertEquals(2,sends.get());
    }

    @Test void processorRequiresDurableExactInstructionAndCurrentScope() throws IOException {
        String token = tokens.bearer(true,Map.of(),false), ref = binding.mandateRef();
        String body = Base64.getEncoder().encodeToString(original());
        assertEquals(200,invoke(true,body,token,ref,false));
        String different = new String(original(),StandardCharsets.US_ASCII).replace("PURCHASE-1","PURCHASE-2");
        assertNotEquals(200,invoke(true,Base64.getEncoder().encodeToString(
                different.getBytes(StandardCharsets.US_ASCII)),token,ref,false));
        assertEquals(403,invoke(true,body,tokens.bearer(false,Map.of(),false),ref,false));
        assertEquals(403,invoke(true,body,tokens.bearer(true,Map.of("sub",CONSOLE_SUB),false),ref,false));
        assertEquals(403,invoke(true,body,tokens.bearer(true,Map.of("azp","svc-console"),false),ref,false));
        current.put("terminalRef",text("FOREIGN"));
        assertEquals(403,invoke(true,body,token,ref,false));
        assertEquals(1,sends.get());
    }

    @Test void onlyReleaseSessionCanReadPublishedVersion() throws Exception {
        String reader = "arn:aws:sts::123456789012:assumed-role/Synthetic/test-release";
        var rest = new TestRest(false, grants, e -> fail(), r -> fail(), CLOCK, "acl.test.invalid", reader);
        var context = (com.amazonaws.services.lambda.runtime.Context) java.lang.reflect.Proxy.newProxyInstance(
                getClass().getClassLoader(), new Class<?>[]{com.amazonaws.services.lambda.runtime.Context.class},
                (proxy, method, args) -> method.getName().equals("getFunctionVersion") ? "7" : fail());
        for (String identity : List.of(reader, "", reader+"-other")) {
            var event = Map.of("path","/version","resource","/version","httpMethod","GET",
                    "requestContext",Map.of("domainName","acl.test.invalid","stage","v1",
                            "identity",Map.of("userArn",identity)));
            var out = new ByteArrayOutputStream();
            new TestAclHandler(rest).handleRequest(new ByteArrayInputStream(
                    WireJson.write(event).getBytes(StandardCharsets.UTF_8)),out,context);
            var result = WireJson.tree(out.toString(StandardCharsets.UTF_8));
            assertEquals(identity.equals(reader) ? 200 : 403, result.get("statusCode").asInt());
            assertEquals(identity.equals(reader) ? "{\"version\":\"7\"}" : "{}",result.get("body").asText());
        }
        assertThrows(IllegalArgumentException.class, () -> TestRest.strict(
                "{\"path\":\"/version\",\"path\":\"/version\"}".getBytes(StandardCharsets.UTF_8),Map.class));
    }

    @Test void privateSignedFixturesRoundTripThroughBothTrustBoundaries() throws Exception {
        var generator = java.security.KeyPairGenerator.getInstance("Ed25519");
        var bank = generator.generateKeyPair();
        var network = generator.generateKeyPair();
        String sender = C4RelayAttestation.PRINCIPAL;
        var issuerKey = new C4TrustedPrincipalKey("test","ISSUER-SIM","issuer",C4PrincipalRole.ISSUER_SIM,
                Set.of(c.acquirerRef()),bank.getPublic());
        var relayKey = new C4TrustedPrincipalKey("test",sender,"network",C4PrincipalRole.NETWORK_SIM,
                Set.of(c.acquirerRef()),network.getPublic());
        C4KeyRegistry trust = (env,principal,kid) -> Optional.of(sender.equals(principal) ? relayKey : issuerKey);
        for (var choice : CredentialDecision.values()) {
            String prefix = switch (choice) {case APPROVE -> "APP"; case DECLINE -> "DEC"; case TIMEOUT -> "TMO";};
            var decision = new SimulatedDecisionRequest("AUTH-1","CORR-1",choice,Route.DOMESTIC,
                    NOW.plusMillis(100),Duration.ofSeconds(30));
            var intent = row("SIM-"+prefix+"-001", decision.dispatchedAt());
            var body = new SyntheticInstructionMaterializer().materialize(intent,decision.correlationId(),decision.dispatchedAt());
            var request = new TestIssuerHandler.Instruction(decision, Base64.getEncoder().encodeToString(body));
            var wire = TestRest.strict(WireJson.write(request).getBytes(StandardCharsets.UTF_8),
                    TestIssuerHandler.Instruction.class);
            assertEquals(request,wire);
            assertThrows(SecurityException.class, () -> TestIssuerHandler.issue(wire,NOW.plusMillis(125),"issuer",bank.getPrivate()));
            var direct = TestIssuerHandler.issue(wire,NOW.plusSeconds(1),"issuer",bank.getPrivate());
            if (choice == CredentialDecision.TIMEOUT) {
                assertNull(direct);
                continue;
            }
            var delivery = NOW.plusSeconds(31);
            var relay = TestNetworkHandler.relay(wire,direct,trust,delivery,"network",network.getPrivate());
            var dispatch = new TestPurchase.Dispatch("ref",TestMandates.hash(body),decision);
            var bytes = Base64.getDecoder().decode(relay.body());
            var candidate = TestPurchase.networkEvidence(dispatch,relay.evidence(),bytes);
            var signed = candidate.envelope().attestation();
            assertArrayEquals(TestPurchase.parseCarrier("ISSUER-SIM",direct.evidence(),bytes).envelope().signature(),
                    candidate.envelope().signature());
            var peer = new C4AuthenticatedTransportContext("test",sender);
            var verified = C4EvidenceVerifier.verify(candidate,peer,trust);
            var bound = C4P6SignedFieldBinder.bind(verified,signed,peer,body,bytes);
            assertEquals(choice == CredentialDecision.APPROVE ? "APPROVED" : "DECLINED", bound.result());
            var capacity = new com.acquiring.simulator.domain.event.CriticalCapacity(5,8);
            var receipt = EvidenceReceiptCriticalComposer.withSlotAccounting("journal","events",intent,
                    verified,signed,bound,capacity).receipt();
            assertEquals(bound.result(),receipt.stateAfter());
            assertEquals(TestMandates.hash(body),receipt.instructionSha256());
            var repo = org.mockito.Mockito.mock(DynamoAuthorizationRepository.class);
            var row = intent.withOutcome(AuthorizationState.valueOf(bound.result()), DecisionSource.ISSUER,
                    null, receipt.evidenceAvailableAt());
            org.mockito.Mockito.when(repo.readEvidenceReceipt("test","ISSUER-SIM",intent.id()))
                    .thenReturn(Optional.of(receipt));
            // Both lost HTTP response and replay without a registry pointer.
            TestPurchase.verifyCommitted(repo,row,receipt.journalVersion(),signed.transactionId(),body,null);
            TestPurchase.verifyCommitted(repo,row,receipt.journalVersion(),signed.transactionId(),body,receipt);
            assertThrows(SecurityException.class, () -> TestPurchase.verifyCommitted(
                    repo,row,receipt.journalVersion()+1,signed.transactionId(),body,null));
            assertThrows(SecurityException.class, () -> TestPurchase.verifyCommitted(
                    repo,row,receipt.journalVersion(),"foreign",body,null));
            assertThrows(SecurityException.class, () -> TestPurchase.verifyCommitted(
                    repo,row,receipt.journalVersion(),signed.transactionId(),bytes,null));
            org.mockito.Mockito.when(repo.readEvidenceReceipt("test","ISSUER-SIM",intent.id()))
                    .thenReturn(Optional.empty());
            assertThrows(NoSuchElementException.class, () -> TestPurchase.verifyCommitted(
                    repo,row,receipt.journalVersion(),signed.transactionId(),body,null));
            assertEquals(LateEvidenceCriticalComposer.Timing.DELIVERY_DELAY, LateEvidenceCriticalComposer.classify(
                    Instant.parse(signed.availableAt()), delivery, decision.dispatchedAt().plus(decision.responseTimeout())));
            var forged = TestNetworkHandler.relay(wire,direct,trust,delivery,"network",bank.getPrivate());
            assertThrows(C4VerificationException.class, () -> C4EvidenceVerifier.verify(
                    TestPurchase.networkEvidence(dispatch,forged.evidence(),bytes),peer,trust));
            var late = TestNetworkHandler.relay(wire,
                    TestIssuerHandler.issue(wire,delivery,"issuer",bank.getPrivate()),trust,
                    delivery.plusMillis(1),"network",network.getPrivate());
            var lateBytes = Base64.getDecoder().decode(late.body());
            var received = TestPurchase.networkEvidence(dispatch,late.evidence(),lateBytes);
            var proof = received.envelope().attestation();
            var checked = C4EvidenceVerifier.verify(received,peer,trust);
            var binding = C4P6SignedFieldBinder.bind(checked,proof,peer,body,lateBytes);
            assertEquals(LateEvidenceCriticalComposer.Timing.LATE, LateSignedEvidenceReceiptComposer
                    .withSlotAccounting("journal","events",intent,checked,proof,binding,
                            decision.dispatchedAt().plus(decision.responseTimeout()),delivery.plusMillis(2),
                            received.envelope().relay().receiptId(),capacity).timing());
        }
    }

    @Test void independentIssuerAndRelaySignaturesBindOriginalAndResponse() throws Exception {
        var repo = org.mockito.Mockito.mock(DynamoAuthorizationRepository.class);
        org.mockito.Mockito.when(repo.findById("AUTH-1")).thenReturn(Optional.of(row()));
        var issuer = new com.acquiring.simulator.presenter.LocalSignedIssuerSimulator(
                id -> Optional.of(original()), repo, "test","ISSUER-SIM","issuer-key","EVID");
        issuer.decide(dispatch().decision());
        var chain = issuer.chain();
        assertNotNull(chain,issuer.lastFailure());
        var signed = chain.signed();
        var network = java.security.KeyPairGenerator.getInstance("Ed25519").generateKeyPair();
        String sender = C4RelayAttestation.PRINCIPAL;
        var peer = new C4AuthenticatedTransportContext("test",sender);
        var unsigned = new C4RelayAttestation(sender,"RELAY-1", NOW.plusSeconds(2).toString(),"network-key",
                signed.responseSha256(), signed.canonicalSha256(), new byte[64]);
        var signer = java.security.Signature.getInstance("Ed25519");
        signer.initSign(network.getPrivate());
        signer.update(unsigned.signedBytes());
        var relay = new C4RelayAttestation(sender,"RELAY-1", NOW.plusSeconds(2).toString(),"network-key",
                signed.responseSha256(), signed.canonicalSha256(), signer.sign());
        var envelope = new C4CarrierEnvelope(C4CarrierEnvelope.VERSION, C4CarrierEnvelope.Mode.RELAY,
                signed, signed.keyId(), chain.candidate().envelope().signature(), relay);
        String header = Base64.getEncoder().encodeToString(envelope.toCanonicalBytes());
        var candidate = TestPurchase.networkEvidence(dispatch(),header,chain.response());
        var key = new C4TrustedPrincipalKey("test",sender,"network-key",C4PrincipalRole.NETWORK_SIM,
                Set.of(c.acquirerRef()),network.getPublic());
        C4KeyRegistry trust = (env,principal,kid) -> sender.equals(principal) ? Optional.of(key)
                : chain.registry().resolve(env,principal,kid);
        var verified = C4EvidenceVerifier.verify(candidate,peer,trust);
        assertEquals("APPROVED", C4P6SignedFieldBinder.bind(verified,signed,peer,original(),chain.response()).result());
        assertThrows(C4VerificationException.class, () -> C4EvidenceVerifier.verify(candidate,peer,chain.registry()));
        assertThrows(C4CarrierException.class, () -> TestPurchase.networkEvidence(dispatch(),header,original()));
    }
}
