package com.acquiring.simulator.adapter.aws;

import com.amazonaws.services.lambda.runtime.*;
import java.io.*;
import java.nio.charset.StandardCharsets;
import software.amazon.awssdk.core.SdkBytes;
import software.amazon.awssdk.services.lambda.model.*;
import static com.acquiring.simulator.adapter.aws.AwsRuntime.*;
import static com.acquiring.simulator.adapter.aws.TestIssuerHandler.*;
import static com.acquiring.simulator.adapter.aws.TestMandates.check;

/** Private TEST relay: forward the issuer proof unchanged. */
public final class TestNetworkHandler implements RequestStreamHandler {
    record Return(TestPurchase.Carrier carrier, String requestId, String version) {}

    static Return invoke(String target, Instruction instruction) {
        String function = env(target);
        String receiver = switch (target) {
            case "ISSUER_FUNCTION" -> "issuer";
            case "MASTERCARD_FUNCTION" -> "network";
            default -> throw new SecurityException();
        };
        check("test".equals(env("ENVIRONMENT")) && function.equals("arn:aws:lambda:us-east-2:"
                + env("TEST_ACCOUNT") + ":function:acq-sim-test-" + receiver + ":test"));
        var response = lambda().invoke(InvokeRequest.builder().functionName(function)
                .invocationType(InvocationType.REQUEST_RESPONSE)
                .payload(SdkBytes.fromUtf8String(WireJson.write(instruction))).build());
        check(response.statusCode() == 200 && response.functionError() == null && response.payload() != null
                && response.executedVersion() != null && response.executedVersion().matches("[1-9][0-9]*"));
        var id = response.responseMetadata().requestId();
        check(id != null && id.matches("[a-zA-Z0-9-]{1,128}"));
        return new Return(TestRest.strict(response.payload().asByteArray(), TestPurchase.Carrier.class),
                id, response.executedVersion());
    }

    @Override public void handleRequest(InputStream in, OutputStream out, Context context) throws IOException {
        try {
            var request = TestRest.strict(in.readNBytes(131073), Instruction.class);
            request.validate();
            var answer = invoke("ISSUER_FUNCTION", request);
            out.write(WireJson.write(answer.carrier()).getBytes(StandardCharsets.UTF_8));
        } catch (Exception failure) {
            throw new IOException("TEST network unavailable");
        }
    }
}
