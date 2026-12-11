package com.acquiring.simulator.adapter.aws;

import com.fasterxml.jackson.databind.JsonNode;
import java.io.InputStream;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.util.Map;
import java.util.function.Function;

/** Shared transport rules: one header value and an allow only for the actual invocation ARN. */
final class GatewayRequestAuthorizer {
    private GatewayRequestAuthorizer() {
    }

    static JsonNode readEvent(InputStream input) throws IOException {
        int limit = 128 * 1024;
        byte[] bytes = input.readNBytes(limit + 1);
        if (bytes.length > limit) {
            throw new IllegalArgumentException("authorizer event exceeds size limit");
        }
        return WireJson.tree(new String(bytes, StandardCharsets.UTF_8));
    }

    static String header(JsonNode event, String name) {
        String value = null;
        var headers = event.path("headers").fields();
        while (headers.hasNext()) {
            var header = headers.next();
            if (header.getKey().equalsIgnoreCase(name)) {
                if (value != null || !header.getValue().isTextual()
                        || header.getValue().textValue().isBlank()) {
                    throw new IllegalArgumentException("ambiguous authorizer header");
                }
                value = header.getValue().textValue();
            }
        }
        var multi = event.path("multiValueHeaders").fields();
        boolean seenMulti = false;
        while (multi.hasNext()) {
            var header = multi.next();
            if (header.getKey().equalsIgnoreCase(name)) {
                var values = header.getValue();
                if (seenMulti || !values.isArray() || values.size() != 1
                        || !values.get(0).isTextual() || !values.get(0).textValue().equals(value)) {
                    throw new IllegalArgumentException("ambiguous authorizer header list");
                }
                seenMulti = true;
            }
        }
        return value;
    }

    static Map<String, Object> policy(JsonNode event, Function<JsonNode, String> verify) {
        String arn = event.path("methodArn").asText("");
        if (!arn.matches("arn:aws:execute-api:[a-z0-9-]+:[0-9]{12}:[a-z0-9]+/[A-Za-z0-9_$-]+"
                + "/(?:\\$connect|[A-Z]+(?:/[A-Za-z0-9/_-]*)?)")) {
            throw new IllegalArgumentException("invalid invocation ARN");
        }
        String principal;
        try {
            principal = verify.apply(event);
        } catch (RuntimeException refused) {
            principal = null;
        }
        return Map.of("principalId", principal == null ? "denied" : principal,
                "policyDocument", Map.of("Version", "2012-10-17", "Statement",
                        java.util.List.of(Map.of("Action", "execute-api:Invoke",
                                "Effect", principal == null ? "Deny" : "Allow", "Resource", arn))));
    }
}
