package com.acquiring.simulator.adapter.aws;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertThrows;

import java.io.IOException;
import java.util.Map;
import org.junit.jupiter.api.Test;

class TestAclTransportTest {
    private static final String NAME = "/test/fixture";
    private static final String VALUE = WireJson.write(Map.of(
            "tlsPkcs12B64", "c3ludGhldGlj", "tlsPassword", "fixture-only",
            "assertionPkcs8B64", "Zml4dHVyZQ=="));

    @Test
    void acceptsOnlyThePinnedSecureString() throws IOException {
        assertEquals("c3ludGhldGlj", TestAclTransport.parameterIdentity(
                response(NAME, "SecureString", 2, VALUE), NAME, 2).tlsPkcs12B64());
        assertThrows(IOException.class, () -> TestAclTransport.parameterIdentity(
                response(NAME, "SecureString", 1, VALUE), NAME, 2));
        assertThrows(IOException.class, () -> TestAclTransport.parameterIdentity(
                response(NAME, "String", 2, VALUE), NAME, 2));
        assertThrows(IOException.class, () -> TestAclTransport.parameterIdentity(
                response("/test/other", "SecureString", 2, VALUE), NAME, 2));
        assertThrows(IOException.class, () -> TestAclTransport.parameterIdentity(
                response(NAME, "SecureString", 2, "{}"), NAME, 2));
    }

    private static String response(String name, String type, int version, String value) {
        return WireJson.write(Map.of("Parameter",
                Map.of("Name", name, "Type", type, "Version", version, "Value", value)));
    }
}
