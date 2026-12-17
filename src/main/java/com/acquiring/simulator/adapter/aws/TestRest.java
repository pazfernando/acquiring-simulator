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
    private final Function<JsonNode,String> verify;
    private final Function<Request,Reply> application;
    private final Clock clock;
    private final String domain;
    private final String reader;

    static TestRest hosted(boolean processor, Function<Request,Reply> application) {
        check("test".equals(AwsRuntime.env("ENVIRONMENT")));
        return new TestRest(processor, TestMandates.hosted(), new MtlsAuthorizerHandler()::verify,
                application, Clock.systemUTC(), AwsRuntime.env("SERVICE_DOMAIN"),
                processor ? "" : AwsRuntime.env("VERSION_READER"));
    }

    TestRest(boolean processor, TestMandates mandates, Function<JsonNode,String> verify,
            Function<Request,Reply> application, Clock clock, String domain, String reader) {
        this.processor = processor;
        this.mandates = mandates;
        this.verify = verify;
        this.application = application;
        this.clock = clock;
        this.domain = domain;
        this.reader = reader;
    }

    void handle(InputStream in, OutputStream out, Context context) throws IOException {
        Reply response;
        try {
            response = route(strict(in.readNBytes(128 * 1024 + 1), JsonNode.class), context);
        } catch (SecurityException | com.acquiring.simulator.console.ConsoleAuthenticationException denied) {
            response = Reply.json(403, "{}");
        } catch (IllegalArgumentException | ChannelRequestValidationException malformed) {
            response = Reply.json(400, "{}");
        } catch (RuntimeException unavailable) {
            response = Reply.json(503, "{}");
        }
        out.write(WireJson.write(response).getBytes(StandardCharsets.UTF_8));
    }

    private Reply route(JsonNode event, Context context) {
        var rc = event.path("requestContext");
        String path = event.path("path").asText();
        check(!event.has("version") && domain.equals(rc.path("domainName").asText())
                && "v1".equals(rc.path("stage").asText()) && !event.hasNonNull("queryStringParameters")
                && !event.hasNonNull("multiValueQueryStringParameters"));
        if (!processor && "/version".equals(path)) {
            check("GET".equals(event.path("httpMethod").asText()) && "/version".equals(event.path("resource").asText())
                    && !reader.isBlank() && reader.equals(rc.at("/identity/userArn").asText())
                    && context.getFunctionVersion().matches("[1-9][0-9]*"));
            return Reply.json(200, WireJson.write(Map.of("version", context.getFunctionVersion())));
        }
        String client = processor ? "svc-acl" : "svc-console";
        check("POST".equals(event.path("httpMethod").asText())
                && path.equals(processor ? HttpApiV2RequestDecoder.INTERNAL_PATH : ConsoleAuthorizationRoute.PATH)
                && client.equals(rc.at("/authorizer/principalId").asText())
                && !event.has("type") && event.path("body").isTextual()
                && event.path("isBase64Encoded").isBoolean() && event.path("isBase64Encoded").asBoolean() == processor);
        var auth = WireJson.tree(WireJson.write(Map.of("type","REQUEST","path",path,"httpMethod","POST",
                "requestContext",rc,"headers",event.path("headers"),"multiValueHeaders",event.path("multiValueHeaders"))));
        check(client.equals(verify.apply(auth)));
        String reference = GatewayRequestAuthorizer.header(event, TestMandates.HEADER);
        var binding = mandates.current(reference, clock.instant());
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
        Runnable recheck = () -> check(client.equals(verify.apply(auth))
                && binding.equals(mandates.current(reference, clock.instant())));
        Reply reply = application.apply(new Request(binding, body, recheck));
        recheck.run();
        return reply;
    }
}
