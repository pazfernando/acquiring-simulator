package com.acquiring.simulator.adapter.aws;

import com.acquiring.simulator.channel.ChannelAuthorizationRequest;
import com.acquiring.simulator.console.ConsoleHistoryMandateRegistry.Mandate;
import com.acquiring.simulator.console.ConsolePrincipal;
import java.security.MessageDigest;
import java.time.Instant;
import java.util.*;
import java.util.function.BiFunction;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.*;
import static com.acquiring.simulator.adapter.aws.DynamoAuthorizationRepository.*;

/** G5-18: only the console may create a C1 assertion. References are not bearer grants. */
record TestMandates(String issuer, String demo, String console, String acl,
        BiFunction<String,String,Map<String,AttributeValue>> read) {
    static final String HEADER = "X-Mandate-Ref";
    record Binding(String mandateRef, String assertingClient, String issuer, String azp, String sub,
            String environment, Mandate context, String operation, String correlationId, String bodySha256,
            Instant verifiedAt, Instant validUntil, String purchaseSha256) {}

    static String purchase(Object... fields) {
        return hash(WireJson.write(fields).getBytes(java.nio.charset.StandardCharsets.UTF_8));
    }

    private static String purchase(ChannelAuthorizationRequest c) {
        return purchase(c.correlationId(), c.paymentRef(), c.amountMinor(), c.currency(),
                c.credentialFixtureRef(), c.entryMode(), c.cvm(), c.cryptogramPresent(), c.risk(),
                c.priorAuthorizationId());
    }

    static TestMandates hosted() {
        String table = AwsRuntime.env("REGISTRY_TABLE");
        return new TestMandates(AwsRuntime.env("OIDC_ISSUER_URL"), AwsRuntime.env("DEMO_SUBJECT"),
                AwsRuntime.env("CONSOLE_SUBJECT"), AwsRuntime.env("ACL_SUBJECT"),
                (pk, sk) -> AwsRuntime.db().getItem(b -> b.tableName(table).key(key(pk, sk))
                        .consistentRead(true)).item());
    }

    static void check(boolean ok) {
        if (!ok) throw new SecurityException("TEST authority refused");
    }

    static String hash(byte[] bytes) {
        try {
            return HexFormat.of().formatHex(MessageDigest.getInstance("SHA-256").digest(bytes));
        } catch (java.security.NoSuchAlgorithmException unavailable) {
            throw new IllegalStateException(unavailable);
        }
    }

    static Binding issue(ConsolePrincipal principal, Mandate context, ChannelAuthorizationRequest request,
            byte[] body, Instant now) {
        check(principal.expiresAt() != null && now.isBefore(principal.expiresAt())
                && "console-demo".equals(principal.authorizedParty())
                && "acq-test-console".equals(principal.audience())
                && principal.scopes().contains("console.demo") && !principal.scopes().contains("ws.observe"));
        var binding = new Binding(UUID.randomUUID().toString(), "svc-console", principal.issuer(),
                principal.authorizedParty(), principal.subject(), "test", context, "A",
                request.correlationId(), hash(body), now, principal.expiresAt(), purchase(request));
        match(binding, request, body);
        return binding;
    }

    static void save(DynamoDbClient db, String table, Binding binding) {
        create(db, table, "MANDATE#" + binding.mandateRef(), binding);
    }

    static void create(DynamoDbClient db, String table, String suffix, Object value) {
        var item = new HashMap<>(key("ENV#test#" + suffix, "BINDING"));
        item.put("payload", text(WireJson.write(value)));
        db.putItem(PutItemRequest.builder().tableName(table).item(item)
                .conditionExpression("attribute_not_exists(pk)").build());
    }

    static void match(Binding binding, ChannelAuthorizationRequest request, byte[] body) {
        Mandate m = binding.context();
        check(purchase(request).equals(binding.purchaseSha256())
                && binding.bodySha256().equals(hash(body)) && binding.correlationId().equals(request.correlationId())
                && m.acquirerRef().equals(request.acquirerRef()) && m.merchantRef().equals(request.merchantRef())
                && request.terminalRef().equals(m.terminalRef()));
    }

    // Join the same generation checks to each ACL financial write, including HEAD retries.
    static List<TransactWriteItem> conditions(String table, Binding b, String console, String acl) {
        var m = b.context();
        var items = new ArrayList<TransactWriteItem>();
        for (String client : List.of("DEMO", "svc-console", "svc-acl")) {
            boolean demo = client.equals("DEMO");
            boolean first = client.equals("svc-console");
            var values = new HashMap<>(Map.of(":active", text("ACTIVE"), ":id", text(m.registryMandateId()),
                    ":v", AttributeValue.fromN(Long.toString(m.registryVersion())), ":a", text(m.acquirerRef()),
                    ":m", text(m.merchantRef()), ":t", text(m.terminalRef())));
            String condition = "#s=:active AND mandateId=:id AND registryVersion=:v AND acquirerRef=:a"
                    + " AND merchantRef=:m AND terminalRef=:t";
            var names = new HashMap<>(Map.of("#s", "status"));
            if (!demo) {
                condition += " AND #subject=:subject AND clientId=:client AND #scope=:scope";
                names.put("#subject", "subject");
                names.put("#scope", "scope");
                values.put(":subject", text(first ? console : acl));
                values.put(":client", text(client));
                values.put(":scope", text(first ? "console.dispatch" : "sim.iso87a.authorize"));
            }
            items.add(TransactWriteItem.builder().conditionCheck(ConditionCheck.builder().tableName(table)
                    .key(key("ENV#test#" + (demo ? "DEMO" : "SERVICE#" + client), demo ? b.sub() : "CLIENT"))
                    .conditionExpression(condition).expressionAttributeNames(names)
                    .expressionAttributeValues(values).build()).build());
        }
        items.add(TransactWriteItem.builder().conditionCheck(ConditionCheck.builder().tableName(table)
                .key(key("ENV#test#MANDATE#" + b.mandateRef(), "BINDING"))
                .conditionExpression("#p=:p").expressionAttributeNames(Map.of("#p","payload"))
                .expressionAttributeValues(Map.of(":p", text(WireJson.write(b)))).build()).build());
        return items;
    }

    Binding current(String reference, Instant now) {
        check(reference != null && UUID.fromString(reference).toString().equals(reference));
        var b = WireJson.read(read.apply("ENV#test#MANDATE#" + reference, "BINDING").get("payload").s(),
                Binding.class);
        check(reference.equals(b.mandateRef()) && "svc-console".equals(b.assertingClient())
                && issuer.equals(b.issuer()) && demo.equals(b.sub()) && "console-demo".equals(b.azp())
                && "test".equals(b.environment()) && "A".equals(b.operation())
                && !now.isBefore(b.verifiedAt()) && now.isBefore(b.validUntil())
                && b.context().registryVersion() > 0 && b.context().terminalRef() != null);
        active(read.apply("ENV#test#DEMO", demo), b.context());
        service(console, "svc-console", "console.dispatch", b.context());
        service(acl, "svc-acl", "sim.iso87a.authorize", b.context());
        return b;
    }

    private void service(String subject, String client, String scope, Mandate m) {
        var row = read.apply("ENV#test#SERVICE#" + client, "CLIENT");
        active(row, m);
        check(text(subject).equals(row.get("subject")) && text(client).equals(row.get("clientId"))
                && text(scope).equals(row.get("scope")));
    }

    private static void active(Map<String,AttributeValue> row, Mandate m) {
        check(text("ACTIVE").equals(row.get("status")) && text(m.registryMandateId()).equals(row.get("mandateId"))
                && Long.toString(m.registryVersion()).equals(row.get("registryVersion").n())
                && text(m.acquirerRef()).equals(row.get("acquirerRef"))
                && text(m.merchantRef()).equals(row.get("merchantRef"))
                && text(m.terminalRef()).equals(row.get("terminalRef")));
    }
}
