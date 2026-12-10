package com.acquiring.simulator.adapter.aws;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

import com.fasterxml.jackson.databind.JsonNode;
import java.util.Map;
import org.junit.jupiter.api.Test;

class GatewayRequestAuthorizerTest {
    private static final String METHOD =
            "arn:aws:execute-api:us-east-2:123456789012:abc123/test/POST/authorizations";

    @Test
    void duplicateCaseInsensitiveHeadersCannotAuthorizeAndNeverReachTheResponse() {
        var event = event(METHOD, Map.of("Authorization", "fixture-a", "authorization", "fixture-b"));
        JsonNode policy = WireJson.tree(WireJson.write(GatewayRequestAuthorizer.policy(
                event, request -> GatewayRequestAuthorizer.header(request, "Authorization"))));
        assertThat(policy.at("/policyDocument/Statement/0/Effect").asText()).isEqualTo("Deny");
        assertThat(policy.toString()).doesNotContain("fixture-a", "fixture-b");
    }

    @Test
    void allowOnlyNamesTheInvokedMethodAndRejectsWildcards() {
        JsonNode policy = WireJson.tree(WireJson.write(GatewayRequestAuthorizer.policy(
                event(METHOD, Map.of()), request -> "svc-acl")));
        assertThat(policy.at("/policyDocument/Statement/0/Effect").asText()).isEqualTo("Allow");
        assertThat(policy.at("/policyDocument/Statement/0/Resource").asText()).isEqualTo(METHOD);
        assertThatThrownBy(() -> GatewayRequestAuthorizer.policy(event(METHOD + "/*", Map.of()),
                request -> "svc-acl")).isInstanceOf(IllegalArgumentException.class);
    }

    private static JsonNode event(String methodArn, Map<String, String> headers) {
        return WireJson.tree(WireJson.write(Map.of("methodArn", methodArn, "headers", headers)));
    }
}
