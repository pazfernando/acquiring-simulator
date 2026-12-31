package com.acquiring.simulator.adapter.aws;

import com.fasterxml.jackson.databind.JsonNode;
import java.io.IOException;
import java.net.http.HttpResponse;
import java.nio.charset.StandardCharsets;
import java.time.Clock;
import java.util.Base64;
import java.util.Map;
import java.util.function.Supplier;
import static com.acquiring.simulator.adapter.aws.TestMandates.check;

/** TEST-only signed integration probe. Fixed, invalid payment bytes, no mandate or business I/O. */
final class TestReadiness {
    static final String HEADER = "X-Acq-Readiness";
    static final String BODY = "acq-readiness-v1";
    record Versions(String version, String processor) {}

    static final class Unavailable extends IllegalStateException {
        private final String reason;
        Unavailable(String reason) { this.reason = reason; }
        TestRest.Reply reply() { return TestRest.Reply.json(503, WireJson.write(Map.of("error", reason))); }
    }

    static TestRest.Reply hosted(JsonNode event) {
        return version(event, AwsRuntime.env("VERSION_API_ID"), AwsRuntime.env("TEST_ACL_FQDN"),
                AwsRuntime.env("VERSION_READER"), () -> read(false));
    }

    static TestRest.Reply version(JsonNode event, String api, String host, String reader, Supplier<Versions> probe) {
        try {
            String account = TestRest.gateway(event, api, host);
            check("GET".equals(event.path("httpMethod").asText()) && "/version".equals(event.path("path").asText())
                    && !event.hasNonNull("body") && !event.has("rawPath")
                    && reader.startsWith("arn:aws:sts::" + account + ":assumed-role/")
                    && reader.equals(event.at("/requestContext/identity/userArn").asText()));
        } catch (SecurityException denied) {
            return TestRest.Reply.json(403, "{}");
        }
        try {
            return TestRest.Reply.json(200, WireJson.write(probe.get()));
        } catch (Unavailable failure) {
            return failure.reply();
        } catch (RuntimeException unavailable) {
            return TestRest.Reply.json(503, "{}");
        }
    }

    private static String media(boolean processor) {
        return processor ? "application/octet-stream" : "text/plain";
    }

    static boolean matches(JsonNode event, boolean processor, String type) {
        return "v1".equals(GatewayRequestAuthorizer.header(event, HEADER)) && media(processor).equals(type)
                && (processor ? Base64.getEncoder().encodeToString(BODY.getBytes(StandardCharsets.US_ASCII)) : BODY)
                .equals(event.path("body").asText());
    }

    static Versions read(boolean processor) {
        check("test".equals(AwsRuntime.env("ENVIRONMENT")));
        var transport = TestAclTransport.from(System::getenv, AwsRuntime.env("OIDC_ISSUER_URL"),
                Clock.systemUTC(), processor);
        var request = transport.post(BODY.getBytes(StandardCharsets.US_ASCII),
                Map.of(HEADER, "v1", "Content-Type", media(processor)));
        try {
            var reply = transport.acl().send(request, HttpResponse.BodyHandlers.ofInputStream());
            try (var stream = reply.body()) {
                return parse(processor, reply.statusCode(), stream.readNBytes(129));
            }
        } catch (InterruptedException interrupted) {
            Thread.currentThread().interrupt();
            throw new Unavailable(processor ? "PROCESSOR_TRANSPORT" : "ACL_TRANSPORT");
        } catch (IOException unavailable) {
            throw new Unavailable(processor ? "PROCESSOR_TRANSPORT" : "ACL_TRANSPORT");
        }
    }

    static Versions parse(boolean processor, int status, byte[] body) {
        if (status != 200) {
            // Forward only a known diagnostic, never an upstream response body.
            if (!processor && status == 503 && body.length <= 128) {
                String reason = TestRest.strict(body, JsonNode.class).path("error").asText();
                if (reason.matches("PROCESSOR_(TRANSPORT|HTTP_[1-5][0-9]{2})")) throw new Unavailable(reason);
            }
            throw new Unavailable((processor ? "PROCESSOR_HTTP_" : "ACL_HTTP_") + status);
        }
        if (body.length > 128) throw new IllegalStateException("oversized readiness reply");
        var json = TestRest.strict(body, JsonNode.class);
        if (json.size() != (processor ? 1 : 2) || !numeric(json.path("processor"))
                || (!processor && !numeric(json.path("version")))) throw new IllegalStateException("wrong version");
        return new Versions(json.path("version").textValue(), json.path("processor").textValue());
    }

    private static boolean numeric(JsonNode node) {
        return node.isTextual() && node.textValue().matches("[1-9][0-9]*");
    }
}
