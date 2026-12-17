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
            Instant verifiedAt, Instant validUntil) {}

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
                request.correlationId(), hash(body), now, principal.expiresAt());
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
        check(binding.bodySha256().equals(hash(body)) && binding.correlationId().equals(request.correlationId())
                && m.acquirerRef().equals(request.acquirerRef()) && m.merchantRef().equals(request.merchantRef())
                && request.terminalRef().equals(m.terminalRef()));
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
