package com.acquiring.simulator.adapter.aws;

import com.acquiring.simulator.console.ConsoleHistoryMandateRegistry;
import com.acquiring.simulator.console.ConsolePrincipal;
import com.acquiring.simulator.console.ConsoleTokenDecoder;
import com.acquiring.simulator.console.jwt.ConsoleTokenComposition;
import com.acquiring.simulator.console.jwt.HttpJwksSource;
import com.amazonaws.services.lambda.runtime.Context;
import com.amazonaws.services.lambda.runtime.RequestStreamHandler;
import com.fasterxml.jackson.databind.JsonNode;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.nio.charset.StandardCharsets;
import java.time.Clock;
import java.util.HashMap;
import java.util.Set;
import java.util.concurrent.atomic.AtomicReference;

/** Authenticate only the notification socket handshake. Grants no payment authority. */
public final class WsConnectAuthorizerHandler implements RequestStreamHandler {
    private final ConsoleTokenDecoder decoder;
    private final ConsoleHistoryMandateRegistry mandates;
    private final Clock clock;
    private final String origin;
    private final String protocol;

    public WsConnectAuthorizerHandler() {
        var token = ConsoleRuntime.tokenConfiguration(System::getenv, true);
        clock = Clock.systemUTC();
        var keys = HttpJwksSource.forConfiguration(token);
        decoder = ConsoleTokenComposition.bearerAccessTokenDecoder(token, keys, clock);
        mandates = new HostedDemoMandates(token.issuer(), token.demoSubject(), HostedDemoMandates.Purpose.OBSERVATION);
        origin = AwsRuntime.env("ALLOWED_ORIGIN");
        protocol = AwsRuntime.env("SUBPROTOCOL_NAME");
        if (!"test".equals(AwsRuntime.env("ENVIRONMENT"))
                || !origin.matches("https://[A-Za-z0-9.-]+") || !protocol.matches("[A-Za-z0-9_-]+")) {
            throw new IllegalStateException("invalid test WebSocket authorizer configuration");
        }
    }

    @Override
    public void handleRequest(InputStream input, OutputStream output, Context context) throws IOException {
        var event = GatewayRequestAuthorizer.readEvent(input);
        var authority = new AtomicReference<String>();
        var result = new HashMap<>(GatewayRequestAuthorizer.policy(event, attempt -> verify(attempt, authority)));
        if (authority.get() != null) {
            result.put("context", java.util.Map.of("lease", authority.get()));
        }
        output.write(WireJson.write(result)
                .getBytes(StandardCharsets.UTF_8));
    }

    private String verify(JsonNode event, AtomicReference<String> authority) {
        var request = event.path("requestContext");
        if (!"$connect".equals(request.path("routeKey").asText())
                || !"CONNECT".equals(request.path("eventType").asText())
                || !event.path("methodArn").asText().endsWith("/$connect")
                || !origin.equals(GatewayRequestAuthorizer.header(event, "Origin"))
                || GatewayRequestAuthorizer.header(event, "Authorization") != null
                || GatewayRequestAuthorizer.header(event, "X-Demo-JWT") != null
                || event.path("queryStringParameters").size() != 0
                || event.path("multiValueQueryStringParameters").size() != 0) {
            return null;
        }
        String offered = GatewayRequestAuthorizer.header(event, "Sec-WebSocket-Protocol");
        if (offered == null || offered.length() > 16 * 1024) {
            return null;
        }
        String[] parts = offered.split(",", -1);
        if (parts.length != 2 || !protocol.equals(parts[0].strip())
                || !parts[1].strip().matches("[A-Za-z0-9_-]+\\.[A-Za-z0-9_-]+\\.[A-Za-z0-9_-]+")) {
            return null;
        }
        var now = clock.instant();
        var claims = decoder.decode(parts[1].strip());
        var principal = new ConsolePrincipal(claims.issuer(), claims.subject(),
                claims.authorizedParty(), claims.audience().getFirst(), Set.copyOf(claims.scopes()));
        var mandate = mandates.currentMandate(principal, "test");
        if (mandate == null || (mandate.terminalRef() != null && !mandates.supportsTerminalOwnership())) {
            return null;
        }
        var expires = claims.expiresAt();
        var lease = new WsNotifierHandler.Lease(principal, mandate,
                Math.min(expires.getEpochSecond(), now.plusSeconds(900).getEpochSecond()),
                java.util.UUID.randomUUID().toString(), null, null, false);
        var serialized = WireJson.write(lease);
        if (clock.instant().getEpochSecond() >= lease.expiry()) return null;
        authority.set(serialized);
        return principal.subject();
    }
}
