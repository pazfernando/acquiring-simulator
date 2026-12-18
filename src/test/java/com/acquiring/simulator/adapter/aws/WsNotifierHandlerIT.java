package com.acquiring.simulator.adapter.aws;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

import com.acquiring.simulator.console.ConsoleHistoryMandateRegistry.Mandate;
import com.acquiring.simulator.console.ConsolePrincipal;
import com.acquiring.simulator.domain.event.CanonicalEventJson;
import com.acquiring.simulator.domain.event.EventContext;
import com.acquiring.simulator.domain.event.EventDurability;
import com.acquiring.simulator.domain.event.EventManifest;
import com.acquiring.simulator.domain.event.EventSubmission;
import com.acquiring.simulator.domain.event.EventTableKeys;
import com.acquiring.simulator.domain.event.EventValidator;
import com.acquiring.simulator.domain.event.OperationAManifest;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import java.io.ByteArrayInputStream;
import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.net.NetworkInterface;
import java.net.URI;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.time.Clock;
import java.time.Instant;
import java.time.ZoneId;
import java.time.ZoneOffset;
import java.util.ArrayList;
import java.util.Collections;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.UUID;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.Executors;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicReference;
import org.junit.jupiter.api.Test;
import software.amazon.awssdk.auth.credentials.AwsBasicCredentials;
import software.amazon.awssdk.auth.credentials.StaticCredentialsProvider;
import software.amazon.awssdk.regions.Region;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.AttributeDefinition;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;
import software.amazon.awssdk.services.dynamodb.model.BillingMode;
import software.amazon.awssdk.services.dynamodb.model.KeySchemaElement;
import software.amazon.awssdk.services.dynamodb.model.KeyType;
import software.amazon.awssdk.services.dynamodb.model.ScalarAttributeType;

class WsNotifierHandlerIT {
    private static final String ISSUER = "https://issuer.example.invalid";
    private static final String STREAM = "synthetic-test-stream";
    private static final String CONNECTION = "CONNECTION-1";
    private static final String OTHER_CONNECTION = "CONNECTION-2";
    private static final EventContext TARGET = new EventContext("test", "ACQ-A", "MERCHANT-A", "TX-001");
    private static final Clock CLOCK = Clock.fixed(Instant.parse("2026-11-18T12:01:00Z"), ZoneOffset.UTC);

    @Test
    void realHandlerReadsRetainedStreamSourceAndReplacesWithoutResurrectingOldControls() throws Exception {
        try (var db = connect()) {
            var fixture = new Fixture(db);
            fixture.open();
            fixture.append(TARGET, 1);
            assertThat(fixture.control("subscribe", "REQ-1", "SUB-1", "TX-001", 0)).isEqualTo(200);
            var ack = fixture.last();
            assertThat(ack.path("headSequence").asLong()).isEqualTo(1);
            long first = ack.path("generation").asLong();

            fixture.append(TARGET, 2);
            fixture.deliver(TARGET, 2);
            var frame = fixture.last();
            assertThat(frame.path("action").asText()).isEqualTo("event");
            assertThat(frame.path("sourceSequence").asLong()).isEqualTo(2);
            assertThat(frame.path("authority").asText()).isEqualTo("RECORDED_EVENT");
            assertThat(frame.at("/record/eventId").asText()).isEqualTo("TX-001-EVENT-2");
            fixture.control("subscribe", "REQ-1", "SUB-1", "TX-001", 0);
            assertThat(fixture.last()).isEqualTo(ack);
            fixture.control("subscribe", "REQ-1", "SUB-1", "TX-002", 0);
            assertThat(fixture.code()).isEqualTo("REQUEST_CONFLICT");
            fixture.control("subscribe", "REQ-2", "SUB-1", "TX-001", 0);
            assertThat(fixture.code()).isEqualTo("SUBSCRIPTION_CONFLICT");
            fixture.control("unsubscribe", "REQ-1", "SUB-1", "TX-001", first);
            assertThat(fixture.code()).isEqualTo("REQUEST_CONFLICT");
            fixture.control("unsubscribe", "RM-1", "SUB-1", "TX-001", first);
            var removed = fixture.last();
            assertThat(removed.path("action").asText()).isEqualTo("unsubscribed");
            assertThat(removed.path("requestId").asText()).isEqualTo("RM-1");

            var replacement = new EventContext("test", "ACQ-A", "MERCHANT-A", "TX-002");
            fixture.append(replacement, 1);
            fixture.control("subscribe", "REQ-3", "SUB-3", "TX-002", 0);
            long second = fixture.last().path("generation").asLong();
            assertThat(second).isGreaterThan(first);
            assertThat(fixture.last().path("headSequence").asLong()).isEqualTo(1);
            fixture.control("unsubscribe", "RM-1", "SUB-1", "TX-001", first);
            assertThat(fixture.last()).isEqualTo(removed);
            fixture.control("unsubscribe", "RM-1", "SUB-1", "TX-001", second);
            assertThat(fixture.code()).isEqualTo("STALE_SUBSCRIPTION");
            fixture.control("subscribe", "REQ-1", "SUB-1", "TX-001", 0);
            assertThat(fixture.code()).isEqualTo("REQUEST_RETIRED");
            int before = fixture.frames.size();
            fixture.deliver(TARGET, 2);
            var foreign = new EventContext("test", "ACQ-B", "MERCHANT-A", "TX-002");
            fixture.append(foreign, 1);
            fixture.deliver(foreign, 1);
            assertThat(fixture.frames).hasSize(before);
            fixture.deliver(replacement, 1);
            assertThat(fixture.last().path("generation").asLong()).isEqualTo(second);
        }
    }

    @Test
    void idleSweepContinuesPastFailedCloseAndRetriesWithoutDisclosing() throws Exception {
        try (var db = connect()) {
            var fixture = new Fixture(db);
            fixture.open();
            fixture.open(OTHER_CONNECTION);
            fixture.append(TARGET, 1);
            assertThat(fixture.control("subscribe", "REQ-1", "SUB-1", "TX-001", 0)).isEqualTo(200);
            assertThat(fixture.control(OTHER_CONNECTION, "subscribe", "REQ-2", "SUB-2", "TX-001", 0))
                    .isEqualTo(200);
            fixture.deliver(TARGET, 1);
            assertThat(fixture.frames).hasSize(4);
            fixture.frames.clear();
            fixture.tick();
            assertThat(fixture.closed).isEmpty();
            fixture.registry("REVOKED");
            fixture.now.set(CLOCK.instant().plusSeconds(15));
            fixture.failClose.set(CONNECTION);
            assertThatThrownBy(fixture::tick).isInstanceOf(IllegalStateException.class)
                    .hasMessage("idle revocation sweep incomplete");
            assertThat(fixture.closed).containsExactly(OTHER_CONNECTION);
            fixture.append(TARGET, 2);
            fixture.deliver(TARGET, 2);
            // Even restoring the registry can't revive an epoch already marked closing.
            fixture.registry("ACTIVE");
            fixture.deliver(TARGET, 2);
            fixture.now.set(CLOCK.instant().plusSeconds(29));
            fixture.failClose.set(null);
            fixture.tick();
            fixture.tick();
            assertThat(fixture.closed).containsExactly(OTHER_CONNECTION, CONNECTION);
            assertThat(fixture.frames).isEmpty();
            assertThat(fixture.control("subscribe", "REQ-1", "SUB-1", "TX-001", 0)).isEqualTo(404);
            assertThat(fixture.control(OTHER_CONNECTION, "subscribe", "REQ-2", "SUB-2", "TX-001", 0))
                    .isEqualTo(404);
        }
    }

    @Test
    void idleTickClosesAtLeaseExpiryWithoutClientActivity() throws Exception {
        try (var db = connect()) {
            var fixture = new Fixture(db);
            fixture.open();
            fixture.now.set(CLOCK.instant().plusSeconds(59));
            fixture.tick();
            assertThat(fixture.closed).isEmpty();
            fixture.now.set(CLOCK.instant().plusSeconds(60));
            fixture.tick();
            assertThat(fixture.closed).containsExactly(CONNECTION);
            assertThat(fixture.frames).isEmpty();
        }
    }

    @Test
    void concurrentRequestsForSameSubscriptionGetOneAckAndOneConflict() throws Exception {
        try (var db = connect(); var tasks = Executors.newVirtualThreadPerTaskExecutor()) {
            var fixture = new Fixture(db);
            fixture.open();
            fixture.append(TARGET, 1);
            var start = new CountDownLatch(1);
            var left = tasks.submit(() -> {
                start.await();
                return fixture.control("subscribe", "REQ-L", "SUB-1", "TX-001", 0);
            });
            var right = tasks.submit(() -> {
                start.await();
                return fixture.control("subscribe", "REQ-R", "SUB-1", "TX-001", 0);
            });
            start.countDown();
            assertThat(List.of(left.get(10, TimeUnit.SECONDS), right.get(10, TimeUnit.SECONDS)))
                    .containsExactlyInAnyOrder(200, 409);
            assertThat(fixture.frames).hasSize(2);
            assertThat(fixture.frames).anySatisfy(frame ->
                    assertThat(frame.path("action").asText()).isEqualTo("subscribed"));
            assertThat(fixture.frames).anySatisfy(frame ->
                    assertThat(frame.path("code").asText()).isEqualTo("SUBSCRIPTION_CONFLICT"));
        }
    }

    @Test
    void unavailableRegistryClosesIdleConnectionWithoutDisclosing() throws Exception {
        try (var db = connect()) {
            var fixture = new Fixture(db);
            fixture.open();
            db.deleteTable(b -> b.tableName(fixture.registry));
            db.waiter().waitUntilTableNotExists(b -> b.tableName(fixture.registry));
            fixture.now.set(CLOCK.instant().plusSeconds(15));
            fixture.tick();
            assertThat(fixture.closed).containsExactly(CONNECTION);
            assertThat(fixture.frames).isEmpty();
        }
    }

    private static DynamoDbClient connect() throws IOException {
        assertThat(System.getenv("H1_NETWORK_NAMESPACE"))
                .isEqualTo(Files.readSymbolicLink(Path.of("/proc/self/ns/net")).toString());
        assertThat(NetworkInterface.networkInterfaces().map(NetworkInterface::getName).toList())
                .containsExactly("lo");
        return DynamoDbClient.builder().endpointOverride(URI.create("http://127.0.0.1:8000"))
                .region(Region.US_EAST_1)
                .credentialsProvider(StaticCredentialsProvider.create(AwsBasicCredentials.create("local", "local")))
                .build();
    }

    private static String table(DynamoDbClient db) {
        String name = "notifier-" + UUID.randomUUID();
        db.createTable(b -> b.tableName(name).billingMode(BillingMode.PAY_PER_REQUEST)
                .attributeDefinitions(AttributeDefinition.builder().attributeName("pk").attributeType(ScalarAttributeType.S).build(),
                        AttributeDefinition.builder().attributeName("sk").attributeType(ScalarAttributeType.S).build())
                .keySchema(KeySchemaElement.builder().attributeName("pk").keyType(KeyType.HASH).build(),
                        KeySchemaElement.builder().attributeName("sk").keyType(KeyType.RANGE).build()));
        db.waiter().waitUntilTableExists(b -> b.tableName(name));
        return name;
    }

    private static final class Fixture {
        final DynamoDbClient db;
        final String registry;
        final String events;
        final Mandate mandate = new Mandate("M-1", 1, "ACQ-A", "MERCHANT-A", "TERMINAL-A");
        final List<JsonNode> frames = Collections.synchronizedList(new ArrayList<>());
        final List<String> closed = new ArrayList<>();
        final AtomicReference<String> failClose = new AtomicReference<>();
        final AtomicReference<Instant> now = new AtomicReference<>(CLOCK.instant());
        final WsNotifierHandler handler;
        final DynamoEventStore store;
        final EventManifest manifest =
                OperationAManifest.manifest();

        Fixture(DynamoDbClient db) {
            this.db = db;
            registry = table(db);
            events = table(db);
            var validator = new EventValidator();
            store = new DynamoEventStore(db, events, manifest, validator, CLOCK, CriticalWriteComposer.NONE,
                    mandate, List::of);
            handler = new WsNotifierHandler(clock(ZoneOffset.UTC), db, new HostedDemoMandates(db, registry, ISSUER, "synthetic"),
                    (connection, bytes) -> {
                        assertThat(connection).isIn(CONNECTION, OTHER_CONNECTION);
                        frames.add(WireJson.tree(new String(bytes, StandardCharsets.UTF_8)));
                    }, connection -> {
                        if (connection.equals(failClose.get())) {
                            throw new IllegalStateException("synthetic callback unavailable");
                        }
                        closed.add(connection);
                    }, table(db), events, STREAM, "expiresAt", "demo-live");
        }

        private Clock clock(ZoneId zone) {
            return new Clock() {
                @Override public ZoneId getZone() { return zone; }
                @Override public Clock withZone(ZoneId otherZone) { return clock(otherZone); }
                @Override public Instant instant() { return now.get(); }
            };
        }

        void registry(String status) {
            db.putItem(b -> b.tableName(registry).item(Map.of(
                    "pk", AttributeValue.fromS("ENV#test#DEMO"), "sk", AttributeValue.fromS("synthetic"),
                    "status", AttributeValue.fromS(status),
                    "mandateId", AttributeValue.fromS(mandate.registryMandateId()),
                    "registryVersion", AttributeValue.fromN("1"),
                    "terminalRef", AttributeValue.fromS(mandate.terminalRef()),
                    "acquirerRef", AttributeValue.fromS(mandate.acquirerRef()),
                    "merchantRef", AttributeValue.fromS(mandate.merchantRef()))));
        }

        void open() throws IOException {
            open(CONNECTION);
        }

        void open(String connection) throws IOException {
            registry("ACTIVE");
            var principal = new ConsolePrincipal(ISSUER, "synthetic", "console-demo", "ws-api", Set.of("ws.observe"));
            var lease = new WsNotifierHandler.Lease(principal, mandate, CLOCK.instant().getEpochSecond() + 60,
                    "EPOCH-1", null, null, false);
            var result = invoke(Map.of("requestContext", Map.of("routeKey", "$connect", "eventType", "CONNECT",
                    "connectionId", connection, "authorizer", Map.of("lease", WireJson.write(lease)))));
            assertThat(result.path("statusCode").asInt()).isEqualTo(200);
        }

        int control(String action, String request, String subscription, String tx, long generation) throws IOException {
            return control(CONNECTION, action, request, subscription, tx, generation);
        }

        int control(String connection, String action, String request, String subscription, String tx,
                    long generation) throws IOException {
            var body = new HashMap<String, Object>(Map.of("version", 1, "action", action, "connectionEpoch", "EPOCH-1",
                    "requestId", request, "subscriptionId", subscription, "environmentId", "test",
                    "transactionId", tx, "context", Map.of("acquirerRef", "ACQ-A", "merchantRef", "MERCHANT-A")));
            if ("unsubscribe".equals(action)) body.put("generation", generation);
            return invoke(Map.of("requestContext", Map.of("routeKey", action, "connectionId", connection),
                    "body", WireJson.write(body))).path("statusCode").asInt();
        }

        void append(EventContext target, int number) throws IOException {
            var source = Path.of("docs/ai-sdlc/work-items/WI-ACQ-OBS-001/vectors/event-vectors.json");
            var payload = (ObjectNode) WireJson.tree(Files.readString(source)).at("/events/0/producerPayload");
            payload.put("eventId", target.transactionId() + "-EVENT-" + number);
            payload.put("producerSequence", number);
            payload.put("transactionId", target.transactionId());
            payload.put("acquirerRef", target.acquirerRef());
            var writer = target.acquirerRef().equals(mandate.acquirerRef()) ? store :
                    new DynamoEventStore(db, events, manifest, new EventValidator(), CLOCK, CriticalWriteComposer.NONE,
                            new Mandate("M-2", 1, target.acquirerRef(), target.merchantRef(), mandate.terminalRef()), List::of);
            writer.append(new EventSubmission(target, CanonicalEventJson.parse(payload.toString(), manifest),
                    EventDurability.TASK_BEST_EFFORT, null, null, "2026-11-18T12:00:00Z",
                    "2026-11-18T12:00:01Z", null));
        }

        void deliver(EventContext target, long sequence) throws IOException {
            invoke(Map.of("Records", List.of(Map.of("eventSourceARN", STREAM, "eventName", "INSERT",
                    "dynamodb", Map.of("Keys", Map.of("pk", Map.of("S", EventTableKeys.eventPartition(target)),
                            "sk", Map.of("S", EventTableKeys.eventSortKey(sequence))))))));
        }

        void tick() throws IOException {
            invoke(Map.of("task", "idle-revocation"));
        }

        String code() { return last().path("code").asText(); }
        JsonNode last() { return frames.getLast(); }

        private JsonNode invoke(Map<String, Object> event) throws IOException {
            var input = new ByteArrayInputStream(WireJson.write(event).getBytes(StandardCharsets.UTF_8));
            var output = new ByteArrayOutputStream();
            handler.handleRequest(input, output, null);
            return WireJson.tree(output.toString(StandardCharsets.UTF_8));
        }
    }
}
