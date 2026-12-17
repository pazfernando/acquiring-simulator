// Started only by accept_test.py. The human signs in through the issuer popup.
import { createRequire } from "node:module";
import { createHash } from "node:crypto";
import { createInterface } from "node:readline";
import { isDeepStrictEqual } from "node:util";

const hash = value => createHash("sha256").update(value).digest("hex");
let browser, page, socket, context, contextHash, origin, payment, tx, reference, trace;
let armed = false, posts = 0, blocked = false, violation = false;
const check = ok => { if (!ok) { violation = true; throw Error(); } };
const recordFields = new Set(("schemaVersion eventId producerId instanceId actor capability version manifestVersion " +
  "acquirerRef merchantRef terminalRef transactionId operationId attemptId correlationId taskExecutionId taskName " +
  "status occurredAt producerSequence provenance reason parentTaskId parentEventId retryOfAttemptId originalOperationId " +
  "startedAt endedAt elapsedMicros clockQuality evidenceRef gapCode").split(" "));
function validate(record) {
  check(record.transactionId === payment && Object.entries(context).every(([k,v]) => record[k] === v)
    && Object.keys(record).every(k => recordFields.has(k)) && typeof record.correlationId === "string");
}

async function step(input) {
  if (input.action === "login") {
    ({ context, contextHash, origin } = input);
    const { chromium } = createRequire(import.meta.url)(process.env.PLAYWRIGHT_MODULE);
    browser = await chromium.launch({ headless: false, args: ["--disable-background-networking"] });
    page = await browser.newPage({ serviceWorkers: "block" });
    page.setDefaultTimeout(45000);
    const auth = origin.replace("https://console.", "https://auth.");
    await page.context().route("**/*", route => {
      const req = route.request();
      const url = new URL(req.url());
      if (url.origin === auth && (url.pathname.startsWith("/realms/acq-test/") ||
          url.pathname.startsWith("/resources/"))) return route.continue();
      if (url.origin === origin && !url.pathname.startsWith("/api/") && req.method() === "GET") {
        return route.continue();
      }
      if (req.method() === "GET" && req.url().startsWith(origin + "/api/console/")) return route.continue();
      if (armed && req.method() === "POST" && req.url() === origin + "/api/console/v1/authorizations"
          && ++posts === 1 && isDeepStrictEqual(req.postDataJSON(), armed)) {
        armed = false;
        return route.continue();
      }
      violation = true;
      return route.abort();
    });
    page.on("websocket", ws => {
      if (ws.url() !== origin.replace("https://console.", "wss://ws.") + "/") violation = true;
      if (blocked) return;
      if (socket) violation = true;
      socket = ws;
      ws.on("framereceived", ({ payload }) => {
        try {
          const frame = JSON.parse(payload);
          if (frame.action !== "event") return;
          check(!blocked && frame.authority === "RECORDED_EVENT" && frame.environmentId === "test"
            && frame.transactionId === payment && frame.context.acquirerRef === context.acquirerRef
            && frame.context.merchantRef === context.merchantRef && frame.eventId === frame.record.eventId
            && frame.producerId === frame.record.producerId);
          validate(frame.record);
          trace = { event_sha256: frame.eventSha256, sequence: frame.sourceSequence,
            operation: frame.record.operationId };
        } catch { violation = true; }
      });
    });
    const response = page.waitForResponse(origin + "/config.json");
    await page.goto(origin + "/");
    check(page.url() === origin + "/" && hash(await (await response).body()) === input.configHash);
    await page.locator("#connect-button").click();
    await page.locator("#observation-button").click({ timeout: 180000 });
    await page.waitForFunction(() => !document.querySelector("#live-start").disabled);
    return { mode: "oidc_pkce", context_sha256: contextHash };
  }
  if (input.action === "purchase") {
    check(!payment && posts === 0);
    payment = "PAY-" + input.attempt.slice(0, 24);
    tx = hash(payment);
    await page.locator("#history-transaction").fill(payment);
    await page.locator("#live-start").click();
    await page.locator("#live-status").filter({ hasText: "Live trace subscribed." }).waitFor();
    const correlationId = "CORR-" + payment;
    await page.locator("#correlation-id").fill(correlationId);
    await page.locator("#payment-ref").fill(payment);
    await page.locator("#amount").fill(input.fixture.amount);
    await page.locator("#credential-fixture").selectOption(input.fixture.credentialFixtureRef);
    armed = { contractVersion: "1", operation: "A", ...context, ...input.fixture, paymentRef: payment, correlationId };
    const result = page.waitForResponse(origin + "/api/console/v1/authorizations");
    await page.locator("#submit-button").click();
    const response = await result;
    check(response.status() === 200 && posts === 1 && !armed);
    const body = await response.json();
    reference = body.authorizationId;
    check(body.correlationId === correlationId && body.transactionId === payment
      && body.disposition === "COMPLETED" && Number.isSafeInteger(body.businessVersion) && body.businessVersion > 0
      && /^AUTH-[\w.-]+$/.test(reference) && body.outcome === "APPROVED");
    await page.locator("#result-summary").filter({ hasText: "synthetic APPROVED" }).waitFor();
    check(isDeepStrictEqual(JSON.parse(await page.locator("#result-json").textContent()), body));
    return { transaction_sha256: tx, attempt_sha256: input.attempt, outcome: body.outcome, context_sha256: contextHash };
  }
  if (input.action === "trace") {
    await page.locator("#live-events li").filter({ hasText: reference }).first().waitFor();
    check(trace && trace.operation === reference && !socket.isClosed());
    return { transaction_sha256: tx, context_sha256: contextHash, event_sha256: trace.event_sha256,
      sequence: trace.sequence, redacted: true };
  }
  if (input.action === "block") {
    let refused = false;
    await page.routeWebSocket("**/*", ws => { refused = true; return ws.close({ code: 1011 }); });
    const closed = socket.waitForEvent("close");
    await page.locator("#live-stop").click();
    await closed;
    blocked = true;
    await page.locator("#live-start").click();
    await page.locator("#live-status").filter({ hasText: "Live trace unavailable." }).waitFor();
    check(refused && socket.isClosed());
    return true;
  }
  check(input.action === "recover" && blocked);
  const pages = [];
  await page.locator("#history-first-limit").selectOption("1");
  let after = 0;
  do {
    const limit = after === 0 ? 1 : 100;
    const url = `${origin}/api/console/v1/transactions/${payment}/events?after=${after}&limit=${limit}`;
    const pending = page.waitForResponse(url);
    await page.locator(after ? "#history-next" : "#history-read").click();
    const res = await pending;
    check(res.status() === 200 && res.request().method() === "GET" && !res.fromServiceWorker()
      && (await res.request().headerValue("authorization"))?.startsWith("Bearer "));
    const body = await res.json();
    check(body.transactionId === payment && !body.gapRanges.length && !body.expiredRanges.length
      && body.coveredThrough > after && body.coveredThrough <= 1000);
    const events = body.events.map(({ event, sourceSequence, eventSha256 }) => {
      validate(event);
      check(event.operationId === reference);
      return { sequence: sourceSequence, event_sha256: eventSha256 };
    });
    pages.push({ source: "authorized_persisted_http", transaction_sha256: tx, context_sha256: contextHash,
      head: body.snapshotHead, after, limit, coveredThrough: body.coveredThrough, events });
    after = body.coveredThrough;
    await page.locator("#history-coverage").filter({ hasText: `Covered through ${after} of ${body.snapshotHead}.` }).waitFor();
    check(await page.locator("#history-events li").count() === after);
    if (after === body.snapshotHead) { check(body.completeThroughSnapshot === true); break; }
  } while (true);
  check(posts === 1 && socket.isClosed());
  return { initial: pages[0], next: pages.slice(1), websocket_blocked_throughout: true };
}

try {
  for await (const line of createInterface({ input: process.stdin })) {
    const input = JSON.parse(line);
    try {
      const value = await step(input);
      check(!violation);
      console.log(JSON.stringify({ value }));
    } catch {
      console.log(JSON.stringify({ failed: violation }));
      break;
    }
  }
} finally {
  await browser?.close();
}
