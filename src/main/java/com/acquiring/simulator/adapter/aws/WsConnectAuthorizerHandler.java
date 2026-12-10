package com.acquiring.simulator.adapter.aws;

import com.acquiring.simulator.console.ConsoleAuthorizer;
import com.acquiring.simulator.console.ConsoleHistoryMandateRegistry;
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

/** Authenticate only the notification socket handshake. Grants no payment authority. */
public final class WsConnectAuthorizerHandler implements RequestStreamHandler {
    private final ConsoleAuthorizer authorizer;
    private final ConsoleHistoryMandateRegistry mandates;
    private final Clock clock;
    private final String origin;
    private final String protocol;

    public WsConnectAuthorizerHandler() {
        var token = ConsoleRuntime.tokenConfiguration(System::getenv, true);
        clock = Clock.systemUTC();
        authorizer = ConsoleTokenComposition.bearerAccessTokenAuthorizer(token,
                HttpJwksSource.forConfiguration(token), clock);
        mandates = new HostedDemoMandates(AwsRuntime.db(), AwsRuntime.env("REGISTRY_TABLE"),
                token.issuer(), token.demoSubject());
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
        output.write(WireJson.write(GatewayRequestAuthorizer.policy(event, this::verify))
                .getBytes(StandardCharsets.UTF_8));
    }

    private String verify(JsonNode event) {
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
        var principal = authorizer.authorize("Bearer " + parts[1].strip(), clock.instant());
        return mandates.currentMandate(principal, "test") == null ? null : principal.subject();
    }
}
