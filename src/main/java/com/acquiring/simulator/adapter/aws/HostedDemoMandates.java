package com.acquiring.simulator.adapter.aws;

import com.acquiring.simulator.console.ConsoleHistoryMandateRegistry;
import com.acquiring.simulator.console.ConsolePrincipal;
import java.util.Map;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;

/** Read current authority from the registry, with no stale or default grant. */
record HostedDemoMandates(DynamoDbClient db, String table, String issuer, String subject)
        implements ConsoleHistoryMandateRegistry {
    @Override public boolean supportsTerminalOwnership() { return true; }
    @Override
    public Mandate currentMandate(ConsolePrincipal principal, String environment) {
        if (!issuer.equals(principal.issuer()) || !subject.equals(principal.subject())
                || !"console-demo".equals(principal.authorizedParty())) {
            return null;
        }
        var item = db.getItem(b -> b.tableName(table).consistentRead(true).key(Map.of(
                "pk", AttributeValue.fromS("ENV#" + environment + "#DEMO"),
                "sk", AttributeValue.fromS(subject)))).item();
        if (item.isEmpty() || !AttributeValue.fromS("ACTIVE").equals(item.get("status"))) {
            return null;
        }
        if (!"test".equals(environment) || !item.containsKey("terminalRef") || item.get("registryVersion") == null
                || Long.parseLong(item.get("registryVersion").n()) <= 0) return null;
        String terminal = text(item, "terminalRef");
        return new Mandate(text(item, "mandateId"), Long.parseLong(item.get("registryVersion").n()),
                text(item, "acquirerRef"), text(item, "merchantRef"), terminal);
    }

    private static String text(Map<String, AttributeValue> item, String name) {
        var attribute = item.get(name);
        if (attribute == null || attribute.s() == null || attribute.s().isBlank()) {
            throw new IllegalStateException("invalid mandate attribute " + name);
        }
        return attribute.s();
    }
}
