// Offline Chromium regressions. Every request is fulfilled in memory or refused.
import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { readFileSync } from "node:fs";

const { chromium } = createRequire(import.meta.url)(process.env.PLAYWRIGHT_MODULE);
const browser = await chromium.launch({ args: ["--disable-background-networking", "--no-proxy-server"] });
const context = { acquirerRef: "A", merchantRef: "M", terminalRef: "T" };
const tx = { transactionId: "TX" };
const errors = [];
const reads = [];
let gap = false;
let head = 1001;

function history(after, limit) {
  const events = [];
  for (let n = after + 1; !gap && n <= Math.min(head, after + limit); n++) {
    events.push({ sourceSequence: n, eventSha256: String(n).padStart(64, "0"),
      event: { ...tx, ...context, producerId: "P", eventId: `E${n}`, operationId: `OP${n}` } });
  }
  const coveredThrough = gap ? 2 : events.at(-1)?.sourceSequence ?? after;
  return { ...tx, version: 1, events, snapshotHead: gap ? 3 : head, coveredThrough,
    expiryRevision: 0, firstRetainedSequence: gap ? 3 : 1, retentionTruncated: gap,
    gapRanges: gap ? [[3, 3]] : [], expiredRanges: gap ? [[1, 2]] : [],
    completeThroughSnapshot: !gap && coveredThrough === head };
}

async function fixture(presenter) {
  const page = await browser.newPage();
  page.setDefaultTimeout(8000);
  page.on("pageerror", error => errors.push(error.message));
  const expiry = Date.now() + 900000;
  await page.route("**/*", route => {
    const req = route.request();
    const { origin, pathname, search } = new URL(req.url());
    if (origin !== "https://fixture.invalid" || req.method() !== "GET") {
      errors.push("unexpected request");
      return route.abort();
    }
    if (pathname === "/console/v1/transactions/TX/events" || pathname === "/api/console/v1/transactions/TX/events") {
      const match = /^\?after=(\d+)&limit=(1|100)$/.exec(search);
      const after = Number(match?.[1]);
      const limit = Number(match?.[2]);
      if (limit !== (shortFirst && after === 0 ? 1 : 100)) errors.push("unexpected page size");
      reads.push(after);
      return route.fulfill({ json: history(after, limit) });
    }
    if (pathname === "/presenter/v1/session") return route.fulfill({ json: {
      context, identityMode: "fixture", environmentId: "test", expiresAt: new Date(expiry).toISOString()
    } });
    if (pathname === "/console/v1/transactions") return route.fulfill({ json: { transactions: [tx] } });
    if (pathname === "/console/v1/transactions/TX") return route.fulfill({ json: tx });
    if (presenter && ["/", "/app.js", "/app.css"].includes(pathname)) {
      return route.fulfill({ path: "src/main/resources/presenter" + (pathname === "/" ? "/index.html" : pathname) });
    }
    if (pathname === "/") return route.fulfill({ contentType: "text/html",
      body: readFileSync("console-ui/index.html", "utf8").replace(/<script[^>]*><\/script>/g, "") });
    if (["/js/live-trace.js", "/js/server-history.js"].includes(pathname)) {
      return route.fulfill({ path: "console-ui" + pathname });
    }
    return route.abort();
  });
  await page.routeWebSocket("**/*", socket => socket.close({ code: 1011 }));
  await page.goto("https://fixture.invalid/");
  return { page, expiry };
}

let shortFirst = false;
try {
  const { page, expiry } = await fixture(true);
  await page.locator("#history-refresh").click();
  await page.locator("#history-rows button").click();
  await page.locator("#detail-follow").click();
  const resync = page.locator("#resync-button");
  await resync.click();
  await page.locator("#live-alert").filter({ hasText: "RESYNC_REQUIRED" }).waitFor();
  const firstPass = Array.from({ length: 10 }, (_, i) => i * 100);
  assert.deepEqual(reads, firstPass);
  assert.equal(await page.locator("#timeline li").count(), 1000);
  await page.evaluate(exp => { Date.now = () => exp - 4000; }, expiry);
  await resync.click();
  await page.locator("#live-alert").filter({ hasText: "Inicie sesión" }).waitFor();
  assert.deepEqual(reads, firstPass);
  await page.evaluate(exp => { Date.now = () => exp - 60000; }, expiry);
  await resync.click();
  await page.locator(".timeline-seq").filter({ hasText: "#1001 " }).waitFor();
  assert.deepEqual(reads, [...firstPass, 1000]);
  assert.equal(await page.locator("#live-covered").textContent(), "1001");
  await page.close();
  console.log("Presenter: bounded 1000, pause, explicit after=1000 through 1001");

  const { page: consolePage } = await fixture(false);
  reads.length = 0;
  await consolePage.evaluate(async context => {
    const { mountServerHistory } = await import("/js/server-history.js");
    const { mountLiveTrace } = await import("/js/live-trace.js");
    window.remaining = 60000;
    const client = { token: () => "synthetic", observationToken: () => "observe",
      expiresAtMillis: () => Date.now() + window.remaining };
    document.querySelector("#history-transaction").value = "TX";
    mountServerHistory(client).credentialChanged(client.token());
    window.WebSocket = class extends EventTarget {
      constructor() { super(); window.socket = this; }
      send(message) { this.subscription = JSON.parse(message); }
      close() {}
    };
    mountLiveTrace({ demoContext: context, environment: "test", wsUrl: "wss://fixture.invalid/" }, client);
  }, context);
  const read = consolePage.locator("#history-read");
  const next = consolePage.locator("#history-next");
  const status = consolePage.locator("#history-read-status");
  shortFirst = true;
  head = 2;
  await consolePage.locator("#history-first-limit").selectOption("1");
  await read.click();
  await consolePage.locator("#history-coverage").filter({ hasText: "Covered through 1 of 2" }).waitFor();
  head = 3;
  await next.click();
  await consolePage.locator("#history-coverage").filter({ hasText: "Covered through 3 of 3" }).waitFor();
  assert.equal(await consolePage.locator("#history-events li").count(), 3);
  assert.deepEqual(reads, [0, 1]);
  shortFirst = false;
  await consolePage.locator("#history-first-limit").selectOption("100");
  reads.length = 0;
  head = 1001;
  async function pause() {
    const before = reads.slice();
    await consolePage.evaluate(() => { window.remaining = 4000; });
    await read.click();
    await status.filter({ hasText: "Sign in again" }).waitFor();
    assert.deepEqual(reads, before);
    await consolePage.evaluate(() => { window.remaining = 60000; });
  }
  gap = true;
  await read.click();
  await consolePage.locator("#history-coverage").filter({ hasText: "Covered through 2 of 3" }).waitFor();
  assert.equal(await next.isDisabled(), true);
  await pause();
  gap = false;
  await read.click();
  await status.filter({ hasText: "head 1001" }).waitFor();
  assert.deepEqual(reads, [0, 2]);
  await consolePage.locator("#history-transaction").fill("OTHER");
  await consolePage.locator("#history-transaction").fill("TX");
  reads.length = 0;
  await read.click();
  for (let i = 0; i < 10; i++) await next.click();
  await status.filter({ hasText: "Partial coverage" }).waitFor();
  await pause();
  await read.click();
  await consolePage.locator("#history-coverage").filter({ hasText: "Resumed after 1000" }).waitFor();
  assert.deepEqual(reads, [...firstPass, 1000, 1000]);
  console.log("History: gap and overflow resumes paused, fresh authorized retries at 2 and 1000");

  reads.length = 0;
  head = 2;
  const rows = consolePage.locator("#live-events li");
  const live = consolePage.locator("#live-status");
  async function start() {
    await consolePage.locator("#live-start").click();
    await consolePage.evaluate(() => {
      window.emit = fields => socket.dispatchEvent(new MessageEvent("message", { data: JSON.stringify({
        ...socket.subscription, generation: 1, ...fields
      }) }));
      socket.dispatchEvent(new Event("open"));
      emit({ action: "ready", version: 1, environmentId: "test", connectionEpoch: "epoch" });
      window.ack = () => emit({ action: "subscribed", headSequence: 1, expiryRevision: 0, firstRetainedSequence: 1 });
      window.eventAt = (n, extra = {}) => emit({ action: "event", authority: "RECORDED_EVENT",
        sourceSequence: n, producerId: "P", eventId: `E${n}`, eventSha256: String(n).padStart(64, "0"),
        record: { transactionId: "TX", operationId: `OP${n}` }, ...extra });
    });
  }
  await start();
  await consolePage.evaluate(() => {
    eventAt(1, { generation: 2, eventSha256: "stale" });
    eventAt(1);
    eventAt(1);
    emit({ action: "subscribed", requestId: "wrong", headSequence: 1, expiryRevision: 0, firstRetainedSequence: 1 });
  });
  assert.equal(await rows.count(), 0);
  await consolePage.evaluate(() => { ack(); eventAt(2); ack(); eventAt(1); eventAt(2); eventAt(3, { generation: 2 }); });
  const expected = ["1 · TX · OP1", "2 · TX · OP2"];
  assert.deepEqual(await rows.allTextContents(), expected);
  assert.deepEqual(reads, []);
  await consolePage.evaluate(() => eventAt(1, { eventSha256: "conflict" }));
  assert.match(await live.textContent(), /integrity gap/);
  await start();
  await consolePage.evaluate(() => { eventAt(2); ack(); });
  await rows.nth(1).waitFor();
  assert.deepEqual(await rows.allTextContents(), expected);
  assert.deepEqual(reads, [0]);
  gap = true;
  await start();
  await consolePage.evaluate(() => { ack(); eventAt(2); });
  assert.match(await live.textContent(), /Partial/);
  assert.equal(await rows.count(), 0);
  await consolePage.evaluate(() => { eventAt(1); eventAt(2); });
  assert.deepEqual(await rows.allTextContents(), expected);
  await start();
  await consolePage.evaluate(() => {
    window.remaining = 4000;
    eventAt(1);
    ack();
    eventAt(3);
  });
  assert.match(await live.textContent(), /Partial/);
  assert.deepEqual(await rows.allTextContents(), expected.slice(0, 1));
  assert.deepEqual(reads, [0, 0]);
  await start();
  await consolePage.evaluate(() => {
    for (let n = 1; n <= 1001; n++) eventAt(n);
    ack();
  });
  assert.match(await live.textContent(), /Partial/);
  assert.equal(await rows.count(), 0);
  assert.deepEqual(errors, []);
  console.log("Live: pre-ACK, wrong tuple/generation, duplicate, conflict, missing 1, HTTP recovery and late 1");
} finally {
  await browser.close();
}
