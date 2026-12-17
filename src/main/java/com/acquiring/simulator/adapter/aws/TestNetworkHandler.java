package com.acquiring.simulator.adapter.aws;

import com.acquiring.simulator.channel.*;
import com.amazonaws.services.lambda.runtime.*;
import java.io.*;
import java.nio.charset.StandardCharsets;
import java.security.*;
import java.time.*;
import java.util.*;
import software.amazon.awssdk.core.SdkBytes;
import software.amazon.awssdk.services.lambda.model.*;
import static com.acquiring.simulator.adapter.aws.AwsRuntime.*;
import static com.acquiring.simulator.adapter.aws.TestIssuerHandler.*;
import static com.acquiring.simulator.adapter.aws.TestMandates.check;

/** Private TEST relay: authenticate the direct issuer proof, sign only its delivery receipt. */
public final class TestNetworkHandler implements RequestStreamHandler {
    static TestPurchase.Carrier invoke(String target, Instruction instruction) {
        var response = lambda().invoke(InvokeRequest.builder().functionName(env(target))
                .invocationType(InvocationType.REQUEST_RESPONSE)
                .payload(SdkBytes.fromUtf8String(WireJson.write(instruction))).build());
        check(response.statusCode() == 200 && response.functionError() == null && response.payload() != null);
        return TestRest.strict(response.payload().asByteArray(), TestPurchase.Carrier.class);
    }

    static TestPurchase.Carrier relay(Instruction request, TestPurchase.Carrier direct, C4KeyRegistry trust,
            Instant delivered, String kid, PrivateKey key) throws GeneralSecurityException {
        byte[] body = Base64.getDecoder().decode(direct.body());
        var candidate = TestPurchase.parseCarrier(ISSUER, direct.evidence(), body);
        var envelope = candidate.envelope();
        var proof = envelope.attestation();
        check(envelope.mode() == C4CarrierEnvelope.Mode.DIRECT && ISSUER.equals(proof.signingPrincipal())
                && !delivered.isBefore(Instant.parse(proof.availableAt())));
        var peer = new C4AuthenticatedTransportContext("test", ISSUER);
        var verified = C4EvidenceVerifier.verify(candidate, peer, trust);
        C4P6SignedFieldBinder.bind(verified, proof, peer, request.bytes(), body);
        var unsigned = new C4RelayAttestation(C4RelayAttestation.PRINCIPAL, UUID.randomUUID().toString(),
                delivered.toString(), kid, proof.responseSha256(), proof.canonicalSha256(), new byte[64]);
        var receipt = new C4RelayAttestation(unsigned.principal(), unsigned.receiptId(), unsigned.deliveredAt(),
                kid, unsigned.responseSha256(), unsigned.attestationSha256(), sign(key, unsigned.signedBytes()));
        return carrier(new C4CarrierEnvelope(C4CarrierEnvelope.VERSION, C4CarrierEnvelope.Mode.RELAY,
                proof, proof.keyId(), envelope.signature(), receipt), body);
    }

    @Override public void handleRequest(InputStream in, OutputStream out, Context context) throws IOException {
        try {
            var request = TestRest.strict(in.readNBytes(131073), Instruction.class);
            request.validate();
            var signer = signingKey("network");
            var direct = invoke("ISSUER_FUNCTION", request);
            var answer = direct == null ? null : relay(request, direct, TestPurchase::key,
                    Instant.now(), env("TEST_ACL_ASSERTION_KEY_ID"), signer);
            out.write(WireJson.write(answer).getBytes(StandardCharsets.UTF_8));
        } catch (Exception failure) {
            throw new IOException("TEST network unavailable");
        }
    }
}
