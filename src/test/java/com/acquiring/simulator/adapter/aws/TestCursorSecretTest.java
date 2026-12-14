package com.acquiring.simulator.adapter.aws;

import static org.junit.jupiter.api.Assertions.*;

import com.acquiring.simulator.console.ConsoleHttpRequest;
import com.acquiring.simulator.console.ConsoleHttpResponse;
import java.util.Base64;
import java.util.List;
import java.util.Map;
import org.junit.jupiter.api.Test;

class TestCursorSecretTest {
    @Test void warmRequestCannotReuseWithdrawnSigningAuthority() {
        String json = WireJson.write(Map.of("ARN", "expected", "VersionId", "v1",
                "VersionStages", List.of("AWSCURRENT"),
                "SecretString", Base64.getEncoder().encodeToString(new byte[64])));
        var versions = List.of(json, json.replace("AWSCURRENT", "AWSPREVIOUS")).iterator();
        var history = ConsoleRuntime.perHistoryRequest(
                () -> TestCursorSecret.decode(versions.next(), "expected", "v1"),
                (request, codec) -> ConsoleHttpResponse.empty(200));
        var request = new ConsoleHttpRequest("GET", "/console/v1/transactions/TXN-1/events", Map.of(), null);
        assertNotNull(history.apply(request));
        var denied = assertThrows(IllegalStateException.class, () -> history.apply(request));
        assertEquals("test history signing key unavailable", denied.getMessage());
    }

    @Test void requiresExactCurrentVersionAndNeverReflectsSecret() {
        String marker = Base64.getEncoder().encodeToString(new byte[64]);
        String json = WireJson.write(Map.of("ARN", "expected", "VersionId", "v1",
                "VersionStages", List.of("AWSCURRENT"), "SecretString", marker));
        assertNotNull(TestCursorSecret.decode(json, "expected", "v1"));
        for (String bad : List.of(json.replace("expected", "foreign"), json.replace("v1", "v2"),
                json.replace("AWSCURRENT", "AWSPREVIOUS"), json.replace(marker, "bad"), json + marker)) {
            var failure = assertThrows(IllegalStateException.class,
                    () -> TestCursorSecret.decode(bad, "expected", "v1"));
            assertNull(failure.getCause());
            assertFalse(failure.getMessage().contains(marker));
        }
    }
}
