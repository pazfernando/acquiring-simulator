package com.acquiring.simulator.adapter.aws;

import java.io.ByteArrayInputStream;
import java.net.URI;
import java.net.http.HttpRequest;
import java.time.Clock;
import java.time.Duration;
import java.util.Map;
import java.util.function.Function;
import software.amazon.awssdk.auth.credentials.AwsSessionCredentials;
import software.amazon.awssdk.auth.signer.Aws4Signer;
import software.amazon.awssdk.auth.signer.params.Aws4SignerParams;
import software.amazon.awssdk.http.SdkHttpFullRequest;
import software.amazon.awssdk.http.SdkHttpMethod;
import software.amazon.awssdk.regions.Region;

/** Sign the final bytes once with the Lambda execution session. */
final class TestAwsPost {
    static HttpRequest sign(URI uri, String service, Map<String,String> headers, byte[] body,
            Clock clock, Function<String,String> env) {
        var credentials = AwsSessionCredentials.create(env.apply("AWS_ACCESS_KEY_ID"),
                env.apply("AWS_SECRET_ACCESS_KEY"), env.apply("AWS_SESSION_TOKEN"));
        var request = SdkHttpFullRequest.builder().uri(uri).method(SdkHttpMethod.POST)
                .contentStreamProvider(() -> new ByteArrayInputStream(body));
        headers.forEach(request::putHeader);
        var signed = Aws4Signer.create().sign(request.build(), Aws4SignerParams.builder()
                .awsCredentials(credentials).signingName(service).signingRegion(Region.US_EAST_2)
                .signingClockOverride(clock).build());
        var post = HttpRequest.newBuilder(uri).timeout(Duration.ofSeconds(5))
                .POST(HttpRequest.BodyPublishers.ofByteArray(body));
        signed.headers().forEach((name, values) -> {
            if (!name.equalsIgnoreCase("Host") && !name.equalsIgnoreCase("Content-Length")) {
                values.forEach(value -> post.header(name, value));
            }
        });
        return post.build();
    }
}
