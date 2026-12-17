package com.acquiring.simulator.adapter.aws;

import com.amazonaws.services.lambda.runtime.*;
import java.io.*;

public final class TestAclHandler implements RequestStreamHandler {
    private final TestRest rest;
    public TestAclHandler() { this(TestRest.hosted(false, TestPurchase::authorize)); }
    TestAclHandler(TestRest rest) { this.rest = rest; }
    @Override public void handleRequest(InputStream in, OutputStream out, Context context) throws IOException {
        rest.handle(in, out, context);
    }
}
