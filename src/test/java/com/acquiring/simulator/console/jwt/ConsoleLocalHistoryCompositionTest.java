package com.acquiring.simulator.console.jwt;

import static org.assertj.core.api.Assertions.assertThat;
import static org.mockito.Mockito.inOrder;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.times;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.verifyNoInteractions;
import static org.mockito.Mockito.verifyNoMoreInteractions;
import static org.mockito.Mockito.when;

import com.acquiring.simulator.console.ConsoleAuthorizationRoute;
import com.acquiring.simulator.console.ConsoleHistoryCursorCodec;
import com.acquiring.simulator.console.ConsoleHistoryMandateRegistry;
import com.acquiring.simulator.console.ConsoleHistoryMandateRegistry.Mandate;
import com.acquiring.simulator.console.ConsoleHistoryRoute;
import com.acquiring.simulator.console.ConsoleHttpRequest;
import com.acquiring.simulator.console.ConsoleHttpResponse;
import com.acquiring.simulator.console.ConsoleIntegrationEntryPoint;
import com.acquiring.simulator.console.ConsoleOriginDenial;
import com.acquiring.simulator.console.ConsoleOriginVerificationGate;
import com.acquiring.simulator.console.ConsolePrincipal;
import com.acquiring.simulator.domain.event.EventContext;
import com.acquiring.simulator.domain.event.EventDurability;
import com.acquiring.simulator.domain.event.EventHead;
import com.acquiring.simulator.domain.event.EventSourceWrapper;
import com.acquiring.simulator.domain.event.RecordedEvent;
import com.acquiring.simulator.domain.port.EventHistoryReader;
import com.acquiring.simulator.domain.port.EventStore;
import java.nio.charset.StandardCharsets;
import java.time.Clock;
import java.time.ZoneOffset;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import java.util.Optional;
import java.util.Set;
import java.util.stream.Stream;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.Arguments;
import org.junit.jupiter.params.provider.MethodSource;

/** Local HTTP boundary contract tests. No listener, issuer or payment adapter is started. */
class ConsoleLocalHistoryCompositionTest {
    private static final Clock CLOCK = Clock.fixed(JwtTestSupport.NOW, ZoneOffset.UTC);
    private static final String KID = "synthetic-k1-key";
    private static final String ORIGIN = "synthetic-k1-origin-0123456789abcdef";
    private static final String ENVIRONMENT = "LOCAL-SYNTHETIC";
    private static final String PATH = "/console/v1/transactions/TX-K1/events?snapshot=new&after=0";
    private static final ConsolePrincipal PRINCIPAL = new ConsolePrincipal(
            JwtTestSupport.ISSUER, JwtTestSupport.SUBJECT, JwtTestSupport.CLIENT,
            JwtTestSupport.AUDIENCE, Set.of(JwtTestSupport.SCOPE));
    private static final Mandate MANDATE =
            new Mandate("K1-SYNTHETIC", 1, "ACQ-A", "MERCHANT-A", null);
    private static final EventContext CONTEXT =
            new EventContext(ENVIRONMENT, MANDATE.acquirerRef(), MANDATE.merchantRef(), "TX-K1");

    private final JwtTestSupport.CountingJwksSource keys = new JwtTestSupport.CountingJwksSource(
            JwtTestSupport.keySet(KID, JwtTestSupport.KEY_ONE.getPublic()));
    private final ConsoleHistoryMandateRegistry mandates = mock(ConsoleHistoryMandateRegistry.class);
    private final EventStore store = mock(EventStore.class);
    private final EventHistoryReader reader = mock(EventHistoryReader.class);
    private final List<ConsoleOriginDenial> denials = new ArrayList<>();
    private final ConsoleIntegrationEntryPoint entry = ConsoleIntegrationEntryPoint.forLocalHistory(
            ConsoleOriginVerificationGate.configured(ORIGIN), JwtTestSupport.configuration(),
            keys, mandates, store, reader, new ConsoleHistoryCursorCodec("fixture-cursor-key",
                    "synthetic-k1-cursor-key-0123456789".getBytes(StandardCharsets.US_ASCII)),
            ENVIRONMENT, denials::add, CLOCK, "local-k1-test");

    @Test
    void originRefusalPrecedesKeyLookupAndMandateResolution() {
        ConsoleHttpResponse response = entry.handle(new ConsoleHttpRequest("GET", PATH,
                Map.of("Authorization", List.of("Bearer " + token(Map.of()))), null), null);

        assertThat(response.status()).isEqualTo(403);
        assertThat(body(response)).isEqualTo(ConsoleIntegrationEntryPoint.DENIAL_BODY);
        assertThat(denials).hasSize(1);
        assertThat(keys.currentCalls()).isZero();
        assertThat(keys.refreshCalls()).isZero();
        verifyNoInteractions(mandates, store, reader);
    }

    @Test
    void signedHttpAccessTokenUsesCurrentMandateBeforeReadAndDisclosure() {
        when(mandates.currentMandate(PRINCIPAL, ENVIRONMENT)).thenReturn(MANDATE);
        stubHistory();

        ConsoleHttpResponse response = history(token(Map.of()));

        assertThat(response.status()).isEqualTo(200);
        assertThat(body(response)).contains("\"eventId\":\"K1-EVENT\"");
        var order = inOrder(mandates, store, reader);
        order.verify(mandates).currentMandate(PRINCIPAL, ENVIRONMENT);
        order.verify(store).head(CONTEXT);
        order.verify(reader).readRange(CONTEXT, 0, 1, ConsoleHistoryRoute.MAX_EVENTS_PER_PAGE);
        order.verify(store).head(CONTEXT);
        order.verify(mandates).currentMandate(PRINCIPAL, ENVIRONMENT);
        assertThat(keys.currentCalls()).isEqualTo(2);
        verifyOnlyHistoryReads();
    }

    @Test
    void refusesCredentialWithoutSignedPayloadTypeBeforeMandate() {
        Map<String, Object> claims = claims(Map.of());
        claims.remove("typ");
        String token = JwtTestSupport.token(JwtTestSupport.KEY_ONE, KID, claims);

        assertError(history(token), 401, "UNAUTHENTICATED");
        assertThat(keys.currentCalls()).isEqualTo(1);
        verifyNoInteractions(mandates, store, reader);
    }

    @ParameterizedTest(name = "{0}")
    @MethodSource("refusedCredentials")
    void refusesInvalidOrWrongClassCredentialBeforeMandate(
            String scenario, Map<String, Object> claimOverrides, boolean badKey, String kid) {
        String token = JwtTestSupport.token(
                badKey ? JwtTestSupport.KEY_TWO : JwtTestSupport.KEY_ONE, kid, claims(claimOverrides));

        assertError(history(token), 401, "UNAUTHENTICATED");
        verifyNoInteractions(mandates, store, reader);
    }

    private static Stream<Arguments> refusedCredentials() {
        return Stream.of(
                Arguments.of("invalid signature", Map.of(), true, KID),
                Arguments.of("unknown kid", Map.of(), false, "unknown-key"),
                claimCase("wrong issuer", "iss", "https://other.example.invalid"),
                claimCase("wrong audience", "aud", "other-api"),
                claimCase("wrong client", "azp", "other-client"),
                claimCase("wrong subject", "sub", "other-user"),
                claimCase("wrong scope", "scope", "openid"),
                claimCase("future iat", "iat", CLOCK.instant().plusSeconds(1).getEpochSecond()),
                claimCase("future nbf", "nbf", CLOCK.instant().plusSeconds(1).getEpochSecond()),
                claimCase("expired", "exp", CLOCK.instant().getEpochSecond()),
                Arguments.of("WS class", Map.of("aud", JwtTestSupport.WS_AUDIENCE,
                        "scope", JwtTestSupport.WS_SCOPE), false, KID),
                claimCase("dual audience", "aud",
                        List.of(JwtTestSupport.AUDIENCE, JwtTestSupport.WS_AUDIENCE)),
                claimCase("dual scope", "scope", JwtTestSupport.SCOPE + " " + JwtTestSupport.WS_SCOPE),
                Arguments.of("service class with HTTP audience and scope",
                        Map.of("azp", "svc-console-ws", "sub", "synthetic-service"), false, KID),
                claimCase("other type", "typ", "Unknown"),
                claimCase("wrong case", "typ", "bearer"),
                claimCase("non-string type", "typ", List.of("Bearer")),
                claimCase("ID class with matching HTTP claims", "typ", "ID"),
                claimCase("refresh class with matching HTTP claims", "typ", "Refresh"));
    }

    @Test
    void refusesKeySourceOutageWithoutFallback() {
        keys.failCurrent();

        assertError(history(token(Map.of())), 401, "UNAUTHENTICATED");
        assertThat(keys.currentCalls()).isEqualTo(1);
        verifyNoInteractions(mandates, store, reader);
    }

    @Test
    void refusesMandateOutageWithoutReadingHistory() {
        when(mandates.currentMandate(PRINCIPAL, ENVIRONMENT))
                .thenThrow(new IllegalStateException("synthetic registry outage"));

        assertError(history(token(Map.of())), 503, "AUTHORIZATION_UNAVAILABLE");
        verify(mandates).currentMandate(PRINCIPAL, ENVIRONMENT);
        verifyNoInteractions(store, reader);
    }

    @Test
    void refusesRevokedMandateBeforeHistoryRead() {
        when(mandates.currentMandate(PRINCIPAL, ENVIRONMENT)).thenReturn(null);

        assertError(history(token(Map.of())), 403, "CONTEXT_DENIED");
        verify(mandates).currentMandate(PRINCIPAL, ENVIRONMENT);
        verifyNoInteractions(store, reader);
    }

    @Test
    void revocationAfterReadWithholdsThePageWithoutReusingTheEarlierMandate() {
        when(mandates.currentMandate(PRINCIPAL, ENVIRONMENT)).thenReturn(MANDATE).thenReturn(null);
        stubHistory();

        assertError(history(token(Map.of())), 403, "CONTEXT_DENIED");
        verify(mandates, times(2)).currentMandate(PRINCIPAL, ENVIRONMENT);
        assertThat(keys.currentCalls()).isEqualTo(2);
        verifyOnlyHistoryReads();
    }

    @Test
    void paymentRouteIsNotMountedEvenWithVerifiedOriginAndSignedHttpCredential() {
        ConsoleHttpResponse response = entry.handle(new ConsoleHttpRequest(
                "POST", ConsoleAuthorizationRoute.PATH, headers(token(Map.of())), null), null);

        assertThat(response.status()).isEqualTo(404);
        assertThat(response.body()).isEmpty();
        assertThat(keys.currentCalls()).isZero();
        verifyNoInteractions(mandates, store, reader);
    }

    private ConsoleHttpResponse history(String token) {
        return entry.handle(new ConsoleHttpRequest("GET", PATH, headers(token), null), null);
    }

    private static Map<String, List<String>> headers(String token) {
        return Map.of("Authorization", List.of("Bearer " + token),
                ConsoleOriginVerificationGate.HEADER_NAME, List.of(ORIGIN));
    }

    private void stubHistory() {
        when(store.head(CONTEXT)).thenReturn(Optional.of(new EventHead(CONTEXT, 1, 1, 0, null, null)));
        EventSourceWrapper wrapper = new EventSourceWrapper(EventDurability.TASK_BEST_EFFORT,
                "synthetic-k1-event-hash", null, null, CLOCK.instant().toString(), 1,
                CLOCK.instant().toString(), null);
        when(reader.readRange(CONTEXT, 0, 1, ConsoleHistoryRoute.MAX_EVENTS_PER_PAGE))
                .thenReturn(List.of(new RecordedEvent(wrapper, "{\"eventId\":\"K1-EVENT\"}")));
    }

    private void verifyOnlyHistoryReads() {
        verify(store, times(2)).head(CONTEXT);
        verify(reader).readRange(CONTEXT, 0, 1, ConsoleHistoryRoute.MAX_EVENTS_PER_PAGE);
        verifyNoMoreInteractions(store, reader, mandates);
    }

    private static Arguments claimCase(String scenario, String claim, Object value) {
        return Arguments.of(scenario, Map.of(claim, value), false, KID);
    }

    private static String token(Map<String, Object> overrides) {
        return JwtTestSupport.token(JwtTestSupport.KEY_ONE, KID, claims(overrides));
    }

    private static Map<String, Object> claims(Map<String, Object> overrides) {
        Map<String, Object> claims = JwtTestSupport.defaultClaims(CLOCK.instant());
        claims.put("typ", "Bearer");
        claims.putAll(overrides);
        return claims;
    }

    private static String body(ConsoleHttpResponse response) {
        return new String(response.body(), StandardCharsets.UTF_8);
    }

    private static void assertError(ConsoleHttpResponse response, int status, String error) {
        assertThat(response.status()).isEqualTo(status);
        assertThat(body(response)).isEqualTo(
                "{\"version\":1,\"error\":\"" + error + "\",\"action\":null}");
    }
}
