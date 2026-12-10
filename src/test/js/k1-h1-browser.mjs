// Synthetic HTTPS origins are fulfilled inside Chromium; only history crosses a real socket.
import assert from "node:assert/strict";
import { createHash, createPrivateKey, createPublicKey, sign } from "node:crypto";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";

const [loopback, transaction, foreignTransaction, issuer] = process.argv.slice(2);
assert.match(loopback, /^http:\/\/127\.0\.0\.1:\d+$/);
assert.equal(issuer, "https://auth.example.invalid/realms/acq-DEMO");
const consoleOrigin = "https://console.invalid";
const redirectUri = consoleOrigin + "/auth/callback";
const endpoint = issuer + "/protocol/openid-connect/";
const historyPath = `/console/v1/transactions/${transaction}/events`;
const foreignPath = `/console/v1/transactions/${foreignTransaction}/events`;
const config = {
  mode: "oidc", pkce: true, issuer, redirectUri, clientId: "console-demo", scope: "console.demo",
  audience: "console-api", wsAudience: "ws-api", demoSubject: "demo-user", apiBaseUrl: "/api",
  demoContext: {
    acquirerRef: "ACQ-A", merchantRef: "MERCHANT-A", terminalRef: "TERMINAL-A", currency: "USD"
  }
};
const historyCapability = { mode: "http-only", serverReadImplemented: true };

// Ephemeral fixture key from the JVM; never written to disk, an argument or browser storage.
const key = createPrivateKey({
  key: Buffer.from(readFileSync(0, "ascii"), "base64"), format: "der", type: "pkcs8"
});
const jwk = {
  ...createPublicKey(key).export({ format: "jwk" }), alg: "RS256", kid: "fixture-key", use: "sig"
};
function token(claims) {
  const encode = (value) => Buffer.from(JSON.stringify(value)).toString("base64url");
  const message = `${encode({ alg: jwk.alg, kid: jwk.kid })}.${encode(claims)}`;
  return `${message}.${sign("RSA-SHA256", Buffer.from(message), key).toString("base64url")}`;
}

// Configure CSP at the serving boundary, without rewriting release bytes.
const consoleHeaders = {
  "content-security-policy": `default-src 'none'; script-src 'self'; style-src 'self'; `
    + `img-src 'self' data:; connect-src 'self' ${new URL(issuer).origin}; `
    + "frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
};
const staticFiles = new Map([
  ["/styles.css", "text/css"],
  ...["app", "form", "live-trace", "render", "server-history", "session-history", "token/callback-page", "token/dev-stub-provider",
    "token/oidc-browser-flow", "token/oidc-callback", "token/oidc-issuer", "token/oidc-pkce-client"]
    .map((name) => [`/js/${name}.js`, "text/javascript"])
]);

const require = createRequire(import.meta.url);
const { chromium } = require(process.env.PLAYWRIGHT_MODULE);
const browser = await chromium.launch({
  args: ["--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1", "--disable-background-networking",
    "--disable-quic", "--no-proxy-server"]
});

try {
  const context = await browser.newContext({ serviceWorkers: "block" });
  const unexpected = [];
  const purchases = [];
  const historyRequests = [];
  const pageErrors = [];
  const sockets = [];
  context.on("page", (page) => {
    page.on("pageerror", () => pageErrors.push("page error"));
    page.on("websocket", () => sockets.push("opened"));
  });
  const cors = { "access-control-allow-origin": consoleOrigin, "cache-control": "no-store" };
  let authorization;
  let accessToken;
  let exchanges = 0;
  let runtimeConfig = config;
  let delayedHistory;
  await context.route("**/*", async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const method = request.method();
    if (url.pathname.endsWith("/authorizations")) {
      purchases.push(method);
      return route.abort();
    }
    if (url.origin === consoleOrigin && method === "GET") {
      if (url.pathname === "/") {
        return route.fulfill({ path: "console-ui/index.html", contentType: "text/html", headers: consoleHeaders });
      }
      if (url.pathname === "/config.json") return route.fulfill({ json: runtimeConfig });
      if (url.pathname === "/auth/callback") {
        return route.fulfill({ path: "console-ui/auth/callback.html", contentType: "text/html" });
      }
      if (staticFiles.has(url.pathname)) {
        return route.fulfill({ path: `console-ui${url.pathname}`, contentType: staticFiles.get(url.pathname) });
      }
      if (url.pathname === "/api" + historyPath || url.pathname === "/api" + foreignPath) {
        const bearer = request.headers().authorization;
        assert.ok(accessToken && bearer === `Bearer ${accessToken}`, "expected browser-issued access token");
        const path = url.pathname.slice("/api".length);
        const response = await fetch(loopback + path + url.search, {
          headers: { authorization: bearer }, redirect: "error", signal: AbortSignal.timeout(5_000)
        });
        const body = await response.json();
        historyRequests.push({ path, query: url.searchParams, status: response.status, body });
        if (delayedHistory) {
          const delay = delayedHistory;
          delayedHistory = undefined;
          delay.ready();
          await delay.release;
          try {
            await route.fulfill({ status: response.status, json: body });
          } finally {
            delay.finished();
          }
          return;
        }
        return route.fulfill({ status: response.status, json: body });
      }
    }
    if (method === "GET" && url.href === issuer + "/.well-known/openid-configuration") {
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
      if (params.get("scope") === "openid ws.observe") {
        assert.equal(params.get("prompt"), "none");
        callback.searchParams.set("error", "login_required");
      } else {
        assert.equal(params.get("scope"), "openid console.demo");
        assert.equal(authorization, undefined);
        authorization = params;
        callback.searchParams.set("code", `fixture-code-${exchanges + 1}`);
      }
      // A distinct navigation lets the context route fulfill the callback too.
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
      accessToken = token({ ...claims, typ: "Bearer", aud: config.audience, scope: config.scope,
        jti: `fixture-http-${exchanges}` });
      const result = {
        access_token: accessToken, token_type: "Bearer", expires_in: 600,
        id_token: token({ ...claims, typ: "ID", aud: config.clientId, nonce: authorization.get("nonce") })
      };
      authorization = undefined;
      return route.fulfill({ headers: cors, json: result });
    }
    if (method === "GET" && url.href === endpoint + "certs") {
      return route.fulfill({ headers: cors, json: { keys: [jwk] } });
    }
    if (method === "GET" && url.origin + url.pathname === endpoint + "logout") {
      assert.equal(url.search, "?client_id=console-demo");
      return route.fulfill({ contentType: "text/html", body: "<title>Synthetic sign-out</title>" });
    }
    unexpected.push([method, url.origin, url.pathname]);
    return route.abort();
  });

  const unauthenticated = await fetch(`${loopback}${historyPath}?snapshot=new&after=0`);
  assert.equal(unauthenticated.status, 401);
  assert.deepEqual(await unauthenticated.json(), { version: 1, error: "UNAUTHENTICATED", action: null });

  for (const testConfig of [
    config,
    { ...config, history: { mode: "http-only" } },
    { ...config, history: { ...historyCapability, serverReadImplemented: false } },
    { ...config, history: { ...historyCapability, serverReadImplemented: "true" } },
    { ...config, history: { ...historyCapability, mode: "off" } },
    { ...config, history: historyCapability, apiBaseUrl: "/api/" },
    { ...config, history: historyCapability, apiBaseUrl: consoleOrigin + "/api" }
  ]) {
    runtimeConfig = testConfig;
    const disabledPage = await context.newPage();
    await disabledPage.goto(consoleOrigin);
    if (testConfig.apiBaseUrl === "/api") {
      await disabledPage.locator("#connect-button").filter({ hasText: "Sign in" }).waitFor();
    } else {
      await disabledPage.locator("#global-notice").filter({ hasText: "requires apiBaseUrl to be /api" }).waitFor();
    }
    assert.equal(await disabledPage.locator("#server-history[hidden]").count(), 1);
    await disabledPage.close();
  }
  runtimeConfig = { ...config, history: historyCapability };
  const page = await context.newPage();
  page.setDefaultTimeout(8_000);
  await page.goto(consoleOrigin);
  const read = page.locator("#history-read");
  const next = page.locator("#history-next");
  const status = page.locator("#history-read-status");
  const coverage = page.locator("#history-coverage");
  const rows = page.locator("#history-events li");
  await read.waitFor();
  assert.equal(await read.isDisabled(), true);
  const target = page.locator("#history-transaction");
  const connect = page.locator("#connect-button");
  const observation = page.locator("#observation-button").filter({ hasText: "Sign in for observation" });
  async function signIn() {
    await connect.click();
    try {
      await observation.waitFor();
    } catch {
      assert.fail(`Sign-in fixture did not finish: ${await page.locator("#global-notice").textContent()} `
        + `(${exchanges} token exchanges, ${unexpected.length} unexpected requests)`);
    }
  }
  await signIn();
  assert.equal(historyRequests.length, 0);
  await target.fill(transaction);
  await read.click();
  await coverage.filter({ hasText: "Covered through 100 of 101. Coverage incomplete." }).waitFor();
  assert.equal(await rows.count(), 100);

  await next.click();
  await coverage.filter({ hasText: "Covered through 101 of 101. Coverage accounted for through snapshot." }).waitFor();
  assert.equal(await rows.count(), 101);
  assert.match(await rows.last().textContent(), /^101 · /);

  await read.click();
  await coverage.filter({ hasText: "Covered through 100 of 102. Coverage incomplete." }).waitFor();
  await next.click();
  await status.filter({ hasText: "Snapshot no longer available." }).waitFor();
  assert.equal(await rows.count(), 0);
  assert.equal(await coverage.textContent(), "");
  assert.equal(await next.isDisabled(), true);
  assert.equal(historyRequests.length, 4);

  await read.click();
  await coverage.filter({ hasText: "Resumed after 100. Covered through 102 of 102." }).waitFor();
  assert.equal(await rows.count(), 2);
  assert.match(await rows.first().textContent(), /^101 · /);
  assert.match(await rows.last().textContent(), /^102 · /);

  await target.fill(foreignTransaction);
  assert.equal(await rows.count(), 0);
  await read.click();
  await status.filter({ hasText: "History read refused (HTTP 404)." }).waitFor();
  assert.equal(await rows.count(), 0);
  await target.fill(transaction);
  const oldToken = accessToken;
  const ready = Promise.withResolvers();
  const release = Promise.withResolvers();
  const finished = Promise.withResolvers();
  delayedHistory = { ready: ready.resolve, release: release.promise, finished: finished.resolve };
  await read.click();
  await ready.promise;
  assert.equal(historyRequests.at(-1).status, 200);
  assert.equal(await read.isDisabled(), true);
  await page.locator("#forget-button").click();
  await page.locator("#credential-badge").filter({ hasText: "No credential" }).waitFor();
  assert.equal(await read.isDisabled(), true);
  await signIn();
  assert.ok(oldToken !== accessToken, "sign-in must replace the credential");
  release.resolve();
  await finished.promise;
  assert.equal(await rows.count(), 0);
  assert.equal(await coverage.textContent(), "");
  assert.equal(await next.isDisabled(), true);
  assert.equal(await status.textContent(), "No snapshot loaded.");

  await read.click();
  await status.filter({ hasText: "History read refused (HTTP 403)." }).waitFor();
  assert.equal(await rows.count(), 0);

  assert.deepEqual(historyRequests.map(({ status }) => status), [200, 200, 200, 410, 200, 404, 200, 403]);
  assert.deepEqual([...historyRequests[0].query], [["snapshot", "new"], ["after", "0"]]);
  assert.deepEqual([...historyRequests[1].query.keys()], ["cursor"]);
  assert.ok(historyRequests[1].query.get("cursor"));
  assert.deepEqual([...historyRequests[4].query], [["snapshot", "new"], ["after", "100"]]);
  assert.deepEqual(historyRequests[3].body, { version: 1, error: "RESYNC_REQUIRED", action: "RESYNC_REQUIRED" });
  assert.equal(historyRequests[5].path, foreignPath);
  assert.deepEqual(historyRequests[5].body, { version: 1, error: "NOT_FOUND", action: null });
  assert.deepEqual([...historyRequests[7].query], [["snapshot", "new"], ["after", "0"]]);
  assert.deepEqual(historyRequests[7].body, { version: 1, error: "CONTEXT_DENIED", action: null });
  assert.equal(exchanges, 2);
  assert.deepEqual(purchases, []);
  assert.deepEqual(unexpected, []);
  assert.deepEqual(sockets, []);
  assert.deepEqual(pageErrors, []);
  console.log(`K1/H1 Chromium ${browser.version()}: unchanged app modules; exact /api + strict capability; `
    + "two PKCE exchanges; loopback history 200/200/200/410/200/404/200/403; fixed head, explicit recovery, "
    + "foreign target isolated, no stale rows after credential replacement, current mandate refusal; "
    + "0 purchase requests, WebSockets, unexpected URLs or page errors.");
} finally {
  await browser.close();
}
