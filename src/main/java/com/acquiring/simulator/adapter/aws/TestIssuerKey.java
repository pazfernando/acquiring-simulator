package com.acquiring.simulator.adapter.aws;

import com.fasterxml.jackson.databind.JsonNode;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpResponse;
import java.nio.charset.StandardCharsets;
import java.security.KeyFactory;
import java.security.PublicKey;
import java.security.spec.X509EncodedKeySpec;
import java.time.Clock;
import java.util.Base64;
import java.util.Map;
import static com.acquiring.simulator.adapter.aws.AwsRuntime.env;
import static com.acquiring.simulator.adapter.aws.TestMandates.check;

/** Immutable key identity from the reviewed TEST stack, never selected by a carrier. */
record TestIssuerKey(String arn) {
    private static final String ALGORITHM = "ED25519_SHA_512";
    private static final HttpClient HTTP = HttpClient.newHttpClient();

    static TestIssuerKey hosted() {
        String arn = env("ISSUER_KEY_ARN");
        check("test".equals(env("ENVIRONMENT")) && env("TEST_ACCOUNT").matches("[0-9]{12}")
                && arn.startsWith("arn:aws:kms:us-east-2:" + env("TEST_ACCOUNT") + ":key/")
                && arn.matches("arn:aws:kms:us-east-2:[0-9]{12}:key/[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}"));
        return new TestIssuerKey(arn);
    }

    String id() { return arn.substring(arn.lastIndexOf('/') + 1); }

    byte[] sign(byte[] canonical) {
        check(canonical.length > 0 && canonical.length <= 4096);
        return signature(call("Sign", Map.of("KeyId", arn, "MessageType", "RAW",
                "Message", Base64.getEncoder().encodeToString(canonical), "SigningAlgorithm", ALGORITHM)));
    }

    byte[] signature(JsonNode result) {
        check(arn.equals(result.path("KeyId").asText()) && ALGORITHM.equals(result.path("SigningAlgorithm").asText()));
        byte[] bytes = Base64.getDecoder().decode(result.path("Signature").asText());
        check(bytes.length == 64);
        return bytes;
    }

    PublicKey publicKey() {
        var result = call("GetPublicKey", Map.of("KeyId", arn));
        check(arn.equals(result.path("KeyId").asText()) && "SIGN_VERIFY".equals(result.path("KeyUsage").asText())
                && "ECC_NIST_EDWARDS25519".equals(result.path("KeySpec").asText())
                && result.path("SigningAlgorithms").isArray()
                && result.path("SigningAlgorithms").valueStream().anyMatch(a -> ALGORITHM.equals(a.asText())));
        try {
            byte[] encoded = Base64.getDecoder().decode(result.path("PublicKey").asText());
            return KeyFactory.getInstance("Ed25519").generatePublic(new X509EncodedKeySpec(encoded));
        } catch (java.security.GeneralSecurityException invalid) {
            throw new SecurityException("invalid TEST issuer key");
        }
    }

    private JsonNode call(String operation, Map<String,String> payload) {
        var post = TestAwsPost.sign(URI.create("https://kms.us-east-2.amazonaws.com/"), "kms",
                Map.of("Content-Type", "application/x-amz-json-1.1", "X-Amz-Target", "TrentService." + operation),
                WireJson.write(payload).getBytes(StandardCharsets.UTF_8), Clock.systemUTC(), System::getenv);
        try {
            var response = HTTP.send(post, HttpResponse.BodyHandlers.ofInputStream());
            try (var stream = response.body()) {
                check(response.statusCode() == 200);
                return TestRest.strict(stream.readNBytes(131073), JsonNode.class);
            }
        } catch (Exception unavailable) {
            if (unavailable instanceof InterruptedException) Thread.currentThread().interrupt();
            throw new IllegalStateException("TEST issuer key unavailable");
        }
    }
}
