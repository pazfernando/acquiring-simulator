package com.acquiring.simulator.adapter.aws;

import com.acquiring.simulator.channel.C3Response.HttpStatus;
import com.acquiring.simulator.channel.C3ResponseEnvelope;
import com.acquiring.simulator.channel.ChannelAuthorizationRequest;
import com.acquiring.simulator.console.ConsoleAuthorizationRoute;
import com.acquiring.simulator.console.ConsoleHttpResponse;
import java.io.ByteArrayInputStream;
import java.io.IOException;
import java.net.URI;
import java.net.URLEncoder;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.nio.charset.StandardCharsets;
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
    private static final HttpClient PARAMETER_STORE = client().build();

    static TestAclTransport from(Function<String, String> env, String issuer, Clock clock) {
        String host = ConsoleRuntime.required(env, "TEST_ACL_FQDN");
        if (!host.matches("[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?\\.[a-z]{2,}")
                || host.equals(URI.create(issuer).getHost())) {
            throw new IllegalStateException("invalid test ACL host");
        }
        try {
            var identity = identity(env);
            // Separate client instances prevent the service certificate being offered to the issuer.
            var keyStore = KeyStore.getInstance("PKCS12");
            char[] password = identity.tlsPassword().toCharArray();
            byte[] store = Base64.getDecoder().decode(identity.tlsPkcs12B64());
            var managers = KeyManagerFactory.getInstance(KeyManagerFactory.getDefaultAlgorithm());
            try {
                keyStore.load(new ByteArrayInputStream(store), password);
                if (keyStore.size() != 1 || !keyStore.isKeyEntry(keyStore.aliases().nextElement())) {
                    throw new IllegalStateException("expected one TLS identity");
                }
                managers.init(keyStore, password);
            } finally {
                Arrays.fill(password, '\0');
                Arrays.fill(store, (byte) 0);
            }
            var tls = SSLContext.getInstance("TLS");
            tls.init(managers.getKeyManagers(), null, null);
            byte[] der = Base64.getDecoder().decode(identity.assertionPkcs8B64());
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
        } catch (InterruptedException interrupted) {
            Thread.currentThread().interrupt();
            throw new IllegalStateException("test ACL service identity lookup interrupted");
        } catch (IOException | java.security.GeneralSecurityException | RuntimeException unavailable) {
            throw new IllegalStateException("test ACL service identity is unavailable");
        }
    }

    record ServiceIdentity(String tlsPkcs12B64, String tlsPassword, String assertionPkcs8B64) { }

    private static ServiceIdentity identity(Function<String, String> env)
            throws IOException, InterruptedException {
        String name = ConsoleRuntime.required(env, "TEST_ACL_IDENTITY_PARAMETER");
        long version = Long.parseLong(ConsoleRuntime.required(env, "TEST_ACL_IDENTITY_VERSION"));
        if (!name.matches("/test(?:/[A-Za-z0-9_.-]+)+") || version < 1) {
            throw new IllegalArgumentException("invalid test ACL parameter reference");
        }
        var uri = URI.create("http://localhost:2773/systemsmanager/parameters/get?name=" + encode(name)
                + "&version=" + version + "&withDecryption=true");
        var request = HttpRequest.newBuilder(uri).timeout(Duration.ofSeconds(2))
                .header("X-Aws-Parameters-Secrets-Token", ConsoleRuntime.required(env, "AWS_SESSION_TOKEN"))
                .GET().build();
        var response = PARAMETER_STORE.send(request, HttpResponse.BodyHandlers.ofInputStream());
        try (var body = response.body()) {
            if (response.statusCode() != 200) {
                throw new IOException("test parameter lookup failed");
            }
            var bytes = body.readNBytes(32769);
            if (bytes.length > 32768) {
                throw new IOException("oversized test parameter response");
            }
            return parameterIdentity(new String(bytes, StandardCharsets.UTF_8), name, version);
        }
    }

    static ServiceIdentity parameterIdentity(String response, String name, long version) throws IOException {
        var parameter = WireJson.tree(response).path("Parameter");
        if (!name.equals(parameter.path("Name").asText()) || !"SecureString".equals(parameter.path("Type").asText())
                || !parameter.path("Version").isIntegralNumber() || parameter.path("Version").asLong() != version
                || !parameter.path("Value").isTextual()) {
            throw new IOException("test parameter readback mismatch");
        }
        var identity = WireJson.read(parameter.path("Value").asText(), ServiceIdentity.class);
        if (identity == null || identity.tlsPkcs12B64() == null || identity.tlsPkcs12B64().isBlank()
                || identity.tlsPassword() == null || identity.tlsPassword().isBlank()
                || identity.assertionPkcs8B64() == null || identity.assertionPkcs8B64().isBlank()) {
            throw new IOException("incomplete test service identity");
        }
        return identity;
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
