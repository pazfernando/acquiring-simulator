package com.acquiring.simulator.adapter.aws;

import com.amazonaws.services.lambda.runtime.*;
import java.io.*;

public final class TestProcessorHandler implements RequestStreamHandler {
    private final TestRest rest;
    public TestProcessorHandler() { this(TestRest.hosted(true, TestPurchase::process)); }
    TestProcessorHandler(TestRest rest) { this.rest = rest; }
    @Override public void handleRequest(InputStream in, OutputStream out, Context context) throws IOException {
        rest.handle(in, out, context);
    }
}
