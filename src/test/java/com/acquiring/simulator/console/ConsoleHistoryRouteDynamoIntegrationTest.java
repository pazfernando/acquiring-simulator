package com.acquiring.simulator.console;

import static org.assertj.core.api.Assertions.assertThat;

import com.acquiring.simulator.adapter.aws.CriticalWriteComposer;
import com.acquiring.simulator.adapter.aws.DynamoEventHistoryReader;
import com.acquiring.simulator.adapter.aws.DynamoEventStore;
import com.acquiring.simulator.console.ConsoleHistoryMandateRegistry.Mandate;
import com.acquiring.simulator.console.dev.ConsoleDevConfig;
import com.acquiring.simulator.console.dev.ConsoleDevServer;
import com.acquiring.simulator.console.dev.DevStubTokenIssuer;
import com.acquiring.simulator.console.jwt.JsonWebKeySet;
import com.acquiring.simulator.console.jwt.JwksSource;
import com.acquiring.simulator.console.jwt.TrustedIssuerConfiguration;
import com.acquiring.simulator.domain.event.CanonicalEvent;
import com.acquiring.simulator.domain.event.CanonicalEventJson;
import com.acquiring.simulator.domain.event.CriticalCapacity;
import com.acquiring.simulator.domain.event.EventContext;
import com.acquiring.simulator.domain.event.EventDurability;
import com.acquiring.simulator.domain.event.EventManifest;
import com.acquiring.simulator.domain.event.EventSubmission;
import com.acquiring.simulator.domain.event.EventTableKeys;
import com.acquiring.simulator.domain.event.EventValidator;
import com.acquiring.simulator.domain.event.OperationAManifest;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ObjectNode;
import com.sun.net.httpserver.HttpServer;
import java.net.InetSocketAddress;
import java.net.NetworkInterface;
import java.net.URI;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.security.KeyPairGenerator;
import java.time.Clock;
import java.time.Duration;
import java.time.Instant;
import java.time.ZoneOffset;
import java.util.Base64;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.UUID;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.concurrent.atomic.AtomicReference;
import java.util.stream.Collectors;
import org.junit.jupiter.api.AfterAll;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.BeforeAll;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import software.amazon.awssdk.auth.credentials.AwsBasicCredentials;
import software.amazon.awssdk.auth.credentials.StaticCredentialsProvider;
import software.amazon.awssdk.regions.Region;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.AttributeDefinition;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;
import software.amazon.awssdk.services.dynamodb.model.BillingMode;
import software.amazon.awssdk.services.dynamodb.model.CreateTableRequest;
import software.amazon.awssdk.services.dynamodb.model.KeySchemaElement;
import software.amazon.awssdk.services.dynamodb.model.KeyType;
import software.amazon.awssdk.services.dynamodb.model.ScalarAttributeType;

/**
 * History route against DynamoDB Local: the same EVENT rows the append path writes, read through the
 * strong HEAD plus the strongly consistent range reader.
 *
 * <p>Run with {@code bash src/test/h1/run-loopback.sh} to supply the isolated fixture.</p>
 *
 * <p>These tests prove local transactional and read behaviour only. AWS strong-consistency across
 * replicas, IAM, encryption, throttling, TTL timing, API Gateway, CloudFront and WAF stay unverified.
 * The cursor key here is a synthetic test key, not a deployment secret.</p>
 */
class ConsoleHistoryRouteDynamoIntegrationTest {

    private static final ObjectMapper MAPPER = new ObjectMapper();
    private static final Path VECTORS =
            Path.of("docs/ai-sdlc/work-items/WI-ACQ-OBS-001/vectors/event-vectors.json");
    /** Test-only example capacity; owner approval of O8 numbers is still pending. */
    private static final EventManifest MANIFEST =
            OperationAManifest.manifest(new CriticalCapacity(5, 8));
    private static final String ENVIRONMENT = "SIM";
    private static final String ACQUIRER = "ACQ-A";
    private static final String MERCHANT = "MERCHANT-A";
    private static final String TRANSACTION = "TX-HISTORY-1";
    private static final String BEARER = "Bearer demo-token";
    private static final String ISSUER = "https://auth.example.invalid/realms/acq-DEMO";
    private static final String TERMINAL = "TERMINAL-A";
    private static final EventContext CONTEXT =
            new EventContext(ENVIRONMENT, ACQUIRER, MERCHANT, TRANSACTION);
    private static final Mandate MANDATE = new Mandate("M-1", 1, ACQUIRER, MERCHANT, null);
    private static final Instant NOW = Instant.parse("2026-11-23T12:00:00Z");
    private static final String PATH =
            "/console/v1/transactions/" + TRANSACTION + "/events";

    static DynamoDbClient db;
    String table;
    DynamoEventStore store;
    ConsoleHistoryCursorCodec codec;
    ConsoleHistoryRoute route;

    @BeforeAll static void connect() throws Exception {
        String namespace = Files.readSymbolicLink(Path.of("/proc/self/ns/net")).toString();
        assertThat(System.getenv("H1_NETWORK_NAMESPACE"))
                .as("Run this suite via bash src/test/h1/run-loopback.sh")
                .isEqualTo(namespace);
        assertThat(NetworkInterface.networkInterfaces().map(NetworkInterface::getName).toList())
                .containsExactly("lo");
        assertThat(System.getenv("PLAYWRIGHT_MODULE")).isNotBlank();

        db = DynamoDbClient.builder()
                .endpointOverride(URI.create("http://127.0.0.1:8000"))
                .region(Region.US_EAST_1)
                .credentialsProvider(StaticCredentialsProvider.create(
                        AwsBasicCredentials.create("local", "local")))
                .build();
    }

    @AfterAll static void close() {
        if (db != null) {
            db.close();
        }
    }

    @BeforeEach void createTable() {
        table = "history-" + UUID.randomUUID();
        db.createTable(CreateTableRequest.builder()
                .tableName(table)
                .billingMode(BillingMode.PAY_PER_REQUEST)
                .attributeDefinitions(
                        AttributeDefinition.builder().attributeName("pk")
                                .attributeType(ScalarAttributeType.S).build(),
                        AttributeDefinition.builder().attributeName("sk")
                                .attributeType(ScalarAttributeType.S).build())
                .keySchema(
                        KeySchemaElement.builder().attributeName("pk")
                                .keyType(KeyType.HASH).build(),
                        KeySchemaElement.builder().attributeName("sk")
                                .keyType(KeyType.RANGE).build())
                .build());
        db.waiter().waitUntilTableExists(b -> b.tableName(table));
        store = new DynamoEventStore(db, table, MANIFEST, new EventValidator(),
                Clock.fixed(NOW, ZoneOffset.UTC), CriticalWriteComposer.NONE);
        codec = new ConsoleHistoryCursorCodec("cursor-key-1",
                "synthetic-cursor-signing-key-0123456789".getBytes(StandardCharsets.UTF_8));
        route = new ConsoleHistoryRoute(authorizer(), (principal, environment) -> MANDATE, store,
                new DynamoEventHistoryReader(db, table), codec, ENVIRONMENT, 900,
                Clock.fixed(NOW, ZoneOffset.UTC));
    }

    @AfterEach void dropTable() {
        db.deleteTable(b -> b.tableName(table));
    }

    @Test
    void snapshotReadsTheRetainedRowsAndReportsCompleteCoverage() {
        append(1);
        append(2);
        append(3);

        ConsoleHttpResponse response = route.handle(get(Map.of("snapshot", List.of("new"))));

        assertThat(response.status()).isEqualTo(200);
        JsonNode body = body(response);
        assertThat(body.get("snapshotHead").asLong()).isEqualTo(3);
        assertThat(body.get("expiryRevision").asLong()).isZero();
        assertThat(body.get("firstRetainedSequence").asLong()).isEqualTo(1);
        assertThat(body.get("events")).hasSize(3);
        assertThat(body.get("events").get(0).get("sourceSequence").asLong()).isEqualTo(1);
        assertThat(body.get("events").get(2).get("sourceSequence").asLong()).isEqualTo(3);
        assertThat(body.get("events").get(0).get("deliveryClass").asText())
                .isEqualTo("TASK_BEST_EFFORT");
        assertThat(body.get("coveredThrough").asLong()).isEqualTo(3);
        assertThat(body.get("completeThroughSnapshot").asBoolean()).isTrue();
        assertThat(body.get("nextCursor").isNull()).isTrue();
        assertThat(body.get("expiredRanges")).isEmpty();
        assertThat(body.get("gapRanges")).isEmpty();
    }

    @Test
    void paginationKeepsTheFrozenHeadWhenTheSourceGrows() {
        for (int sequence = 1; sequence <= 101; sequence++) {
            append(sequence);
        }

        ConsoleHttpResponse first = route.handle(get(Map.of("snapshot", List.of("new"))));
        assertThat(first.status()).isEqualTo(200);
        JsonNode firstBody = body(first);
        assertThat(firstBody.get("snapshotHead").asLong()).isEqualTo(101);
        assertThat(firstBody.get("events")).hasSize(100);
        assertThat(firstBody.get("coveredThrough").asLong()).isEqualTo(100);
        assertThat(firstBody.get("completeThroughSnapshot").asBoolean()).isFalse();
        String nextCursor = firstBody.get("nextCursor").asText();
        assertThat(nextCursor).isNotBlank();

        // A later append must not extend the frozen page.
        append(102);

        ConsoleHttpResponse continuation = route.handle(
                get(Map.of("cursor", List.of(nextCursor))));
        assertThat(continuation.status()).isEqualTo(200);
        JsonNode continuationBody = body(continuation);
        assertThat(continuationBody.get("snapshotHead").asLong()).isEqualTo(101);
        assertThat(continuationBody.get("events")).hasSize(1);
        assertThat(continuationBody.get("events").get(0).get("sourceSequence").asLong())
                .isEqualTo(101);
        assertThat(continuationBody.get("coveredThrough").asLong()).isEqualTo(101);
        assertThat(continuationBody.get("completeThroughSnapshot").asBoolean()).isTrue();
        assertThat(continuationBody.get("nextCursor").isNull()).isTrue();
    }

    @Test
    void changedRetentionRevisionAgainstTheRealHeadForcesFourTen() {
        for (int sequence = 1; sequence <= 101; sequence++) {
            append(sequence);
        }
        ConsoleHttpResponse first = route.handle(get(Map.of("snapshot", List.of("new"))));
        assertThat(first.status()).isEqualTo(200);
        String cursor = body(first).path("nextCursor").asText();
        assertThat(cursor).isNotBlank();

        db.updateItem(b -> b.tableName(table)
                .key(Map.of("pk", text(EventTableKeys.eventPartition(CONTEXT)),
                        "sk", text(EventTableKeys.headSortKey())))
                .updateExpression("SET expiryRevision = :revision")
                .expressionAttributeValues(Map.of(":revision", numeric(1))));

        ConsoleHttpResponse response = route.handle(get(Map.of("cursor", List.of(cursor))));

        assertThat(response.status()).isEqualTo(410);
        JsonNode body = body(response);
        assertThat(body.get("error").asText()).isEqualTo("RESYNC_REQUIRED");
        assertThat(body.get("action").asText()).isEqualTo("RESYNC_REQUIRED");
        assertThat(body.toString()).doesNotContain("\"events\"");
    }

    @Test
    void physicallyMissingRetainedRowIsAnExplicitGapNotAFabricatedEvent() {
        append(1);
        append(2);
        append(3);
        db.deleteItem(b -> b.tableName(table).key(Map.of(
                "pk", text(EventTableKeys.eventPartition(CONTEXT)),
                "sk", text(EventTableKeys.eventSortKey(2)))));

        ConsoleHttpResponse response = route.handle(get(Map.of("snapshot", List.of("new"))));

        assertThat(response.status()).isEqualTo(200);
        JsonNode body = body(response);
        assertThat(body.get("snapshotHead").asLong()).isEqualTo(3);
        assertThat(body.get("events")).hasSize(1);
        assertThat(body.get("events").get(0).get("sourceSequence").asLong()).isEqualTo(1);
        assertThat(body.get("coveredThrough").asLong()).isEqualTo(1);
        assertThat(body.get("gapRanges")).hasSize(1);
        assertThat(body.get("gapRanges").get(0).get(0).asLong()).isEqualTo(2);
        assertThat(body.get("gapRanges").get(0).get(1).asLong()).isEqualTo(2);
        assertThat(body.get("completeThroughSnapshot").asBoolean()).isFalse();
        assertThat(body.get("nextCursor").isNull()).isTrue();
    }

    @Test
    void browserRecoversHistoryOverHttpWithoutAnyPaymentRouteInvocation() throws Exception {
        for (int sequence = 1; sequence <= 101; sequence++) {
            append(sequence);
        }
        EventContext foreign = new EventContext(ENVIRONMENT, "ACQ-B", "MERCHANT-B", "TX-FOREIGN");
        append(foreign, 1);
        assertThat(store.head(foreign)).isPresent();

        Clock clock = Clock.fixed(NOW, ZoneOffset.UTC);
        ConsoleDevConfig config = ConsoleDevConfig.fromArgs(new String[] {
            "--port=0", "--environment=" + ENVIRONMENT, "--issuer=" + ISSUER,
            "--acquirer=" + ACQUIRER, "--merchant=" + MERCHANT, "--terminal=" + TERMINAL
        }, Map.of());
        DevStubTokenIssuer tokens = new DevStubTokenIssuer(config.issuer(), config.audience(),
                config.subject(), config.clientId(), config.scope(), clock);
        DemoConsoleAuthorizer authorizer = new DemoConsoleAuthorizer(config.issuer(), config.audience(),
                config.subject(), config.clientId(), config.scope(), tokens.decoder());
        AtomicInteger credentialChecks = new AtomicInteger();
        AtomicInteger paymentRouteCalls = new AtomicInteger();
        AtomicInteger freshPages = new AtomicInteger();
        AtomicReference<ConsoleOriginDenial> denial = new AtomicReference<>();
        ConsoleHistoryRoute history = new ConsoleHistoryRoute((header, now) -> {
            credentialChecks.incrementAndGet();
            return authorizer.authorize(header, now);
        }, (principal, environment) -> MANDATE, store, new DynamoEventHistoryReader(db, table), codec,
                ENVIRONMENT, 900, clock);

        String edgeValue = "SYNTHETIC-HISTORY-EDGE-0123456789abcdef";
        ConsoleIntegrationEntryPoint entry = new ConsoleIntegrationEntryPoint(
                ConsoleOriginVerificationGate.configured(edgeValue), request -> {
                    if (ConsoleAuthorizationRoute.PATH.equals(request.path())) {
                        paymentRouteCalls.incrementAndGet();
                        return ConsoleHttpResponse.empty(500);
                    }
                    ConsoleHttpResponse response = history.handle(request);
                    if (response.status() == 200 && request.path().equals(PATH + "?snapshot=new&after=0")) {
                        // Test-side source changes after the first page has already been built.
                        // Append does not extend the cursor; a retention revision invalidates it.
                        switch (freshPages.incrementAndGet()) {
                            case 1 -> append(102);
                            case 2 -> advanceFixtureRetention();
                            default -> { }
                        }
                    }
                    return response;
                }, denial::set, clock, "history-browser-fixture");

        ConsoleHttpResponse direct = entry.handle(new ConsoleHttpRequest(
                "POST", PATH + "?cursor=synthetic-opaque-handle", Map.of(), null), null);
        assertThat(direct.status()).isEqualTo(403);
        assertThat(new String(direct.body(), StandardCharsets.UTF_8))
                .isEqualTo(ConsoleIntegrationEntryPoint.DENIAL_BODY);
        assertThat(credentialChecks.get()).isZero();
        assertThat(denial.get().path()).isEqualTo(PATH);

        try (ConsoleDevServer server = new ConsoleDevServer(
                config, Path.of(config.staticRoot()), entry, edgeValue, tokens, true)) {
            server.start();
            runBrowser(new ProcessBuilder("node", "src/test/js/h1-history-browser.mjs",
                    server.url(), TRANSACTION, foreign.transactionId()), new byte[0]);
        }
        assertThat(freshPages.get()).isEqualTo(3);
        assertThat(paymentRouteCalls.get()).isZero();
        assertThat(store.head(CONTEXT).orElseThrow().lastSequence()).isEqualTo(102);
        assertThat(store.head(foreign).orElseThrow().lastSequence()).isEqualTo(1);
        System.out.println("H1 Java fixture: 0 payment route invocations (no dispatch wired).");
    }

    @Test
    void oidcBrowserCredentialReadsAndRecoversThroughStrictLocalHistory() throws Exception {
        for (int sequence = 1; sequence <= 101; sequence++) {
            append(sequence);
        }
        EventContext foreign = new EventContext(ENVIRONMENT, "ACQ-B", "MERCHANT-B", "TX-FOREIGN");
        append(foreign, 1);
        var generator = KeyPairGenerator.getInstance("RSA");
        generator.initialize(2048);
        var key = generator.generateKeyPair();
        var keySet = new JsonWebKeySet(Map.of("fixture-key", key.getPublic()));
        JwksSource keys = new JwksSource() {
            @Override public JsonWebKeySet current() { return keySet; }
            @Override public JsonWebKeySet refresh() { return keySet; }
        };
        var issuer = new TrustedIssuerConfiguration(
                ISSUER, "console-api", URI.create(ISSUER + "/protocol/openid-connect/certs"),
                "demo-user", "console-demo", "console.demo", "ws.observe", "ws-api",
                Set.of("RS256"), Duration.ofSeconds(900));
        var expected = new ConsolePrincipal(ISSUER, "demo-user", "console-demo",
                "console-api", Set.of("console.demo"));
        AtomicInteger mandateChecks = new AtomicInteger();
        AtomicReference<Mandate> current = new AtomicReference<>(MANDATE);
        String edge = "SYNTHETIC-K1-H1-EDGE-0123456789abcdef";
        var entry = ConsoleIntegrationEntryPoint.forLocalHistory(
                ConsoleOriginVerificationGate.configured(edge), issuer, keys, (principal, environment) -> {
                    mandateChecks.incrementAndGet();
                    return expected.equals(principal) && ENVIRONMENT.equals(environment) ? current.get() : null;
                }, store, new DynamoEventHistoryReader(db, table), codec, ENVIRONMENT,
                denial -> { }, Clock.systemUTC(), "k1-h1-browser-fixture");

        AtomicInteger paymentRequests = new AtomicInteger();
        AtomicInteger served = new AtomicInteger();
        HttpServer server = HttpServer.create(new InetSocketAddress("127.0.0.1", 0), 0);
        server.createContext("/", exchange -> {
            try (exchange) {
                var requestUri = exchange.getRequestURI();
                if (ConsoleAuthorizationRoute.PATH.equals(requestUri.getPath())) {
                    paymentRequests.incrementAndGet();
                }
                Map<String, List<String>> headers = new LinkedHashMap<>();
                exchange.getRequestHeaders().forEach((name, values) -> {
                    if (!name.equalsIgnoreCase(ConsoleOriginVerificationGate.HEADER_NAME)) {
                        headers.put(name, List.copyOf(values));
                    }
                });
                headers.put(ConsoleOriginVerificationGate.HEADER_NAME, List.of(edge));
                var response = entry.handle(new ConsoleHttpRequest(
                        exchange.getRequestMethod(), requestUri.toString(), headers, null), null);
                if (response.status() == 200) {
                    // Change fixture state after the page was authorized and built, before the next request.
                    switch (served.incrementAndGet()) {
                        case 1 -> append(102);
                        case 3 -> advanceFixtureRetention();
                        case 5 -> current.set(null);
                        default -> { }
                    }
                }
                response.headers().forEach((name, values) -> exchange.getResponseHeaders().put(name, values));
                byte[] body = response.body();
                exchange.sendResponseHeaders(response.status(), body.length == 0 ? -1 : body.length);
                exchange.getResponseBody().write(body);
            }
        });
        server.start();
        try {
            runBrowser(new ProcessBuilder("node", "src/test/js/k1-h1-browser.mjs",
                    "http://127.0.0.1:" + server.getAddress().getPort(),
                    TRANSACTION, foreign.transactionId(), ISSUER),
                    Base64.getEncoder().encode(key.getPrivate().getEncoded()));
        } finally {
            server.stop(0);
        }
        assertThat(served.get()).isEqualTo(5);
        assertThat(paymentRequests.get()).isZero();
        assertThat(store.head(CONTEXT).orElseThrow().lastSequence()).isEqualTo(102);
        assertThat(store.head(foreign).orElseThrow().lastSequence()).isEqualTo(1);
        System.out.printf("K1/H1 Java fixture: %d current mandate lookups; 0 purchase requests.%n",
                mandateChecks.get());
    }

    private static void runBrowser(ProcessBuilder command, byte[] input) throws Exception {
        Process browser = command.redirectErrorStream(true).start();
        var browserOutput = CompletableFuture.supplyAsync(
                () -> browser.inputReader().lines().collect(Collectors.joining("\n")));
        try {
            try (var stdin = browser.getOutputStream()) {
                stdin.write(input);
            }
            assertThat(browser.waitFor(60, TimeUnit.SECONDS)).isTrue();
            System.out.println(browserOutput.get(5, TimeUnit.SECONDS));
            assertThat(browser.exitValue()).isZero();
        } finally {
            browser.destroyForcibly();
        }
    }

    private void advanceFixtureRetention() {
        db.updateItem(b -> b.tableName(table)
                .key(Map.of("pk", text(EventTableKeys.eventPartition(CONTEXT)),
                        "sk", text(EventTableKeys.headSortKey())))
                .updateExpression("SET expiryRevision = :revision, firstRetainedSequence = :first")
                .expressionAttributeValues(Map.of(":revision", numeric(1), ":first", numeric(2))));
    }

    // ------------------------------------------------------------------ fixtures

    private void append(int sequence) {
        append(CONTEXT, sequence);
    }

    private void append(EventContext context, int sequence) {
        store.append(new EventSubmission(context,
                payload(context, context.transactionId() + "-EVENT-" + sequence),
                EventDurability.TASK_BEST_EFFORT, null, null, "2026-11-23T12:00:00Z",
                "2026-11-23T12:00:01Z", null));
    }

    private static CanonicalEvent payload(EventContext context, String eventId) {
        try {
            ObjectNode node = (ObjectNode) MAPPER.readTree(VECTORS.toFile())
                    .path("events").get(0).path("producerPayload");
            node.put("eventId", eventId);
            node.put("instanceId", "BOOT-HISTORY-1");
            node.put("status", "SUCCEEDED");
            node.put("acquirerRef", context.acquirerRef());
            node.put("merchantRef", context.merchantRef());
            node.put("transactionId", context.transactionId());
            return CanonicalEventJson.parse(node.toString(), MANIFEST);
        } catch (Exception failure) {
            throw new IllegalStateException("cannot read event fixture", failure);
        }
    }

    private static ConsoleAuthorizer authorizer() {
        return (header, now) -> {
            if (!BEARER.equals(header)) {
                throw new ConsoleAuthenticationException(
                        ConsoleAuthenticationException.Reason.MISSING_TOKEN);
            }
            return new ConsolePrincipal(ISSUER, "demo-user", "console-demo", "console-api",
                    Set.of("console.history"));
        };
    }

    private static ConsoleHttpRequest get(Map<String, List<String>> query) {
        Map<String, List<String>> headers = new LinkedHashMap<>();
        headers.put("Authorization", List.of(BEARER));
        return new ConsoleHttpRequest("GET", PATH, headers, new byte[0], query);
    }

    private static JsonNode body(ConsoleHttpResponse response) {
        try {
            return MAPPER.readTree(response.body());
        } catch (Exception failure) {
            throw new IllegalStateException("response body is not JSON", failure);
        }
    }

    private static AttributeValue text(String value) {
        return AttributeValue.builder().s(value).build();
    }

    private static AttributeValue numeric(long value) {
        return AttributeValue.builder().n(Long.toString(value)).build();
    }
}
