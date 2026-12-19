package com.acquiring.simulator.console;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

import com.acquiring.simulator.MutableClock;
import com.acquiring.simulator.domain.event.EventContext;
import com.acquiring.simulator.domain.event.EventDurability;
import com.acquiring.simulator.domain.event.EventHead;
import com.acquiring.simulator.domain.event.EventSourceWrapper;
import com.acquiring.simulator.domain.event.RecordedEvent;
import com.acquiring.simulator.domain.event.StoredEvent;
import com.acquiring.simulator.console.ConsoleHistoryMandateRegistry.Mandate;
import com.acquiring.simulator.domain.port.EventHistoryReader;
import com.acquiring.simulator.domain.port.EventStore;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import java.nio.charset.StandardCharsets;
import java.time.Duration;
import java.time.Instant;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.NavigableMap;
import java.util.Optional;
import java.util.Set;
import java.util.TreeMap;
import java.util.concurrent.atomic.AtomicInteger;
import org.junit.jupiter.api.Test;

class ConsoleHistoryRouteTest {

    private static final ObjectMapper MAPPER = new ObjectMapper();
    private static final String ENVIRONMENT = "SIM";
    private static final String ACQUIRER = "ACQ-A";
    private static final String MERCHANT = "MERCHANT-A";
    private static final String TRANSACTION = "TX-001";
    private static final String BEARER = "Bearer demo-token";
    private static final String ISSUER = "https://auth.example.invalid/realms/acq-DEMO";
    private static final String SUBJECT = "demo-user";
    private static final String AUTHORIZED_PARTY = "console-demo";
    private static final String AUDIENCE = "console-api";
    private static final String TERMINAL = "TERMINAL-A";
    private static final Instant NOW = Instant.parse("2026-11-23T12:00:00Z");
    private static final EventContext CONTEXT =
            new EventContext(ENVIRONMENT, ACQUIRER, MERCHANT, TRANSACTION);
    private static final Mandate MANDATE = new Mandate("M-1", 1, ACQUIRER, MERCHANT, null);

    private final MutableClock clock = new MutableClock(NOW);

    @Test
    void routeCannotExistWithoutItsRequiredCollaborators() {
        StubStore store = new StubStore();
        StubReader reader = new StubReader();
        ConsoleHistoryMandateRegistry registry = (principal, env) -> MANDATE;

        assertThatThrownBy(() -> new ConsoleHistoryRoute(null, registry, store, reader,
                ENVIRONMENT, clock))
                .isInstanceOf(NullPointerException.class)
                .hasMessageContaining("authorizer");
        assertThatThrownBy(() -> new ConsoleHistoryRoute(authorizer(), null, store, reader,
                ENVIRONMENT, clock))
                .isInstanceOf(NullPointerException.class)
                .hasMessageContaining("context registry");
        assertThatThrownBy(() -> new ConsoleHistoryRoute(authorizer(), registry, (EventStore) null, reader,
                ENVIRONMENT, clock))
                .isInstanceOf(NullPointerException.class)
                .hasMessageContaining("event store");
        assertThatThrownBy(() -> new ConsoleHistoryRoute(authorizer(), registry, store, null,
                ENVIRONMENT, clock))
                .isInstanceOf(NullPointerException.class)
                .hasMessageContaining("event reader");
        assertThatThrownBy(() -> new ConsoleHistoryRoute(authorizer(), registry, store, reader,
                " ", clock))
                .isInstanceOf(IllegalArgumentException.class)
                .hasMessageContaining("environment");
    }

    @Test
    void newSnapshotReturnsTheFixedHeadAndCompleteCoverage() {
        StubStore store = head(3, 1, 0);
        StubReader reader = rows(1, 2, 3);

        ConsoleHttpResponse response = route(store, reader, authorizer())
                .handle(get("?after=0"));

        assertThat(response.status()).isEqualTo(200);
        JsonNode body = body(response);
        assertThat(body.get("version").asInt()).isEqualTo(1);
        assertThat(body.get("transactionId").asText()).isEqualTo(TRANSACTION);
        assertThat(body.get("snapshotHead").asLong()).isEqualTo(3);
        assertThat(body.get("expiryRevision").asLong()).isZero();
        assertThat(body.get("firstRetainedSequence").asLong()).isEqualTo(1);
        assertThat(body.get("events")).hasSize(3);
        assertThat(body.get("events").get(0).get("sourceSequence").asLong()).isEqualTo(1);
        assertThat(body.get("coveredThrough").asLong()).isEqualTo(3);
        assertThat(body.get("expiredRanges")).isEmpty();
        assertThat(body.get("gapRanges")).isEmpty();
        assertThat(!body.has("nextCursor")).isTrue();
        assertThat(body.get("completeThroughSnapshot").asBoolean()).isTrue();
        assertThat(body.get("retentionTruncated").asBoolean()).isFalse();
        assertThat(reader.calls).isEqualTo(1);
        assertThat(reader.observedThrough).isEqualTo(3);
    }

    @Test
    void originGatedHistoryChecksTheCurrentMandateOnBothSidesOfTheRead() {
        StubStore store = head(1, 1, 0);
        StubReader reader = rows(1);
        AtomicInteger authenticationCalls = new AtomicInteger();
        ConsoleAuthorizer tokenVerifier = authorizer();
        ConsoleAuthorizer countedAuthorizer = (header, now) -> {
            authenticationCalls.incrementAndGet();
            return tokenVerifier.authorize(header, now);
        };
        List<Integer> queryCountsAtMandateResolution = new ArrayList<>();
        Mandate moved = new Mandate("M-1", 2, ACQUIRER, "MERCHANT-B", null);
        ConsoleHistoryMandateRegistry registry = (principal, env) -> {
            assertThat(principal.subject()).isEqualTo(SUBJECT);
            assertThat(env).isEqualTo(ENVIRONMENT);
            queryCountsAtMandateResolution.add(reader.calls);
            return reader.calls == 0 ? MANDATE : moved;
        };
        ConsoleHistoryRoute history = route(store, reader, countedAuthorizer, registry);
        String originFixture = "SYNTHETIC-H1-ORIGIN-0123456789abcdef";
        List<ConsoleOriginDenial> denials = new ArrayList<>();
        ConsoleIntegrationEntryPoint entry = new ConsoleIntegrationEntryPoint(
                ConsoleOriginVerificationGate.configured(originFixture),
                history::handle, denials::add, clock, "test-version");
        ConsoleHttpRequest direct = get("");

        ConsoleHttpResponse originDenied = entry.handle(direct, null);

        assertThat(originDenied.status()).isEqualTo(403);
        assertThat(new String(originDenied.body(), StandardCharsets.UTF_8))
                .isEqualTo(ConsoleIntegrationEntryPoint.DENIAL_BODY);
        assertThat(authenticationCalls).hasValue(0);
        assertThat(queryCountsAtMandateResolution).isEmpty();
        assertThat(store.headCalls).isZero();
        assertThat(reader.calls).isZero();

        Map<String, List<String>> headers = authorizedHeaders();
        headers.put(ConsoleOriginVerificationGate.HEADER_NAME, List.of(originFixture));
        ConsoleHttpRequest fromEdge = new ConsoleHttpRequest(direct.method(), direct.path(),
                headers, direct.body(), direct.query());
        ConsoleHttpResponse mandateDenied = entry.handle(fromEdge, null);

        assertThat(mandateDenied.status()).isEqualTo(403);
        assertThat(new String(mandateDenied.body(), StandardCharsets.UTF_8))
                .isEqualTo("{\"version\":1,\"error\":\"CONTEXT_DENIED\",\"action\":null}");
        assertThat(authenticationCalls).hasValue(2);
        assertThat(queryCountsAtMandateResolution).containsExactly(0, 1);
        assertThat(store.headCalls).isEqualTo(2);
        assertThat(reader.calls).isEqualTo(1);
        assertThat(denials).extracting(ConsoleOriginDenial::reason).containsExactly("ABSENT");
    }

    @Test
    void terminalScopeWithoutAuthorityIsDenied() {
        Mandate terminal = new Mandate("M-1", 1, ACQUIRER, MERCHANT, TERMINAL);
        StubStore store = head(3, 1, 0);
        StubReader reader = rows(1, 2, 3);
        ConsoleHistoryRoute history = route(store, reader, authorizer(), (p, e) -> terminal);

        assertError(history.handle(get("")), 403, "CONTEXT_DENIED", null);
        assertThat(store.headCalls).isZero();
        assertThat(reader.calls).isZero();
    }

    @Test
    void postReadContextMismatchWinsOverARetiredGeneration() {
        StubStore store = head(3, 1, 0);
        StubReader reader = rows(1, 2, 3);
        AtomicInteger registryCalls = new AtomicInteger();
        Mandate moved = new Mandate("M-1", 2, ACQUIRER, "MERCHANT-B", null);
        ConsoleHistoryMandateRegistry changesAfterTheRead = (p, e) -> registryCalls.incrementAndGet() == 1
                ? MANDATE : moved;

        ConsoleHttpResponse response = route(store, reader, authorizer(), changesAfterTheRead)
                .handle(get(""));

        assertThat(response.status()).isEqualTo(403);
        assertThat(body(response).get("error").asText()).isEqualTo("CONTEXT_DENIED");
        assertThat(body(response).get("action").isNull()).isTrue();
        assertThat(registryCalls).hasValue(2);
        assertThat(reader.calls).isEqualTo(1);
        assertThat(new String(response.body(), StandardCharsets.UTF_8)).doesNotContain("\"events\"");
    }

    @Test
    void postReadRetiredGenerationAloneStaysFourTen() {
        StubStore store = head(3, 1, 0);
        StubReader reader = rows(1, 2, 3);
        AtomicInteger registryCalls = new AtomicInteger();
        Mandate reissued = new Mandate("M-REISSUED", 1, ACQUIRER, MERCHANT, null);
        ConsoleHistoryMandateRegistry reissuesAfterTheRead = (p, e) -> registryCalls.incrementAndGet() == 1
                ? MANDATE : reissued;

        ConsoleHttpResponse response = route(store, reader, authorizer(), reissuesAfterTheRead)
                .handle(get(""));

        // Same acquirer/merchant/terminal: only the mandate generation retired.
        assertThat(response.status()).isEqualTo(410);
        assertThat(body(response).get("error").asText()).isEqualTo("RESYNC_REQUIRED");
        assertThat(body(response).get("action").asText()).isEqualTo("RESYNC_REQUIRED");
        assertThat(registryCalls).hasValue(2);
        assertThat(new String(response.body(), StandardCharsets.UTF_8)).doesNotContain("\"events\"");
    }

    @Test
    void gapHaltsCoverageAndSuppressesTheNextCursor() {
        StubStore store = head(3, 1, 0);

        ConsoleHttpResponse response = route(store, rows(1, 3), authorizer())
                .handle(get(""));

        assertThat(response.status()).isEqualTo(200);
        JsonNode body = body(response);
        assertThat(body.get("events")).hasSize(1);
        assertThat(body.get("events").get(0).get("sourceSequence").asLong()).isEqualTo(1);
        assertThat(body.get("coveredThrough").asLong()).isEqualTo(1);
        assertThat(body.get("gapRanges")).hasSize(1);
        assertThat(body.get("gapRanges").get(0).get(0).asLong()).isEqualTo(2);
        assertThat(body.get("gapRanges").get(0).get(1).asLong()).isEqualTo(2);
        assertThat(body.get("completeThroughSnapshot").asBoolean()).isFalse();
        assertThat(!body.has("nextCursor")).isTrue();
    }

    @Test
    void logicallyExpiredPrefixIsReportedAsARangeNotSkipped() {
        StubStore store = head(3, 2, 0);

        ConsoleHttpResponse response = route(store, rows(2, 3), authorizer())
                .handle(get(""));

        assertThat(response.status()).isEqualTo(200);
        JsonNode body = body(response);
        assertThat(body.get("events")).hasSize(2);
        assertThat(body.get("coveredThrough").asLong()).isEqualTo(3);
        assertThat(body.get("expiredRanges")).hasSize(1);
        assertThat(body.get("expiredRanges").get(0).get(0).asLong()).isEqualTo(1);
        assertThat(body.get("expiredRanges").get(0).get(1).asLong()).isEqualTo(1);
        assertThat(body.get("retentionTruncated").asBoolean()).isTrue();
        assertThat(body.get("completeThroughSnapshot").asBoolean()).isTrue();
    }

    @Test
    void verifiedExpiryDuringFinalMandateLookupPrecedesEveryTargetResult() {
        Instant expiry = NOW.plusSeconds(1);
        var policy = new DemoConsoleAuthorizer(ISSUER, AUDIENCE, SUBJECT, AUTHORIZED_PARTY,
                "console.demo", token -> new ConsoleTokenClaims(ISSUER, List.of(AUDIENCE), SUBJECT,
                AUTHORIZED_PARTY, List.of("console.demo"), NOW, NOW, expiry));
        record Case(String query, int status) { }
        for (int delta : List.of(-1, 0, 1)) {
            for (Case scenario : List.of(new Case("", 200), new Case("?after=1", 200),
                    new Case("?after=2", 400), new Case("", 404), new Case("", 403),
                    new Case("", 503), new Case("", 410))) {
                int result = scenario.status();
                clock.setInstant(NOW);
                AtomicInteger calls = new AtomicInteger();
                var route = route(result == 404 ? new StubStore() : head(1, 1, 0), rows(1), policy, (p, e) -> {
                    if (calls.incrementAndGet() == 2) {
                        clock.setInstant(expiry.plusNanos(delta));
                        if (result == 403) return null;
                        if (result == 503) throw new IllegalStateException();
                        if (result == 410) return new Mandate("M-1", 2, ACQUIRER, MERCHANT, null);
                    }
                    return MANDATE;
                });
                var response = route.handle(get(scenario.query()));
                assertThat(calls).hasValue(2);
                if (delta >= 0) {
                    assertError(response, 401, "UNAUTHENTICATED", null);
                } else {
                    assertThat(response.status()).isEqualTo(result);
                    if (result == 200) {
                        assertThat(body(response).get("events")).hasSize(scenario.query().isEmpty() ? 1 : 0);
                    }
                }
            }
        }
    }

    @Test
    void expiryStopsFurtherReadsOnInitialAndContinuationPages() {
        var expiry = NOW.plusSeconds(1);
        for (int after : List.of(0, 1)) {
            for (int boundary : List.of(0, 1, 2, 3)) {
                clock.setInstant(NOW);
                var calls = new AtomicInteger();
                Runnable delay = () -> {
                    if (calls.getAndIncrement() == boundary) clock.setInstant(expiry);
                };
                var route = new ConsoleHistoryRoute((header, now) ->
                        new ConsolePrincipal(ISSUER, SUBJECT, AUTHORIZED_PARTY, AUDIENCE,
                                Set.of("console.history"), expiry),
                        (p, env) -> { if (calls.get() == 0) delay.run(); return MANDATE; },
                        context -> { delay.run(); return head(3, 1, 0).head(context); },
                        (context, start, end, limit) -> { delay.run(); return List.of(row(start + 1)); },
                        ENVIRONMENT, clock);
                assertError(route.handle(get("?after=" + after + "&limit=1")), 401, "UNAUTHENTICATED", null);
                assertThat(calls).hasValue(boundary + 1);
            }
        }
    }

    @Test
    void tokenExpiryDuringTheStoreReadDisclosesNoPayload() {
        StubStore store = head(3, 1, 0);
        StubReader reader = rows(1, 2, 3);
        AtomicInteger credentialCalls = new AtomicInteger();
        ConsoleAuthorizer expiresDuringRead = (header, now) -> {
            if (credentialCalls.incrementAndGet() > 1) {
                throw new ConsoleAuthenticationException(
                        ConsoleAuthenticationException.Reason.EXPIRED);
            }
            return principal();
        };

        ConsoleHttpResponse response = route(store, reader, expiresDuringRead)
                .handle(get(""));

        assertThat(response.status()).isEqualTo(401);
        assertThat(body(response).get("error").asText()).isEqualTo("UNAUTHENTICATED");
        assertThat(new String(response.body(), StandardCharsets.UTF_8)).doesNotContain("\"events\"");
        assertThat(reader.calls).isEqualTo(1);
        assertThat(credentialCalls).hasValue(2);
    }

    @Test
    void registryOutageAfterTheStoreReadIsFiveZeroThreeWithNoPayload() {
        StubStore store = head(3, 1, 0);
        AtomicInteger registryCalls = new AtomicInteger();
        ConsoleHistoryMandateRegistry failsAfterFirstRead = (p, e) -> {
            if (registryCalls.incrementAndGet() > 1) {
                throw new IllegalStateException("registry unavailable");
            }
            return MANDATE;
        };

        ConsoleHttpResponse response = route(store, rows(1, 2, 3), authorizer(), failsAfterFirstRead)
                .handle(get(""));

        assertThat(response.status()).isEqualTo(503);
        assertThat(body(response).get("error").asText())
                .isEqualTo("AUTHORIZATION_UNAVAILABLE");
        assertThat(new String(response.body(), StandardCharsets.UTF_8)).doesNotContain("\"events\"");
    }

    @Test
    void storeFailureIsFiveZeroThreeWithNoPayload() {
        StubStore store = head(3, 1, 0);
        StubReader reader = rows(1, 2, 3);
        reader.fail = true;

        ConsoleHttpResponse response = route(store, reader, authorizer())
                .handle(get(""));

        assertThat(response.status()).isEqualTo(503);
        assertThat(body(response).get("error").asText())
                .isEqualTo("AUTHORIZATION_UNAVAILABLE");
    }

    /**
     * QA-DEF-2: the reviewed {@code historyErrors["503"]} fixture is the authority. The previous
     * assertion and implementation encoded {@code UNAVAILABLE}; that was changed because it
     * contradicted the adopted contract, not to make a red test green.
     */
    @Test
    void serviceUnavailableBodyExactlyMatchesTheReviewedFixture() {
        StubStore store = head(3, 1, 0);
        StubReader reader = rows(1, 2, 3);
        reader.fail = true;

        ConsoleHttpResponse response = route(store, reader, authorizer())
                .handle(get(""));

        assertThat(response.status()).isEqualTo(503);
        assertThat(new String(response.body(), StandardCharsets.UTF_8))
                .isEqualTo("{\"version\":1,\"error\":\"AUTHORIZATION_UNAVAILABLE\","
                        + "\"action\":null}");
    }

    @Test
    void authorizedUnknownTargetIsFourZeroFourAndDisclosesNothing() {
        StubStore store = new StubStore();

        ConsoleHttpResponse response = route(store, rows(1), authorizer())
                .handle(get(""));

        assertThat(response.status()).isEqualTo(404);
        assertThat(body(response).get("error").asText()).isEqualTo("NOT_FOUND");
        assertThat(response.toString()).doesNotContain("events");
    }

    @Test
    void missingOrDuplicatedTokenIsRefusedBeforeTheStoreRead() {
        StubStore store = head(3, 1, 0);
        StubReader reader = rows(1, 2, 3);
        ConsoleHistoryRoute route = route(store, reader, authorizer());

        ConsoleHttpResponse missing = route.handle(new ConsoleHttpRequest("GET",
                "/console/v1/transactions/" + TRANSACTION + "/events", Map.of(), new byte[0]));
        Map<String, List<String>> duplicated = authorizedHeaders();
        duplicated.put("Authorization", List.of(BEARER, BEARER));
        ConsoleHttpResponse twice = route.handle(new ConsoleHttpRequest("GET",
                "/console/v1/transactions/" + TRANSACTION + "/events", duplicated, new byte[0]));

        assertThat(missing.status()).isEqualTo(401);
        assertThat(twice.status()).isEqualTo(401);
        assertThat(store.headCalls).isZero();
        assertThat(reader.calls).isZero();
    }

    @Test
    void foreignMethodAndPathAreRejectedWithoutAnyRead() {
        StubStore store = head(3, 1, 0);
        StubReader reader = rows(1, 2, 3);
        ConsoleHistoryRoute route = route(store, reader, authorizer());

        ConsoleHttpResponse wrongMethod = route.handle(new ConsoleHttpRequest("POST",
                "/console/v1/transactions/" + TRANSACTION + "/events",
                authorizedHeaders(), new byte[0]));
        ConsoleHttpResponse wrongPath = route.handle(new ConsoleHttpRequest("GET",
                "/console/v1/transactions/" + TRANSACTION + "/other",
                authorizedHeaders(), new byte[0]));

        assertThat(wrongMethod.status()).isEqualTo(405);
        assertThat(wrongPath.status()).isEqualTo(404);
        assertThat(reader.calls).isZero();
    }

    /**
     * C-3.1: every syntactically unusable pagination form is {@code 400 INVALID_CURSOR} with a null
     * action. The method name is historical (the mapping was provisional before C-3 was adopted);
     * the assertion is now the reviewed contract text for the request-form step. A value of
     * {@code after} beyond the frozen head is deliberately absent: C-3.4 fixes it later.
     */
    @Test
    void malformedPaginationInputUsesTheRecordedProvisionalMapping() {
        StubStore store = head(3, 1, 0);
        ConsoleHistoryRoute route = route(store, rows(1, 2, 3), authorizer());

        for (String query : List.of("?after=abc", "?after=-1", "?after=1&after=2",
                "?limit=", "?limit=0", "?limit=101", "?limit=1&limit=2", "?limit=+1",
                "?cursor=old", "?snapshot=new", "?snapshot=old", "?snapshot=new&snapshot=new", "?cursor=",
                "?unknown=1", "?after=", "?after=9999999999999")) {
            ConsoleHttpResponse response = route.handle(get(query));
            assertThat(response.status()).as(query).isEqualTo(400);
            assertThat(body(response).get("error").asText()).as(query).isEqualTo("INVALID_CURSOR");
            assertThat(body(response).get("action").isNull()).as(query).isTrue();
        }
        assertThat(store.headCalls).isZero();
    }

    @Test
    void afterBeyondTheDurableHeadIsInvalidRatherThanSilentlyClamped() {
        StubStore store = head(3, 1, 0);
        StubReader reader = rows(1, 2, 3);

        ConsoleHttpResponse response = route(store, reader, authorizer())
                .handle(get("?after=4"));

        assertThat(response.status()).isEqualTo(400);
        assertThat(body(response).get("error").asText()).isEqualTo("INVALID_CURSOR");
        assertThat(body(response).get("action").isNull()).isTrue();
        // C-3.4 position: the head was read exactly once, and no page/range read occurred.
        assertThat(store.headCalls).isEqualTo(1);
        assertThat(reader.calls).isZero();
    }

    @Test
    void registryOutageBeforeTheStoreReadIsFiveZeroThreeWithNoHead() {
        StubStore store = head(3, 1, 0);
        StubReader reader = rows(1, 2, 3);
        ConsoleHistoryMandateRegistry failing = (p, e) -> {
            throw new IllegalStateException("registry unavailable");
        };

        ConsoleHttpResponse response = route(store, reader, authorizer(), failing)
                .handle(get(""));

        // C-3.3 resolution step 503, before the store head and before any read.
        assertThat(response.status()).isEqualTo(503);
        assertThat(body(response).get("error").asText())
                .isEqualTo("AUTHORIZATION_UNAVAILABLE");
        assertThat(body(response).get("action").isNull()).isTrue();
        assertThat(store.headCalls).isZero();
        assertThat(reader.calls).isZero();
    }

    @Test
    void missingMandateIsFourZeroThreeBeforeTheStoreRead() {
        StubStore store = head(3, 1, 0);
        StubReader reader = rows(1, 2, 3);

        ConsoleHttpResponse response = route(store, reader, authorizer(), (p, e) -> null)
                .handle(get(""));

        // C-3.3 resolution step 403, before the store head and before any read.
        assertThat(response.status()).isEqualTo(403);
        assertThat(body(response).get("error").asText()).isEqualTo("CONTEXT_DENIED");
        assertThat(body(response).get("action").isNull()).isTrue();
        assertThat(store.headCalls).isZero();
        assertThat(reader.calls).isZero();
    }

    @Test
    void headUnavailableIsFiveZeroThreeBeforeAnyRead() {
        StubStore store = head(3, 1, 0);
        store.failHead = true;
        StubReader reader = rows(1, 2, 3);

        ConsoleHttpResponse response = route(store, reader, authorizer())
                .handle(get("?after=4"));

        // C-3.3 head step 503 wins over the later head-dependent after > H 400.
        assertThat(response.status()).isEqualTo(503);
        assertThat(body(response).get("error").asText())
                .isEqualTo("AUTHORIZATION_UNAVAILABLE");
        assertThat(body(response).get("action").isNull()).isTrue();
        assertThat(store.headCalls).isEqualTo(1);
        assertThat(reader.calls).isZero();
    }

    @Test
    void unknownQueryParameterIsRefusedInTheRequestFormStep() {
        StubStore store = head(3, 1, 0);
        StubReader reader = rows(1, 2, 3);
        AtomicInteger registryCalls = new AtomicInteger();
        ConsoleHistoryMandateRegistry counting = (p, e) -> {
            registryCalls.incrementAndGet();
            return MANDATE;
        };

        ConsoleHttpResponse response = route(store, reader, authorizer(), counting)
                .handle(get("?snapshot=new&unknown=1"));

        // C-3.1(c): the form step runs before mandate resolution and any store read.
        assertThat(response.status()).isEqualTo(400);
        assertThat(body(response).get("error").asText()).isEqualTo("INVALID_CURSOR");
        assertThat(body(response).get("action").isNull()).isTrue();
        assertThat(registryCalls).hasValue(0);
        assertThat(store.headCalls).isZero();
        assertThat(reader.calls).isZero();
    }

    @Test
    void repeatedQueryParameterIsRefusedInTheRequestFormStep() {
        StubStore store = head(3, 1, 0);
        StubReader reader = rows(1, 2, 3);
        AtomicInteger registryCalls = new AtomicInteger();
        ConsoleHistoryMandateRegistry counting = (p, e) -> {
            registryCalls.incrementAndGet();
            return MANDATE;
        };

        ConsoleHttpResponse response = route(store, reader, authorizer(), counting)
                .handle(get("?after=1&after=2"));

        // C-3.1(d): a repeated pagination parameter is refused before resolution and the store.
        assertThat(response.status()).isEqualTo(400);
        assertThat(body(response).get("error").asText()).isEqualTo("INVALID_CURSOR");
        assertThat(body(response).get("action").isNull()).isTrue();
        assertThat(registryCalls).hasValue(0);
        assertThat(store.headCalls).isZero();
        assertThat(reader.calls).isZero();
    }

    @Test
    void malformedFormWinsOverARegistryOutage() {
        StubStore store = head(3, 1, 0);
        StubReader reader = rows(1, 2, 3);
        ConsoleHistoryMandateRegistry failing = (p, e) -> {
            throw new IllegalStateException("registry unavailable");
        };

        ConsoleHttpResponse response = route(store, reader, authorizer(), failing)
                .handle(get("?after=abc"));

        // C-3.3 order: the request-form 400 precedes the resolution 503.
        assertThat(response.status()).isEqualTo(400);
        assertThat(store.headCalls).isZero();
        assertThat(reader.calls).isZero();
    }

    @Test
    void independentPagesIncludeNewAppendsAndStopAtHead() {
        var store = head(101, 1, 0);
        var reader = rows(java.util.stream.LongStream.rangeClosed(1, 102).toArray());
        var route = route(store, reader, authorizer());
        var first = body(route.handle(get("")));
        assertThat(first.size()).isEqualTo(11);
        assertThat(first.path("events")).hasSize(50);
        store.head = head(102, 1, 1).head;
        var next = body(route.handle(get("?after=50&limit=100")));
        assertThat(next.path("events")).hasSize(52);
        assertThat(next.path("coveredThrough").asLong()).isEqualTo(102);
        assertThat(body(route.handle(get("?after=50&limit=100")))).isEqualTo(next);
        var end = body(route.handle(get("?after=102")));
        assertThat(end.path("events").size()).isZero();
        assertThat(end.path("completeThroughSnapshot").asBoolean()).isTrue();
    }

    @Test
    void logicalExpiryAndConcurrentRetentionAreIndependent() {
        var store = head(3, 1, 0);
        var reader = rows(1, 2);
        var route = new ConsoleHistoryRoute(authorizer(), (p, e) -> MANDATE, store, reader,
                ENVIRONMENT, java.time.Clock.fixed(NOW.plusSeconds(604800), java.time.ZoneOffset.UTC));
        var page = body(route.handle(get("")));
        assertThat(page.path("expiredRanges").toString()).isEqualTo("[[1,2]]");
        assertThat(page.path("gapRanges").toString()).isEqualTo("[[3,3]]");
        assertThat(page.path("coveredThrough").asLong()).isEqualTo(2);
        assertThat(page.path("events").size()).isZero();
        var changed = new ConsoleHistoryRoute(authorizer(), (p, e) -> MANDATE, store,
                (context, after, through, limit) -> {
                    store.head = head(3, 2, 1).head;
                    return List.of(row(1));
                }, ENVIRONMENT, clock);
        assertError(changed.handle(get("")), 410, "RESYNC_REQUIRED", "RESYNC_REQUIRED");
    }

    private static void assertError(ConsoleHttpResponse response, int status, String error,
            String action) {
        assertThat(response.status()).isEqualTo(status);
        String actionJson = action == null ? "null" : "\"" + action + "\"";
        assertThat(new String(response.body(), StandardCharsets.UTF_8)).isEqualTo(
                "{\"version\":1,\"error\":\"" + error + "\",\"action\":" + actionJson + "}");
    }

    private ConsoleHistoryRoute route(StubStore store, StubReader reader,
            ConsoleAuthorizer authorizer) {
        return route(store, reader, authorizer, (p, e) -> MANDATE);
    }

    private ConsoleHistoryRoute route(StubStore store, StubReader reader,
            ConsoleAuthorizer authorizer, ConsoleHistoryMandateRegistry registry) {
        return new ConsoleHistoryRoute(authorizer, registry, store, reader, ENVIRONMENT,
                clock);
    }

    private static ConsoleAuthorizer authorizer() {
        return (header, now) -> {
            if (!BEARER.equals(header)) {
                throw new ConsoleAuthenticationException(
                        ConsoleAuthenticationException.Reason.MISSING_TOKEN);
            }
            return principal();
        };
    }

    private static ConsolePrincipal principal() {
        return new ConsolePrincipal(ISSUER, SUBJECT, AUTHORIZED_PARTY, AUDIENCE,
                Set.of("console.history"), Instant.MAX);
    }

    private static ConsoleHttpRequest get(String query) {
        Map<String, List<String>> parsed = query.startsWith("?") && query.length() > 1
                ? parse(query.substring(1)) : Map.of();
        return new ConsoleHttpRequest("GET",
                "/console/v1/transactions/" + TRANSACTION + "/events",
                authorizedHeaders(), new byte[0], parsed);
    }

    private static Map<String, List<String>> authorizedHeaders() {
        Map<String, List<String>> headers = new LinkedHashMap<>();
        headers.put("Authorization", List.of(BEARER));
        headers.put("Accept", List.of("application/json"));
        return headers;
    }

    private static Map<String, List<String>> parse(String raw) {
        Map<String, List<String>> parsed = new LinkedHashMap<>();
        for (String pair : raw.split("&", -1)) {
            int equals = pair.indexOf('=');
            String name = equals < 0 ? pair : pair.substring(0, equals);
            String value = equals < 0 ? "" : pair.substring(equals + 1);
            parsed.computeIfAbsent(name, key -> new java.util.ArrayList<>()).add(value);
        }
        return parsed;
    }

    private static JsonNode body(ConsoleHttpResponse response) {
        try {
            return MAPPER.readTree(response.body());
        } catch (Exception failure) {
            throw new IllegalStateException("response body is not JSON", failure);
        }
    }

    private static StubStore head(long lastSequence, long firstRetained, long revision) {
        StubStore store = new StubStore();
        store.head = new EventHead(CONTEXT, lastSequence, firstRetained, revision, null, null);
        return store;
    }

    private static StubReader rows(long... sequences) {
        StubReader reader = new StubReader();
        for (long sequence : sequences) {
            reader.rows.put(sequence, row(sequence));
        }
        return reader;
    }

    private static RecordedEvent row(long sequence) {
        return row(sequence, "E-" + sequence);
    }

    private static RecordedEvent row(long sequence, String id) {
        String payload = "{\"eventId\":\"" + id + "\",\"producerId\":\"P\",\"transactionId\":\"TX-001\","
                + "\"acquirerRef\":\"ACQ-A\",\"merchantRef\":\"MERCHANT-A\"}";
        EventSourceWrapper wrapper = new EventSourceWrapper(EventDurability.TASK_BEST_EFFORT,
                ConsoleHistoryRoute.payloadHash(payload), null, null, NOW.toString(), sequence,
                "2026-11-23T12:00:01Z", null);
        return new RecordedEvent(wrapper, payload);
    }

    @Test
    void duplicateRowsCollapseAndConflictingRowsStopCoverage() {
        var route = new ConsoleHistoryRoute(authorizer(), (p, e) -> MANDATE, head(3, 1, 0),
                (context, after, through, limit) -> List.of(row(1), row(1), row(2), row(2, "OTHER"), row(3)),
                ENVIRONMENT, clock);
        var page = body(route.handle(get("")));
        assertThat(page.path("events")).hasSize(1);
        assertThat(page.path("coveredThrough").asLong()).isEqualTo(1);
        assertThat(page.path("gapRanges").toString()).isEqualTo("[[2,2]]");
    }

    @Test
    void pageIncludesEnvelopeInByteBudgetAndDoesNotFabricateAGap() {
        var reader = rows(1, 2, 3);
        reader.rows.put(2L, row(2, "x".repeat(262000)));
        var response = route(head(3, 1, 0), reader, authorizer()).handle(get(""));
        assertThat(response.body().length).isLessThanOrEqualTo(ConsoleHistoryRoute.MAX_PAGE_BYTES);
        assertThat(body(response).path("coveredThrough").asLong()).isEqualTo(1);
        assertThat(body(response).path("gapRanges").size()).isZero();
    }

    @Test
    void expiryDuringFinalMandateLookupRequiresResync() {
        var calls = new AtomicInteger();
        var route = route(head(1, 1, 0), rows(1), authorizer(), (p, e) -> {
            if (calls.incrementAndGet() == 2) clock.advance(Duration.ofDays(7));
            return MANDATE;
        });
        assertError(route.handle(get("")), 410, "RESYNC_REQUIRED", "RESYNC_REQUIRED");
    }

    /** Read-only double: any append or dedupe lookup would fail the test. */
    private static final class StubStore implements EventStore {
        private EventHead head;
        private int headCalls;
        private boolean failHead;

        @Override
        public com.acquiring.simulator.domain.event.EventAppendResult append(
                com.acquiring.simulator.domain.event.EventSubmission submission) {
            throw new AssertionError("the history route must not append");
        }

        @Override
        public Optional<StoredEvent> find(
                com.acquiring.simulator.domain.event.EventDedupeKey dedupeKey) {
            throw new AssertionError("the history route must not read the dedupe index");
        }

        @Override
        public Optional<EventHead> head(EventContext context) {
            headCalls++;
            if (failHead) {
                throw new IllegalStateException("event store unavailable");
            }
            return Optional.ofNullable(head);
        }
    }

    private static final class StubReader implements EventHistoryReader {
        private final NavigableMap<Long, RecordedEvent> rows = new TreeMap<>();
        private int calls;
        private long observedThrough = -1;
        private boolean fail;

        @Override
        public List<RecordedEvent> readRange(
                EventContext context, long afterSequence, long throughSequence, int limit) {
            calls++;
            observedThrough = throughSequence;
            if (fail) {
                throw new IllegalStateException("event source unavailable");
            }
            return List.copyOf(rows.subMap(afterSequence, false, throughSequence, true)
                    .values()).stream().limit(limit).toList();
        }
    }
}
