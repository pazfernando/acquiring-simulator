package com.acquiring.simulator.adapter.aws;

import com.acquiring.simulator.console.ConsoleAuthorizationRoute;
import com.acquiring.simulator.console.ConsoleHistoryCursorCodec;
import com.acquiring.simulator.console.ConsoleHistoryRoute;
import com.acquiring.simulator.console.ConsoleHttpRequest;
import com.acquiring.simulator.console.ConsoleHttpResponse;
import com.acquiring.simulator.console.ConsoleIntegrationEntryPoint;
import com.acquiring.simulator.console.ConsoleOriginDenialSink;
import com.acquiring.simulator.console.ConsoleOriginVerificationGate;
import com.acquiring.simulator.console.ConsoleRateLimitHook;
import com.acquiring.simulator.console.StandardStreamOriginDenialSink;
import com.acquiring.simulator.console.jwt.ConsoleTokenComposition;
import com.acquiring.simulator.console.jwt.HttpJwksSource;
import com.acquiring.simulator.console.jwt.TrustedIssuerConfiguration;
import java.net.URI;
import java.time.Clock;
import java.util.Objects;
import java.util.Set;
import java.util.function.BiFunction;
import java.util.function.Function;
import java.util.function.Supplier;

/**
 * Cold-start composition for the deployed console Lambda.
 *
 * <p>The origin-verification gate is built here, from the process environment, <strong>before any
 * request is served</strong>. {@link ConsoleOriginVerificationGate#from} throws when
 * {@code EDGE_ORIGIN_VERIFY} is absent, empty, shorter than the minimum or outside the fixed
 * alphabet, so a misconfigured deployment fails handler construction (a platform 5xx) instead of
 * starting unverified. There is no default, placeholder or degraded mode.</p>
 *
 * <p>This composition is the reason the boundary control runs in a real path rather than only in
 * tests: {@code ConsoleHandler} has no other way to obtain an entry point, and every request on the
 * {@code ANY /api/{proxy+}} integration is handed to
 * {@link ConsoleIntegrationEntryPoint#handle}.</p>
 *
 * <p>Test history uses the verified browser token, current registry and shared read-pass store.
 * The optional test purchase route requires the separate S2 service identity.</p>
 */
final class ConsoleRuntime {

    /**
     * Platform-supplied version of the deployed function, used for the denial record's
     * {@code appVersion} field. It is the deployed version fact, not a new configuration surface and
     * not a secret; it never carries request data.
     */
    static final String APP_VERSION_VARIABLE = "AWS_LAMBDA_FUNCTION_VERSION";

    private ConsoleRuntime() {
    }

    /** The production composition: gate and version from the process environment. */
    static ConsoleIntegrationEntryPoint consoleEntryPoint() {
        return consoleEntryPoint(System::getenv);
    }

    /**
     * Resolver-seam variant so fail-closed initialization can be asserted without mutating the
     * process environment.
     */
    static ConsoleIntegrationEntryPoint consoleEntryPoint(Function<String, String> environment) {
        Clock clock = Clock.systemUTC();
        var gate = ConsoleOriginVerificationGate.from(environment);
        String version = required(environment, APP_VERSION_VARIABLE);
        return new ConsoleIntegrationEntryPoint(gate, application(environment, clock),
                new StandardStreamOriginDenialSink(System.out), clock, version);
    }

    private static Function<ConsoleHttpRequest, ConsoleHttpResponse> application(
            Function<String, String> environment, Clock clock) {
        // Keep the pre-existing composition for other environments in this test-only slice.
        if (!"test".equals(environment.apply("ENVIRONMENT"))) {
            return deployedApplication();
        }
        var token = tokenConfiguration(environment, false);
        String registry = required(environment, "REGISTRY_TABLE");
        String passes = required(environment, "CONNECTIONS_TABLE");
        String ttl = required(environment, "CONNECTIONS_TTL_ATTRIBUTE");
        String events = required(environment, "EVENT_TABLE");
        String keyId = required(environment, "HISTORY_CURSOR_KEY_ID");
        String secret = required(environment, "HISTORY_CURSOR_SECRET_ARN");
        var authorizer = ConsoleTokenComposition.bearerAccessTokenAuthorizer(token,
                HttpJwksSource.forConfiguration(token), clock);
        var db = AwsRuntime.db();
        var mandates = new HostedDemoMandates(db, registry, token.issuer(), token.demoSubject());
        // Resolve AWSCURRENT on every history request, including warm invocations.
        var history = perHistoryRequest(() -> TestCursorSecret.load(environment, secret, keyId),
                (request, cursors) -> new ConsoleHistoryRoute(authorizer, mandates,
                        context -> DynamoEventStore.readHead(db, events, context),
                        new DynamoEventHistoryReader(db, events), cursors, "test",
                        ConsoleHistoryRoute.MAX_CURSOR_TTL_SECONDS, clock,
                        new DynamoHistoryReadPassStore(db, passes, ttl)).handle(request));

        var unavailable = deployedApplication();
        var purchase = "true".equals(environment.apply("TEST_ACL_ENABLED"))
                ? new ConsoleAuthorizationRoute(authorizer, mandates,
                        (request, body) -> TestAclTransport.from(environment, token.issuer(), clock)
                                .submit(request, body),
                        ConsoleRateLimitHook.PERMISSIVE, clock)
                : null;
        return request -> {
            if (!request.path().startsWith("/api/")) {
                return ConsoleHttpResponse.empty(404);
            }
            var routed = new ConsoleHttpRequest(request.method(), request.path().substring(4),
                    request.headers(), request.body(), request.query());
            if (ConsoleHistoryRoute.transactionIdOf(routed.path()) != null) {
                return history.apply(routed);
            }
            if (purchase != null && ConsoleAuthorizationRoute.PATH.equals(routed.path())) {
                return purchase.handle(routed);
            }
            return unavailable.apply(routed);
        };
    }

    static Function<ConsoleHttpRequest, ConsoleHttpResponse> perHistoryRequest(
            Supplier<ConsoleHistoryCursorCodec> current,
            BiFunction<ConsoleHttpRequest, ConsoleHistoryCursorCodec, ConsoleHttpResponse> handle) {
        return request -> handle.apply(request, current.get());
    }

    static TrustedIssuerConfiguration tokenConfiguration(Function<String, String> env,
            boolean ws) {
        String issuer = required(env, "OIDC_ISSUER_URL");
        URI uri = URI.create(issuer);
        if (!"https".equals(uri.getScheme()) || uri.getHost() == null
                || uri.getRawUserInfo() != null || uri.getRawQuery() != null
                || uri.getRawFragment() != null || issuer.endsWith("/")) {
            throw new IllegalStateException("invalid hosted issuer URL");
        }
        String httpAudience = required(env, "OAUTH_AUDIENCE_CONSOLE");
        String wsAudience = required(env, "WS_API_AUDIENCE");
        return new TrustedIssuerConfiguration(issuer, ws ? wsAudience : httpAudience,
                URI.create(issuer + "/protocol/openid-connect/certs"), required(env, "DEMO_SUBJECT"),
                "console-demo", ws ? "ws.observe" : "console.demo",
                ws ? "console.demo" : "ws.observe", ws ? httpAudience : wsAudience,
                Set.of("RS256"), TrustedIssuerConfiguration.MAXIMUM_LIFETIME);
    }

    /**
     * The one composition used by production and by the composed-path tests. The gate and the
     * version are read from the same resolver; a failure in either prevents construction.
     */
    static ConsoleIntegrationEntryPoint compose(Function<String, String> environment,
            Function<ConsoleHttpRequest, ConsoleHttpResponse> application,
            ConsoleOriginDenialSink denials, Clock clock) {
        Objects.requireNonNull(environment, "environment");
        Objects.requireNonNull(application, "application");
        Objects.requireNonNull(denials, "denials");
        Objects.requireNonNull(clock, "clock");

        ConsoleOriginVerificationGate gate = ConsoleOriginVerificationGate.from(environment);
        String appVersion = required(environment, APP_VERSION_VARIABLE);
        return new ConsoleIntegrationEntryPoint(gate, application, denials, clock, appVersion);
    }

    /**
     * Recognizes the two existing console routes and reports them unavailable; every other path is
     * an empty {@code 404}. This is a composition statement, not business logic: the route
     * collaborators are undelivered (see the class note), so returning a fabricated success or a
     * fake authentication failure would be less truthful than {@code 503}.
     */
    static Function<ConsoleHttpRequest, ConsoleHttpResponse> deployedApplication() {
        return request -> {
            if (ConsoleAuthorizationRoute.METHOD.equals(request.method())
                    && ConsoleAuthorizationRoute.PATH.equals(request.path())) {
                return ConsoleHttpResponse.empty(503);
            }
            if (ConsoleHistoryRoute.METHOD.equals(request.method())
                    && ConsoleHistoryRoute.transactionIdOf(request.path()) != null) {
                return ConsoleHttpResponse.empty(503);
            }
            return ConsoleHttpResponse.empty(404);
        };
    }

    static String required(Function<String, String> environment, String name) {
        String value = environment.apply(name);
        if (value == null || value.isBlank()) {
            throw new IllegalStateException("missing environment " + name);
        }
        return value.trim();
    }
}
