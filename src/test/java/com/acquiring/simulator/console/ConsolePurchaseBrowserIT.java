package com.acquiring.simulator.console;

import static org.assertj.core.api.Assertions.assertThat;

import com.acquiring.simulator.adapter.aws.CriticalWriteComposer;
import com.acquiring.simulator.adapter.aws.DynamoAuthorizationRepository;
import com.acquiring.simulator.adapter.aws.DynamoClaimGateway;
import com.acquiring.simulator.adapter.aws.DynamoDispatchIntentGateway;
import com.acquiring.simulator.adapter.aws.DynamoEventHistoryReader;
import com.acquiring.simulator.adapter.aws.DynamoEventStore;
import com.acquiring.simulator.adapter.aws.DynamoResultGateway;
import com.acquiring.simulator.channel.SyntheticInstructionMaterializer;
import com.acquiring.simulator.config.SimulatorProperties;
import com.acquiring.simulator.console.ConsoleHistoryMandateRegistry.Mandate;
import com.acquiring.simulator.console.dev.ConsoleDevConfig;
import com.acquiring.simulator.console.dev.ConsoleDevServer;
import com.acquiring.simulator.console.dev.DevIssuerSimulator;
import com.acquiring.simulator.console.dev.DevStubTokenIssuer;
import com.acquiring.simulator.console.jwt.ConsoleTokenComposition;
import com.acquiring.simulator.console.jwt.JsonWebKeySet;
import com.acquiring.simulator.console.jwt.JwksSource;
import com.acquiring.simulator.console.jwt.TrustedIssuerConfiguration;
import com.acquiring.simulator.domain.AuthorizationService;
import com.acquiring.simulator.domain.IdentifierSource;
import com.acquiring.simulator.domain.event.CriticalCapacity;
import com.acquiring.simulator.domain.event.EventContext;
import com.acquiring.simulator.domain.event.EventValidator;
import com.acquiring.simulator.domain.event.OperationAManifest;
import com.acquiring.simulator.domain.model.AuthorizationState;
import com.acquiring.simulator.domain.model.AuthorizedContext;
import com.acquiring.simulator.domain.model.CredentialDecision;
import com.acquiring.simulator.domain.model.DecisionSource;
import com.acquiring.simulator.domain.model.Route;
import java.net.NetworkInterface;
import java.net.URI;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.security.KeyPairGenerator;
import java.time.Clock;
import java.time.Duration;
import java.util.Base64;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.UUID;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.stream.Collectors;
import org.junit.jupiter.api.Test;
import software.amazon.awssdk.auth.credentials.AwsBasicCredentials;
import software.amazon.awssdk.auth.credentials.StaticCredentialsProvider;
import software.amazon.awssdk.regions.Region;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.AttributeDefinition;
import software.amazon.awssdk.services.dynamodb.model.BillingMode;
import software.amazon.awssdk.services.dynamodb.model.KeySchemaElement;
import software.amazon.awssdk.services.dynamodb.model.KeyType;
import software.amazon.awssdk.services.dynamodb.model.ScalarAttributeType;

/** Opt-in fixture: real browser submissions and reads over an isolated local atomic graph. */
class ConsolePurchaseBrowserIT {

    private static final String ENVIRONMENT = "SIM";
    private static final String ACQUIRER = "ACQ-SIM-001";
    private static final String MERCHANT = "MERCH-SIM-001";
    private static final String TERMINAL = "TERM-SIM-001";
    private static final String ISSUER = "https://auth.example.invalid/realms/acq-DEMO";
    private static final String BOOT = "BOOT-PURCHASE";
    private static final CriticalCapacity CAPACITY = new CriticalCapacity(5, 8);
    private static final Clock CLOCK = Clock.systemUTC();

    @Test
    void explicitPurchasesProduceHistoryAndReloginDoesNotResend() throws Exception {
        String namespace = Files.readSymbolicLink(Path.of("/proc/self/ns/net")).toString();
        assertThat(System.getenv("H1_NETWORK_NAMESPACE"))
                .as("Run via bash src/test/h1/run-loopback.sh --purchase").isEqualTo(namespace);
        assertThat(NetworkInterface.networkInterfaces().map(NetworkInterface::getName).toList())
                .containsExactly("lo");
        assertThat(System.getenv("PLAYWRIGHT_MODULE")).isNotBlank();

        try (var db = DynamoDbClient.builder().endpointOverride(URI.create("http://127.0.0.1:8000"))
                .region(Region.US_EAST_1)
                .credentialsProvider(StaticCredentialsProvider.create(
                        AwsBasicCredentials.create("local", "local")))
                .build()) {
            // The isolated DynamoDB process is in-memory and dies with the launcher namespace.
            String journal = createTable(db, "purchase-journal-");
            String events = createTable(db, "purchase-events-");
            exercise(db, journal, events);
        }
    }

    private void exercise(DynamoDbClient db, String journal, String events) throws Exception {
        var repo = new DynamoAuthorizationRepository(db, journal);
        var store = new DynamoEventStore(db, events, OperationAManifest.manifest(CAPACITY),
                new EventValidator(), CLOCK, CriticalWriteComposer.NONE);
        var simulator = new DevIssuerSimulator();
        var claims = new AtomicInteger();
        var dispatches = new AtomicInteger();
        var claimsGateway = new DynamoClaimGateway(store, repo, journal, events, CAPACITY, ENVIRONMENT, BOOT);
        var dispatchGateway = new DynamoDispatchIntentGateway(store, repo, journal, events, CAPACITY,
                ENVIRONMENT, BOOT, new SyntheticInstructionMaterializer());
        // Same claim, possible-send and verified-result composition as ConsoleDevHarness.
        var service = new AuthorizationService(repo, simulator, properties(), CLOCK,
                (record, correlation, time) -> {
                    claims.incrementAndGet();
                    return claimsGateway.claim(record, correlation, time);
                },
                (record, correlation, time) -> {
                    dispatches.incrementAndGet();
                    return dispatchGateway.dispatchIntent(record, correlation, time);
                },
                new DynamoResultGateway(store, repo, journal, events, CAPACITY, ENVIRONMENT, BOOT),
                IdentifierSource.randomHex());

        var config = ConsoleDevConfig.fromArgs(new String[] {
            "--port=0", "--environment=" + ENVIRONMENT, "--issuer=" + ISSUER,
            "--acquirer=" + ACQUIRER, "--merchant=" + MERCHANT, "--terminal=" + TERMINAL
        }, Map.of());
        var issuer = new TrustedIssuerConfiguration(ISSUER, config.audience(),
                URI.create(ISSUER + "/protocol/openid-connect/certs"), config.subject(),
                config.clientId(), config.scope(), "ws.observe", "ws-api",
                Set.of("RS256"), Duration.ofSeconds(900));
        var generator = KeyPairGenerator.getInstance("RSA");
        generator.initialize(2048);
        var key = generator.generateKeyPair();
        var keySet = new JsonWebKeySet(Map.of("fixture-key", key.getPublic()));
        var authorizer = ConsoleTokenComposition.bearerAccessTokenAuthorizer(issuer, new JwksSource() {
            @Override public JsonWebKeySet current() { return keySet; }
            @Override public JsonWebKeySet refresh() { return keySet; }
        }, CLOCK);
        var principal = new ConsolePrincipal(ISSUER, config.subject(), config.clientId(),
                config.audience(), Set.of(config.scope()));
        var context = new AuthorizedContext(ACQUIRER, MERCHANT, "SUB-DEMO", Set.of(Route.DOMESTIC));
        var mandate = new Mandate("M-PURCHASE", 1, ACQUIRER, MERCHANT, null);
        var purchase = new ConsoleAuthorizationRoute(authorizer,
                caller -> principal.equals(caller) ? context : null,
                service, ConsoleRateLimitHook.PERMISSIVE, CLOCK);
        var history = new ConsoleHistoryRoute(authorizer,
                (caller, env) -> principal.equals(caller) && ENVIRONMENT.equals(env) ? mandate : null,
                store, new DynamoEventHistoryReader(db, events),
                new ConsoleHistoryCursorCodec("fixture-cursor",
                        "synthetic-purchase-cursor-key-0123456789".getBytes(StandardCharsets.UTF_8)),
                ENVIRONMENT, ConsoleHistoryRoute.MAX_CURSOR_TTL_SECONDS, CLOCK);
        var posts = new AtomicInteger();
        String edge = "SYNTHETIC-PURCHASE-EDGE-0123456789abcdef";
        var entry = new ConsoleIntegrationEntryPoint(ConsoleOriginVerificationGate.configured(edge),
                request -> {
                    if (ConsoleAuthorizationRoute.PATH.equals(request.path())) {
                        posts.incrementAndGet();
                        return purchase.handle(request);
                    }
                    return history.handle(request);
                }, denial -> { }, CLOCK, "purchase-browser-fixture");

        // Required by the dev server, but its unsigned token endpoint is outside the browser allowlist.
        var unusedStub = new DevStubTokenIssuer(ISSUER, config.audience(), config.subject(),
                config.clientId(), config.scope(), CLOCK);
        try (var server = new ConsoleDevServer(config, Path.of(config.staticRoot()),
                entry, edge, unusedStub, true)) {
            server.start();
            var browser = new ProcessBuilder("node", "src/test/js/console-purchase-browser.mjs",
                    server.url(), ISSUER).redirectErrorStream(true).start();
            var output = CompletableFuture.supplyAsync(
                    () -> browser.inputReader().lines().collect(Collectors.joining("\n")));
            try {
                try (var stdin = browser.getOutputStream()) {
                    stdin.write(Base64.getEncoder().encode(key.getPrivate().getEncoded()));
                }
                assertThat(browser.waitFor(75, TimeUnit.SECONDS)).as("browser finished").isTrue();
                System.out.println(output.get(5, TimeUnit.SECONDS));
                assertThat(browser.exitValue()).as("browser assertions").isZero();
            } finally {
                browser.destroyForcibly();
            }
        }

        assertThat(posts.get()).isEqualTo(3);
        assertThat(claims.get()).isEqualTo(3);
        assertThat(dispatches.get()).isEqualTo(3);
        assertThat(simulator.dispatchCount()).isEqualTo(3);
        checkJournal(repo, store, "BUY-APPROVE", AuthorizationState.APPROVED, DecisionSource.ISSUER, 3);
        checkJournal(repo, store, "BUY-DECLINE", AuthorizationState.DECLINED, DecisionSource.ISSUER, 3);
        // This graph records possible send, but has no atomic timeout disposition or issuer result.
        checkJournal(repo, store, "BUY-TIMEOUT", AuthorizationState.AWAITING, DecisionSource.NONE, 2);
        System.out.println("Purchase Java fixture: 3 console POSTs / 3 atomic claims / "
                + "3 dispatch intents / 3 synthetic downstream calls; "
                + "journal APPROVED / DECLINED / AWAITING; event heads 3 / 3 / 2.");
    }

    private static void checkJournal(DynamoAuthorizationRepository repo, DynamoEventStore store,
            String payment, AuthorizationState state, DecisionSource source, int expectedHead) {
        var record = repo.findLatestByBusinessKey(ACQUIRER + "|" + MERCHANT + "|" + payment)
                .orElseThrow();
        assertThat(record.state()).isEqualTo(state);
        assertThat(record.decisionSource()).isEqualTo(source);
        assertThat(record.generation()).isEqualTo(1);
        assertThat(record.dispatchCorrelationId()).isNotBlank();
        var context = new EventContext(ENVIRONMENT, ACQUIRER, MERCHANT, payment);
        assertThat(store.head(context).orElseThrow().lastSequence()).isEqualTo(expectedHead);
    }

    private static SimulatorProperties properties() {
        return new SimulatorProperties(
                new SimulatorProperties.Authorization(Duration.ofHours(24), Duration.ofSeconds(2)),
                new SimulatorProperties.Profile(
                        List.of(new SimulatorProperties.AcquirerFixture(ACQUIRER, List.of(Route.DOMESTIC))),
                        List.of(new SimulatorProperties.MerchantFixture(MERCHANT, ACQUIRER)),
                        List.of(new SimulatorProperties.TerminalFixture(TERMINAL, MERCHANT)),
                        List.of(new SimulatorProperties.CredentialRange("SIM-APP-",
                                        CredentialDecision.APPROVE, Route.DOMESTIC),
                                new SimulatorProperties.CredentialRange("SIM-DEC-",
                                        CredentialDecision.DECLINE, Route.DOMESTIC),
                                new SimulatorProperties.CredentialRange("SIM-TMO-",
                                        CredentialDecision.TIMEOUT, Route.DOMESTIC))));
    }

    private static String createTable(DynamoDbClient db, String prefix) {
        String name = prefix + UUID.randomUUID();
        db.createTable(b -> b.tableName(name).billingMode(BillingMode.PAY_PER_REQUEST)
                .attributeDefinitions(
                        AttributeDefinition.builder().attributeName("pk").attributeType(ScalarAttributeType.S).build(),
                        AttributeDefinition.builder().attributeName("sk").attributeType(ScalarAttributeType.S).build())
                .keySchema(KeySchemaElement.builder().attributeName("pk").keyType(KeyType.HASH).build(),
                        KeySchemaElement.builder().attributeName("sk").keyType(KeyType.RANGE).build()));
        db.waiter().waitUntilTableExists(b -> b.tableName(name));
        return name;
    }
}
