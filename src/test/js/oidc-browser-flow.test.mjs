import assert from "node:assert/strict";
import { test } from "node:test";
import { createTokenClient } from "../../../console-ui/js/token/oidc-pkce-client.js";
import { relayCallback } from "../../../console-ui/js/token/oidc-callback.js";

const origin = "https://console.invalid";
const issuer = "https://issuer.invalid/realms/acq-fixture";
const endpoint = issuer + "/protocol/openid-connect/";
const config = {
  mode: "oidc", pkce: true, issuer, clientId: "console-demo", redirectUri: origin + "/auth/callback",
  scope: "console.demo", audience: "fixture-http", wsAudience: "fixture-ws", demoSubject: "fixture-demo",
  apiBaseUrl: "/api"
};
const algorithm = { name: "RSASSA-PKCS1-v1_5", modulusLength: 2048,
  publicExponent: new Uint8Array([1, 0, 1]), hash: "SHA-256" };
const keys = await crypto.subtle.generateKey(algorithm, true, ["sign", "verify"]);
const jwk = { ...await crypto.subtle.exportKey("jwk", keys.publicKey), kid: "fixture-key", use: "sig" };
const encode = (value) => Buffer.from(JSON.stringify(value)).toString("base64url");

async function sign(claims, header = {}) {
  const input = encode({ alg: "RS256", kid: jwk.kid, ...header }) + "." + encode(claims);
  const signature = await crypto.subtle.sign(algorithm.name, keys.privateKey, Buffer.from(input));
  return input + "." + Buffer.from(signature).toString("base64url");
}

function harness(t, options = {}) {
  const restore = [globalThis.window, globalThis.fetch, Date.now];
  t.after(() => {
    [globalThis.window, globalThis.fetch, Date.now] = restore;
  });
  let now = 1_800_000_000_000;
  Date.now = () => now;
  const events = new Map();
  const timers = new Set();
  const deadlines = new Map();
  const children = [];
  const notices = [];
  const calls = [];
  const exchangedCodes = new Set();
  const parent = {
    location: new URL(origin + "/"),
    addEventListener(type, listener) {
      if (!events.has(type)) events.set(type, new Set());
      events.get(type).add(listener);
    },
    removeEventListener: (type, listener) => events.get(type)?.delete(listener),
    setInterval(listener) { timers.add(listener); return listener; },
    clearInterval: (listener) => timers.delete(listener),
    setTimeout(listener, delay) { deadlines.set(listener, now + delay); return listener; },
    clearTimeout: (listener) => deadlines.delete(listener),
    open(url, target, features) {
      assert.deepEqual([url, target, features], ["", "_blank", "popup"]);
      if (options.denyPopup?.(children.length)) return null;
      const child = {
        closed: false,
        close() { this.closed = true; },
        location: { replace(url) { child.destination = new URL(url); } }
      };
      children.push(child);
      return child;
    }
  };
  globalThis.window = parent;
  globalThis.fetch = async (url, request) => {
    calls.push({ url, request });
    let body;
    switch (url) {
      case "/config.json":
        body = config;
        break;
      case issuer + "/.well-known/openid-configuration":
        body = {
          issuer, authorization_endpoint: endpoint + "auth", token_endpoint: endpoint + "token",
          jwks_uri: endpoint + "certs", code_challenge_methods_supported: ["S256"],
          id_token_signing_alg_values_supported: ["RS256"],
          authorization_response_iss_parameter_supported: true, ...options.metadata
        };
        break;
      case endpoint + "certs":
        body = { keys: [jwk] };
        break;
      case endpoint + "token": {
        await options.beforeExchange?.();
        const form = new URLSearchParams(request.body);
        const code = form.get("code");
        if (exchangedCodes.has(code)) return { ok: false };
        exchangedCodes.add(code);
        const params = children.at(-1).destination.searchParams;
        const challenge = await crypto.subtle.digest("SHA-256", Buffer.from(form.get("code_verifier")));
        assert.equal(Buffer.from(challenge).toString("base64url"), params.get("code_challenge"));
        assert.equal(form.get("redirect_uri"), config.redirectUri);
        assert.equal(form.has("client_secret"), false);
        assert.equal(request.credentials, "omit");
        assert.equal(request.redirect, "error");
        assert.equal(request.cache, "no-store");
        const scope = params.get("scope").split(" ")[1];
        const iat = Date.now() / 1000;
        const exp = iat + (options.ttl?.[scope] ?? 900);
        const claims = { iss: issuer, azp: config.clientId, sub: config.demoSubject, iat, exp };
        const id = {
          ...claims, aud: config.clientId, typ: "ID", nonce: params.get("nonce"), ...options.id
        };
        const access = {
          ...claims, aud: scope === config.scope ? config.audience : config.wsAudience,
          typ: "Bearer", scope: "openid " + scope, ...options.access
        };
        body = {
          access_token: await sign(access, options.header), id_token: await sign(id),
          token_type: "Bearer", expires_in: exp - iat, ...options.response
        };
        if (options.tamper) body.id_token = body.id_token.replace(/\.[^.]+$/, ".AAAA");
        break;
      }
      default:
        throw new Error("Unexpected request in offline fixture");
    }
    return { ok: true, json: async () => body };
  };
  const client = createTokenClient(config, (notice) => notices.push(notice));
  t.after(() => {
    assert.equal(calls.filter(({ url }) => url.includes("/authorizations")).length, 0);
    assert.equal(parent.location.href, origin + "/");
  });

  async function emit(type, event) {
    await Promise.all([...(events.get(type) ?? [])].map((listener) => listener(event)));
  }
  async function callback(child, fields = {}, event = {}) {
    const data = {
      type: "console-oidc-callback", iss: issuer, state: child.destination.searchParams.get("state"),
      code: "fixture-code-" + children.indexOf(child), ...fields
    };
    if ("error" in data) delete data.code;
    await emit("message", { data, origin, source: child, ...event });
  }

  return {
    client, calls, children, notices, emit, callback, parent, events,
    exchanges: () => calls.filter(({ url }) => url === endpoint + "token").length,
    advance(millis) {
      now += millis;
      for (const [tick, at] of [...deadlines]) {
        if (at <= now && deadlines.delete(tick)) tick();
      }
      for (const tick of timers) tick();
    }
  };
}

async function until(read) {
  for (let attempt = 0; attempt < 1000; attempt++) {
    const result = read();
    if (result) return result;
    await new Promise((resolve) => setImmediate(resolve));
  }
  assert.fail("Fixture did not reach expected state");
}

async function opened(fixture, index = 0) {
  return until(() => fixture.children[index]?.destination && fixture.children[index]);
}

const denials = [401, 403].flatMap(status =>
  ["delayed", "rejected", "never", "replaced"].map(timing => ({ status, timing })));
for (const transition of ["valid", "expiry", "late", "logout", "restore", "replacement", "old401", "old403", "failure",
  ...denials.map(({ status, timing }) => `${status}-${timing}`)]) {
  test(`hosted purchase completion belongs only to its original login: ${transition}`, async (t) => {
    const denial = denials.find(({ status, timing }) => transition === `${status}-${timing}`);
    const headers = Promise.withResolvers();
    let bodyReads = 0;
    const f = harness(t, { ttl: { "console.demo": 300, "ws.observe": 120 } });
    const elements = new Map();
    const element = (id) => {
      if (!elements.has(id)) elements.set(id, {
        textContent: "", children: [], value: ({ amount: "1.00", currency: "USD" })[id] ?? "fixture",
        addEventListener(name, listener) { this[name] = listener; },
        append(...nodes) { this.children.push(...nodes); },
        replaceChildren(...nodes) { this.children = nodes; }
      });
      return elements.get(id);
    };
    const form = element("authorization-form");
    form.elements = { namedItem: element };
    form.checkValidity = () => true;
    const before = [globalThis.document, globalThis.WebSocket];
    t.after(() => { [globalThis.document, globalThis.WebSocket] = before; });
    let socket;
    const frames = [];
    globalThis.WebSocket = class {
      constructor() { socket = this; }
      addEventListener(name, listener) { this["on" + name] = listener; }
      send(data) { frames.push(JSON.parse(data)); }
      close() { this.closed = true; }
    };
    globalThis.document = { getElementById: element, createElement: () => element(Symbol()) };
    const issuerFetch = globalThis.fetch;
    let posts = 0;
    const body = Promise.withResolvers();
    const page = Promise.withResolvers();
    let reads = 0;
    globalThis.fetch = async (url, request) => {
      if (url === "/config.json") {
        return { ok: true, json: async () => ({ ...config, liveTraceImplemented: true,
          wsUrl: "wss://observation.invalid", demoContext: { acquirerRef: "acq", merchantRef: "merchant" },
          history: { mode: "http-only", serverReadImplemented: true } }) };
      }
      if (url === "/api/console/v1/transactions/fixture/events?after=0&limit=100") {
        assert.equal(request.method, "GET");
        reads++;
        return { ok: true, json: () => page.promise };
      }
      if (url !== "/api/console/v1/authorizations") return issuerFetch(url, request);
      assert.equal(request.method, "POST");
      posts++;
      if (denial) {
        await headers.promise;
        return { status: denial.status, text() {
          bodyReads++;
          if (denial.timing === "rejected") return Promise.reject(new Error("refusal-marker"));
          return body.promise;
        } };
      }
      return { status: ({ old401: 401, old403: 403 })[transition] ?? 200, text: () => body.promise };
    };
    await import(`../../../console-ui/js/app.js?${transition}`);
    const login = async () => {
      const index = f.children.length;
      element("connect-button").click();
      await f.callback(await opened(f, index));
      await f.callback(await opened(f, index + 1));
    };
    await login();
    element("live-start").click();
    let subscription;
    if (denial) {
      socket.onopen();
      socket.onmessage({ data: JSON.stringify({ version: 1, environmentId: config.environment,
        action: "ready", connectionEpoch: "original" }) });
      subscription = frames.pop();
      assert.equal(subscription.action, "subscribe");
      socket.onmessage({ data: JSON.stringify({ ...subscription, action: "subscribed", generation: 1,
        headSequence: 0, expiryRevision: 0, firstRetainedSequence: 1 }) });
    }
    if (transition === "valid") {
      socket.onopen();
      assert.deepEqual(frames.pop(), { action: "ready" });
    }
    const historyRead = element("history-read").click();
    const reference = element("paymentRef").value;
    form.submit({ preventDefault() {} });
    await new Promise(resolve => setImmediate(resolve));
    if (denial) {
      const replaced = denial.timing === "replaced";
      if (replaced) {
        element("forget-button").click();
        await login(); // unchanged clock and identical signed token
      }
      headers.resolve();
      await new Promise(resolve => setImmediate(resolve));
      assert.equal(bodyReads, 0);
      assert.equal(socket.closed, true);
      assert.match(element("credential-badge").textContent, replaced ? /Signed in/ : /No credential/);
      assert.match(element("global-notice").textContent, /outcome unknown/);
      assert.equal(element("paymentRef").value, reference);
      socket.onmessage({ data: JSON.stringify({ ...subscription, action: "event", generation: 1,
        producerId: "test", eventId: "late", eventSha256: "fixture", authority: "RECORDED_EVENT",
        sourceSequence: 1, record: { transactionId: subscription.transactionId, operationId: "op" } }) });
      page.resolve({ version: 1, transactionId: "fixture", snapshotHead: 2, coveredThrough: 1,
        gapRanges: [], expiredRanges: [], events: [{ sourceSequence: 1, eventSha256: "fixture",
          event: { transactionId: "fixture", producerId: "test", eventId: "late" } }] });
      await historyRead;
      assert.equal(element("history-events").children.length, 0);
      assert.equal(element("live-events").children.length, 0);
      if (!replaced) {
        await element("history-read").click();
        assert.equal(reads, 1);
        await login();
      }
      if (denial.timing === "delayed") body.resolve("refusal-marker");
      form.input();
      form.submit({ preventDefault() {} });
      await new Promise(resolve => setImmediate(resolve));
      assert.equal(element("submit-button").disabled, true);
      assert.equal(posts, 1);
      assert.match(element("credential-badge").textContent, /Signed in/);
      assert.equal(element("result-json").textContent, "");
      assert.doesNotMatch(element("global-notice").textContent, /refusal-marker/);
      return;
    }
    if (transition === "restore") {
      await f.emit("pagehide", {});
      await f.emit("pageshow", { persisted: true });
    } else if (["valid", "expiry", "late"].includes(transition)) {
      f.advance(({ valid: 299999, expiry: 300000, late: 300001 })[transition]);
    } else {
      element("forget-button").click();
      if (transition !== "logout") await login(); // same signed bytes and deadline
    }
    assert.equal(socket.closed, true);
    socket.onopen();
    socket.onmessage({ data: JSON.stringify({ action: "ready", connectionEpoch: "old" }) });
    assert.equal(frames.length, 0);
    if (transition === "failure") body.reject(new Error("old-marker"));
    else body.resolve('{"authorizationReference":"old-marker"}');
    page.resolve({ version: 1, transactionId: "fixture", snapshotHead: 2, coveredThrough: 1,
      gapRanges: [], expiredRanges: [], events: [{ sourceSequence: 1, eventSha256: "fixture",
        event: { transactionId: "fixture", producerId: "test", eventId: "old-marker" } }] });
    await historyRead;
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(posts, 1);
    if (transition !== "valid") assert.equal(element("submit-button").disabled, true);
    if (transition === "valid") {
      assert.equal(element("history-events").children.length, 1);
      assert.match(element("result-json").textContent, /old-marker/);
      assert.equal(element("history-body").children.length, 1);
      f.advance(1);
    }
    if (["old401", "old403", "replacement", "failure"].includes(transition)) {
      assert.match(element("credential-badge").textContent, /Signed in/);
    }
    assert.doesNotMatch(element("global-notice").textContent, /old-marker/);
    assert.equal(element("result-json").textContent, "");
    assert.equal(element("history-body").children.length, 0);
    assert.equal(element("history-events").children.length, 0);
    await element("history-next").click();
    assert.equal(reads, 1);
  });
}

test("two fresh resource flows; consume once; independent credentials; no parent navigation", async (t) => {
  const f = harness(t);
  f.client.start();
  const http = await opened(f);
  const request = http.destination.searchParams;
  assert.equal(request.get("scope"), "openid console.demo");
  assert.equal(request.get("code_challenge_method"), "S256");
  assert.equal(request.has("code_verifier"), false);
  assert.equal(new Set(["state", "nonce", "code_challenge"].map((key) => request.get(key))).size, 3);
  await f.callback(http, {}, { source: {} });
  assert.equal(f.exchanges(), 0);
  await Promise.all([f.callback(http), f.callback(http)]);
  const ws = await opened(f, 1);
  assert.equal(f.exchanges(), 1);
  assert.equal(http.closed, true);
  assert.ok(f.client.token());
  assert.equal(f.client.observationToken(), null);
  assert.equal(ws.destination.searchParams.get("scope"), "openid ws.observe");
  assert.equal(ws.destination.searchParams.get("prompt"), "none");
  for (const field of ["state", "nonce", "code_challenge"]) {
    assert.notEqual(ws.destination.searchParams.get(field), request.get(field));
  }
  await f.callback(ws);
  assert.equal(f.exchanges(), 2);
  assert.ok(f.client.observationToken());
  assert.notEqual(f.client.observationToken(), f.client.token());
  await f.emit("pagehide", {});
  await f.emit("pageshow", { persisted: true });
  assert.equal(f.client.token(), null);
  assert.equal(f.client.observationToken(), null);
});

test("silent login_required needs a fresh user action for interactive observation", async (t) => {
  const f = harness(t);
  f.client.start();
  await f.callback(await opened(f));
  const silent = await opened(f, 1);
  await f.callback(silent, { error: "login_required" });
  assert.equal(silent.closed, true);
  assert.equal(f.client.observationStatus(), "interactive");
  assert.equal(f.children.length, 2);
  assert.equal(f.exchanges(), 1);
  f.client.startObservation();
  const interactive = await opened(f, 2);
  assert.equal(interactive.destination.searchParams.has("prompt"), false);
  assert.notEqual(interactive.destination.searchParams.get("nonce"), silent.destination.searchParams.get("nonce"));
  await f.callback(interactive);
  assert.ok(f.client.observationToken());
});

for (const [label, fields, event] of [
  ["wrong origin", {}, { origin: "https://wrong.invalid" }],
  ["wrong state", { state: "unbound" }],
  ["wrong issuer", { iss: "https://wrong.invalid" }],
  ["unexpected payload", { extra: true }],
  ["unknown error", { error: "unknown" }]
]) {
  test(label + " retires the correct child without exchange", async (t) => {
    const f = harness(t);
    f.client.start();
    const child = await opened(f);
    await f.callback(child, fields, event);
    await f.callback(child);
    assert.equal(child.closed, true);
    assert.equal(f.exchanges(), 0);
    assert.equal(f.client.token(), null);
  });
}

for (const [label, options] of [
  ["wrong nonce", { id: { nonce: "previous-flow" } }],
  ["missing nonce", { id: { nonce: undefined } }],
  ["wrong resource", { access: { aud: config.wsAudience } }],
  ["combined scopes", { access: { scope: "console.demo ws.observe" } }],
  ["ID token as access token", { access: { typ: "ID" } }],
  ["invalid ID signature", { tamper: true }],
  ["unknown signing key", { header: { kid: "unknown" } }],
  ["unexpected refresh", { response: { refresh_token: "fixture-not-for-use" } }]
]) {
  test(label + " grants no session", async (t) => {
    const f = harness(t, options);
    f.client.start();
    const child = await opened(f);
    await f.callback(child);
    assert.equal(child.closed, true);
    assert.equal(f.exchanges(), 1);
    assert.equal(f.client.token(), null);
    assert.equal(f.client.observationToken(), null);
    assert.ok(f.notices.at(-1).includes("Authentication unavailable"));
  });
}

test("cancelled in-flight exchange cannot install credentials", async (t) => {
  let release;
  const barrier = new Promise((resolve) => { release = resolve; });
  const f = harness(t, { beforeExchange: () => barrier });
  f.client.start();
  const child = await opened(f);
  const completion = f.callback(child);
  await until(() => f.exchanges());
  await f.emit("pagehide", {});
  release();
  await completion;
  assert.equal(child.closed, true);
  assert.equal(f.client.token(), null);
  assert.equal(f.children.length, 1);
});

test("unexpected discovery endpoint never receives the code or verifier", async (t) => {
  const f = harness(t, { metadata: { token_endpoint: "https://wrong.invalid/token" } });
  f.client.start();
  await until(() => f.children[0]?.closed);
  assert.equal(f.children[0].destination, undefined);
  assert.equal(f.exchanges(), 0);
  assert.equal(f.client.token(), null);
});

test("expired epoch and reused code cannot install credentials after a new sign-in", async (t) => {
  const f = harness(t);
  f.client.start();
  const old = await opened(f);
  await f.callback(old);
  const oldWs = await opened(f, 1);
  await f.emit("pagehide", {});
  f.client.start();
  const fresh = await opened(f, 2);
  await f.callback(oldWs);
  assert.equal(f.exchanges(), 1);
  await f.callback(fresh, { code: "fixture-code-0" });
  assert.equal(f.exchanges(), 2);
  assert.equal(fresh.closed, true);
  assert.equal(f.client.token(), null);
  assert.equal(f.client.observationToken(), null);
});

test("blocked silent follow-up keeps HTTP while observation waits for a user retry", async (t) => {
  let blockNext = true;
  const f = harness(t, {
    denyPopup: (count) => {
      if (count !== 1 || !blockNext) return false;
      blockNext = false;
      return true;
    }
  });
  f.client.start();
  await f.callback(await opened(f));
  const http = f.client.token();
  assert.ok(http);
  assert.equal(f.client.observationStatus(), "retry");
  assert.equal(f.client.observationToken(), null);
  f.client.startObservation();
  const ws = await opened(f, 1);
  await f.callback(ws, { state: "wrong" });
  assert.equal(f.client.token(), http);
  assert.equal(f.client.observationToken(), null);
});

for (const label of ["popup denied", "child closed", "deadline elapsed"]) {
  test(label + " fails closed", async (t) => {
    const f = harness(t, { denyPopup: () => label === "popup denied" });
    f.client.start();
    if (label !== "popup denied") {
      const child = await opened(f);
      if (label === "child closed") child.closed = true;
      f.advance(label === "deadline elapsed" ? 120_000 : 250);
      await f.callback(child);
    }
    assert.equal(f.exchanges(), 0);
    assert.equal(f.client.token(), null);
    assert.ok(f.notices.at(-1).includes("Authentication unavailable"));
  });
}

test("HTTP expiry cancels a pending observation flow", async (t) => {
  const f = harness(t, { ttl: { "console.demo": 1 } });
  f.client.start();
  await f.callback(await opened(f));
  const ws = await opened(f, 1);
  f.advance(1000);
  await f.callback(ws);
  assert.equal(ws.closed, true);
  assert.equal(f.client.token(), null);
  assert.equal(f.client.observationToken(), null);
  assert.equal(f.exchanges(), 1);
});

test("observation expiry preserves HTTP and logout clears local credentials", async (t) => {
  const f = harness(t, { ttl: { "ws.observe": 1 } });
  f.client.start();
  await f.callback(await opened(f));
  await f.callback(await opened(f, 1));
  f.advance(1000);
  assert.equal(f.client.observationToken(), null);
  assert.ok(f.client.token());
  f.client.logout();
  assert.equal(f.client.token(), null);
  assert.equal(f.children[2].destination.pathname, new URL(endpoint + "logout").pathname);
  assert.ok(f.notices.at(-1).includes("revocation is unconfirmed"));
});

test("static callback scrubs before exact-origin relay and forwards no malformed input", () => {
  const search = "?code=fixture&iss=" + encodeURIComponent(issuer) + "&state=fixture";
  function run(query, hasOpener = true) {
    const steps = [];
    const child = {
      location: new URL(config.redirectUri + query),
      history: { replaceState: (...args) => steps.push(args) },
      opener: hasOpener ? { postMessage: (...args) => steps.push(args) } : null
    };
    return { valid: relayCallback(child), steps };
  }
  const good = run(search);
  assert.equal(good.valid, true);
  assert.deepEqual(good.steps, [
    [null, "", "/auth/callback"],
    [{ type: "console-oidc-callback", code: "fixture", iss: issuer, state: "fixture" }, origin]
  ]);
  for (const suffix of ["&code=duplicate", "&extra=fixture", "#fragment"]) {
    assert.deepEqual(run(search + suffix), {
      valid: false,
      steps: [[null, "", "/auth/callback"], [{ type: "console-oidc-callback" }, origin]]
    });
  }
  assert.deepEqual(run(search, false), { valid: false, steps: [[null, "", "/auth/callback"]] });
});

test("app sign-in, observation retry and logout never submit the purchase form", async (t) => {
  const f = harness(t);
  const originalDocument = globalThis.document;
  t.after(() => { globalThis.document = originalDocument; });
  const elements = new Map();
  globalThis.document = {
    getElementById(id) {
      if (!elements.has(id)) {
        elements.set(id, {
          listeners: {},
          addEventListener(type, listener) { this.listeners[type] = listener; },
          elements: { namedItem: () => ({ value: "" }) },
          replaceChildren() {},
          checkValidity: () => true
        });
      }
      return elements.get(id);
    }
  };
  await import("../../../console-ui/js/app.js");
  const click = (id) => elements.get(id).listeners.click();
  await until(() => elements.get("connect-button").listeners.click);
  // A valid-form submission before authentication is rejected and must not be queued.
  elements.get("authorization-form").listeners.submit({ preventDefault() {} });
  click("connect-button");
  await f.callback(await opened(f));
  await f.callback(await opened(f, 1), { error: "login_required" });
  assert.equal(elements.get("observation-button").hidden, false);
  click("observation-button");
  await f.callback(await opened(f, 2));
  assert.equal(elements.get("credential-badge").textContent, "Signed in · memory only");
  click("forget-button");
  assert.equal(elements.get("credential-badge").textContent, "No credential");
  assert.deepEqual(f.calls.filter(({ request }) => request?.method === "POST").map(({ url }) => url), [
    endpoint + "token", endpoint + "token"
  ]);
});
