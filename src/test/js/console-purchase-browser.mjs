// Only the allowlisted console API goes over a socket. The synthetic OIDC issuer stays in Chromium.
import assert from "node:assert/strict";
import { createHash, createPrivateKey, createPublicKey, sign } from "node:crypto";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";

const [loopback, issuer] = process.argv.slice(2);
assert.match(loopback, /^http:\/\/127\.0\.0\.1:\d+\/$/);
assert.equal(issuer, "https://auth.example.invalid/realms/acq-DEMO");
const origin = "https://console.invalid";
const redirectUri = `${origin}/auth/callback`;
const endpoint = `${issuer}/protocol/openid-connect/`;
const postPath = "/console/v1/authorizations";
const config = {
  mode: "oidc", pkce: true, apiBaseUrl: "/api", issuer, redirectUri,
  clientId: "console-demo", audience: "console-api", wsAudience: "ws-api",
  demoSubject: "demo-user", scope: "console.demo",
  environment: "SIM", wsUrl: "wss://trace.invalid/", liveTraceImplemented: true,
  history: { mode: "http-only", serverReadImplemented: true },
  demoContext: {
    acquirerRef: "ACQ-SIM-001", merchantRef: "MERCH-SIM-001", terminalRef: "TERM-SIM-001", currency: "USD"
  }
};
const cases = [
  ["BUY-APPROVE", "SIM-APP-001", "APPROVED", 3],
  ["BUY-DECLINE", "SIM-DEC-001", "ISSUER_DECLINED", 3],
  ["BUY-TIMEOUT", "SIM-TMO-001", "NOT_CONFIRMED", 2]
];
const historyPath = (payment) => `/console/v1/transactions/${payment}/events`;
const historyPaths = new Set(cases.map(([payment]) => historyPath(payment)));
const key = createPrivateKey({
  key: Buffer.from(readFileSync(0, "ascii"), "base64"), type: "pkcs8", format: "der"
});
const jwk = { ...createPublicKey(key).export({ format: "jwk" }), alg: "RS256", kid: "fixture-key", use: "sig" };
function token(claims) {
  const encode = (value) => Buffer.from(JSON.stringify(value)).toString("base64url");
  const message = `${encode({ alg: jwk.alg, kid: jwk.kid })}.${encode(claims)}`;
  return `${message}.${sign("RSA-SHA256", Buffer.from(message), key).toString("base64url")}`;
}

const pageSource = readFileSync("console-ui/index.html", "utf8")
  .replace("connect-src 'self';", `connect-src 'self' ${new URL(issuer).origin} ${config.wsUrl};`);

const { chromium } = createRequire(import.meta.url)(process.env.PLAYWRIGHT_MODULE);
const browser = await chromium.launch({
  args: ["--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
    "--disable-background-networking", "--disable-quic", "--no-proxy-server"]
});

try {
  const context = await browser.newContext({ serviceWorkers: "block" });
  const errors = [];
  context.on("page", (page) => {
    page.on("pageerror", () => errors.push("page error"));
  });
  const cors = { "access-control-allow-origin": origin, "cache-control": "no-store" };
  const purchases = [];
  const reads = [];
  let armedPayment;
  let interruptNextRead = false;
  let authorization;
  let accessToken;
  let observationToken;
  let socket;
  let subscription;
  let outage = false;
  let socketAttempts = 0;
  let exchanges = 0;
  let logoutRequests = 0;

  // The socket transport is intercepted; the event sent below comes from the real persisted source.
  await context.routeWebSocket(config.wsUrl, async (route) => {
    socketAttempts++;
    if (outage) return route.close({ code: 1011 });
    assert.deepEqual(route.protocols(), ["bearer", observationToken]);
    socket = route;
    route.onMessage((message) => {
      subscription = JSON.parse(message);
      if (subscription.action === "ready") {
        socket.send(JSON.stringify({ version: 1, action: "ready", connectionEpoch: "fixture-epoch",
          environmentId: config.environment }));
        return;
      }
      assert.equal(subscription.action, "subscribe");
      assert.equal(subscription.transactionId, "BUY-APPROVE");
      assert.equal(subscription.connectionEpoch, "fixture-epoch");
      assert.deepEqual(subscription.context, { acquirerRef: config.demoContext.acquirerRef,
        merchantRef: config.demoContext.merchantRef });
      socket.send(JSON.stringify({ ...subscription, action: "subscribed", generation: 1,
        headSequence: 0, expiryRevision: 0, firstRetainedSequence: 1 }));
    });
  });

  await context.route("**/*", async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const method = request.method();
    if (url.origin === origin && method === "GET") {
      if (url.pathname === "/") return route.fulfill({ contentType: "text/html", body: pageSource });
      if (url.pathname === "/config.json") return route.fulfill({ json: config });
      if (url.pathname === "/auth/callback") {
        return route.fulfill({ path: "console-ui/auth/callback.html", contentType: "text/html" });
      }
      if (/^\/js\/(?:token\/)?[a-z-]+\.js$/.test(url.pathname)) {
        return route.fulfill({ path: `console-ui${url.pathname}`, contentType: "text/javascript" });
      }
      if (url.pathname === "/styles.css") {
        return route.fulfill({ path: "console-ui/styles.css", contentType: "text/css" });
      }
    }
    const purchase = url.origin === origin && method === "POST" && url.pathname === "/api" + postPath
      && url.search === "";
    const read = url.origin === origin && method === "GET" && url.pathname.startsWith("/api")
      && historyPaths.has(url.pathname.slice(4));
    if (purchase || read) {
      const bearer = request.headers().authorization;
      assert.ok(accessToken && bearer === `Bearer ${accessToken}`, "expected a signed browser access token");
      if (purchase) {
        if (!armedPayment || JSON.parse(request.postData()).paymentRef !== armedPayment) {
          errors.push("purchase outside explicit submit");
          return route.abort();
        }
        armedPayment = undefined;
      } else if (interruptNextRead) {
        interruptNextRead = false;
        reads.push({ path: url.pathname, interrupted: true });
        return route.abort();
      }
      const path = purchase ? postPath : url.pathname.slice(4) + url.search;
      const response = await fetch(new URL(path, loopback), {
        method, headers: { authorization: bearer, "content-type": "application/json" },
        body: purchase ? request.postData() : undefined,
        redirect: "error", signal: AbortSignal.timeout(5_000)
      });
      const body = await response.json();
      (purchase ? purchases : reads).push({ path: purchase ? postPath : url.pathname.slice(4),
        status: response.status, body });
      return route.fulfill({ status: response.status, json: body });
    }
    if (method === "GET" && url.href === `${issuer}/.well-known/openid-configuration`) {
      return route.fulfill({ headers: cors, json: {
        issuer, authorization_endpoint: endpoint + "auth", token_endpoint: endpoint + "token",
        jwks_uri: endpoint + "certs", code_challenge_methods_supported: ["S256"],
        id_token_signing_alg_values_supported: ["RS256"],
        authorization_response_iss_parameter_supported: true
      } });
    }
    if (method === "GET" && url.origin + url.pathname === endpoint + "auth") {
      const params = url.searchParams;
      assert.equal(params.get("client_id"), config.clientId);
      assert.equal(params.get("redirect_uri"), redirectUri);
      assert.equal(params.get("response_type"), "code");
      assert.equal(params.get("code_challenge_method"), "S256");
      const callback = new URL(redirectUri);
      callback.searchParams.set("iss", issuer);
      callback.searchParams.set("state", params.get("state"));
      if (params.get("scope") === "openid ws.observe" && params.get("prompt") === "none") {
        callback.searchParams.set("error", "login_required");
      } else {
        assert.ok(["openid console.demo", "openid ws.observe"].includes(params.get("scope")));
        assert.equal(authorization, undefined);
        authorization = params;
        callback.searchParams.set("code", `fixture-code-${exchanges + 1}`);
      }
      return route.fulfill({ contentType: "text/html",
        body: `<script>location.replace(${JSON.stringify(callback.href)})</script>` });
    }
    if (method === "POST" && url.href === endpoint + "token") {
      const form = new URLSearchParams(request.postData());
      assert.equal(form.get("grant_type"), "authorization_code");
      assert.equal(form.get("code"), `fixture-code-${++exchanges}`);
      assert.equal(form.get("client_id"), config.clientId);
      assert.equal(form.get("redirect_uri"), redirectUri);
      assert.equal(createHash("sha256").update(form.get("code_verifier")).digest("base64url"),
        authorization.get("code_challenge"));
      const iat = Math.floor(Date.now() / 1000);
      const claims = { iss: issuer, sub: config.demoSubject, azp: config.clientId, iat, exp: iat + 600 };
      const observation = authorization.get("scope") === "openid ws.observe";
      const issued = token({ ...claims, typ: "Bearer",
        aud: observation ? config.wsAudience : config.audience,
        scope: observation ? "ws.observe" : config.scope, jti: `fixture-exchange-${exchanges}` });
      if (observation) observationToken = issued;
      else accessToken = issued;
      const idToken = token({ ...claims, typ: "ID", aud: config.clientId, nonce: authorization.get("nonce") });
      authorization = undefined;
      return route.fulfill({ headers: cors, json: {
        access_token: issued, token_type: "Bearer", expires_in: 600, id_token: idToken
      } });
    }
    if (method === "GET" && url.href === endpoint + "certs") {
      return route.fulfill({ headers: cors, json: { keys: [jwk] } });
    }
    if (method === "GET" && url.origin + url.pathname === endpoint + "logout") {
      logoutRequests++;
      return route.fulfill({ contentType: "text/html", body: "<script>window.close()</script>" });
    }
    errors.push(`unexpected ${method} ${url.origin}${url.pathname}`);
    return route.abort();
  });

  const page = await context.newPage();
  page.setDefaultTimeout(8_000);
  await page.goto(origin);
  const signIn = page.locator("#connect-button");
  const badge = page.locator("#credential-badge");
  const read = page.locator("#history-read");
  const status = page.locator("#history-read-status");
  const rows = page.locator("#history-events li");
  const target = page.locator("#history-transaction");
  const submit = page.locator("#submit-button");
  const result = page.locator("#result-summary");
  async function login(expectedExchanges) {
    await signIn.click();
    try {
      await badge.filter({ hasText: "Signed in" }).waitFor();
      await page.locator("#observation-button").filter({ hasText: "Sign in for observation" }).waitFor();
    } catch {
      assert.fail(`Browser sign-in did not finish (${exchanges} exchanges; ${errors.join(", ")}): `
        + await page.locator("#global-notice").textContent());
    }
    assert.equal(exchanges, expectedExchanges);
  }
  await page.locator("#server-history").waitFor();
  assert.equal(await read.isDisabled(), true);
  await login(1);
  assert.equal(purchases.length, 0);
  assert.equal(reads.length, 0);
  await page.locator("#observation-button").click();
  await target.fill("BUY-APPROVE");
  await page.locator("#live-start").click();
  await page.locator("#live-status").filter({ hasText: "Live trace subscribed." }).waitFor();

  async function readSnapshot(payment, count, reference, outcome) {
    await target.fill(payment);
    await read.click();
    await status.filter({ hasText: `History through head ${count} read via HTTP.` }).waitFor();
    assert.equal(await rows.count(), count);
    const snapshot = reads.at(-1);
    assert.equal(snapshot.path, historyPath(payment));
    assert.equal(snapshot.status, 200);
    assert.equal(snapshot.body.completeThroughSnapshot, true);
    assert.deepEqual(snapshot.body.events.map(({ sourceSequence }) => sourceSequence),
      count === 3 ? [1, 2, 3] : [1, 2]);
    const states = ["CLAIMED_NOT_SENT", "POSSIBLE_SEND"];
    if (count === 3) states.push(outcome === "ISSUER_DECLINED" ? "DECLINED" : outcome);
    assert.deepEqual(snapshot.body.events.map(({ stateAfter }) => stateAfter), states);
    for (const { event } of snapshot.body.events) {
      assert.equal(event.operationId, reference);
      assert.equal(event.transactionId, payment);
    }
    assert.match(await rows.first().textContent(), /^1 · /);
  }

  for (const [payment, fixture, outcome, count] of cases) {
    await page.locator("#correlation-id").fill(`CORR-${payment}`);
    await page.locator("#payment-ref").fill(payment);
    await page.locator("#credential-fixture").selectOption(fixture);
    armedPayment = payment;
    await submit.click();
    const headline = {
      APPROVED: "synthetic APPROVED",
      ISSUER_DECLINED: "synthetic issuer decline",
      NOT_CONFIRMED: "202 · in flight, not final"
    }[outcome];
    try {
      await result.filter({ hasText: headline }).waitFor();
    } catch {
      const last = purchases.at(-1);
      assert.fail(`${payment}: expected ${headline}; got ${await result.textContent()} `
        + `(${purchases.length} POSTs; last ${last?.status}/${last?.body.outcome}; ${errors.join(", ")})`);
    }
    assert.equal(armedPayment, undefined);
    const response = purchases.at(-1);
    assert.equal(response.status, outcome === "NOT_CONFIRMED" ? 202 : 200);
    assert.equal(response.body.outcome, outcome);
    assert.equal(response.body.correlationId, `CORR-${payment}`);
    assert.match(response.body.authorizationReference, /^AUTH-/);
    assert.match(await page.locator("#result-notice").textContent(), /provisional acknowledgement/);
    const tabEntry = page.locator("#history-body tr").filter({ hasText: payment });
    assert.match(await tabEntry.textContent(), new RegExp(outcome));
    if (payment === "BUY-APPROVE") {
      const persisted = await fetch(new URL(historyPath(payment), loopback), {
        headers: { authorization: `Bearer ${accessToken}` }, redirect: "error"
      });
      assert.equal(persisted.status, 200);
      for (const { event: record, sourceSequence, eventSha256 } of (await persisted.json()).events) {
        const frame = { ...subscription, action: "event", generation: 1,
          authority: "RECORDED_EVENT", sourceSequence, record, eventSha256,
          producerId: record.producerId, eventId: record.eventId };
        socket.send(JSON.stringify({ ...frame, context: { ...frame.context, acquirerRef: "FOREIGN" } }));
        socket.send(JSON.stringify(frame));
        socket.send(JSON.stringify(frame));
      }
      await page.locator("#live-events li").nth(2).filter({ hasText: response.body.authorizationReference }).waitFor();
      assert.equal(await page.locator("#live-events li").count(), 3);
      outage = true;
      await socket.close({ code: 1011 });
      await page.locator("#live-status").filter({ hasText: "Live trace unavailable." }).waitFor();
      assert.equal(await page.locator("#live-events li").count(), 0);
    }
    await readSnapshot(payment, count, response.body.authorizationReference, outcome);
    assert.equal(socketAttempts, 1);
  }
  assert.equal(purchases.length, 3);
  assert.equal(reads.length, 3);

  // Clear credentials with the unconfirmed purchase still in the form. Relogin must not send it.
  await page.locator("#forget-button").click();
  await badge.filter({ hasText: "No credential" }).waitFor();
  assert.equal(await read.isDisabled(), true);
  assert.equal(await rows.count(), 0);
  await login(3);
  assert.equal(purchases.length, 3);
  assert.equal(reads.length, 3);

  interruptNextRead = true;
  await read.click();
  await status.filter({ hasText: "History read interrupted." }).waitFor();
  assert.equal(reads.length, 4);
  assert.equal(reads.at(-1).interrupted, true);
  assert.equal(await rows.count(), 0);
  await readSnapshot("BUY-TIMEOUT", 2, purchases.at(-1).body.authorizationReference, "NOT_CONFIRMED");
  assert.equal(reads.length, 5);
  assert.equal(purchases.length, 3);
  assert.equal(logoutRequests, 1);
  assert.deepEqual(errors, []);
  console.log(`Purchase Chromium ${browser.version()}: disjoint browser PKCE credentials, `
    + "3 explicit purchases, persisted event delivered via intercepted WebSocket, "
    + "4 persisted browser history reads / 1 interrupted read, zero additional purchase requests.");
} finally {
  await browser.close();
}
