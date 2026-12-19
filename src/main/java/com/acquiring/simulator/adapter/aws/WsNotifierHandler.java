package com.acquiring.simulator.adapter.aws;

import com.acquiring.simulator.console.ConsoleHistoryMandateRegistry.Mandate;
import com.acquiring.simulator.console.ConsolePrincipal;
import com.acquiring.simulator.domain.event.EventContext;
import com.acquiring.simulator.console.ConsoleHistoryMandateRegistry;
import com.acquiring.simulator.domain.event.EventValidator;
import com.acquiring.simulator.domain.event.CanonicalEventJson;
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
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.function.BiConsumer;
import java.util.function.Consumer;
import java.util.regex.Pattern;
import software.amazon.awssdk.core.SdkBytes;
import software.amazon.awssdk.core.retry.RetryPolicy;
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
    private final Clock clock;
    private final DynamoDbClient db;
    private final ConsoleHistoryMandateRegistry mandates;
    private final DynamoEventHistoryReader history;
    @FunctionalInterface
    private interface Post {
        void send(String connection, byte[] bytes, Duration remaining);
    }
    private final Post post;
    private final Consumer<String> disconnect;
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
        db = AwsRuntime.guardedDb();
        history = new DynamoEventHistoryReader(db, eventTable);
        mandates = new HostedDemoMandates(AwsRuntime.env("OIDC_ISSUER_URL"), AwsRuntime.env("DEMO_SUBJECT"),
                HostedDemoMandates.Purpose.OBSERVATION);
        var management = ApiGatewayManagementApiClient.builder().endpointOverride(endpoint).build();
        clock = Clock.systemUTC();
        // A transport retry would skip the lease and routing checks. Keep cleanup independent.
        var delivery = ApiGatewayManagementApiClient.builder().endpointOverride(endpoint)
                .overrideConfiguration(c -> c.retryPolicy(RetryPolicy.none())).build();
        post = (connection, bytes, remaining) -> delivery.postToConnection(
                b -> b.connectionId(connection).data(SdkBytes.fromByteArray(bytes))
                        .overrideConfiguration(c -> c.apiCallTimeout(remaining)));
        disconnect = connection -> management.deleteConnection(b -> b.connectionId(connection));
    }

    WsNotifierHandler(Clock clock, DynamoDbClient db, ConsoleHistoryMandateRegistry mandates,
                      BiConsumer<String, byte[]> post, Consumer<String> disconnect,
                      String table, String eventTable, String stream, String ttl, String protocol) {
        this.clock = clock;
        this.db = db;
        this.mandates = mandates;
        this.post = (connection, bytes, remaining) -> post.accept(connection, bytes);
        this.disconnect = disconnect;
        this.table = table;
        this.eventTable = eventTable;
        this.stream = stream;
        this.ttl = ttl;
        this.protocol = protocol;
        history = new DynamoEventHistoryReader(db, eventTable);
    }

    record Subscription(String requestId, String subscriptionId, String transactionId) { }
    record Ack(long headSequence, long firstRetainedSequence, long expiryRevision) { }
    record Lease(ConsolePrincipal principal, Mandate mandate, long expiry, String epoch,
                 Subscription subscription, Ack ack, boolean retired) { }
    record Control(String action, Subscription tuple, long generation, Ack ack) { }
    record State(Lease lease, String active, Map<String, Control> controls, boolean closing) {
        State change(String active, Control control) {
            var next = new HashMap<>(controls);
            next.put(control.tuple().requestId(), control);
            return new State(lease, active, next, false);
        }
    }
    record Stored(State state, String raw) { }

    @Override
    public void handleRequest(InputStream input, OutputStream output, Context context) throws IOException {
        JsonNode event = GatewayRequestAuthorizer.readEvent(input);
        // Internal tick. API Gateway proxy events always enter through requestContext.
        if (event.isObject() && event.size() == 1 && "idle-revocation".equals(event.path("task").asText())) {
            var failed = new AtomicBoolean();
            forEachConnection((connection, stored) -> {
                if (stored.state().closing() || !current(stored.state().lease())) {
                    try {
                        closeRevoked(connection, stored);
                    } catch (RuntimeException unavailable) {
                        // Continue the sweep; any saved closing marker still blocks disclosure.
                        failed.set(true);
                    }
                }
            });
            if (failed.get()) throw new IllegalStateException("idle revocation sweep incomplete");
            write(output, Map.of());
            return;
        }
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
            save(connection, null, new State(lease, null, Map.of(), false));
            return Map.of("statusCode", 200, "headers", Map.of("Sec-WebSocket-Protocol", protocol));
        }
        var old = read(connection);
        if (old == null) return Map.of("statusCode", 404);
        if ("$disconnect".equals(action) && "DISCONNECT".equals(context.path("eventType").asText())) {
            retire(connection, old);
            return Map.of("statusCode", 200);
        }
        var state = old.state();
        var lease = state.lease();
        if (state.closing() || !current(lease)) {
            closeRevoked(connection, old);
            return Map.of("statusCode", 403);
        }
        String body = event.path("body").asText("");
        if (body.length() > 4096) return Map.of("statusCode", 400);
        var request = WireJson.tree(body);
        if (request == null || !action.equals(request.path("action").asText())) {
            return Map.of("statusCode", 400);
        }
        if ("ready".equals(action)) {
            send(connection, old, Map.of("version", 1, "action", "ready",
                    "connectionEpoch", lease.epoch(), "environmentId", "test",
                    "jwtExpiresAt", Instant.ofEpochSecond(lease.expiry()).toString()));
            return Map.of("statusCode", 200);
        }
        if (!lease.epoch().equals(request.path("connectionEpoch").asText())
                || !"test".equals(request.path("environmentId").asText())
                || request.path("version").asInt() != 1
                || !lease.mandate().acquirerRef().equals(request.at("/context/acquirerRef").asText())
                || !lease.mandate().merchantRef().equals(request.at("/context/merchantRef").asText())) {
            return Map.of("statusCode", 403);
        }
        var requested = new Subscription(request.path("requestId").asText(""),
                request.path("subscriptionId").asText(""), request.path("transactionId").asText(""));
        if (!safeRef(requested.requestId()) || requested.requestId().length() > 64
                || !safeRef(requested.subscriptionId()) || requested.subscriptionId().length() > 64
                || !safeRef(requested.transactionId())) {
            return Map.of("statusCode", 400);
        }
        long generation = request.path("generation").isIntegralNumber()
                && request.path("generation").canConvertToLong() ? request.path("generation").asLong() : 0;
        try {
            return control(connection, old, action, requested, generation);
        } catch (ConditionalCheckFailedException raced) {
            // Resolve the winner's binding instead of losing the protocol reply to a generic 409.
            if (!live(lease)) return Map.of("statusCode", 403);
            var winner = read(connection);
            if (winner == null || !lease.equals(winner.state().lease())) return Map.of("statusCode", 409);
            if (winner.state().closing() || !current(lease)) {
                closeRevoked(connection, winner);
                return Map.of("statusCode", 403);
            }
            return control(connection, winner, action, requested, generation);
        }
    }

    private Map<String, Object> control(String connection, Stored old, String action,
                                        Subscription requested, long generation) {
        var state = old.state();
        var lease = state.lease();
        var existing = state.controls().get(requested.requestId());
        boolean removing = "unsubscribe".equals(action);
        if (!removing && !"subscribe".equals(action)) return Map.of("statusCode", 400);
        if (existing != null) {
            if (!existing.action().equals(action) || !existing.tuple().equals(requested)) {
                return reject(connection, old, requested, "REQUEST_CONFLICT");
            }
            if (removing) {
                if (existing.generation() != generation) {
                    return reject(connection, old, requested, "STALE_SUBSCRIPTION");
                }
                return removed(connection, old, existing);
            }
            if (!requested.requestId().equals(state.active())) {
                return reject(connection, old, requested, "REQUEST_RETIRED");
            }
        } else {
            if (state.controls().size() >= 100) {
                return reject(connection, old, requested, "CONTROL_LIMIT");
            }
            if (removing) {
                var active = active(state);
                if (active == null || active.generation() != generation
                        || !active.tuple().subscriptionId().equals(requested.subscriptionId())
                        || !active.tuple().transactionId().equals(requested.transactionId())) {
                    return reject(connection, old, requested, "STALE_SUBSCRIPTION");
                }
                var removal = new Control(action, requested, generation, null);
                return removed(connection, save(connection, old, state.change(null, removal)), removal);
            }
            if (state.active() != null || state.controls().values().stream()
                    .anyMatch(control -> control.tuple().subscriptionId().equals(requested.subscriptionId()))) {
                return reject(connection, old, requested, "SUBSCRIPTION_CONFLICT");
            }
            if (lease.mandate().terminalRef() != null && !watchable(lease, requested, true)) return Map.of("statusCode", 403);
            if (!live(lease)) return Map.of("statusCode", 403);
            existing = new Control(action, requested, state.controls().size() + 1L, null);
            old = save(connection, old, state.change(requested.requestId(), existing));
        }
        if (existing.ack() == null) {
            if (!live(lease)) return Map.of("statusCode", 403);
            var head = DynamoEventStore.readHead(db, eventTable, target(lease, requested));
            if (!lease.mandate().owns(head.orElse(null)) && !(head.isEmpty() && pending(lease, requested))) {
                return Map.of("statusCode", 403);
            }
            var ack = new Ack(head.map(value -> value.lastSequence()).orElse(0L),
                    head.map(value -> value.firstRetainedSequence()).orElse(1L),
                    head.map(value -> value.expiryRevision()).orElse(0L));
            existing = new Control(action, requested, existing.generation(), ack);
            if (!live(lease)) return Map.of("statusCode", 403);
            old = save(connection, old, old.state().change(requested.requestId(), existing));
        }
        if (!live(lease)) return Map.of("statusCode", 403);
        if (lease.mandate().terminalRef() != null && !watchable(lease, requested, existing.ack().headSequence() == 0)) {
            return Map.of("statusCode", 403);
        }
        if (!live(lease)) return Map.of("statusCode", 403);
        var response = frame("subscribed", lease, requested);
        response.put("generation", existing.generation());
        response.put("headSequence", existing.ack().headSequence());
        response.put("firstRetainedSequence", existing.ack().firstRetainedSequence());
        response.put("expiryRevision", existing.ack().expiryRevision());
        send(connection, old, response);
        return Map.of("statusCode", 200);
    }

    private Map<String, Object> removed(String connection, Stored old, Control removal) {
        send(connection, old, Map.of("version", 1, "action", "unsubscribed",
                "connectionEpoch", old.state().lease().epoch(), "requestId", removal.tuple().requestId(),
                "subscriptionId", removal.tuple().subscriptionId(), "generation", removal.generation()), false);
        return Map.of("statusCode", 200);
    }

    private Map<String, Object> reject(String connection, Stored old, Subscription requested, String code) {
        var response = frame("subscriptionRejected", old.state().lease(), requested);
        response.put("code", code);
        send(connection, old, response, false);
        return Map.of("statusCode", 409);
    }

    private static Control active(State state) {
        return state.active() == null ? null : state.controls().get(state.active());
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
        var record = CanonicalEventJson.parse(row.canonicalJson());
        new EventValidator().validateWrapper(row.wrapper(), record);
        if (!target.acquirerRef().equals(record.acquirerRef()) || !target.merchantRef().equals(record.merchantRef())
                || !target.transactionId().equals(record.transactionId())
                || !row.canonicalJson().equals(CanonicalEventCodec.canonicalJson(record))) {
            return;
        }
        if (row.sourceSequence() != sequence) return;
        forEachConnection((connection, stored) -> {
            var state = stored.state();
            var active = active(state);
            if (state.closing() || active == null || !target.equals(target(state.lease(), active.tuple()))) return;
            if (!current(state.lease())) {
                closeRevoked(connection, stored);
                return;
            }
            var terminal = state.lease().mandate().terminalRef();
            if (terminal != null && (!terminal.equals(record.terminalRef()) || !owns(state.lease(), active.tuple()))) return;
            var message = frame("event", state.lease(), active.tuple());
            message.put("generation", active.generation());
            message.put("authority", "RECORDED_EVENT");
            message.put("sourceSequence", sequence);
            message.put("eventId", record.eventId());
            message.put("producerId", record.producerId());
            message.put("eventSha256", row.wrapper().eventSha256());
            message.put("record", WireJson.tree(row.canonicalJson()));
            send(connection, stored, message);
        });
    }

    private void forEachConnection(BiConsumer<String, Stored> consume) {
        Map<String, AttributeValue> cursor = Map.of();
        do {
            var start = cursor;
            var page = db.query(b -> {
                b.tableName(table).consistentRead(true).keyConditionExpression("pk = :pk")
                        .expressionAttributeValues(Map.of(":pk", text(CONNECTIONS)))
                        .limit(MAX_CONNECTIONS_PER_BATCH);
                if (!start.isEmpty()) b.exclusiveStartKey(start);
            });
            for (var item : page.items()) consume.accept(item.get("sk").s(), decode(item));
            cursor = page.lastEvaluatedKey();
        } while (!cursor.isEmpty());
    }

    private static boolean safeRef(String value) {
        return value.matches("[A-Za-z0-9._:-]{1,128}");
    }

    private static EventContext target(Lease lease, Subscription subscription) {
        return new EventContext("test", lease.mandate().acquirerRef(), lease.mandate().merchantRef(),
                subscription.transactionId());
    }

    private static Map<String, Object> frame(String action, Lease lease, Subscription subscription) {
        return new HashMap<>(Map.of("version", 1, "action", action, "environmentId", "test",
                "connectionEpoch", lease.epoch(), "requestId", subscription.requestId(),
                "subscriptionId", subscription.subscriptionId(), "transactionId", subscription.transactionId(),
                "context", Map.of("acquirerRef", lease.mandate().acquirerRef(),
                        "merchantRef", lease.mandate().merchantRef())));
    }

    private boolean current(Lease lease) {
        try {
            return (lease.mandate().terminalRef() == null || mandates.supportsTerminalOwnership()) && live(lease)
                    && lease.mandate().equals(mandates.currentMandate(lease.principal(), "test")) && live(lease);
        } catch (RuntimeException unavailable) {
            return false;
        }
    }

    private boolean owns(Lease lease, Subscription subscription) {
        return lease.mandate().owns(DynamoEventStore.readHead(db, eventTable, target(lease, subscription)).orElse(null));
    }

    // Only a zero-head watch may precede the purchase. Never use this for event delivery.
    private boolean pending(Lease lease, Subscription subscription) {
        return mandates instanceof HostedDemoMandates hosted
                && hosted.purpose() == HostedDemoMandates.Purpose.OBSERVATION
                && HostedDemoMandates.OWNER.equals(lease.mandate())
                && subscription.transactionId().matches("PAY-(?:[0-9a-f]{24}|[0-9A-HJKMNP-TV-Z]{10})");
    }

    private boolean watchable(Lease lease, Subscription subscription, boolean allowPending) {
        var head = DynamoEventStore.readHead(db, eventTable, target(lease, subscription));
        return head.isEmpty() ? allowPending && pending(lease, subscription) : lease.mandate().owns(head.get());
    }

    private boolean live(Lease lease) {
        return clock.instant().getEpochSecond() < lease.expiry();
    }

    private void send(String connection, Stored expected, Map<String, Object> message) {
        send(connection, expected, message, true);
    }

    private void send(String connection, Stored expected, Map<String, Object> message, boolean bindRoute) {
        byte[] bytes = WireJson.write(message).getBytes(StandardCharsets.UTF_8);
        if (bytes.length > 4096 || !live(expected.state().lease())) return;
        var before = read(connection);
        if (!matches(expected, before, bindRoute)) return;
        if (!current(expected.state().lease())) {
            closeRevoked(connection, before);
            return;
        }
        var latest = read(connection);
        if (!matches(expected, latest, bindRoute)) return;
        var remaining = Duration.between(clock.instant(), Instant.ofEpochSecond(expected.state().lease().expiry()));
        if (remaining.toMillis() < 1) return;
        try {
            post.send(connection, bytes, remaining);
        } catch (GoneException gone) {
            retire(connection, latest);
        }
    }

    private static boolean matches(Stored expected, Stored actual, boolean bindRoute) {
        // Rejections and removal ACKs contain only caller-known fields and survive independent
        // routing changes. Events and subscription ACKs require the original route snapshot.
        return actual != null && !actual.state().closing() && (bindRoute
                ? expected.equals(actual) : expected.state().lease().equals(actual.state().lease()));
    }

    private void closeRevoked(String connection, Stored stored) {
        var state = stored.state();
        if (!state.closing()) {
            try {
                stored = save(connection, stored, new State(state.lease(), null, Map.of(), true));
            } catch (ConditionalCheckFailedException changed) {
                return;
            }
        }
        try {
            disconnect.accept(connection);
        } catch (GoneException gone) {
            // A prior disconnect already closed this connection.
        }
        // Keep the closing marker if the callback fails so a later idle tick can retry.
        retire(connection, stored);
    }

    private Stored read(String connection) {
        return decode(db.getItem(b -> b.tableName(table).key(key(connection)).consistentRead(true)).item());
    }

    private static Stored decode(Map<String, AttributeValue> item) {
        if (item.isEmpty()) return null;
        String raw = item.get("lease").s();
        if (WireJson.tree(raw).has("lease")) return new Stored(WireJson.read(raw, State.class), raw);
        // Read pre-replacement leases without reviving an explicitly removed request.
        var lease = WireJson.read(raw, Lease.class);
        var subscription = lease.subscription();
        var controls = subscription == null ? Map.<String, Control>of() : Map.of(
                subscription.requestId(), new Control("subscribe", subscription, 1, lease.ack()));
        String active = subscription == null || lease.retired() ? null : subscription.requestId();
        return new Stored(new State(lease, active, controls, false), raw);
    }

    private Stored save(String connection, Stored previous, State state) {
        String raw = WireJson.write(state);
        var item = new HashMap<>(key(connection));
        item.put("lease", text(raw));
        // Expiry denies disclosure immediately; keep a cleanup window to close the actual socket.
        item.put(ttl, AttributeValue.fromN(Long.toString(state.lease().expiry() + 900)));
        db.putItem(b -> {
            b.tableName(table).item(item);
            if (previous == null) {
                b.conditionExpression("attribute_not_exists(pk)");
            } else {
                b.conditionExpression("lease = :previous").expressionAttributeValues(
                        Map.of(":previous", text(previous.raw())));
            }
        });
        return new Stored(state, raw);
    }

    private boolean retire(String connection, Stored stored) {
        try {
            db.deleteItem(b -> b.tableName(table).key(key(connection))
                    .conditionExpression("lease = :previous").expressionAttributeValues(
                            Map.of(":previous", text(stored.raw()))));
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
