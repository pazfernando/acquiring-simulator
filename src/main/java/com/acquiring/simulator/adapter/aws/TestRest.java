package com.acquiring.simulator.adapter.aws;

import com.amazonaws.services.lambda.runtime.*;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.DeserializationFeature;
import com.fasterxml.jackson.core.JsonFactory;
import com.fasterxml.jackson.core.StreamReadFeature;
import com.acquiring.simulator.channel.*;
import com.acquiring.simulator.console.ConsoleAuthorizationRoute;
import java.io.*;
import java.nio.charset.StandardCharsets;
import java.time.Clock;
import java.util.*;
import java.util.function.Function;
import static com.acquiring.simulator.adapter.aws.TestMandates.check;

/** REST v1 is distinct from the legacy HTTP v2 processor. Never trust body identity. */
final class TestRest {
    private static final ObjectMapper JSON = new ObjectMapper(JsonFactory.builder()
            .enable(StreamReadFeature.STRICT_DUPLICATE_DETECTION).build())
            .registerModule(new com.fasterxml.jackson.datatype.jsr310.JavaTimeModule())
            .enable(DeserializationFeature.FAIL_ON_TRAILING_TOKENS);

    static <T> T strict(byte[] bytes, Class<T> type) {
        try {
            if (bytes.length > 128 * 1024) throw new IllegalArgumentException("oversized TEST contract");
            return JSON.readValue(bytes, type);
        } catch (IOException malformed) {
            throw new IllegalArgumentException("invalid TEST contract");
        }
    }
    record Request(TestMandates.Binding binding, byte[] body, Runnable recheck) {}
    record Reply(int statusCode, Map<String,String> headers, String body, boolean isBase64Encoded) {
        static Reply json(int status, String body) {
            return new Reply(status, Map.of("Content-Type","application/json","Cache-Control","no-store"), body, false);
        }
    }

    private final boolean processor;
    private final TestMandates mandates;
    private final String apiId;
    private final Function<Request,Reply> application;
    private final Clock clock;
    private final String domain;
    private final java.util.function.Supplier<String> processorVersion;

    static TestRest hosted(boolean processor, Function<Request,Reply> application) {
        check("test".equals(AwsRuntime.env("ENVIRONMENT")));
        return new TestRest(processor, TestMandates.hosted(), AwsRuntime.env("SERVICE_API_ID"),
                application, Clock.systemUTC(), AwsRuntime.env("SERVICE_DOMAIN"),
                () -> TestReadiness.read(true).processor());
    }

    TestRest(boolean processor, TestMandates mandates, String apiId,
            Function<Request,Reply> application, Clock clock, String domain,
            java.util.function.Supplier<String> processorVersion) {
        this.processor = processor;
        this.mandates = mandates;
        this.apiId = apiId;
        this.application = application;
        this.clock = clock;
        this.domain = domain;
        this.processorVersion = processorVersion;
    }

    void handle(InputStream in, OutputStream out, Context context) throws IOException {
        Reply response;
        try {
            response = route(strict(in.readNBytes(128 * 1024 + 1), JsonNode.class), context);
        } catch (TestReadiness.Unavailable failure) {
            response = failure.reply();
        } catch (SecurityException | com.acquiring.simulator.console.ConsoleAuthenticationException denied) {
            response = Reply.json(403, "{}");
        } catch (IllegalArgumentException | ChannelRequestValidationException malformed) {
            response = Reply.json(400, "{}");
        } catch (RuntimeException unavailable) {
            response = Reply.json(503, "{}");
        }
        out.write(WireJson.write(response).getBytes(StandardCharsets.UTF_8));
    }

    static String gateway(JsonNode event, String apiId, String domain) {
        var rc = event.path("requestContext");
        String path = event.path("path").asText();
        check(apiId.matches("[a-z0-9]{10}") && apiId.equals(rc.path("apiId").asText())
                && event.path("httpMethod").asText().equals(rc.path("httpMethod").asText())
                && event.path("resource").asText().equals(rc.path("resourcePath").asText())
                && !rc.hasNonNull("authorizer") && !event.has("version") && domain.equals(rc.path("domainName").asText())
                && "v1".equals(rc.path("stage").asText()) && !event.hasNonNull("queryStringParameters")
                && !event.hasNonNull("multiValueQueryStringParameters")
                && path.equals(event.path("resource").asText()) && !event.hasNonNull("pathParameters"));
        String account = rc.path("accountId").asText();
        check(account.matches("[0-9]{12}") && account.equals(rc.at("/identity/accountId").asText()));
        return account;
    }

    private Reply route(JsonNode event, Context context) {
        String account = gateway(event, apiId, domain);
        var rc = event.path("requestContext");
        String path = event.path("path").asText();
        String role = processor ? mandates.acl() : mandates.console();
        String expected = "acq-sim-test-" + (processor ? "acl" : "console-api");
        check(role.equals("arn:aws:iam::" + account + ":role/" + expected)
                && rc.at("/identity/userArn").asText().matches("arn:aws:sts::" + account
                        + ":assumed-role/" + expected + "/[A-Za-z0-9_+=,.@-]{2,64}"));
        check("POST".equals(event.path("httpMethod").asText())
                && path.equals(processor ? HttpApiV2RequestDecoder.INTERNAL_PATH : ConsoleAuthorizationRoute.PATH)
                && !event.has("type") && event.path("body").isTextual()
                && event.path("isBase64Encoded").isBoolean() && event.path("isBase64Encoded").asBoolean() == processor);
        String reference = GatewayRequestAuthorizer.header(event, TestMandates.HEADER);
        var headers = event.path("headers").fieldNames();
        while (headers.hasNext()) GatewayRequestAuthorizer.header(event, headers.next());
        var multi = event.path("multiValueHeaders").fieldNames();
        while (multi.hasNext()) GatewayRequestAuthorizer.header(event, multi.next());
        String type = GatewayRequestAuthorizer.header(event, "Content-Type");
        for (String name : List.of("X-Authenticated-Sender", "X-Authenticated-Principal",
                "X-Simulator-Principal", "X-Simulator-Sender", "X-Remote-User", "X-Forwarded-User")) {
            check(GatewayRequestAuthorizer.header(event, name) == null);
        }
        check(GatewayRequestAuthorizer.header(event, "Content-Encoding") == null);
        String authorization = GatewayRequestAuthorizer.header(event, "Authorization");
        check(authorization == null || authorization.startsWith("AWS4-HMAC-SHA256 "));
        if (GatewayRequestAuthorizer.header(event, TestReadiness.HEADER) != null) {
            check(reference == null && TestReadiness.matches(event, processor, type));
            String version = context.getFunctionVersion();
            check(version.matches("[1-9][0-9]*"));
            return Reply.json(200, WireJson.write(processor ? Map.of("processor", version)
                    : new TestReadiness.Versions(version, processorVersion.get())));
        }
        var binding = mandates.current(reference, clock.instant());
        byte[] body;
        if (processor) {
            check(HttpApiV2RequestDecoder.MEDIA_TYPE.equals(type)
                    && HttpApiV2RequestDecoder.PROFILE.equals(GatewayRequestAuthorizer.header(event,"X-Simulator-Profile")));
            body = Base64.getDecoder().decode(event.path("body").asText());
            check(body.length > 0 && body.length <= HttpApiV2RequestDecoder.MAX_BODY_BYTES
                    && Base64.getEncoder().encodeToString(body).equals(event.path("body").asText()));
        } else {
            check(ConsoleAuthorizationRoute.MEDIA_TYPE.equals(type));
            body = event.path("body").asText().getBytes(StandardCharsets.UTF_8);
            TestMandates.match(binding, ChannelRequestValidator.validate(body), body);
        }
        Runnable recheck = () -> {
            check(clock.instant().isBefore(binding.validUntil()));
            check(binding.equals(mandates.current(reference, clock.instant())));
            check(clock.instant().isBefore(binding.validUntil()));
        };
        check(clock.instant().isBefore(binding.validUntil()));
        Reply reply = application.apply(new Request(binding, body, recheck));
        recheck.run();
        return reply;
    }
}
