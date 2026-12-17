package com.acquiring.simulator.adapter.aws;

import static org.junit.jupiter.api.Assertions.*;

import com.acquiring.simulator.console.ConsolePrincipal;
import java.time.Clock;
import java.util.Map;
import java.util.Set;
import org.junit.jupiter.api.Test;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;

class TestServiceGrantTest {
    @Test
    void noCertificateRequiredAndRevocationTakesEffectOnNextRequest() {
        var grant = new java.util.HashMap<>(Map.of("status", AttributeValue.fromS("ACTIVE"),
                "mandateId", AttributeValue.fromS("demo"), "registryVersion", AttributeValue.fromN("1"),
                "acquirerRef", AttributeValue.fromS("ACQ-SIM-001"), "merchantRef", AttributeValue.fromS("MERCH-SIM-001"),
                "terminalRef", AttributeValue.fromS("TERM-SIM-001"),
                "scope", AttributeValue.fromS("console.dispatch"), "subject", AttributeValue.fromS("service"),
                "clientId", AttributeValue.fromS("svc-console")));
        var event = WireJson.tree("""
                {"type":"REQUEST","httpMethod":"POST","requestContext":{"domainName":"acl.test.invalid"},
                 "path":"/console/v1/authorizations","headers":{"Authorization":"Bearer synthetic"}}
                """);
        var principal = new ConsolePrincipal("https://auth.test.invalid/realms/acq-test",
                "service", "svc-console", "acq-test-acl", Set.of("console.dispatch"));
        java.util.function.Supplier<String> check = () -> MtlsAuthorizerHandler.verify(event, "acl.test.invalid",
                "svc-console", "console.dispatch", Clock.systemUTC(),
                (header, now) -> {
                    assertEquals("Bearer synthetic", header);
                    return principal;
                }, subject -> grant);
        assertEquals("svc-console", check.get());
        var terminal = grant.remove("terminalRef");
        assertNull(check.get());
        grant.put("terminalRef", terminal);
        grant.put("status", AttributeValue.fromS("REVOKED"));
        assertNull(check.get());
        grant.put("status", AttributeValue.fromS("ACTIVE"));
        grant.put("subject", AttributeValue.fromS("other"));
        assertNull(check.get());
        assertNull(MtlsAuthorizerHandler.verify(event, "processor.test.invalid", "svc-acl",
                "sim.iso87a.authorize", Clock.systemUTC(), (header, now) -> fail(), subject -> fail()));
    }
}
