package com.acquiring.simulator.adapter.aws;

import com.acquiring.simulator.channel.C3Response.HttpStatus;
import com.acquiring.simulator.channel.C3ResponseEnvelope;
import com.acquiring.simulator.channel.ChannelAuthorizationRequest;
import com.acquiring.simulator.console.ConsoleAuthorizationRoute;
import com.acquiring.simulator.console.ConsoleHttpResponse;
import java.io.IOException;
import java.net.URI;
import java.net.URLEncoder;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.security.KeyFactory;
import java.security.KeyStore;
import java.security.PrivateKey;
import java.security.Signature;
import java.security.spec.PKCS8EncodedKeySpec;
import java.time.Clock;
import java.time.Duration;
import java.util.Arrays;
import java.util.Base64;
import java.util.Map;
import java.util.UUID;
import java.util.function.Function;
import javax.net.ssl.KeyManagerFactory;
import javax.net.ssl.SSLContext;

/** Test-only S2 client. No browser credential is forwarded and no response initiates a retry. */
record TestAclTransport(HttpClient issuer, HttpClient acl, URI tokenEndpoint, URI purchaseEndpoint,
        PrivateKey assertionKey, String keyId, Clock clock) {
    private static final String CLIENT = "svc-console";
    private static final Duration TIMEOUT = Duration.ofSeconds(5);

    static TestAclTransport from(Function<String, String> env, String issuer, Clock clock) {
        String host = ConsoleRuntime.required(env, "TEST_ACL_FQDN");
        if (!host.matches("[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?\\.[a-z]{2,}")
                || host.equals(URI.create(issuer).getHost())) {
            throw new IllegalStateException("invalid test ACL host");
        }
        try {
            // Separate client instances prevent the service certificate being offered to the issuer.
            var keyStore = KeyStore.getInstance("PKCS12");
            char[] password = ConsoleRuntime.required(env, "TEST_ACL_TLS_PASSWORD").toCharArray();
            var managers = KeyManagerFactory.getInstance(KeyManagerFactory.getDefaultAlgorithm());
            try (var input = Files.newInputStream(Path.of(ConsoleRuntime.required(env, "TEST_ACL_TLS_STORE")))) {
                keyStore.load(input, password);
                if (keyStore.size() != 1 || !keyStore.isKeyEntry(keyStore.aliases().nextElement())) {
                    throw new IllegalStateException("expected one TLS identity");
                }
                managers.init(keyStore, password);
            } finally {
                Arrays.fill(password, '\0');
            }
            var tls = SSLContext.getInstance("TLS");
            tls.init(managers.getKeyManagers(), null, null);
            byte[] der = Files.readAllBytes(Path.of(ConsoleRuntime.required(env, "TEST_ACL_ASSERTION_KEY")));
            PrivateKey assertionKey;
            try {
                assertionKey = KeyFactory.getInstance("RSA").generatePrivate(new PKCS8EncodedKeySpec(der));
            } finally {
                Arrays.fill(der, (byte) 0);
            }
            return new TestAclTransport(client().build(), client().sslContext(tls).build(),
                    URI.create(issuer + "/protocol/openid-connect/token"),
                    URI.create("https://" + host + ConsoleAuthorizationRoute.PATH),
                    assertionKey, ConsoleRuntime.required(env, "TEST_ACL_ASSERTION_KEY_ID"), clock);
        } catch (IOException | java.security.GeneralSecurityException unavailable) {
            throw new IllegalStateException("test ACL service identity is unavailable");
        }
    }

    private static HttpClient.Builder client() {
        return HttpClient.newBuilder().connectTimeout(TIMEOUT).followRedirects(HttpClient.Redirect.NEVER);
    }

    ConsoleHttpResponse submit(ChannelAuthorizationRequest request, byte[] body) {
        try {
            String form = "grant_type=client_credentials&scope=console.dispatch&client_id=" + CLIENT
                    + "&client_assertion_type=" + encode("urn:ietf:params:oauth:client-assertion-type:jwt-bearer")
                    + "&client_assertion=" + encode(assertion());
            var grant = issuer.send(HttpRequest.newBuilder(tokenEndpoint).timeout(TIMEOUT)
                    .header("Content-Type", "application/x-www-form-urlencoded")
                    .POST(HttpRequest.BodyPublishers.ofString(form)).build(),
                    HttpResponse.BodyHandlers.ofInputStream());
            String bearer;
            try (var stream = grant.body()) {
                if (grant.statusCode() != 200) {
                    return ConsoleHttpResponse.empty(503);
                }
                byte[] bytes = stream.readNBytes(32 * 1024 + 1);
                if (bytes.length > 32 * 1024) {
                    return ConsoleHttpResponse.empty(503);
                }
                var json = WireJson.tree(new String(bytes, StandardCharsets.UTF_8));
                bearer = json.path("access_token").asText("");
                if (!"Bearer".equalsIgnoreCase(json.path("token_type").asText(""))
                        || !bearer.matches("[A-Za-z0-9_-]+\\.[A-Za-z0-9_-]+\\.[A-Za-z0-9_-]+")) {
                    return ConsoleHttpResponse.empty(503);
                }
            }
            var reply = acl.send(HttpRequest.newBuilder(purchaseEndpoint).timeout(TIMEOUT)
                    .header("Content-Type", ConsoleAuthorizationRoute.MEDIA_TYPE)
                    .header("Authorization", "Bearer " + bearer)
                    .POST(HttpRequest.BodyPublishers.ofByteArray(body)).build(),
                    HttpResponse.BodyHandlers.ofInputStream());
            try (var stream = reply.body()) {
                byte[] bytes = stream.readNBytes(C3ResponseEnvelope.MAX_UTF8_BYTES + 1);
                return response(request, reply.statusCode(), bytes);
            }
        } catch (InterruptedException interrupted) {
            Thread.currentThread().interrupt();
        } catch (IOException | java.security.GeneralSecurityException | IllegalArgumentException unavailable) {
            // Once the POST is attempted, a transport failure is not proof of non-delivery.
        }
        return ConsoleHttpResponse.empty(503);
    }

    static ConsoleHttpResponse response(ChannelAuthorizationRequest request, int status, byte[] bytes) {
        if (Arrays.stream(HttpStatus.values()).noneMatch(value -> value.code() == status)
                || bytes.length > C3ResponseEnvelope.MAX_UTF8_BYTES) {
            return ConsoleHttpResponse.empty(503);
        }
        String json = new String(bytes, StandardCharsets.UTF_8);
        var envelope = WireJson.read(json, C3ResponseEnvelope.class);
        String canonical = envelope.toCanonicalJson();
        // A canonical round-trip refuses missing, duplicated, coerced or unapproved properties.
        if (!canonical.equals(json) || (envelope.correlationId() != null
                && !request.correlationId().equals(envelope.correlationId()))) {
            return ConsoleHttpResponse.empty(503);
        }
        return ConsoleHttpResponse.json(status, canonical);
    }

    private String assertion() throws java.security.GeneralSecurityException {
        long now = clock.instant().getEpochSecond();
        String input = segment(Map.of("alg", "RS256", "typ", "JWT", "kid", keyId)) + "."
                + segment(Map.of("iss", CLIENT, "sub", CLIENT, "aud", tokenEndpoint.toString(),
                        "iat", now, "exp", now + 60, "jti", UUID.randomUUID().toString()));
        var signer = Signature.getInstance("SHA256withRSA");
        signer.initSign(assertionKey);
        signer.update(input.getBytes(StandardCharsets.US_ASCII));
        return input + "." + Base64.getUrlEncoder().withoutPadding().encodeToString(signer.sign());
    }

    private static String segment(Map<String, ?> fields) {
        return Base64.getUrlEncoder().withoutPadding().encodeToString(
                WireJson.write(fields).getBytes(StandardCharsets.UTF_8));
    }

    private static String encode(String value) {
        return URLEncoder.encode(value, StandardCharsets.UTF_8);
    }
}
