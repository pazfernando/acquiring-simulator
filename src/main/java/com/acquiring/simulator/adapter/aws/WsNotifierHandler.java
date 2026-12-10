package com.acquiring.simulator.adapter.aws;

import com.acquiring.simulator.console.ConsoleHistoryMandateRegistry.Mandate;
import com.acquiring.simulator.console.ConsolePrincipal;
import com.acquiring.simulator.domain.event.EventContext;
import com.acquiring.simulator.domain.event.EventTableKeys;
import com.acquiring.simulator.domain.event.EventValidator;
import com.acquiring.simulator.domain.event.CanonicalEvent;
import com.acquiring.simulator.domain.event.CanonicalEventCodec;
import com.amazonaws.services.lambda.runtime.Context;
import com.amazonaws.services.lambda.runtime.RequestStreamHandler;
import com.fasterxml.jackson.databind.JsonNode;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.URI;
import java.nio.charset.StandardCharsets;
import java.time.Clock;
import java.time.Duration;
import java.time.Instant;
import java.util.HashMap;
import java.util.Map;
import java.util.regex.Pattern;
import software.amazon.awssdk.core.SdkBytes;
import software.amazon.awssdk.services.apigatewaymanagementapi.ApiGatewayManagementApiClient;
import software.amazon.awssdk.services.apigatewaymanagementapi.model.GoneException;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;
import software.amazon.awssdk.services.dynamodb.model.ConditionalCheckFailedException;

/** Test WebSocket lifecycle and Streams callback. Has no journal or financial send collaborator. */
public final class WsNotifierHandler implements RequestStreamHandler {
    private static final String CONNECTIONS = "WS#test";
    private static final Pattern PARTITION = Pattern.compile(
            "^ENV#test#ACQ#([A-Za-z0-9._:-]{1,128})#MID#([A-Za-z0-9._:-]{1,128})#TX#([A-Za-z0-9._:-]{1,128})$");
    private static final int MAX_CONNECTIONS_PER_BATCH = 100;
    private final Clock clock = Clock.systemUTC();
    private final DynamoDbClient db;
    private final HostedDemoMandates mandates;
    private final DynamoEventHistoryReader history;
    private final ApiGatewayManagementApiClient management;
    private final String table;
    private final String eventTable;
    private final String stream;
    private final String ttl;
    private final String protocol;

    public WsNotifierHandler() {
        if (!"test".equals(AwsRuntime.env("ENVIRONMENT"))) {
            throw new IllegalStateException("notification runtime requires test");
        }
        var endpoint = URI.create(AwsRuntime.env("WS_MANAGEMENT_ENDPOINT"));
        if (!"https".equals(endpoint.getScheme()) || endpoint.getHost() == null
                || !endpoint.getRawPath().isEmpty() || endpoint.getRawUserInfo() != null
                || endpoint.getRawQuery() != null || endpoint.getRawFragment() != null) {
            throw new IllegalStateException("invalid notification callback endpoint");
        }
        table = AwsRuntime.env("CONNECTIONS_TABLE");
        ttl = AwsRuntime.env("CONNECTIONS_TTL_ATTRIBUTE");
        protocol = AwsRuntime.env("SUBPROTOCOL_NAME");
        eventTable = AwsRuntime.env("EVENT_TABLE");
        stream = AwsRuntime.env("EVENT_STREAM_ARN");
        db = AwsRuntime.db();
        history = new DynamoEventHistoryReader(db, eventTable);
        mandates = new HostedDemoMandates(db, AwsRuntime.env("REGISTRY_TABLE"),
                AwsRuntime.env("OIDC_ISSUER_URL"), AwsRuntime.env("DEMO_SUBJECT"));
        management = ApiGatewayManagementApiClient.builder().endpointOverride(endpoint).build();
    }

    record Subscription(String requestId, String subscriptionId, String transactionId) { }
    record Ack(long headSequence, long firstRetainedSequence, long expiryRevision) { }
    record Lease(ConsolePrincipal principal, Mandate mandate, long expiry, String epoch,
                 Subscription subscription, Ack ack, boolean retired) { }

    @Override
    public void handleRequest(InputStream input, OutputStream output, Context context) throws IOException {
        JsonNode event = GatewayRequestAuthorizer.readEvent(input);
        if (event.has("Records")) {
            if (!event.get("Records").isArray()) {
                throw new IllegalArgumentException("invalid notification delivery");
            }
            for (var record : event.get("Records")) {
                if (!stream.equals(record.path("eventSourceARN").asText())) {
                    throw new IllegalArgumentException("unexpected notification source");
                }
                if ("INSERT".equals(record.path("eventName").asText())) {
                    publish(record.path("dynamodb").path("Keys"));
                }
            }
            output.write("{}".getBytes(StandardCharsets.UTF_8));
            return;
        }
        try {
            write(output, route(event));
        } catch (ConditionalCheckFailedException concurrentControl) {
            write(output, Map.of("statusCode", 409));
        } catch (IllegalArgumentException malformedControl) {
            write(output, Map.of("statusCode", 400));
        }
    }

    private Map<String, Object> route(JsonNode event) {
        var context = event.path("requestContext");
        String connection = context.path("connectionId").asText("");
        if (!connection.matches("[A-Za-z0-9_=-]{1,128}")) {
            return Map.of("statusCode", 400);
        }
        String action = context.path("routeKey").asText("");
        if ("$connect".equals(action) && "CONNECT".equals(context.path("eventType").asText())) {
            var lease = WireJson.read(context.path("authorizer").path("lease").asText(""), Lease.class);
            if (lease.subscription() != null || lease.retired() || !current(lease)) {
                return Map.of("statusCode", 403);
            }
            save(connection, null, lease);
            return Map.of("statusCode", 200, "headers", Map.of("Sec-WebSocket-Protocol", protocol));
        }
        var old = read(connection);
        if (old == null) return Map.of("statusCode", 404);
        if ("$disconnect".equals(action)) {
            retire(connection, old);
            return Map.of("statusCode", 200);
        }
        if (!current(old)) {
            closeRevoked(connection, old);
            return Map.of("statusCode", 403);
        }
        String body = event.path("body").asText("");
        if (body.length() > 4096) return Map.of("statusCode", 400);
        var request = WireJson.tree(body);
        if ("ready".equals(action) && "ready".equals(request.path("action").asText())) {
            send(connection, old, Map.of("version", 1, "action", "ready",
                    "connectionEpoch", old.epoch(), "environmentId", "test"));
            return Map.of("statusCode", 200);
        }
        if (!old.epoch().equals(request.path("connectionEpoch").asText())
                || !"test".equals(request.path("environmentId").asText())
                || request.path("version").asInt() != 1
                || !old.mandate().acquirerRef().equals(request.at("/context/acquirerRef").asText())
                || !old.mandate().merchantRef().equals(request.at("/context/merchantRef").asText())) {
            return Map.of("statusCode", 403);
        }
        var requested = new Subscription(request.path("requestId").asText(""),
                request.path("subscriptionId").asText(""), request.path("transactionId").asText(""));
        if (!safeRef(requested.requestId()) || !safeRef(requested.subscriptionId())
                || !safeRef(requested.transactionId())) {
            return Map.of("statusCode", 400);
        }
        if ("unsubscribe".equals(action) && !old.retired() && old.subscription() != null
                && old.subscription().subscriptionId().equals(requested.subscriptionId())
                && old.subscription().transactionId().equals(requested.transactionId())
                && !old.subscription().requestId().equals(requested.requestId())
                && request.path("generation").asInt() == 1) {
            save(connection, old, new Lease(old.principal(), old.mandate(), old.expiry(),
                    old.epoch(), old.subscription(), old.ack(), true));
            return Map.of("statusCode", 200);
        }
        // One active transaction per test socket. A different target needs a fresh authenticated epoch.
        if (!"subscribe".equals(action) || old.retired()
                || (old.subscription() != null && !old.subscription().equals(requested))) {
            return Map.of("statusCode", 409);
        }
        if (old.subscription() == null) {
            var reserved = new Lease(old.principal(), old.mandate(), old.expiry(),
                    old.epoch(), requested, null, false);
            save(connection, old, reserved);
            old = reserved;
        }
        if (old.ack() == null) {
            var head = DynamoEventStore.readHead(db, eventTable, target(old));
            var ack = new Ack(head.map(value -> value.lastSequence()).orElse(0L),
                    head.map(value -> value.firstRetainedSequence()).orElse(1L),
                    head.map(value -> value.expiryRevision()).orElse(0L));
            var active = new Lease(old.principal(), old.mandate(), old.expiry(),
                    old.epoch(), requested, ack, false);
            save(connection, old, active);
            old = active;
        }
        var response = frame("subscribed", old);
        response.put("headSequence", old.ack().headSequence());
        response.put("firstRetainedSequence", old.ack().firstRetainedSequence());
        response.put("expiryRevision", old.ack().expiryRevision());
        send(connection, old, response);
        return Map.of("statusCode", 200);
    }

    private void publish(JsonNode keys) {
        var partition = PARTITION.matcher(keys.at("/pk/S").asText());
        String sort = keys.at("/sk/S").asText();
        if (!partition.matches() || !sort.matches("E#[0-9]{12}")) return;
        long sequence = Long.parseLong(sort.substring(2));
        if (sequence == 0) return;
        var target = new EventContext("test", partition.group(1), partition.group(2), partition.group(3));
        var rows = history.readRange(target, sequence - 1, sequence, 1);
        if (rows.isEmpty()) return;
        var row = rows.getFirst();
        if (!clock.instant().isBefore(Instant.parse(row.wrapper().collectedAt()).plus(Duration.ofDays(7)))) return;
        var record = WireJson.read(row.canonicalJson(), CanonicalEvent.class);
        new EventValidator().validateWrapper(row.wrapper(), record);
        if (!target.acquirerRef().equals(record.acquirerRef()) || !target.merchantRef().equals(record.merchantRef())
                || !target.transactionId().equals(record.transactionId())
                || !row.canonicalJson().equals(CanonicalEventCodec.canonicalJson(record))) {
            return;
        }
        var candidates = db.query(b -> b.tableName(table).consistentRead(true)
                .keyConditionExpression("pk = :pk").expressionAttributeValues(Map.of(":pk", text(CONNECTIONS)))
                .limit(MAX_CONNECTIONS_PER_BATCH)).items();
        for (var item : candidates) {
            var lease = decode(item);
            if (lease == null || lease.retired() || lease.ack() == null || !target.equals(target(lease))) continue;
            var message = frame("event", lease);
            message.put("authority", "RECORDED_EVENT");
            message.put("sourceSequence", sequence);
            message.put("eventId", record.eventId());
            message.put("producerId", record.producerId());
            message.put("eventSha256", row.wrapper().eventSha256());
            message.put("record", WireJson.tree(row.canonicalJson()));
            send(item.get("sk").s(), lease, message);
        }
    }

    private static boolean safeRef(String value) {
        return value.matches("[A-Za-z0-9._:-]{1,128}");
    }

    private static EventContext target(Lease lease) {
        return new EventContext("test", lease.mandate().acquirerRef(), lease.mandate().merchantRef(),
                lease.subscription().transactionId());
    }

    private static Map<String, Object> frame(String action, Lease lease) {
        var subscription = lease.subscription();
        return new HashMap<>(Map.of("version", 1, "action", action, "environmentId", "test",
                "connectionEpoch", lease.epoch(), "generation", 1, "requestId", subscription.requestId(),
                "subscriptionId", subscription.subscriptionId(), "transactionId", subscription.transactionId(),
                "context", Map.of("acquirerRef", lease.mandate().acquirerRef(),
                        "merchantRef", lease.mandate().merchantRef())));
    }

    private boolean current(Lease lease) {
        try {
            return lease.mandate().terminalRef() == null && live(lease)
                    && lease.mandate().equals(mandates.currentMandate(lease.principal(), "test")) && live(lease);
        } catch (RuntimeException unavailable) {
            return false;
        }
    }

    private boolean live(Lease lease) {
        return clock.instant().getEpochSecond() < lease.expiry();
    }

    private void send(String connection, Lease expected, Map<String, Object> message) {
        byte[] bytes = WireJson.write(message).getBytes(StandardCharsets.UTF_8);
        if (bytes.length > 4096 || !expected.equals(read(connection))) return;
        if (!current(expected)) {
            closeRevoked(connection, expected);
            return;
        }
        try {
            management.postToConnection(b -> b.connectionId(connection).data(SdkBytes.fromByteArray(bytes)));
        } catch (GoneException gone) {
            retire(connection, expected);
        }
    }

    private void closeRevoked(String connection, Lease lease) {
        if (!retire(connection, lease)) return;
        try {
            management.deleteConnection(b -> b.connectionId(connection));
        } catch (GoneException gone) {
            // A prior disconnect already closed this connection.
        }
    }

    private Lease read(String connection) {
        return decode(db.getItem(b -> b.tableName(table).key(key(connection)).consistentRead(true)).item());
    }

    private static Lease decode(Map<String, AttributeValue> item) {
        return item.isEmpty() ? null : WireJson.read(item.get("lease").s(), Lease.class);
    }

    private void save(String connection, Lease previous, Lease lease) {
        var item = new HashMap<>(key(connection));
        item.put("lease", text(WireJson.write(lease)));
        item.put(ttl, AttributeValue.fromN(Long.toString(lease.expiry())));
        db.putItem(b -> {
            b.tableName(table).item(item);
            if (previous == null) {
                b.conditionExpression("attribute_not_exists(pk)");
            } else {
                b.conditionExpression("lease = :previous").expressionAttributeValues(
                        Map.of(":previous", text(WireJson.write(previous))));
            }
        });
    }

    private boolean retire(String connection, Lease lease) {
        try {
            db.deleteItem(b -> b.tableName(table).key(key(connection))
                    .conditionExpression("lease = :previous").expressionAttributeValues(
                            Map.of(":previous", text(WireJson.write(lease)))));
            return true;
        } catch (ConditionalCheckFailedException changed) {
            // Never retire a more recent state observed by another invocation.
            return false;
        }
    }

    private static Map<String, AttributeValue> key(String connection) {
        return Map.of("pk", text(CONNECTIONS), "sk", text(connection));
    }

    private static AttributeValue text(String value) {
        return AttributeValue.fromS(value);
    }

    private static void write(OutputStream output, Map<String, Object> response) throws IOException {
        output.write(WireJson.write(response).getBytes(StandardCharsets.UTF_8));
    }
}
