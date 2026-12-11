package com.acquiring.simulator.adapter.aws;

import com.acquiring.simulator.console.ConsoleAuthorizer;
import com.acquiring.simulator.console.jwt.ConsoleTokenComposition;
import com.acquiring.simulator.console.jwt.HttpJwksSource;
import com.acquiring.simulator.console.jwt.TrustedIssuerConfiguration;
import com.amazonaws.services.lambda.runtime.Context;
import com.amazonaws.services.lambda.runtime.RequestStreamHandler;
import com.fasterxml.jackson.databind.JsonNode;
import java.io.ByteArrayInputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.URI;
import java.nio.charset.StandardCharsets;
import java.security.GeneralSecurityException;
import java.security.MessageDigest;
import java.security.cert.CertificateFactory;
import java.security.cert.X509Certificate;
import java.time.Clock;
import java.util.Date;
import java.util.HexFormat;
import java.util.Map;
import java.util.Set;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;

/** Regional REST authorizer: match a Gateway-verified leaf to the current OAuth client grant. */
public final class MtlsAuthorizerHandler implements RequestStreamHandler {
    private final Clock clock = Clock.systemUTC();
    private final ConsoleAuthorizer authorizer;
    private final DynamoDbClient db;
    private final String table;
    private final String client;
    private final String domain;

    public MtlsAuthorizerHandler() {
        String boundary = AwsRuntime.env("BOUNDARY");
        String scope = AwsRuntime.env("REQUIRED_SCOPE");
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
                || uri.getRawFragment() != null || issuer.endsWith("/")) {
            throw new IllegalStateException("invalid hosted issuer URL");
        }
        var token = new TrustedIssuerConfiguration(issuer, AwsRuntime.env("EXPECTED_AUDIENCE"),
                URI.create(issuer + "/protocol/openid-connect/certs"),
                AwsRuntime.env("SERVICE_SUBJECT"), client, scope, forbiddenScope,
                AwsRuntime.env("OTHER_SERVICE_AUDIENCE"), Set.of("RS256"),
                TrustedIssuerConfiguration.MAXIMUM_LIFETIME);
        authorizer = ConsoleTokenComposition.bearerAccessTokenAuthorizer(token,
                HttpJwksSource.forConfiguration(token), clock);
        domain = AwsRuntime.env("MTLS_DOMAIN");
        table = AwsRuntime.env("REGISTRY_TABLE");
        db = AwsRuntime.db();
    }

    @Override
    public void handleRequest(InputStream input, OutputStream output, Context context) throws IOException {
        var event = GatewayRequestAuthorizer.readEvent(input);
        output.write(WireJson.write(GatewayRequestAuthorizer.policy(event, this::verify))
                .getBytes(StandardCharsets.UTF_8));
    }

    private String verify(JsonNode event) {
        var request = event.path("requestContext");
        if (!"REQUEST".equals(event.path("type").asText())
                || !domain.equals(request.path("domainName").asText())
                || !"POST".equals(event.path("httpMethod").asText())) {
            return null;
        }
        String pem = request.path("identity").path("clientCert").path("clientCertPem").asText("");
        if (pem.isEmpty() || pem.length() > 16 * 1024) {
            return null;
        }
        var now = clock.instant();
        var principal = authorizer.authorize(GatewayRequestAuthorizer.header(event, "Authorization"), now);
        String fingerprint;
        try {
            var leaf = (X509Certificate) CertificateFactory.getInstance("X.509")
                    .generateCertificate(new ByteArrayInputStream(pem.getBytes(StandardCharsets.US_ASCII)));
            leaf.checkValidity(Date.from(now));
            fingerprint = HexFormat.of().formatHex(
                    MessageDigest.getInstance("SHA-256").digest(leaf.getEncoded()));
        } catch (GeneralSecurityException invalid) {
            return null;
        }
        var binding = db.getItem(b -> b.tableName(table).consistentRead(true).key(Map.of(
                "pk", AttributeValue.fromS("ENV#test#TLS#" + fingerprint),
                "sk", AttributeValue.fromS("CLIENT")))).item();
        if (!AttributeValue.fromS("ACTIVE").equals(binding.get("status"))
                || !AttributeValue.fromS(client).equals(binding.get("clientId"))
                || !AttributeValue.fromS(principal.subject()).equals(binding.get("subject"))) {
            return null;
        }
        return client;
    }
}
