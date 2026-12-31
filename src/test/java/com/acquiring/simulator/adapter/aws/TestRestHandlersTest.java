package com.acquiring.simulator.adapter.aws;

import com.acquiring.simulator.channel.*;
import com.acquiring.simulator.console.*;
import com.acquiring.simulator.domain.model.*;
import com.acquiring.simulator.domain.event.*;
import com.acquiring.simulator.config.SimulatorProperties.*;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.*;
import static org.mockito.Mockito.*;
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
    // Exercise the real composers and readers with a synthetic item transport. This does
    // not emulate DynamoDB's evaluation of conditions or contention.
    private final Map<String,Map<String,AttributeValue>> rows = new HashMap<>();
    private final List<TransactWriteItemsRequest> transactions = new ArrayList<>();
    private Runnable afterAccess = () -> {};

    private String address(Map<String,AttributeValue> item) {
        return item.get("pk").s()+"/"+item.get("sk").s();
    }

    private DynamoDbClient memory() {
        var db = mock(DynamoDbClient.class, CALLS_REAL_METHODS);
        doAnswer(call -> {
            GetItemRequest get = call.getArgument(0);
            afterAccess.run();
            return GetItemResponse.builder().item(rows.getOrDefault(address(get.key()),Map.of())).build();
        }).when(db).getItem(any(GetItemRequest.class));
        doAnswer(call -> {
            PutItemRequest put = call.getArgument(0);
            if (rows.containsKey(address(put.item())) && "attribute_not_exists(pk)".equals(put.conditionExpression()))
                throw ConditionalCheckFailedException.builder().build();
            rows.put(address(put.item()), put.item());
            afterAccess.run();
            return PutItemResponse.builder().build();
        }).when(db).putItem(any(PutItemRequest.class));
        doAnswer(call -> {
            TransactWriteItemsRequest tx = call.getArgument(0);
            if (transactions.size() == throttleAt) {
                refused++;
                throw ProvisionedThroughputExceededException.builder().build();
            }
            transactions.add(tx);
            for (var item : tx.transactItems()) {
                if (item.put()!=null) rows.put(address(item.put().item()),item.put().item());
            }
            afterAccess.run();
            return TransactWriteItemsResponse.builder().build();
        }).when(db).transactWriteItems(any(TransactWriteItemsRequest.class));
        doAnswer(call -> {
            QueryRequest query = call.getArgument(0);
            var v = query.expressionAttributeValues();
            var items = rows.values().stream().filter(i -> v.get(":pk").equals(i.get("pk")))
                    .filter(i -> !v.containsKey(":from") || (i.get("sk").s().compareTo(v.get(":from").s()) >= 0
                            && i.get("sk").s().compareTo(v.get(":to").s()) <= 0))
                    .sorted(Comparator.comparing(i -> i.get("sk").s())).limit(query.limit()).toList();
            return QueryResponse.builder().items(items).build();
        }).when(db).query(any(QueryRequest.class));
        doReturn(DeleteItemResponse.builder().build()).when(db).deleteItem(any(DeleteItemRequest.class));
        return db;
    }

    @Test void joinedPurchaseReplayTraceAndRecovery() throws Exception {
        joined("ok");
    }

    @Test void firstPurchaseLiveTraceAndRecovery() throws Exception {
        assertTrue(rows.isEmpty());
        observe(memory());
        assertTrue(rows.keySet().stream().noneMatch(k -> k.startsWith("CONFIG#") || k.startsWith("CALLER#")
                || k.startsWith("ENV#test#DEMO") || k.startsWith("ENV#test#SERVICE#")));
    }

    @Test void exactPresenterAndTerminalAreRequiredEvenWithValidRole() {
        var policy = new HostedDemoMandates(ISSUER, HostedDemoMandates.PRESENTER, HostedDemoMandates.Purpose.HTTP);
        var user = new ConsolePrincipal(ISSUER, HostedDemoMandates.PRESENTER, "console-demo",
                "acq-test-console", Set.of("console.demo"), NOW.plusSeconds(30));
        assertNull(policy.currentMandate(null, "test"));
        assertNull(policy.currentMandate(user, "production"));
        assertNull(new HostedDemoMandates(ISSUER, "other", HostedDemoMandates.Purpose.HTTP).currentMandate(user, "test"));
        assertNull(new HostedDemoMandates(ISSUER, user.subject(), HostedDemoMandates.Purpose.OBSERVATION)
                .currentMandate(user, "test"));
        assertNull(policy.currentMandate(new ConsolePrincipal(ISSUER, user.subject(), "console-demo",
                "acq-test-observation", Set.of("ws.observe")), "test"));
        assertNull(policy.currentMandate(new ConsolePrincipal(ISSUER, "other", "console-demo",
                "acq-test-console", Set.of("console.demo")), "test"));
        assertNull(policy.currentMandate(new ConsolePrincipal(ISSUER, user.subject(), "console-demo",
                "acq-test-observation", Set.of("console.demo")), "test"));
        for (String field : List.of("ACQ-SIM-001", "MERCH-SIM-001", "TERM-SIM-001", "test-pos-a")) {
            String redirected = WireJson.write(binding).replace(field, "FOREIGN");
            var service = new TestMandates(ISSUER, user.subject(), CONSOLE_SUB, ACL_SUB,
                    (pk, sk) -> Map.of("payload", text(redirected)));
            assertThrows(SecurityException.class, () -> service.current(binding.mandateRef(), NOW));
        }
    }
    @Test void lateIssuerReturnHasOneCorrelatedReceipt() throws Exception { joined("late"); }
    @Test void lateApprovalAfterRetainedHistoryStillCommitsOnce() throws Exception {
        var context = new EventContext("test",c.acquirerRef(),c.merchantRef(),c.paymentRef());
        String partition = EventTableKeys.eventPartition(context);
        rows.put(partition+"/HEAD", Map.of("lastSequence",AttributeValue.fromN("9"),
                "firstRetainedSequence",AttributeValue.fromN("1"), "expiryRevision",AttributeValue.fromN("0"),
                "ownerTerminal",text(c.terminalRef()), "ownerMandate",text("test-pos-a"),
                "ownerGeneration",AttributeValue.fromN("1")));
        joined("late");
        assertEquals("12",rows.get(partition+"/HEAD").get("lastSequence").n());
        for (int i=10;i<=12;i++) assertTrue(rows.containsKey(partition+"/"+EventTableKeys.eventSortKey(i)));
        for (var tx : transactions) for (var write : tx.transactItems())
            assertTrue(write.put()!=null || write.conditionCheck()!=null);
    }

    @Test void generationsShareAnOrderedHistoryDespiteNotifierFailure() {
        var config = AwsRuntime.AtomicConfig.from(Map.of("EVENT_TABLE","events",
                "ENVIRONMENT","test","BOOT_INSTANCE_ID","QA-1")::get);
        var db = memory();
        var store = new DynamoEventStore(db,config.eventTable(),OperationAManifest.manifest());
        var notifications = new AtomicInteger();
        store.addCommitObserver((context,sequence) -> {
            notifications.incrementAndGet();
            throw new IllegalStateException("notifier unavailable");
        });
        var claims = new DynamoClaimGateway(store,new DynamoAuthorizationRepository(db,"journal"),
                "journal",config.environment(),config.instanceId());
        var context = new EventContext("test",c.acquirerRef(),c.merchantRef(),c.paymentRef());
        for (int generation=1; generation<=10; generation++) {
            var at = NOW.plusSeconds(86401L * generation);
            var claim = new AuthorizationRecord("AUTH-"+generation,"key",c.acquirerRef(),c.merchantRef(),
                    c.paymentRef(),c.amountMinor(),c.currency(),c.credentialFixtureRef(),c.terminalRef(),
                    c.entryMode(),c.cvm(),true,RiskIndicator.PASS,Route.DOMESTIC,"fingerprint",generation,
                    AuthorizationState.AWAITING,DecisionSource.NONE,null,null,at,null,null,at.plusSeconds(86400));
            assertEquals("CLAIMED",claims.claim(claim,"CORR-"+generation,at).status().name());
            assertEquals("REPLAY",claims.claim(claim,"CORR-"+generation,at).status().name());
            assertEquals(generation,notifications.get());
            assertEquals(generation,transactions.size());
            assertEquals(generation,store.head(context).orElseThrow().lastSequence());
            assertEquals(5,transactions.getLast().transactItems().size());
        }
    }
    @Test void lostInvokeCannotProveReturnOrResend() throws Exception { joined("lost"); }
    @Test void functionFailureCannotProveReturnOrResend() throws Exception { joined("error"); }
    @Test void revokedDuringLookupStopsClaim() throws Exception { joined("lookup"); }
    @Test void revokedAfterClaimStopsIntent() throws Exception { joined("intent"); }
    @Test void revokedDuringHeadRaceStopsRetry() throws Exception { joined("race"); }
    private int throttleAt = -1, refused;
    @Test void noBlindClaimRetry() throws Exception { throttleAt=0; joined("throttle"); }
    @Test void cancelledFreshClaimWithoutHeadIsProvenUnsent() throws Exception { joined("cancel"); }
    @Test void noBlindIntentRetry() throws Exception { throttleAt=1; joined("throttle"); }
    @Test void deadlineCrossedDuringReservationStopsSend() throws Exception { joined("deadline"); }
    @Test void assertionExpiresDuringReservationStopsSend() throws Exception { joined("expired"); }
    @Test void usedAssertionCannotSendSecondAuthorization() throws Exception { joined("used"); }
    @Test void delegatedExpiryStopsAtEachProtectedRead() throws Exception {
        for (int read = 1; read <= 4; read++) {
            new TestRestHandlersTest().joined("cutoff", read, 0);
            new TestRestHandlersTest().joined("cutoff", read, 1);
        }
    }
    @Test void delegatedExpiryStopsBetweenReservations() throws Exception {
        joined("cutoff", 5, 0);
        new TestRestHandlersTest().joined("cutoff", 5, 1);
    }
    @Test void deniedBindingStopsSecondReservation() throws Exception { joined("denied", 5, -1); }
    @Test void liveDelegationReservesAndSendsOnce() throws Exception { joined("live", 1, -1); }

    @Test void processorStopsOnChangedTerminal() throws Exception {
        processorWithdrawal(false);
    }

    @Test void processorStopsOnExplicitRefusal() throws Exception {
        processorWithdrawal(true);
    }

    private void processorWithdrawal(boolean refuse) throws Exception {
        joined("cutoff", 1, 0);
        for (int operation = 1; operation <= 6; operation++)
            processorCutoff(operation, 0, -1, refuse);
    }

    @Test void processorExpiryDuringEveryOperationAndGrant() throws Exception {
        joined("cutoff", 1, 0);
        for (int offset : List.of(0, 1)) {
            for (int operation = 1; operation <= 6; operation++)
                processorCutoff(operation, 0, offset, false);
            // Initial grant, one before each protected operation, then before invoke.
            for (int grant = 1; grant <= 8; grant++)
                processorCutoff(Math.max(0, grant - 2), grant, offset, false);
        }
    }

    private void processorCutoff(int permitted, int grant, int offset, boolean refuse) throws Exception {
        var fixture = new TestRestHandlersTest();
        fixture.rows.putAll(rows);
        var db = fixture.memory();
        var saved = rows.entrySet().stream().filter(e -> e.getKey().startsWith("ENV#test#MANDATE#"))
                .findFirst().orElseThrow();
        var payload = saved.getValue().get("payload").s();
        var assertion = WireJson.read(payload, TestMandates.Binding.class);
        var clock = new com.acquiring.simulator.MutableClock(assertion.validUntil().minusMillis(refuse ? 5000 : 1));
        var dispatch = rows.entrySet().stream().filter(e -> e.getKey().startsWith("ENV#test#C2#"))
                .findFirst().orElseThrow().getValue();
        var id = WireJson.read(dispatch.get("payload").s(), TestPurchase.Dispatch.class).decision().authorizationId();
        var original = new DynamoOriginalInstructionReader(db,"journal").readPersistedOriginal0100(id).orElseThrow();
        var event = hop(true,Base64.getEncoder().encodeToString(original),ACL,assertion.mandateRef());
        var operations = new AtomicInteger();
        var lookups = new AtomicInteger();
        fixture.afterAccess = () -> {
            if (operations.incrementAndGet() != permitted || grant != 0) return;
            if (offset >= 0) clock.setInstant(assertion.validUntil().plusMillis(offset));
            else if (!refuse) fixture.rows.put(saved.getKey(),
                    Map.of("payload",text(payload.replace("TERM-SIM-001","FOREIGN"))));
        };
        var access = new TestMandates(ISSUER,HostedDemoMandates.PRESENTER,CONSOLE_SUB,ACL_SUB,(pk,sk) -> {
            assertTrue(clock.instant().isBefore(assertion.validUntil()), "late grant");
            if (lookups.incrementAndGet() == grant) clock.setInstant(assertion.validUntil().plusMillis(offset));
            TestMandates.check(!refuse || operations.get() < permitted);
            return fixture.rows.get(pk+"/"+sk);
        });
        try (var rt = mockStatic(AwsRuntime.class); var cfg = mockStatic(AwsRuntime.AtomicConfig.class);
             var network = mockStatic(TestNetworkHandler.class)) {
            cfg.when(AwsRuntime.AtomicConfig::fromEnvironment).thenReturn(new AwsRuntime.AtomicConfig("events","test","QA-1"));
            rt.when(AwsRuntime::db).thenReturn(mock(DynamoDbClient.class));
            rt.when(AwsRuntime::guardedDb).thenReturn(db);
            rt.when(() -> AwsRuntime.env("JOURNAL_TABLE")).thenReturn("journal");
            rt.when(() -> AwsRuntime.env("REGISTRY_TABLE")).thenReturn("registry");
            var rest = new TestRest(true,access,"abcdefghij",r -> new TestPurchase(r,clock).receive(),
                    clock,"processor.test.invalid",() -> fail());
            var out = new ByteArrayOutputStream();
            new TestProcessorHandler(rest).handleRequest(new ByteArrayInputStream(event.getBytes(StandardCharsets.UTF_8)),out,null);
            var reply = WireJson.tree(out.toString(StandardCharsets.UTF_8));
            assertEquals(403,reply.path("statusCode").asInt());
            assertEquals("{}",reply.path("body").asText());
            assertEquals(permitted,operations.get(),"protected processor operations");
            assertEquals(grant != 0 ? grant : permitted + (offset < 0 ? 2 : 1),lookups.get());
            assertEquals(Math.max(0,permitted-4),fixture.rows.keySet().stream().filter(k -> k.startsWith("ENV#test#SEND#")).count());
            assertTrue(fixture.transactions.isEmpty());
            network.verifyNoInteractions();
        }
    }

    @Test void aclStopsBetweenFreshReadsWritesAndC2() throws Exception {
        for (int offset : List.of(-1, 0, 1)) {
            // Walk through the first C2 write, including the readbacks of both commits.
            for (int boundary = 1; boundary <= 20; boundary++) {
                if (new TestRestHandlersTest().aclCutoff(C1, boundary, offset, false)) break;
                assertTrue(boundary < 20, "C2 not reached");
            }
        }
    }

    @Test void aclDoesNotReadAfterContendedHeadOrDeniedRetry() throws Exception {
        for (int offset : List.of(-1, 0, 1))
            new TestRestHandlersTest().aclCutoff(C1, 4, offset, true);
    }

    @Test void aclStopsWithinUnresolvedAndConfirmedReplay() throws Exception {
        for (String seed : List.of("cutoff", "live")) {
            var fixture = new TestRestHandlersTest();
            fixture.joined(seed, 1, seed.equals("live") ? -1 : 0);
            int reads = seed.equals("live") ? 7 : 6;
            for (int offset : List.of(-1, 0, 1))
                for (int i = 1; i <= reads; i++) fixture.aclCutoff(C1, i, offset, false);
            for (int offset : List.of(0, 1))
                for (int grant : List.of(1, 2, 4)) fixture.aclCutoff(C1, grant, offset, false, true);
        }
    }

    @Test void aclStopsWithinUnsentAndLinkedReplay() throws Exception {
        joined("intent");
        String id = rows.values().stream().filter(r -> r.get("pk").s().startsWith("BIZ#"))
                .findFirst().orElseThrow().get("id").s();
        String linked = C1.replace("true}", "true,\"priorAuthorizationId\":\"" + id + "\"}");
        for (int offset : List.of(0, 1)) {
            for (int i = 1; i <= 6; i++) aclCutoff(C1, i, offset, false);
            for (int i = 1; i <= 5; i++) aclCutoff(linked, i, offset, false);
        }
    }

    private boolean aclCutoff(String body, int boundary, int offset, boolean race) throws Exception {
        return aclCutoff(body, boundary, offset, race, false);
    }

    // Negative offset: still live but explicitly denied on the next authorization check.
    private boolean aclCutoff(String body, int boundary, int offset, boolean race, boolean duringGrant) throws Exception {
        boolean fresh = rows.isEmpty();
        var now = Instant.now();
        var clock = new com.acquiring.simulator.MutableClock(now);
        var payload = body.getBytes(StandardCharsets.UTF_8);
        var assertion = TestMandates.issue(new ConsolePrincipal(ISSUER, HostedDemoMandates.PRESENTER,
                "console-demo","acq-test-console",Set.of("console.demo"),now.plusMillis(1)),
                binding.context(),ChannelRequestValidator.validate(payload),payload,now);
        var calls = new AtomicInteger();
        var grantsRead = new AtomicInteger();
        var access = new TestMandates(ISSUER,HostedDemoMandates.PRESENTER,CONSOLE_SUB,ACL_SUB,(pk,sk) -> {
            assertTrue(clock.instant().isBefore(assertion.validUntil()), "late grant lookup");
            TestMandates.check(offset >= 0 || calls.get() < boundary);
            if (duringGrant && grantsRead.incrementAndGet() == boundary)
                clock.setInstant(assertion.validUntil().plusMillis(offset));
            return Map.of("payload",text(WireJson.write(assertion)));
        });
        var db = memory();
        var guarded = mock(DynamoDbClient.class, org.mockito.AdditionalAnswers.delegatesTo(db));
        var transport = mock(TestAclTransport.class);
        var http = mock(java.net.http.HttpClient.class);
        when(transport.acl()).thenReturn(http);
        afterAccess = () -> {
            assertTrue(clock.instant().isBefore(assertion.validUntil()), "late protected access");
            if (calls.incrementAndGet() == boundary && !duringGrant)
                clock.setInstant(assertion.validUntil().plusMillis(offset));
        };
        if (race) doAnswer(call -> {
            afterAccess.run();
            var none = CancellationReason.builder().code("None").build();
            throw TransactionCanceledException.builder().cancellationReasons(none,none,
                    CancellationReason.builder().code("ConditionalCheckFailed").build()).build();
        }).when(db).transactWriteItems(any(TransactWriteItemsRequest.class));
        try (var rt = mockStatic(AwsRuntime.class); var cfg = mockStatic(AwsRuntime.AtomicConfig.class);
             var client = mockStatic(TestAclTransport.class)) {
            cfg.when(AwsRuntime.AtomicConfig::fromEnvironment).thenReturn(new AwsRuntime.AtomicConfig("events","test","QA-1"));
            rt.when(AwsRuntime::db).thenReturn(db);
            rt.when(AwsRuntime::guardedDb).thenReturn(guarded);
            rt.when(() -> AwsRuntime.env("JOURNAL_TABLE")).thenReturn("journal");
            rt.when(() -> AwsRuntime.env("REGISTRY_TABLE")).thenReturn("registry");
            rt.when(() -> AwsRuntime.env("CONSOLE_SUBJECT")).thenReturn(CONSOLE_SUB);
            rt.when(() -> AwsRuntime.env("OIDC_ISSUER_URL")).thenReturn(ISSUER);
            client.when(() -> TestAclTransport.from(any(),any(),any(),eq(true))).thenReturn(transport);
            var rest = new TestRest(false,access,"abcdefghij",
                    r -> new TestPurchase(r,clock).submit(ChannelRequestValidator.validate(r.body())),
                    clock,"acl.test.invalid",() -> { throw new AssertionError(); });
            var out = new ByteArrayOutputStream();
            rest.handle(new ByteArrayInputStream(hop(false,body,CONSOLE,assertion.mandateRef())
                    .getBytes(StandardCharsets.UTF_8)),out,null);
            var reply = WireJson.tree(out.toString(StandardCharsets.UTF_8));
            assertEquals(403,reply.path("statusCode").asInt());
            assertEquals("{}",reply.path("body").asText());
            if (duringGrant) assertEquals(boundary, grantsRead.get());
            else assertEquals(boundary,calls.get(),"protected accesses at cutoff " + boundary);
            verifyNoInteractions(http);
            if (!fresh) verify(db,never()).transactWriteItems(any(TransactWriteItemsRequest.class));
            boolean c2 = rows.keySet().stream().anyMatch(k -> k.startsWith("ENV#test#C2#"));
            if (fresh && c2) verify(guarded).putItem(any(PutItemRequest.class));
            return c2;
        } finally {
            afterAccess = () -> {};
        }
    }

    private void joined(String scenario) throws Exception {
        joined(scenario, 6, 0);
    }

    private void joined(String scenario, int boundary, int offsetMillis) throws Exception {
        var db = memory();
        var guarded = mock(DynamoDbClient.class, org.mockito.AdditionalAnswers.delegatesTo(db));
        if ("cancel".equals(scenario)) {
            doThrow(TransactionCanceledException.builder().build()).when(db)
                    .transactWriteItems(any(TransactWriteItemsRequest.class));
        }
        if ("lookup".equals(scenario)) {
            doAnswer(call -> {
                invalidated = true;
                return GetItemResponse.builder().build();
            }).when(db).getItem(any(GetItemRequest.class));
        }
        if ("race".equals(scenario)) {
            doAnswer(call -> {
                invalidated = true;
                var none=CancellationReason.builder().code("None").build();
                throw TransactionCanceledException.builder().cancellationReasons(none,none,
                        CancellationReason.builder().code("ConditionalCheckFailed").build()).build();
            }).when(db).transactWriteItems(any(TransactWriteItemsRequest.class));
        }
        var pair = java.security.KeyPairGenerator.getInstance("Ed25519").generateKeyPair();
        var key = mock(TestIssuerKey.class);
        when(key.id()).thenReturn(HttpProbeTest.K);
        when(key.publicKey()).thenReturn(pair.getPublic());
        var http = mock(java.net.http.HttpClient.class);
        var transport = mock(TestAclTransport.class);
        when(transport.acl()).thenReturn(http);
        var observed = new AtomicInteger();
        var assertion = TestMandates.issue(new ConsolePrincipal(ISSUER,HostedDemoMandates.PRESENTER,"console-demo","acq-test-console",
                Set.of("console.demo"),Instant.now().plusSeconds(
                        Set.of("expired","cutoff","denied","live").contains(scenario) ? 15 : 240)),
                binding.context(),c,bytes,Instant.now());
        TestMandates.save(db, "registry", assertion);
        var access = new TestMandates(ISSUER, HostedDemoMandates.PRESENTER, CONSOLE_SUB, ACL_SUB,
                (pk, sk) -> rows.get(pk+"/"+sk));
        var check = (Runnable) () -> {
            if ("intent".equals(scenario) && transactions.size()==1) invalidated = true;
            TestMandates.check(!invalidated);
            TestMandates.check(assertion.equals(access.current(assertion.mandateRef(), Instant.now())));
        };
        var request = new TestRest.Request(assertion,bytes,check);
        var processorClock = new com.acquiring.simulator.MutableClock(NOW);
        var accesses = new AtomicInteger();
        if ("used".equals(scenario)) rows.put("ENV#test#SEND#C1#"+assertion.mandateRef()+"/BINDING",
                Map.of("payload",text("AUTH-previous")));
        try (var rt=mockStatic(AwsRuntime.class); var cfg=mockStatic(AwsRuntime.AtomicConfig.class);
             var client=mockStatic(TestAclTransport.class); var network=mockStatic(TestNetworkHandler.class);
             var kms=mockStatic(TestIssuerKey.class)) {
            cfg.when(AwsRuntime.AtomicConfig::fromEnvironment).thenReturn(
                    new AwsRuntime.AtomicConfig("events","test","QA-1"));
            rt.when(AwsRuntime::db).thenReturn(db);
            rt.when(AwsRuntime::guardedDb).thenReturn(guarded);
            rt.when(()->AwsRuntime.env(anyString())).thenAnswer(call -> switch ((String)call.getArgument(0)) {
                case "CONSOLE_SUBJECT" -> CONSOLE_SUB;
                case "ACL_SUBJECT" -> ACL_SUB;
                case "JOURNAL_TABLE" -> "journal";
                case "REGISTRY_TABLE" -> "registry";
                case "OIDC_ISSUER_URL" -> ISSUER;
                case "DEMO_SUBJECT" -> HostedDemoMandates.PRESENTER;
                default -> throw new AssertionError();
            });
            kms.when(TestIssuerKey::hosted).thenReturn(key);
            client.when(()->TestAclTransport.from(any(),any(),any(),eq(true))).thenReturn(transport);
            network.when(()->TestNetworkHandler.invoke(eq("MASTERCARD_FUNCTION"),any())).thenAnswer(call -> {
                afterAccess = () -> {};
                assertEquals(1,observed.incrementAndGet());
                if ("lost".equals(scenario)) throw new IllegalStateException("lost invoke");
                if ("error".equals(scenario)) throw new SecurityException("function error");
                TestIssuerHandler.Instruction instruction = call.getArgument(1);
                processorClock.setInstant(instruction.decision().dispatchedAt().plusSeconds(
                        "late".equals(scenario) ? 32 : "live".equals(scenario) ? 16 : 2));
                var at = Instant.ofEpochSecond(instruction.decision().dispatchedAt().getEpochSecond()
                        + ("late".equals(scenario) ? 31 : 1));
                return new TestNetworkHandler.Return(TestIssuerHandler.issue(instruction,at,key.id(),data -> {
                    var signer=java.security.Signature.getInstance("Ed25519");
                    signer.initSign(pair.getPrivate());
                    signer.update(data);
                    return signer.sign();
                }),"relay-123","7");
            });
            when(http.send(any(),any())).thenAnswer(call -> {
                var original = rows.values().stream().filter(i -> i.containsKey("payload")
                        && i.get("pk").s().startsWith("ENV#test#C2#")).findFirst().orElseThrow();
                var d = WireJson.read(original.get("payload").s(),TestPurchase.Dispatch.class).decision();
                var body = new DynamoOriginalInstructionReader(db,"journal").readPersistedOriginal0100(d.authorizationId()).orElseThrow();
                processorClock.setInstant(d.dispatchedAt());
                // C2, C1 digest, META, ORIGINAL, SEND, SEND#C1. Advance on I/O, not clock calls.
                afterAccess = () -> {
                    if (accesses.incrementAndGet() != boundary) return;
                    switch (scenario) {
                        case "deadline" -> processorClock.setInstant(d.dispatchedAt().plusSeconds(30));
                        case "expired", "cutoff", "live" ->
                            processorClock.setInstant(assertion.validUntil().plusMillis(offsetMillis));
                    }
                };
                Runnable current = () -> {
                    TestMandates.check(processorClock.instant().isBefore(assertion.validUntil()));
                    TestMandates.check(!"denied".equals(scenario) || accesses.get() < boundary);
                    check.run();
                };
                try {
                    var result = new TestPurchase(new TestRest.Request(assertion,body,current),processorClock).receive();
                    assertEquals(200,result.statusCode());
                    throw new IOException("reply lost after receipt");
                } finally {
                    afterAccess = () -> {};
                }
            });
            if (Set.of("lookup","intent","race").contains(scenario)) {
                assertThrows(SecurityException.class, () -> TestPurchase.authorize(request));
                assertEquals("intent".equals(scenario) ? 1 : 0, transactions.size());
                verify(db,times("lookup".equals(scenario) ? 0 : 1)).transactWriteItems(any(TransactWriteItemsRequest.class));
                verifyNoInteractions(http);
                network.verifyNoInteractions();
                return;
            }
            var answer = TestPurchase.authorize(request);
            if ("cancel".equals(scenario)) {
                assertEquals(503,answer.statusCode());
                var body = WireJson.tree(answer.body());
                assertTrue(body.path("outcome").isNull());
                assertEquals("NOT_DISPATCHED",body.path("disposition").asText());
                assertEquals("BUSINESS_ADMISSION_UNAVAILABLE",body.path("error").asText());
                assertEquals(Set.of("ENV#test#MANDATE#" + assertion.mandateRef() + "/BINDING"), rows.keySet());
                verify(db,times(1)).transactWriteItems(any(TransactWriteItemsRequest.class));
                verifyNoInteractions(http);
                network.verifyNoInteractions();
                return;
            }
            if ("throttle".equals(scenario)) {
                if (throttleAt == 0) assertEquals("UNAVAILABLE",WireJson.tree(answer.body()).path("disposition").asText());
                assertEquals(1,refused);
                verify(guarded,times(throttleAt+1)).transactWriteItems(any(TransactWriteItemsRequest.class));
                assertEquals(throttleAt,transactions.size());
                verifyNoInteractions(http);
                network.verifyNoInteractions();
                return;
            }
            if (Set.of("lost","error","deadline","used","expired","cutoff","denied").contains(scenario)) {
                for (var reply : List.of(answer,TestPurchase.authorize(request))) {
                    assertEquals(202,reply.statusCode(),reply.body());
                    assertEquals("NOT_CONFIRMED",WireJson.tree(reply.body()).path("outcome").asText());
                }
                assertEquals(Set.of("lost","error").contains(scenario) ? 1 : 0,observed.get());
                if (!"used".equals(scenario)) assertEquals(boundary, accesses.get(), scenario);
                assertEquals(2,transactions.size());
                assertFalse(rows.keySet().stream().anyMatch(k -> k.endsWith("/NETWORK_RETURN")));
                verify(http,times(1)).send(any(),any());
                return;
            }
            assertEquals(200,answer.statusCode(),answer.body());
            assertEquals(6, accesses.get());
            var result = WireJson.tree(answer.body());
            assertEquals("APPROVED",result.path("outcome").asText());
            assertEquals("COMPLETED",result.path("disposition").asText());
            if (!"launcher".equals(scenario)) {
                assertEquals("REPLAY",WireJson.tree(TestPurchase.authorize(request).body()).path("disposition").asText());
            }
            assertEquals(3,transactions.size());
            for (var tx : transactions.subList(0,2)) {
                var limit = tx.overrideConfiguration().orElseThrow().apiCallTimeout().orElseThrow();
                assertTrue(limit.isPositive() && limit.compareTo(Duration.ofSeconds(240)) <= 0);
                assertEquals(1,tx.transactItems().stream().filter(i -> i.conditionCheck()!=null).count());
            }
            String id = result.path("authorizationId").asText();
            assertFalse(rows.containsKey("AUTH#"+id+"/NETWORK_RETURN"));
            var audit = rows.get("EVID#test#ISSUER-SIM#"+id+"/NETWORK_RETURN");
            assertNotNull(audit);
            assertTrue(transactions.getLast().transactItems().stream().anyMatch(i -> i.put()!=null && audit.equals(i.put().item())));
            var relay = WireJson.tree(audit.get("payload").s());
            assertEquals("relay-123",relay.path("requestId").asText());
            assertEquals("7",relay.path("executedVersion").asText());
            var receipt = new DynamoAuthorizationRepository(db,"journal").readEvidenceReceipt("test","ISSUER-SIM",id).orElseThrow();
            assertEquals(receipt.canonicalAttestationSha256(),relay.path("canonicalAttestationSha256").asText());
            assertEquals(1,observed.get());
            assertEquals(3,transactions.size());
            verify(http,times(1)).send(any(),any());
        }
    }

    @Test void watchabilityLookupCrossingExpiryCannotSaveOrAcknowledge() throws Exception {
        var db = memory();
        var clock = new com.acquiring.simulator.MutableClock(NOW);
        var policy = new HostedDemoMandates(ISSUER, HostedDemoMandates.PRESENTER, HostedDemoMandates.Purpose.OBSERVATION);
        var ws = new WsNotifierHandler(clock, db, policy, (id, data) -> fail("expired ACK"),
                ignored -> {}, "leases", "events", "stream", "ttl", "trace");
        var lease = new WsNotifierHandler.Lease(new ConsolePrincipal(ISSUER, HostedDemoMandates.PRESENTER,
                "console-demo", "acq-test-observation", Set.of("ws.observe")), binding.context(),
                NOW.plusSeconds(1).getEpochSecond(), "epoch", null, null, false);
        assertEquals(200, invokeWs(ws, Map.of("requestContext", Map.of("routeKey", "$connect",
                "eventType", "CONNECT", "connectionId", "c1", "authorizer", Map.of("lease", WireJson.write(lease))))));
        var initial = Map.copyOf(rows);
        var reads = new AtomicInteger();
        doAnswer(call -> {
            GetItemRequest get = call.getArgument(0);
            if ("events".equals(get.tableName())) {
                reads.incrementAndGet();
                clock.advance(Duration.ofSeconds(1));
            }
            return GetItemResponse.builder().item(rows.getOrDefault(address(get.key()), Map.of())).build();
        }).when(db).getItem(any(GetItemRequest.class));
        var subscribe = Map.of("requestContext", Map.of("routeKey", "subscribe", "connectionId", "c1"),
                "body", WireJson.write(Map.of("version", 1, "action", "subscribe", "connectionEpoch", "epoch",
                        "environmentId", "test", "requestId", "req", "subscriptionId", "sub", "transactionId", c.paymentRef(),
                        "context", Map.of("acquirerRef", c.acquirerRef(), "merchantRef", c.merchantRef()))));
        assertEquals(403, invokeWs(ws, subscribe));
        assertEquals(1, reads.get());
        assertEquals(initial, rows);
    }

    private void observe(DynamoDbClient db) throws Exception {
        var registry = new HostedDemoMandates(ISSUER, HostedDemoMandates.PRESENTER, HostedDemoMandates.Purpose.HTTP);
        var clock = Clock.systemUTC();
        var principal = new ConsolePrincipal(ISSUER,HostedDemoMandates.PRESENTER,"console-demo","acq-test-console",
                Set.of("console.demo"),clock.instant().plusSeconds(120));
        var history = new ConsoleHistoryRoute((header,now)->principal,registry,
                context -> DynamoEventStore.readHead(db,"events",context),
                new DynamoEventHistoryReader(db,"events"),"test",clock);
        var frames = new ArrayList<String>();
        var observation = new HostedDemoMandates(ISSUER, HostedDemoMandates.PRESENTER, HostedDemoMandates.Purpose.OBSERVATION);
        var ws = new WsNotifierHandler(clock,db,observation,(connection,data)->frames.add(new String(data)),
                ignored->{}, "leases","events","stream","ttl","trace");
        var lease = new WsNotifierHandler.Lease(new ConsolePrincipal(ISSUER,HostedDemoMandates.PRESENTER,"console-demo","acq-test-observation",
                Set.of("ws.observe")),binding.context(),clock.instant().plusSeconds(100).getEpochSecond(),"epoch",null,null,false);
        var connection = Map.of("routeKey","$connect","eventType","CONNECT","connectionId","c1",
                "authorizer",Map.of("lease",WireJson.write(lease)));
        var absent = new WsNotifierHandler.Lease(null,binding.context(),lease.expiry(),"epoch",null,null,false);
        assertEquals(403,invokeWs(ws,Map.of("requestContext",Map.of("routeKey","$connect","eventType","CONNECT",
                "connectionId","c1","authorizer",Map.of("lease",WireJson.write(absent))))));
        for (String wrong : List.of(HostedDemoMandates.PRESENTER, "ws.observe", "acq-test-observation")) {
            var invalid = WireJson.write(connection).replace(wrong,"foreign");
            assertEquals(403,invokeWs(ws,Map.of("requestContext",WireJson.tree(invalid))));
        }
        assertEquals(200,invokeWs(ws,Map.of("requestContext",connection)));
        assertEquals(200,invokeWs(ws,Map.of("requestContext",Map.of("routeKey","ready","connectionId","c1"),
                "body",WireJson.write(Map.of("version",1,"action","ready")))));
        assertEquals("ready",WireJson.tree(frames.removeFirst()).path("action").asText());
        var subscribe = Map.of("requestContext",Map.of("routeKey","subscribe","connectionId","c1"),
                "body",WireJson.write(Map.of("version",1,"action","subscribe","connectionEpoch","epoch",
                        "environmentId","test","requestId","req","subscriptionId","sub","transactionId",c.paymentRef(),
                        "context",Map.of("acquirerRef",c.acquirerRef(),"merchantRef",c.merchantRef()))));
        assertEquals(403,invokeWs(ws,WireJson.tree(WireJson.write(subscribe).replace(c.paymentRef(),"unrelated"))));
        assertEquals(403,history.handle(page(0)).status());
        assertEquals(200,invokeWs(ws,subscribe));
        var ack = WireJson.tree(frames.getFirst());
        assertEquals("subscribed",ack.path("action").asText());
        assertEquals(0,ack.path("headSequence").asInt(-1));
        assertEquals(403,history.handle(page(0)).status());
        joined("launcher");
        var partition = EventTableKeys.eventPartition(new EventContext("test",c.acquirerRef(),c.merchantRef(),c.paymentRef()));
        var delivery = Map.of("Records",List.of(Map.of("eventSourceARN","stream","eventName","INSERT",
                "dynamodb",Map.of("Keys",Map.of("pk",Map.of("S",partition),"sk",Map.of("S",EventTableKeys.eventSortKey(3)))))));
        invokeWs(ws,delivery);
        assertEquals(2,frames.size());
        assertEquals("event",WireJson.tree(frames.getLast()).path("action").asText());
        assertEquals(c.paymentRef(),WireJson.tree(frames.getLast()).at("/record/transactionId").asText());
        for (int after=0;after<3;after++) {
            var response=history.handle(page(after));
            assertEquals(200,response.status());
            assertEquals(after+1,WireJson.tree(new String(response.body())).path("coveredThrough").asInt());
        }
        for (var field : List.of("ownerTerminal","ownerMandate","ownerGeneration")) {
            var key = partition+"/HEAD";
            var owner = rows.get(key);
            var foreign = new HashMap<>(owner);
            foreign.put(field,field.equals("ownerGeneration")?AttributeValue.fromN("2"):text("other"));
            rows.put(key,foreign);
            assertEquals(403,history.handle(page(1)).status());
            assertEquals(403,invokeWs(ws,subscribe));
            invokeWs(ws,delivery);
            assertEquals(2,frames.size());
            rows.put(key,owner);
        }
        String last = partition+"/"+EventTableKeys.eventSortKey(3);
        var original = rows.get(last);
        var mixed = new HashMap<>(original);
        mixed.put("payload",text(original.get("payload").s().replace(c.terminalRef(),"OTHER-TERMINAL")));
        mixed.put("eventSha256",text(CanonicalEventCodec.sha256(CanonicalEventJson.parse(mixed.get("payload").s()))));
        rows.put(last,mixed);
        assertEquals(403,history.handle(page(2)).status());
        invokeWs(ws,delivery);
        assertEquals(2,frames.size());
        rows.put(last,original);
        var head = rows.remove(partition+"/HEAD");
        assertEquals(403,history.handle(page(0)).status());
        invokeWs(ws,delivery);
        rows.put(partition+"/HEAD",head);
        var expired = new WsNotifierHandler(Clock.fixed(Instant.ofEpochSecond(lease.expiry()),ZoneOffset.UTC),db,observation,
                (id,data)->frames.add(new String(data)),ignored->{}, "leases","events","stream","ttl","trace");
        invokeWs(expired,delivery);
        assertEquals(2,frames.size());
        rows.remove(partition+"/HEAD");
        assertEquals(403,history.handle(page(1)).status());
        invokeWs(ws,delivery);
        assertEquals(2,frames.size());
    }

    private ConsoleHttpRequest page(int after) {
        return new ConsoleHttpRequest("GET","/console/v1/transactions/"+c.paymentRef()+"/events",
                Map.of("Authorization",List.of("Bearer synthetic")),new byte[0],
                Map.of("after",List.of(Integer.toString(after)),"limit",List.of("1")));
    }

    private int invokeWs(WsNotifierHandler handler,Object event) throws IOException {
        var output=new ByteArrayOutputStream();
        handler.handleRequest(new ByteArrayInputStream(WireJson.write(event).getBytes()),output,null);
        return WireJson.tree(output.toString()).path("statusCode").asInt();
    }
    private static final Instant NOW = Instant.parse("2026-12-17T12:00:00Z");
    private static final Clock CLOCK = Clock.fixed(NOW, ZoneOffset.UTC);
    private static final String ISSUER = "https://auth.test.invalid/realms/acq-test";
    private static final String C1 = """
            {"contractVersion":"1","operation":"A","correlationId":"CORR-CONSOLE-1",
             "acquirerRef":"ACQ-SIM-001","merchantRef":"MERCH-SIM-001","terminalRef":"TERM-SIM-001",
             "paymentRef":"PAY-0123456789abcdef01234567","credentialFixtureRef":"SIM-APP-001","amount":"10.00","currency":"USD",
             "entryMode":"simulated-contact","cvm":"simulated-verified","cryptogramPresent":true}""";
    private final byte[] bytes = C1.getBytes(StandardCharsets.UTF_8);
    private final ChannelAuthorizationRequest c = ChannelRequestValidator.validate(bytes);
    private final TestMandates.Binding binding = TestMandates.issue(
            new ConsolePrincipal(ISSUER,HostedDemoMandates.PRESENTER,"console-demo","acq-test-console",Set.of("console.demo"),NOW.plusSeconds(30)),
            HostedDemoMandates.OWNER,
            c, bytes, NOW);
    private boolean invalidated;
    private static final String ACCOUNT = "123456789012";
    private static final String ROLE = "arn:aws:iam::" + ACCOUNT + ":role/acq-sim-test-";
    private static final String CONSOLE_SUB = ROLE + "console-api", ACL_SUB = ROLE + "acl";
    private static final String SESSION = "arn:aws:sts::" + ACCOUNT + ":assumed-role/acq-sim-test-";
    private static final String CONSOLE = SESSION + "console-api/function", ACL = SESSION + "acl/function";
    private final TestMandates grants = new TestMandates(ISSUER,HostedDemoMandates.PRESENTER,CONSOLE_SUB,ACL_SUB,(pk,sk) -> {
        assertTrue(pk.startsWith("ENV#test#MANDATE#"));
        return Map.of("payload",text(invalidated ? WireJson.write(binding).replace("TERM-SIM-001","FOREIGN")
                : WireJson.write(binding)));
    });
    private final AtomicInteger sends = new AtomicInteger();
    private int invoke(boolean processor, String body, String token, String ref, boolean revoke) throws IOException {
        return invoke(processor,body,token,ref,revoke,java.util.function.UnaryOperator.identity());
    }

    private int invoke(boolean processor, String body, String token, String ref, boolean revoke,
                       java.util.function.UnaryOperator<String> alter) throws IOException {
        String domain = processor ? "processor.test.invalid" : "acl.test.invalid";
        String event = hop(processor,body,token,ref);
        var rest = new TestRest(processor, grants, "abcdefghij",
                request -> {
                    if (processor) TestPurchase.bind(request, dispatch(), row(), original(), NOW, TestPurchase.assertionDigest(binding));
                    request.recheck().run();
                    sends.incrementAndGet();
                    if (revoke) invalidated = true;
                    return TestRest.Reply.json(200,"{}");
                },CLOCK,domain,() -> fail());
        RequestStreamHandler handler = processor ? new TestProcessorHandler(rest) : new TestAclHandler(rest);
        var out = new ByteArrayOutputStream();
        handler.handleRequest(new ByteArrayInputStream(alter.apply(event).getBytes(StandardCharsets.UTF_8)),out,null);
        return WireJson.tree(out.toString(StandardCharsets.UTF_8)).get("statusCode").asInt();
    }

    private static String hop(boolean processor, String body, String token, String ref) {
        String domain = processor ? "processor.test.invalid" : "acl.test.invalid";
        var headers = new HashMap<>(Map.of("Content-Type",processor ? "application/octet-stream" : "application/json",
                TestMandates.HEADER,ref));
        if (processor) headers.put("X-Simulator-Profile",HttpApiV2RequestDecoder.PROFILE);
        String path = processor ? HttpApiV2RequestDecoder.INTERNAL_PATH : ConsoleAuthorizationRoute.PATH;
        var event = Map.of("path",path,"resource",path,
                "requestContext",Map.of("domainName",domain,"stage","v1","apiId","abcdefghij","accountId",ACCOUNT,
                        "resourcePath",path,"httpMethod","POST","identity",Map.of("userArn",token,"accountId",ACCOUNT)),
                "httpMethod","POST","body",body,"isBase64Encoded",processor,"headers",headers);
        return WireJson.write(event);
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

    @Test void hostedPostStopsAtOriginalExpiryEvenAcrossBlockingWork() {
        var post = new ConsoleHttpRequest("POST", ConsoleAuthorizationRoute.PATH,
                Map.of("Authorization", List.of("Bearer synthetic"), "Content-Type", List.of("application/json")), bytes);
        var expiry = binding.validUntil();
        for (String delay : List.of("verification", "mandate", "response", "none")) {
            var clock = new com.acquiring.simulator.MutableClock(NOW);
            var calls = new AtomicInteger();
            var route = new ConsoleAuthorizationRoute((header, now) -> {
                if ("verification".equals(delay)) clock.setInstant(expiry);
                return new ConsolePrincipal(ISSUER, HostedDemoMandates.PRESENTER, "console-demo",
                        "acq-test-console", Set.of("console.demo"), expiry);
            }, (principal, environment) -> {
                assertNotEquals("verification", delay);
                clock.setInstant("mandate".equals(delay) ? expiry : expiry.minusMillis(1));
                return binding.context();
            }, (principal, mandate, request, body, verifiedAt) -> {
                assertEquals(expiry.minusMillis(1), verifiedAt);
                calls.incrementAndGet();
                if ("response".equals(delay)) clock.setInstant(expiry);
                return ConsoleHttpResponse.json(200, "{\"protected\":true}");
            }, ConsoleRateLimitHook.PERMISSIVE, clock);
            var reply = route.handle(post);
            assertEquals("none".equals(delay) ? 200 : 401, reply.status());
            if (reply.status() == 401) assertEquals(0, reply.body().length);
            assertEquals(List.of("none", "response").contains(delay) ? 1 : 0, calls.get());
        }
    }

    @Test void independentlyBindsConsolePurchaseAndDeadlineBeforeSend() {
        for (var changed : List.of(C1.replace("10.00","11.00"), C1.replace(c.paymentRef(),"PAY-0123456789abcdef01234568"),
                C1.replace("SIM-APP-001","SIM-DEC-001"), C1.replace("true}", "true,\"priorAuthorizationId\":\"AUTH-1\"}"))) {
            var data = changed.getBytes(StandardCharsets.UTF_8);
            var assertion = TestMandates.issue(new ConsolePrincipal(ISSUER,HostedDemoMandates.PRESENTER,"console-demo","acq-test-console",
                    Set.of("console.demo"),NOW.plusSeconds(30)), binding.context(),
                    ChannelRequestValidator.validate(data),data,NOW);
            var other = new TestPurchase.Dispatch(assertion.mandateRef(),dispatch().digest(),dispatch().decision());
            assertThrows(SecurityException.class, () -> TestPurchase.bind(
                    new TestRest.Request(assertion,original(),()->{}),other,row(),original(),NOW,TestPurchase.assertionDigest(assertion)));
        }
        var swapped = C1.replace("CORR-CONSOLE-1","CORR-CONSOLE-2").getBytes(StandardCharsets.UTF_8);
        var second = TestMandates.issue(new ConsolePrincipal(ISSUER,HostedDemoMandates.PRESENTER,"console-demo","acq-test-console",
                Set.of("console.demo"),NOW.plusSeconds(30)),binding.context(),
                ChannelRequestValidator.validate(swapped),swapped,NOW);
        var redirected = new TestPurchase.Dispatch(second.mandateRef(),dispatch().digest(),dispatch().decision());
        assertThrows(SecurityException.class, () -> TestPurchase.bind(new TestRest.Request(second,original(),()->{}),
                redirected,row(),original(),NOW,TestPurchase.assertionDigest(binding)));
        var slow = new TestPurchase.Dispatch(binding.mandateRef(),dispatch().digest(),
                new SimulatedDecisionRequest("AUTH-1","CORR-1",CredentialDecision.APPROVE,Route.DOMESTIC,NOW,
                        Duration.ofSeconds(31)));
        assertThrows(SecurityException.class, () -> TestPurchase.bind(
                new TestRest.Request(binding,original(),()->{}),slow,row(),original(),NOW,TestPurchase.assertionDigest(binding)));
    }

    @Test void aclBindsExactBytesAndChecksAgainBeforeDisclosure() throws IOException {
        String token = CONSOLE, ref = binding.mandateRef();
        assertEquals(200,invoke(false,C1,token,ref,false));
        assertEquals(403,invoke(false,C1+" ",token,ref,false));
        for (var wrong : List.of(ACL, "", "Bearer synthetic", CONSOLE.replace(ACCOUNT,"000000000000"),
                CONSOLE.replace("api/", "api-foreign/"), CONSOLE_SUB, SESSION+"release/test-release")) {
            assertEquals(403,invoke(false,C1,wrong,ref,false));
        }
        assertNotEquals(200,invoke(false,C1,token,UUID.randomUUID().toString(),false));
        assertEquals(403,invoke(false,C1,token,ref,true));
        assertEquals(403,invoke(false,C1,token,ref,false));
        assertEquals(2,sends.get());
    }

    @Test void invalidGatewayContextAndForwardedIdentityCannotSend() throws IOException {
        for (var change : Map.of("abcdefghij","otherapi99", "acl.test.invalid","processor.test.invalid",
                "\"v1\"","\"wrong\"", "\"POST\"","\"GET\"", ConsoleAuthorizationRoute.PATH,"/foreign",
                "\"headers\":{","\"headers\":{\"Authorization\":\"Bearer legacy\",",
                "\"identity\":{","\"authorizer\":{\"principalId\":\"svc-console\"},\"identity\":{").entrySet()) {
            assertEquals(403,invoke(false,C1,CONSOLE,binding.mandateRef(),false,
                    json -> json.replace(change.getKey(),change.getValue())));
        }
        assertEquals(0,sends.get());
    }

    @Test void processorRequiresDurableExactInstructionAndCurrentScope() throws IOException {
        String token = ACL, ref = binding.mandateRef();
        String body = Base64.getEncoder().encodeToString(original());
        assertEquals(200,invoke(true,body,token,ref,false));
        String different = new String(original(),StandardCharsets.US_ASCII).replace(c.paymentRef(),"PAY-0123456789abcdef01234568");
        assertNotEquals(200,invoke(true,Base64.getEncoder().encodeToString(
                different.getBytes(StandardCharsets.US_ASCII)),token,ref,false));
        assertEquals(403,invoke(true,body,CONSOLE,ref,false));
        assertEquals(403,invoke(true,body,ACL_SUB,ref,false));
        assertEquals(403,invoke(true,body,"Bearer synthetic",ref,false));
        invalidated = true;
        assertEquals(403,invoke(true,body,token,ref,false));
        assertEquals(1,sends.get());
    }

    private TestReadiness.Versions probe(boolean processor, String version, boolean withMandate, int expected) {
        String body = processor ? Base64.getEncoder().encodeToString(TestReadiness.BODY.getBytes(StandardCharsets.US_ASCII))
                : TestReadiness.BODY;
        var event = WireJson.tree(hop(processor,body,processor ? ACL : CONSOLE,binding.mandateRef()));
        var headers = (com.fasterxml.jackson.databind.node.ObjectNode) event.get("headers");
        if (!withMandate) headers.remove(TestMandates.HEADER);
        if (!processor) headers.put("Content-Type","text/plain");
        headers.put(TestReadiness.HEADER,"v1");
        var rest = new TestRest(processor, grants, "abcdefghij", r -> fail("no purchase"),
                CLOCK, processor ? "processor.test.invalid" : "acl.test.invalid",
                () -> probe(true,"9",false,200).processor());
        var context = mock(com.amazonaws.services.lambda.runtime.Context.class);
        when(context.getFunctionVersion()).thenReturn(version);
        var out = new ByteArrayOutputStream();
        try {
            rest.handle(new ByteArrayInputStream(WireJson.write(event).getBytes(StandardCharsets.UTF_8)),out,context);
        } catch (IOException e) { return fail(e); }
        var response = WireJson.tree(out.toString(StandardCharsets.UTF_8));
        assertEquals(expected, response.path("statusCode").asInt());
        return expected == 200 ? TestReadiness.parse(processor,expected,
                response.path("body").asText().getBytes(StandardCharsets.UTF_8)) : null;
    }

    @Test void onlyReleaseSessionCanReadPublishedVersion() throws Exception {
        String reader = "arn:aws:sts::123456789012:assumed-role/Synthetic/test-release";
        for (String identity : List.of(reader, "", reader+"-other")) {
            var event = Map.of("path","/version","resource","/version","httpMethod","GET",
                    "requestContext",Map.of("domainName","acl.test.invalid","stage","v1","apiId","abcdefghij","resourcePath","/version","httpMethod","GET",
                            "accountId",ACCOUNT,"identity",Map.of("userArn",identity,"accountId",ACCOUNT)));
            var request = WireJson.tree(WireJson.write(event));
            var result = TestReadiness.version(request,"abcdefghij","acl.test.invalid",reader,
                    () -> { assertEquals(reader,identity); return probe(false,"7",false,200); });
            assertEquals(identity.equals(reader) ? 200 : 403, result.statusCode());
            assertEquals(identity.equals(reader) ? "{\"version\":\"7\",\"processor\":\"9\"}" : "{}",result.body());
            if (identity.equals(reader)) {
                var failure = TestReadiness.version(request,"abcdefghij","acl.test.invalid",reader,
                        () -> TestReadiness.parse(false,500,"{\"message\": \"Internal server error\"}".getBytes(StandardCharsets.UTF_8)));
                assertEquals(503,failure.statusCode());
                assertEquals("{\"error\":\"ACL_HTTP_500\"}",failure.body());
            }
        }
        assertThrows(IllegalArgumentException.class, () -> TestRest.strict(
                "{\"path\":\"/version\",\"path\":\"/version\"}".getBytes(StandardCharsets.UTF_8),Map.class));
    }

    @Test void probeCannotAuthorizeOrAcceptAnUnpublishedBackend() {
        for (boolean processor : List.of(true,false)) {
            probe(processor,"7",true,403);
            probe(processor,"$LATEST",false,403);
        }
        for (String invalid : List.of("{}", "{\"version\":\"7\"}", "{\"version\":\"7\",\"processor\":\"$LATEST\"}")) {
            assertThrows(IllegalStateException.class, () ->
                    TestReadiness.parse(false,200,invalid.getBytes(StandardCharsets.UTF_8)));
        }
        assertTrue(transactions.isEmpty());
        assertTrue(rows.isEmpty());
    }

    @Test void readinessForwardsOnlyClosedFailureCodes() {
        for (String reason : List.of("PROCESSOR_HTTP_500", "PROCESSOR_TRANSPORT", "PROCESSOR_HTTP_500 private")) {
            byte[] body = WireJson.write(Map.of("error", reason)).getBytes(StandardCharsets.UTF_8);
            var failure = assertThrows(TestReadiness.Unavailable.class, () -> TestReadiness.parse(false,503,body));
            assertEquals(reason.contains("private") ? "ACL_HTTP_503" : reason,
                    WireJson.tree(failure.reply().body()).path("error").asText());
        }
    }

    @Test void privateSignedFixturesRoundTripThroughBothTrustBoundaries() throws Exception {
        var generator = java.security.KeyPairGenerator.getInstance("Ed25519");
        var bank = generator.generateKeyPair();
        TestIssuerHandler.Signer signer = data -> {
            var signature = java.security.Signature.getInstance("Ed25519");
            signature.initSign(bank.getPrivate());
            signature.update(data);
            return signature.sign();
        };
        String sender = C4RelayAttestation.PRINCIPAL;
        var issuerKey = new C4TrustedPrincipalKey("test","ISSUER-SIM","issuer",C4PrincipalRole.ISSUER_SIM,
                Set.of(c.acquirerRef()),bank.getPublic());
        C4KeyRegistry trust = (env,principal,kid) -> Optional.of(issuerKey);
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
            assertThrows(SecurityException.class, () -> TestIssuerHandler.issue(wire,NOW.plusMillis(125),"issuer",signer));
            var direct = TestIssuerHandler.issue(wire,NOW.plusSeconds(1),"issuer",signer);
            if (choice == CredentialDecision.TIMEOUT) {
                assertNull(direct);
                continue;
            }
            var delivery = NOW.plusSeconds(31);
            var relay = TestRest.strict(WireJson.write(direct).getBytes(StandardCharsets.UTF_8), TestPurchase.Carrier.class);
            var dispatch = new TestPurchase.Dispatch("ref",TestMandates.hash(body),decision);
            var bytes = Base64.getDecoder().decode(relay.body());
            var candidate = TestPurchase.networkEvidence(dispatch,relay.evidence(),bytes);
            var signed = candidate.envelope().attestation();
            assertArrayEquals(TestPurchase.parseCarrier("ISSUER-SIM",direct.evidence(),bytes).envelope().signature(),
                    candidate.envelope().signature());
            var peer = new C4AuthenticatedTransportContext("test",sender);
            var verified = C4EvidenceVerifier.verifyTestNetwork(candidate,peer,trust);
            var bound = C4P6SignedFieldBinder.bind(verified,signed,peer,body,bytes);
            assertEquals(choice == CredentialDecision.APPROVE ? "APPROVED" : "DECLINED", bound.result());
            var receipt = EvidenceReceiptCriticalComposer.create("journal",intent,
                    verified,signed,bound).receipt();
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
            assertThrows(C4VerificationException.class, () -> C4EvidenceVerifier.verify(candidate,peer,trust));
            assertThrows(C4VerificationException.class, () -> C4EvidenceVerifier.verifyTestNetwork(candidate,peer,
                    (e,p,k) -> Optional.empty()));
            var forged = TestIssuerHandler.issue(wire,NOW.plusSeconds(1),"issuer",data -> new byte[64]);
            var doubleHash = TestIssuerHandler.issue(wire,NOW.plusSeconds(1),"issuer",
                    data -> signer.sign(java.security.MessageDigest.getInstance("SHA-512").digest(data)));
            assertThrows(C4VerificationException.class, () -> C4EvidenceVerifier.verifyTestNetwork(
                    TestPurchase.networkEvidence(dispatch,doubleHash.evidence(),bytes),peer,trust));
            assertThrows(SecurityException.class, () -> TestIssuerHandler.issue(wire,NOW.plusSeconds(1),"issuer",
                    data -> { throw new SecurityException(); }));
            assertThrows(C4VerificationException.class, () -> C4EvidenceVerifier.verifyTestNetwork(
                    TestPurchase.networkEvidence(dispatch,forged.evidence(),bytes),peer,trust));
            var late = TestIssuerHandler.issue(wire,delivery,"issuer",signer);
            var lateBytes = Base64.getDecoder().decode(late.body());
            var received = TestPurchase.networkEvidence(dispatch,late.evidence(),lateBytes);
            var proof = received.envelope().attestation();
            var checked = C4EvidenceVerifier.verifyTestNetwork(received,peer,trust);
            var binding = C4P6SignedFieldBinder.bind(checked,proof,peer,body,lateBytes);
            assertEquals(LateEvidenceCriticalComposer.Timing.LATE, LateSignedEvidenceReceiptComposer
                    .create("journal",intent,checked,proof,binding,
                            decision.dispatchedAt().plus(decision.responseTimeout()),delivery.plusMillis(2),
                            "processor-delivery").timing());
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
        assertThrows(C4CarrierException.class, () -> TestPurchase.networkEvidence(dispatch(),header,chain.response()));
        var candidate = C4CarrierParser.parse(new C4TransportResponse(200,Map.of("Content-Type",
                List.of(HttpApiV2RequestDecoder.MEDIA_TYPE), C4CarrierParser.HEADER_NAME,List.of(header)),
                chain.response(),sender,header.length()+100));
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
