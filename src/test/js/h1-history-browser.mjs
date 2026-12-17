// Invoked by ConsoleHistoryRouteDynamoIntegrationTest with a loopback fixture URL.
import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { mountServerHistory } from "../../../console-ui/js/server-history.js";

// The loopback store's browser fixture drives a real retention invalidation. Exercise an
// explicit source gap separately so the shared Java fixture does not need a mutation hook.
async function checkGapRecovery() {
  const elements = new Map();
  const originalDocument = globalThis.document;
  const originalFetch = globalThis.fetch;
  let credential = "synthetic-first";
  let gapResponse = true;
  let deferredPage;
  const requests = [];
  try {
    globalThis.document = {
      getElementById(id) {
        const element = {
          value: id === "history-transaction" ? "TX-GAP" : "",
          addEventListener(event, listener) { this[event] = listener; },
          rows: [],
          replaceChildren() { this.rows = []; },
          append(...rows) { this.rows.push(...rows); }
        };
        elements.set(id, element);
        return element;
      },
      createElement: () => ({})
    };
    globalThis.fetch = async (path, { method }) => {
      requests.push([method, path]);
      const body = gapResponse ? {
        version: 1, transactionId: "TX-GAP",
        snapshotHead: 4, expiryRevision: 0, firstRetainedSequence: 1,
        events: [{ sourceSequence: 1, eventSha256: "test", event: { transactionId: "TX-GAP", producerId: "P", eventId: "E" } }],
        coveredThrough: 1, gapRanges: [[2, 3]], expiredRanges: [],
        retentionTruncated: false, completeThroughSnapshot: false
      } : { version: 1, error: "RESYNC_REQUIRED", action: "RESYNC_REQUIRED" };
      const page = deferredPage;
      return {
        ok: gapResponse,
        status: gapResponse ? 200 : 410,
        json: async () => {
          if (page) {
            page.parsing.resolve();
            await page.release.promise;
          }
          return body;
        }
      };
    };
    const history = mountServerHistory({ token: () => credential });
    const read = elements.get("history-read");
    const target = elements.get("history-transaction");

    await read.click();
    assert.match(elements.get("history-coverage").textContent,
      /Covered through 1 of 4\. Coverage incomplete\. Source gaps: 2–3\./);
    assert.equal(elements.get("history-next").disabled, true);
    assert.equal(requests.length, 1);
    gapResponse = false;
    await read.click();

    // Leaving and returning to the same target discards the replacement position.
    target.value = "TX-OTHER";
    target.input();
    target.value = "TX-GAP";
    target.input();
    gapResponse = true;
    await read.click();

    // Hold a successful response in JSON handling after fetch has already resolved.
    deferredPage = { parsing: Promise.withResolvers(), release: Promise.withResolvers() };
    const supersededRead = read.click();
    await deferredPage.parsing.promise;
    credential = "synthetic-replacement";
    history.credentialChanged(credential);
    deferredPage.release.resolve();
    await supersededRead;
    assert.equal(elements.get("history-read-status").textContent, "No history loaded.");
    assert.equal(elements.get("history-coverage").textContent, "");
    assert.equal(elements.get("history-next").disabled, true);

    // Replacing the credential with the target unchanged also starts from zero.
    deferredPage = undefined;
    gapResponse = false;
    await read.click();
    assert.deepEqual(requests, [0, 1, 0, 1, 0].map((after) => [
      "GET", `/console/v1/transactions/TX-GAP/events?after=${after}&limit=100`
    ]));
    console.log("H1 history component: completed old-credential JSON ignored; replacement starts at after=0.");

    let remaining = 60000;
    let calls = 0;
    const event = (n) => ({ sourceSequence: n, eventSha256: `hash-${n}`,
      event: { transactionId: "TX-GAP", producerId: "P", eventId: `E-${n}` } });
    let rows = [event(1)];
    globalThis.fetch = async () => {
      calls++;
      return { ok: true, json: async () => ({
        version: 1, transactionId: "TX-GAP", snapshotHead: 4, expiryRevision: 0,
        firstRetainedSequence: 1, expiredRanges: [], gapRanges: [], events: rows,
        coveredThrough: rows.at(-1)?.sourceSequence ?? 2,
        completeThroughSnapshot: false, retentionTruncated: false
      }) };
    };
    mountServerHistory({ token: () => credential, expiresAtMillis: () => Date.now() + remaining });
    const start = elements.get("history-read");
    const advance = elements.get("history-next");
    const displayed = elements.get("history-events");
    await start.click();
    remaining = 5000;
    await advance.click();
    assert.equal(calls, 1);
    remaining = 60000;
    rows = [event(1), event(2)];
    await advance.click();
    assert.equal(displayed.rows.length, 2);
    rows = [{ ...event(2), eventSha256: "conflict" }];
    await advance.click();
    assert.equal(advance.disabled, true);
    assert.match(elements.get("history-coverage").textContent, /Integrity gap at 2/);
    assert.equal(displayed.rows.length, 2);
  } finally {
    globalThis.document = originalDocument;
    globalThis.fetch = originalFetch;
  }
}

await checkGapRecovery();

const [base, transaction, foreignTransaction] = process.argv.slice(2);
const origin = new URL(base).origin;
assert.match(origin, /^http:\/\/127\.0\.0\.1:\d+$/);
const historyUrl = (id, query) => `${origin}/console/v1/transactions/${id}/events?${query}`;
const require = createRequire(import.meta.url);
const { chromium } = require(process.env.PLAYWRIGHT_MODULE);
const browser = await chromium.launch({
  args: ["--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1", "--disable-background-networking",
    "--disable-quic", "--no-proxy-server"]
});

try {
  // Supplement the browser journey with real HTTP refusals, without extracting its credential.
  const unauthenticated = await fetch(historyUrl(transaction, "after=0"));
  assert.equal(unauthenticated.status, 401);
  assert.deepEqual(await unauthenticated.json(),
    { version: 1, error: "UNAUTHENTICATED", action: null });
  const issued = await fetch(`${origin}/dev/v1/stub-token`, { method: "POST" });
  assert.equal(issued.status, 200);
  const headers = { Authorization: `Bearer ${(await issued.json()).accessToken}` };
  const initial = await fetch(historyUrl(transaction, "after=0"), { headers });
  assert.equal(initial.status, 200);
  const first = await initial.json();
  assert.equal(first.coveredThrough, 50);
  assert.equal(Object.hasOwn(first, "nextCursor"), false);
  const foreign = await fetch(historyUrl(foreignTransaction, `after=${first.coveredThrough}`), { headers });
  assert.equal(foreign.status, 404);
  assert.deepEqual(await foreign.json(), { version: 1, error: "NOT_FOUND", action: null });

  const context = await browser.newContext({ serviceWorkers: "block" });
  const outsideRequests = [];
  let interruptNextPage = false;
  await context.route("**/*", (route) => {
    const url = new URL(route.request().url());
    if (url.origin !== origin) {
      outsideRequests.push(url.origin);
      return route.abort();
    }
    if (interruptNextPage && url.searchParams.get("after") === "100") {
      interruptNextPage = false;
      return route.abort();
    }
    return route.continue();
  });

  const page = await context.newPage();
  page.setDefaultTimeout(8_000);
  const paymentPosts = [];
  const historyMethods = [];
  const sockets = [];
  const pageErrors = [];
  page.on("request", (request) => {
    const { pathname } = new URL(request.url());
    if (pathname.endsWith("/authorizations") && request.method() === "POST") {
      paymentPosts.push(pathname);
    }
    if (pathname.endsWith("/events")) historyMethods.push(request.method());
  });
  page.on("websocket", () => sockets.push("opened"));
  page.on("pageerror", (error) => pageErrors.push(error.message));

  const target = page.locator("#history-transaction");
  const read = page.locator("#history-read");
  const next = page.locator("#history-next");
  const status = page.locator("#history-read-status");
  const coverage = page.locator("#history-coverage");
  const rows = page.locator("#history-events li");

  async function readPage(button, expectedStatus, expectedAfter) {
    const [response] = await Promise.all([
      page.waitForResponse((response) => new URL(response.url()).pathname.endsWith("/events")),
      button.click()
    ]);
    assert.equal(response.status(), expectedStatus);
    const query = new URL(response.url()).searchParams;
    assert.deepEqual([...query], [["after", String(expectedAfter)], ["limit", "100"]]);
  }

  await page.goto(base);
  await page.locator("#server-history").waitFor();
  assert.equal(await read.isDisabled(), true);
  await page.locator("#connect-button").click();
  await page.locator("#credential-badge").filter({ hasText: "dev stub credential" }).waitFor();

  await target.fill(transaction);
  await readPage(read, 200, 0);
  await coverage.filter({ hasText: "Covered through 100 of 101. Coverage incomplete." }).waitFor();
  assert.equal(await rows.count(), 100);
  interruptNextPage = true;
  await next.click();
  await status.filter({ hasText: "History read interrupted." }).waitFor();
  assert.equal(await rows.count(), 100);
  await readPage(next, 200, 100);
  await coverage.filter({ hasText: "Covered through 102 of 102." }).waitFor();
  assert.equal(await rows.count(), 102);
  assert.match(await rows.last().textContent(), /^102 · /);
  assert.equal(await next.isDisabled(), true);

  await readPage(read, 200, 0);
  await status.filter({ hasText: "History through head 102 read via HTTP." }).waitFor();
  await coverage.filter({ hasText: "Covered through 100 of 102. Coverage incomplete." }).waitFor();
  await readPage(next, 200, 100);
  await coverage.filter({ hasText: "Expired ranges: 1–1." }).waitFor();
  assert.equal(await next.isDisabled(), true);

  await target.fill(foreignTransaction);
  await readPage(read, 404, 0);
  await status.filter({ hasText: "History read refused (HTTP 404)." }).waitFor();
  assert.equal(await rows.count(), 0);
  await target.fill(transaction);
  await readPage(read, 200, 0);
  await coverage.filter({ hasText: "Covered through 101 of 102. Coverage incomplete." }).waitFor();
  assert.equal(await rows.count(), 100);
  assert.match(await rows.first().textContent(), /^2 · /);
  await page.locator("#forget-button").click();
  assert.equal(await read.isDisabled(), true);
  await page.reload();
  await page.locator("#server-history").waitFor();
  assert.equal(await read.isDisabled(), true);
  assert.equal(await rows.count(), 0);

  assert.deepEqual(historyMethods, Array(7).fill("GET"));
  assert.deepEqual(paymentPosts, []);
  assert.deepEqual(sockets, []);
  assert.deepEqual(outsideRequests, []);
  assert.deepEqual(pageErrors, []);
  console.log("H1 client gap fixture: recovered after sequence 1, discarded position on target or credential change.");
  console.log(`H1 Chromium ${browser.version()}: 7 history GET attempts (1 interrupted), `
    + "0 payment POSTs, WebSockets, external requests or page errors.");
} finally {
  await browser.close();
}
