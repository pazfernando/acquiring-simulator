package com.acquiring.simulator.adapter.aws;

import com.acquiring.simulator.channel.C3Response.HttpStatus;
import com.acquiring.simulator.channel.C3ResponseEnvelope;
import com.acquiring.simulator.channel.C3ResponseBuilder;
import com.acquiring.simulator.channel.C3ResponseBuilder.*;
import com.acquiring.simulator.channel.ChannelAuthorizationRequest;
import com.acquiring.simulator.console.ConsoleAuthorizationRoute;
import com.acquiring.simulator.console.ConsoleHttpResponse;
import java.io.IOException;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.nio.charset.StandardCharsets;
import java.time.Clock;
import java.time.Duration;
import java.time.Instant;
import java.util.Arrays;
import java.util.Map;
import java.util.function.Function;

/** Test-only S2 client. No browser credential is forwarded and no response initiates a retry. */
record TestAclTransport(HttpClient acl, URI purchaseEndpoint, Clock clock) {
    private static final Duration TIMEOUT = Duration.ofSeconds(5);

    static TestAclTransport from(Function<String, String> env, String issuer, Clock clock) {
        return from(env, issuer, clock, false);
    }

    static TestAclTransport from(Function<String, String> env, String issuer, Clock clock, boolean processor) {
        String host = ConsoleRuntime.required(env, "TEST_ACL_FQDN");
        String service = processor ? "processor" : "acl";
        if (!host.matches(service + "\\.[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?\\.[a-z]{2,}")
                || !issuer.equals("https://auth." + host.substring(service.length()+1) + "/realms/acq-test")) {
            throw new IllegalStateException("invalid test ACL host");
        }
        return new TestAclTransport(client().build(), URI.create("https://" + host + (processor
                ? com.acquiring.simulator.channel.HttpApiV2RequestDecoder.INTERNAL_PATH
                : ConsoleAuthorizationRoute.PATH)), clock);
    }

    private static HttpClient.Builder client() {
        return HttpClient.newBuilder().connectTimeout(TIMEOUT).followRedirects(HttpClient.Redirect.NEVER);
    }

    ConsoleHttpResponse submit(ChannelAuthorizationRequest request, byte[] body, String reference, Instant expiry) {
        try {
            if (!clock.instant().isBefore(expiry)) return ConsoleHttpResponse.empty(401);
            var signed = post(body, Map.of("Content-Type", ConsoleAuthorizationRoute.MEDIA_TYPE,
                    TestMandates.HEADER, reference));
            if (!clock.instant().isBefore(expiry)) return ConsoleHttpResponse.empty(401);
            var reply = acl.send(signed, HttpResponse.BodyHandlers.ofInputStream());
            try (var stream = reply.body()) {
                byte[] bytes = stream.readNBytes(C3ResponseEnvelope.MAX_UTF8_BYTES + 1);
                return response(request, reply.statusCode(), bytes);
            }
        } catch (InterruptedException interrupted) {
            Thread.currentThread().interrupt();
        } catch (IOException | RuntimeException unavailable) {
            // Never resubmit after uncertain delivery.
        }
        var failure = C3ResponseBuilder.build(new Facts(Denial.NONE, null, false,
                new Evidence.UnreadableStore(InvocationIdentifiers.none(request.correlationId())),
                Origin.SUBMISSION, new AttemptIdentifiers(null, request.correlationId()), clock.instant()));
        return ConsoleHttpResponse.json(503, failure.envelope().toCanonicalJson());
    }

    HttpRequest post(byte[] body, Map<String,String> headers) {
        return TestAwsPost.sign(purchaseEndpoint, "execute-api", headers, body, clock, System::getenv);
    }

    static ConsoleHttpResponse response(ChannelAuthorizationRequest request, int status, byte[] bytes) {
        if (status == 401 || status == 403) return ConsoleHttpResponse.empty(403);
        if (Arrays.stream(HttpStatus.values()).noneMatch(value -> value.code() == status)
                || bytes.length > C3ResponseEnvelope.MAX_UTF8_BYTES) {
            throw new IllegalArgumentException("invalid ACL response status or length");
        }
        String json = new String(bytes, StandardCharsets.UTF_8);
        var envelope = WireJson.read(json, C3ResponseEnvelope.class);
        String canonical = envelope.toCanonicalJson();
        // A canonical round-trip refuses missing, duplicated, coerced or unapproved properties.
        boolean identified = envelope.authorizationId() != null
                && request.paymentRef().equals(envelope.transactionId())
                && (request.priorAuthorizationId() == null
                    || request.priorAuthorizationId().equals(envelope.authorizationId()))
                && envelope.originalCorrelationId() != null && envelope.businessVersion() != null;
        boolean anonymous = envelope.authorizationId() == null && envelope.transactionId() == null
                && envelope.originalCorrelationId() == null && envelope.businessVersion() == null;
        boolean bound = switch (envelope.disposition()) {
            case COMPLETED, REPLAY -> identified && status == 200;
            case PENDING -> identified && (status == 202 || status == 503)
                    && envelope.outcome() == C3ResponseEnvelope.Outcome.NOT_CONFIRMED;
            case NOT_DISPATCHED -> status == 503 && (identified || anonymous);
            case UNAVAILABLE -> status == 503 && anonymous;
            case REJECTED -> anonymous && (status == 400 || status == 409 || status == 413 || status == 415);
        };
        if (!canonical.equals(json) || !bound || !request.correlationId().equals(envelope.correlationId())) {
            throw new IllegalArgumentException("unbound ACL response");
        }
        return ConsoleHttpResponse.json(status, canonical);
    }

}
