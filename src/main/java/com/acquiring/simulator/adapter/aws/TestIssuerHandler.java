package com.acquiring.simulator.adapter.aws;

import com.acquiring.simulator.channel.*;
import com.acquiring.simulator.domain.model.*;
import com.acquiring.simulator.protocol.iso8583.*;
import com.amazonaws.services.lambda.runtime.*;
import java.io.*;
import java.nio.charset.StandardCharsets;
import java.time.*;
import java.time.format.DateTimeFormatter;
import java.util.*;
import software.amazon.awssdk.services.dynamodb.model.*;
import static com.acquiring.simulator.adapter.aws.AwsRuntime.*;
import static com.acquiring.simulator.adapter.aws.DynamoAuthorizationRepository.*;
import static com.acquiring.simulator.adapter.aws.TestMandates.*;

/** Private synthetic issuer. The relay cannot choose the decision or read issuer truth. */
public final class TestIssuerHandler implements RequestStreamHandler {
    static final String ISSUER = "ISSUER-SIM";
    record Instruction(SimulatedDecisionRequest decision, String original) {
        byte[] bytes() { return Base64.getDecoder().decode(original); }
        Iso8583De48Request validate() {
            var fields = TestPurchase.validate(bytes(), decision.dispatchedAt(), Iso8583AdmissionMode.NEW_FIRST_DISPATCH);
            check(fields.value("aid").equals(decision.authorizationId())
                    && fields.value("cid").equals(decision.correlationId())
                    && fields.value("acq").equals("ACQ-SIM-001") && fields.value("mid").equals("MERCH-SIM-001")
                    && fields.value("term").equals("TERM-SIM-001") && decision.route() == Route.DOMESTIC);
            String prefix = switch (decision.credentialDecision()) {
                case APPROVE -> "SIM-APP-";
                case DECLINE -> "SIM-DEC-";
                case TIMEOUT -> "SIM-TMO-";
            };
            check(fields.value("fixture").startsWith(prefix));
            return fields;
        }
    }

    @FunctionalInterface interface Signer {
        byte[] sign(byte[] canonical) throws Exception;
    }

    static TestPurchase.Carrier carrier(C4CarrierEnvelope envelope, byte[] body) {
        return new TestPurchase.Carrier(Base64.getEncoder().encodeToString(envelope.toCanonicalBytes()),
                Base64.getEncoder().encodeToString(body));
    }

    static TestPurchase.Carrier issue(Instruction request, Instant slot, String kid, Signer key)
            throws Exception {
        var f = request.validate();
        check(slot.getNano() == 0 && !slot.isBefore(request.decision().dispatchedAt()));
        if (request.decision().credentialDecision() == CredentialDecision.TIMEOUT) return null;
        boolean approved = request.decision().credentialDecision() == CredentialDecision.APPROVE;
        String code = approved ? "00" : "05", result = approved ? "APPROVED" : "DECLINED";
        String reason = approved ? "APPROVED" : "DELIBERATE_DECLINE";
        var original = Iso8583Scanner.scan(new String(request.bytes(), StandardCharsets.US_ASCII));
        var fields = new LinkedHashMap<Integer,String>();
        for (int n : List.of(3,4,7,11,22,25,32,37,41,42,49)) fields.put(n, original.field(n));
        fields.put(39, code);
        String evidence = f.value("aid");
        String at = DateTimeFormatter.ofPattern("yyyyMMddHHmmss", Locale.ROOT).withZone(ZoneOffset.UTC).format(slot);
        fields.put(48, original.field(48) + ";actor=ISSUER;stage=ISSUER_REPLIED;result=" + result
                + ";reason=" + reason + ";evidence=" + evidence + ";at=" + at);
        byte[] body = Iso8583Packer.pack("0110", fields).getBytes(StandardCharsets.US_ASCII);
        var proof = new C4EvidenceAttestation(1, "test", ISSUER, evidence, hash(request.bytes()), "SIM-ISO87A-v1",
                f.value("aid"), f.value("tid"), f.value("cid"), f.value("att"), f.value("acq"), f.value("mid"),
                f.value("term"), f.value("pay"), Integer.parseInt(f.value("gen")), Integer.parseInt(fields.get(4)),
                fields.get(49), fields.get(11), fields.get(37), fields.get(7), f.value("sent"),
                "ISSUER", "ISSUER_REPLIED", code, result, reason, null, slot.toString(), ISSUER, kid, hash(body));
        return carrier(new C4CarrierEnvelope(C4CarrierEnvelope.VERSION, C4CarrierEnvelope.Mode.DIRECT,
                proof, kid, key.sign(proof.toCanonicalBytes()), null), body);
    }

    @Override public void handleRequest(InputStream in, OutputStream out, Context context) throws IOException {
        try {
            var request = TestRest.strict(in.readNBytes(131073), Instruction.class);
            request.validate();
            var signer = TestIssuerKey.hosted();
            // Schedule a new fixture on the next UTC tick. No existing timestamp is converted.
            var now = Instant.now();
            check(!now.isBefore(request.decision().dispatchedAt()));
            var slot = Instant.ofEpochSecond(now.getEpochSecond() + 1);
            while (now.isBefore(slot)) {
                Thread.sleep(Duration.between(now, slot));
                now = Instant.now();
            }
            var answer = issue(request, slot, signer.id(), signer::sign);
            var key = key("ISSUER#" + request.decision().authorizationId(), "DECISION");
            var item = new HashMap<>(key);
            item.put("request", text(hash(WireJson.write(request).getBytes(StandardCharsets.UTF_8))));
            item.put("payload", text(WireJson.write(answer)));
            String table = env("ISSUER_TRUTH_TABLE");
            try {
                db().putItem(PutItemRequest.builder().tableName(table).item(item)
                        .conditionExpression("attribute_not_exists(pk)").build());
            } catch (ConditionalCheckFailedException duplicate) {
                var prior = db().getItem(GetItemRequest.builder().tableName(table).key(key).consistentRead(true).build()).item();
                check(item.get("request").equals(prior.get("request")));
                item.put("payload", prior.get("payload"));
            }
            out.write(item.get("payload").s().getBytes(StandardCharsets.UTF_8));
        } catch (Exception failure) {
            if (failure instanceof InterruptedException) Thread.currentThread().interrupt();
            throw new IOException("TEST issuer unavailable");
        }
    }
}
