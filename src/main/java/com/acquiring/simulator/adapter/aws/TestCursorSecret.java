package com.acquiring.simulator.adapter.aws;

import com.acquiring.simulator.console.ConsoleHistoryCursorCodec;
import java.io.IOException;
import java.net.URI;
import java.net.URLEncoder;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.nio.charset.StandardCharsets;
import java.time.Duration;
import java.util.Arrays;
import java.util.Base64;
import java.util.function.Function;

final class TestCursorSecret {
    private TestCursorSecret() {}

    static ConsoleHistoryCursorCodec load(Function<String, String> env, String arn, String version) {
        if (!arn.matches("arn:aws:secretsmanager:us-east-1:[0-9]{12}:secret:/acq-sim/test/history-cursor-[A-Za-z0-9]{6}")
                || !version.matches("[A-Za-z0-9-]{32,64}")) {
            throw unavailable();
        }
        URI uri = URI.create("http://localhost:2773/secretsmanager/get?secretId="
                + URLEncoder.encode(arn, StandardCharsets.UTF_8) + "&versionId=" + version);
        try (var client = HttpClient.newHttpClient()) {
            var request = HttpRequest.newBuilder(uri).timeout(Duration.ofSeconds(3))
                    .header("X-Aws-Parameters-Secrets-Token", ConsoleRuntime.required(env, "AWS_SESSION_TOKEN"))
                    .GET().build();
            var response = client.send(request, HttpResponse.BodyHandlers.ofByteArray());
            byte[] bytes = response.body();
            try {
                if (response.statusCode() != 200 || bytes.length > 4096) throw unavailable();
                return decode(new String(bytes, StandardCharsets.UTF_8), arn, version);
            } finally {
                Arrays.fill(bytes, (byte) 0);
            }
        } catch (InterruptedException interrupted) {
            Thread.currentThread().interrupt();
            throw unavailable();
        } catch (IOException | RuntimeException failure) {
            throw unavailable();
        }
    }

    static ConsoleHistoryCursorCodec decode(String json, String arn, String version) {
        try {
            var result = WireJson.tree(json);
            if (!arn.equals(result.path("ARN").textValue()) || !version.equals(result.path("VersionId").textValue())
                    || !result.path("VersionStages").isArray()
                    || !result.path("VersionStages").valueStream().anyMatch(s -> "AWSCURRENT".equals(s.textValue()))) {
                throw unavailable();
            }
            byte[] key = Base64.getDecoder().decode(result.path("SecretString").textValue());
            try {
                if (key.length != 64) throw unavailable();
                return new ConsoleHistoryCursorCodec(version, key);
            } finally {
                Arrays.fill(key, (byte) 0);
            }
        } catch (RuntimeException invalid) {
            throw unavailable();
        }
    }

    private static IllegalStateException unavailable() {
        return new IllegalStateException("test history signing key unavailable");
    }
}
