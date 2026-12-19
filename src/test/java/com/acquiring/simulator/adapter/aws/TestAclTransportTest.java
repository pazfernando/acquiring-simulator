package com.acquiring.simulator.adapter.aws;

import com.acquiring.simulator.channel.C3ResponseEnvelope;
import com.acquiring.simulator.channel.C3ResponseEnvelope.*;
import com.acquiring.simulator.channel.ChannelAuthorizationRequest;
import java.net.URI;
import java.time.*;
import java.util.*;
import org.junit.jupiter.api.Test;
import static org.junit.jupiter.api.Assertions.*;
import static org.mockito.Mockito.*;

class TestAclTransportTest {
    @Test void checksExchangeTransactionAndExplicitPriorBeforeDisplay() {
        var request = mock(ChannelAuthorizationRequest.class);
        when(request.correlationId()).thenReturn("exchange");
        when(request.paymentRef()).thenReturn("purchase");
        when(request.priorAuthorizationId()).thenReturn("prior");
        for (var disposition : Disposition.values()) {
            boolean anonymous = switch (disposition) {
                case UNAVAILABLE, REJECTED -> true;
                default -> false;
            };
            int status = switch (disposition) {
                case COMPLETED, REPLAY -> 200;
                case PENDING -> 202;
                case REJECTED -> 409;
                default -> 503;
            };
            var envelope = new C3ResponseEnvelope("1",
                    anonymous ? null : "prior", anonymous ? null : "purchase", "attempt","exchange",
                    anonymous ? null : "original", switch (disposition) {
                        case COMPLETED, REPLAY -> Outcome.APPROVED;
                        case PENDING -> Outcome.NOT_CONFIRMED;
                        default -> null;
                    }, disposition, anonymous ? null : 3L, Instant.EPOCH,
                    Observation.PARTIAL, ServerFreshness.CURRENT, switch (disposition) {
                        case REJECTED -> ErrorCode.PAYLOAD_CONFLICT;
                        case UNAVAILABLE -> ErrorCode.BUSINESS_JOURNAL_UNAVAILABLE;
                        case NOT_DISPATCHED -> ErrorCode.RESERVED_UNSENT;
                        default -> null;
                    });
            String json = envelope.toCanonicalJson();
            assertEquals(status,TestAclTransport.response(request,status,json.getBytes()).status());
            for (String field : List.of("correlationId","transactionId","authorizationId")) {
                String bad = json.replaceFirst("\""+field+"\":(null|\"[^\"]+\")","\""+field+"\":\"foreign\"");
                assertNotEquals(json,bad);
                assertThrows(IllegalArgumentException.class,()->TestAclTransport.response(request,status,bad.getBytes()));
            }
            for (String value : List.of("exchange","prior","purchase")) {
                if (json.contains("\""+value+"\"")) assertThrows(IllegalArgumentException.class, () ->
                        TestAclTransport.response(request,status,json.replace("\""+value+"\"","null").getBytes()));
            }
        }
    }

    @Test void invalidGatewayReplyIsCanonicalUnavailabilityWithoutRetry() throws Exception {
        var request = mock(com.acquiring.simulator.channel.ChannelAuthorizationRequest.class);
        when(request.correlationId()).thenReturn(HttpProbeTest.C);
        var http = mock(java.net.http.HttpClient.class);
        var transport = spy(new TestAclTransport(http, URI.create("https://acl.test.invalid"), Clock.systemUTC()));
        var post = java.net.http.HttpRequest.newBuilder(transport.purchaseEndpoint()).build();
        byte[] body = new byte[]{1};
        doReturn(post).when(transport).post(same(body),any());
        var response = mock(java.net.http.HttpResponse.class);
        when(response.statusCode()).thenReturn(502);
        when(response.body()).thenReturn(new java.io.ByteArrayInputStream(body));
        doReturn(response).when(http).send(eq(post),any());
        var result = transport.submit(request,body,"synthetic",Instant.MAX);
        assertEquals(503,result.status());
        var envelope = WireJson.tree(new String(result.body()));
        assertEquals("UNAVAILABLE",envelope.path("disposition").asText());
        assertEquals("BUSINESS_JOURNAL_UNAVAILABLE",envelope.path("error").asText());
        verify(http).send(eq(post),any());
    }

    @Test void signingAcrossOriginalExpiryCannotStartAnAclSend() {
        var clock = new com.acquiring.simulator.MutableClock(Instant.EPOCH);
        var deadline = Instant.EPOCH.plusSeconds(1);
        var http = mock(java.net.http.HttpClient.class);
        var transport = spy(new TestAclTransport(http, URI.create("https://acl.test.invalid"), clock));
        doAnswer(call -> {
            clock.setInstant(deadline);
            return java.net.http.HttpRequest.newBuilder(transport.purchaseEndpoint()).build();
        }).when(transport).post(any(), any());
        var request = mock(com.acquiring.simulator.channel.ChannelAuthorizationRequest.class);
        assertEquals(401, transport.submit(request, new byte[]{1}, "synthetic", deadline).status());
        verifyNoInteractions(http);
    }

    private String authorization(String host, String mandate, byte[] body) {
        var request = TestAwsPost.sign(URI.create("https://" + host + ".test.invalid/console/v1/authorizations"),
                "execute-api", Map.of("X-Mandate-Ref", mandate, "Content-Type", "application/json"), body,
                Clock.fixed(Instant.EPOCH, ZoneOffset.UTC), key -> "synthetic");
        assertEquals("synthetic", request.headers().firstValue("X-Amz-Security-Token").orElseThrow());
        return request.headers().firstValue("Authorization").orElseThrow();
    }

    @Test void bindsSessionHostMandateAndExactBytes() {
        var auth = authorization("acl", "one", new byte[]{1});
        assertTrue(auth.contains("/us-east-2/execute-api/aws4_request"));
        assertTrue(auth.contains("x-mandate-ref"));
        assertNotEquals(auth, authorization("processor", "one", new byte[]{1}));
        assertNotEquals(auth, authorization("acl", "two", new byte[]{1}));
        assertNotEquals(auth, authorization("acl", "one", new byte[]{2}));
    }

    @Test void refusesWrongSigningResponse() {
        var key = new TestIssuerKey("synthetic");
        var response = new HashMap<>(Map.of("KeyId", "synthetic", "SigningAlgorithm", "ED25519_SHA_512",
                "Signature", Base64.getEncoder().encodeToString(new byte[64])));
        assertEquals(64, key.signature(WireJson.tree(WireJson.write(response))).length);
        for (String field : response.keySet()) {
            var changed = new HashMap<>(response);
            changed.put(field, "AAAA");
            assertThrows(SecurityException.class, () -> key.signature(WireJson.tree(WireJson.write(changed))));
        }
    }
}
