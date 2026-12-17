package com.acquiring.simulator.adapter.aws;

import com.acquiring.simulator.console.ConsoleAuthorizer;
import com.acquiring.simulator.console.jwt.ConsoleTokenComposition;
import com.acquiring.simulator.console.jwt.HttpJwksSource;
import com.acquiring.simulator.console.jwt.TrustedIssuerConfiguration;
import com.amazonaws.services.lambda.runtime.Context;
import com.amazonaws.services.lambda.runtime.RequestStreamHandler;
import com.fasterxml.jackson.databind.JsonNode;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.URI;
import java.nio.charset.StandardCharsets;
import java.time.Clock;
import java.util.Map;
import java.util.Set;
import java.util.function.Function;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;

/** Regional REST authorizer: legacy entry point name; require a current OAuth service grant. */
public final class MtlsAuthorizerHandler implements RequestStreamHandler {
    private final Clock clock = Clock.systemUTC();
    private final ConsoleAuthorizer authorizer;
    private final DynamoDbClient db;
    private final String table;
    private final String client;
    private final String scope;
    private final String domain;

    public MtlsAuthorizerHandler() {
        String boundary = AwsRuntime.env("BOUNDARY");
        scope = AwsRuntime.env("REQUIRED_SCOPE");
        String forbiddenScope;
        switch (boundary) {
            case "acq-sim-test-acl" -> {
                client = "svc-console";
                forbiddenScope = "sim.iso87a.authorize";
                if (!"console.dispatch".equals(scope)) {
                    throw new IllegalStateException("invalid ACL scope");
                }
            }
            case "acq-sim-test-processor" -> {
                client = "svc-acl";
                forbiddenScope = "console.dispatch";
                if (!"sim.iso87a.authorize".equals(scope)) {
                    throw new IllegalStateException("invalid processor scope");
                }
            }
            default -> throw new IllegalStateException("unknown test service boundary");
        }
        String issuer = AwsRuntime.env("OIDC_ISSUER_URL");
        URI uri = URI.create(issuer);
        if (!"https".equals(uri.getScheme()) || uri.getHost() == null
                || uri.getRawUserInfo() != null || uri.getRawQuery() != null
                || uri.getRawFragment() != null || !"/realms/acq-test".equals(uri.getRawPath())) {
            throw new IllegalStateException("invalid hosted issuer URL");
        }
        table = AwsRuntime.env("REGISTRY_TABLE");
        db = AwsRuntime.db();
        // Terraform knows the client, never the future Keycloak user ID.
        String subject = grant().get("subject").s();
        if (!client.equals(AwsRuntime.env("SERVICE_CLIENT"))
                || !subject.matches("[A-Za-z0-9_.:-]{1,128}")) {
            throw new IllegalStateException("invalid service enrollment");
        }
        var token = new TrustedIssuerConfiguration(issuer, AwsRuntime.env("EXPECTED_AUDIENCE"),
                URI.create(issuer + "/protocol/openid-connect/certs"),
                subject, client, scope, forbiddenScope,
                AwsRuntime.env("OTHER_SERVICE_AUDIENCE"), Set.of("RS256"),
                TrustedIssuerConfiguration.MAXIMUM_LIFETIME);
        authorizer = ConsoleTokenComposition.bearerAccessTokenAuthorizer(token,
                HttpJwksSource.forConfiguration(token), clock);
        domain = AwsRuntime.env("SERVICE_DOMAIN");
        String service = client.equals("svc-console") ? "acl" : "processor";
        String expectedAudience = client.equals("svc-console") ? "acq-test-acl" : "acq-test-simulator";
        if (!domain.startsWith(service + ".") || !issuer.equals(
                "https://auth." + domain.substring(service.length() + 1) + "/realms/acq-test")
                || !expectedAudience.equals(token.audience())) {
            throw new IllegalStateException("foreign TEST service binding");
        }
    }

    @Override
    public void handleRequest(InputStream input, OutputStream output, Context context) throws IOException {
        var event = GatewayRequestAuthorizer.readEvent(input);
        output.write(WireJson.write(GatewayRequestAuthorizer.policy(event, this::verify))
                .getBytes(StandardCharsets.UTF_8));
    }

    String verify(JsonNode event) {
        return verify(event, domain, client, scope, clock, authorizer, ignored -> grant());
    }

    private Map<String, AttributeValue> grant() {
        return db.getItem(b -> b.tableName(table).consistentRead(true).key(Map.of(
                "pk", AttributeValue.fromS("ENV#test#SERVICE#" + client),
                "sk", AttributeValue.fromS("CLIENT")))).item();
    }

    static String verify(JsonNode event, String domain, String client, String scope, Clock clock,
            ConsoleAuthorizer authorizer, Function<String, Map<String, AttributeValue>> grants) {
        var request = event.path("requestContext");
        String route = client.equals("svc-console")
                ? com.acquiring.simulator.console.ConsoleAuthorizationRoute.PATH
                : com.acquiring.simulator.channel.HttpApiV2RequestDecoder.INTERNAL_PATH;
        if (!"REQUEST".equals(event.path("type").asText())
                || !domain.equals(request.path("domainName").asText())
                || !route.equals(event.path("path").asText())
                || !"POST".equals(event.path("httpMethod").asText())) {
            return null;
        }
        var now = clock.instant();
        var principal = authorizer.authorize(GatewayRequestAuthorizer.header(event, "Authorization"), now);
        if (!client.equals(principal.authorizedParty()) || !Set.of(scope).equals(principal.scopes())) {
            return null;
        }
        var binding = grants.apply(principal.subject());
        if (!AttributeValue.fromS("ACTIVE").equals(binding.get("status"))
                || !binding.containsKey("registryVersion") || binding.get("registryVersion").n() == null
                || !binding.get("registryVersion").n().matches("[1-9][0-9]{0,17}")
                || !Set.of("mandateId", "acquirerRef", "merchantRef", "terminalRef").stream()
                        .allMatch(key -> binding.containsKey(key) && binding.get(key).s() != null
                                && !binding.get(key).s().isBlank())
                || !AttributeValue.fromS(scope).equals(binding.get("scope"))
                || !AttributeValue.fromS(client).equals(binding.get("clientId"))
                || !AttributeValue.fromS(principal.subject()).equals(binding.get("subject"))) {
            return null;
        }
        return client;
    }
}
