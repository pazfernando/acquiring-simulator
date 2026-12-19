// Live frames are observation only. HTTP history and purchase are separate entry points.
export function mountLiveTrace(config, tokenClient) {
  const url = new URL(config.wsUrl);
  if (url.protocol !== "wss:" || url.username || url.password || url.search || url.hash) {
    throw new Error("Invalid live trace endpoint");
  }
  const panel = document.getElementById("live-trace");
  const target = document.getElementById("history-transaction");
  const start = document.getElementById("live-start");
  const stop = document.getElementById("live-stop");
  const status = document.getElementById("live-status");
  const events = document.getElementById("live-events");
  const { acquirerRef, merchantRef } = config.demoContext;
  let socket;
  let credential;

  function close(message) {
    const previous = socket;
    socket = undefined;
    previous?.close();
    stop.disabled = true;
    status.textContent = message;
    events.replaceChildren();
  }

  function credentialChanged() {
    const next = tokenClient.observationToken();
    if (next !== credential) {
      close("Live trace disconnected.");
      credential = next;
    }
    start.disabled = !credential;
  }

  start.addEventListener("click", () => {
    credentialChanged();
    if (!credential) return;
    const transactionId = target.value.trim();
    if (!/^[A-Za-z0-9._:-]{1,64}$/.test(transactionId) || transactionId === "." || transactionId === "..") {
      close("Enter a synthetic transaction ID to observe.");
      return;
    }
    close("Connecting to live trace…");
    const current = new WebSocket(url, ["bearer", credential]);
    socket = current;
    stop.disabled = false;
    const requestId = crypto.randomUUID();
    const subscriptionId = crypto.randomUUID();
    let epoch;
    let generation;
    const pending = [];
    const seen = new Map();
    const identities = new Set();
    let bytes = 0;
    let through = 0;
    let head = 0;
    let recoveryAfter = -1;
    let recovering = false;
    const context = { acquirerRef, merchantRef };

    function accept(frame, size) {
      const n = frame.sourceSequence;
      const key = JSON.stringify([frame.producerId, frame.eventId]);
      const identity = JSON.stringify([key, frame.eventSha256]);
      if (seen.has(n)) {
        if (seen.get(n).identity !== identity) close("Live integrity gap. Resync over HTTP.");
        return;
      }
      if (identities.has(key)) {
        close("Live integrity gap. Resync over HTTP.");
        return;
      }
      if (seen.size >= 1000 || bytes + size > 1024 * 1024) {
        close("Partial live coverage. Resync over HTTP.");
        return;
      }
      bytes += size;
      head = Math.max(head, n);
      identities.add(key);
      seen.set(n, { identity, operation: frame.record.operationId });
    }

    function render() {
      if (socket !== current) return;
      while (seen.has(through + 1)) {
        const row = document.createElement("li");
        through++;
        row.textContent = `${through} · ${transactionId} · ${seen.get(through).operation}`;
        events.append(row);
      }
      status.textContent = through < head
        ? "Partial live coverage. Read retained history over HTTP."
        : "Live trace subscribed.";
    }

    // One bounded source read per observed hole. Further recovery is explicit, never polling.
    async function recover() {
      const token = tokenClient.token?.();
      if (!token || recovering || recoveryAfter === through || socket !== current || through >= head
          || (through > 0 && tokenClient.expiresAtMillis?.() - Date.now() <= 5000)) return;
      const after = through;
      recoveryAfter = after;
      recovering = true;
      try {
        const path = `/api/console/v1/transactions/${encodeURIComponent(transactionId)}/events`;
        const response = await fetch(`${path}?after=${after}&limit=100`, {
          headers: { Authorization: "Bearer " + token, Accept: "application/json" },
          cache: "no-store", credentials: "omit", redirect: "error"
        });
        const page = response.ok ? await response.json() : null;
        credentialChanged();
        if (socket !== current || token !== tokenClient.token() || target.value.trim() !== transactionId) return;
        if (response.status === 401 || response.status === 403) {
          tokenClient.clear();
          credentialChanged();
          close("History access refused.");
          return;
        }
        if (page?.version !== 1 || page.transactionId !== transactionId || !Array.isArray(page.events)
            || page.events.length > 100 || !Number.isSafeInteger(page.coveredThrough)
            || page.coveredThrough < after || !Array.isArray(page.gapRanges)
            || page.gapRanges.some(([start]) => start <= page.coveredThrough)
            || !Number.isSafeInteger(page.snapshotHead) || page.coveredThrough > page.snapshotHead) return;
        head = Math.max(head, page.snapshotHead);
        let expected = after;
        for (const entry of page.events) {
          const record = entry.event;
          if (socket !== current || entry.sourceSequence !== ++expected || expected > page.coveredThrough
              || record?.transactionId !== transactionId || record.acquirerRef !== acquirerRef
              || record.merchantRef !== merchantRef || !record.producerId || !record.eventId
              || !entry.eventSha256 || typeof record.operationId !== "string"
              || !/^[A-Za-z0-9._:-]{1,128}$/.test(record.operationId)) break;
          accept({ ...entry, record, producerId: record.producerId, eventId: record.eventId },
            new TextEncoder().encode(JSON.stringify(entry)).length);
        }
        render();
      } catch {
        // Leave the incomplete-coverage notice and independent HTTP controls available.
      } finally {
        recovering = false;
      }
    }
    current.addEventListener("open", () => {
      credentialChanged();
      if (socket === current) current.send(JSON.stringify({ action: "ready" }));
    });
    current.addEventListener("message", ({ data }) => {
      credentialChanged();
      if (socket !== current || typeof data !== "string" || data.length > 4096) return;
      let frame;
      try {
        frame = JSON.parse(data);
      } catch {
        return;
      }
      if (frame?.version !== 1 || frame.environmentId !== config.environment) return;
      if (frame.action === "ready" && !epoch && typeof frame.connectionEpoch === "string" && frame.connectionEpoch) {
        epoch = frame.connectionEpoch;
        current.send(JSON.stringify({ version: 1, action: "subscribe", requestId, subscriptionId,
          connectionEpoch: epoch, transactionId, environmentId: config.environment, context }));
        return;
      }
      if (!epoch || frame.connectionEpoch !== epoch || frame.requestId !== requestId
          || frame.subscriptionId !== subscriptionId || frame.transactionId !== transactionId
          || frame.context?.acquirerRef !== acquirerRef || frame.context?.merchantRef !== merchantRef) return;
      if (frame.action === "subscribed" && !generation && Number.isSafeInteger(frame.generation)
          && frame.generation > 0 && Number.isSafeInteger(frame.headSequence) && frame.headSequence >= 0
          && Number.isSafeInteger(frame.expiryRevision) && frame.expiryRevision >= 0
          && Number.isSafeInteger(frame.firstRetainedSequence) && frame.firstRetainedSequence >= 1) {
        generation = frame.generation;
        head = frame.headSequence;
        bytes = 0;
        for (const item of pending) {
          if (socket !== current) return;
          if (item.frame.generation === generation) accept(item.frame, item.size);
        }
        pending.length = 0;
      } else if (frame.action === "event" && Number.isSafeInteger(frame.generation) && frame.generation > 0
          && (!generation || generation === frame.generation)
          && frame.producerId && frame.eventId && frame.eventSha256
          && frame.authority === "RECORDED_EVENT" && Number.isSafeInteger(frame.sourceSequence)
          && frame.sourceSequence > 0
          && frame.record?.transactionId === transactionId
          && typeof frame.record.operationId === "string"
          && /^[A-Za-z0-9._:-]{1,128}$/.test(frame.record.operationId)) {
        const size = new TextEncoder().encode(data).length;
        if (size > 4096) return;
        if (!generation) {
          bytes += size;
          if (pending.length >= 1000 || bytes > 1024 * 1024) close("Partial live coverage. Resync over HTTP.");
          else pending.push({ frame, size });
          return;
        }
        if (seen.has(frame.sourceSequence)) return accept(frame, size);
        accept(frame, size);
      } else return;
      render();
      if (through < head) void recover();
    });
    const unavailable = () => {
      if (socket === current) close("Live trace unavailable. Read retained history over HTTP.");
    };
    current.addEventListener("close", unavailable);
    current.addEventListener("error", unavailable);
  });
  stop.addEventListener("click", () => close("Live trace disconnected. Read retained history over HTTP."));
  target.addEventListener("input", () => {
    if (socket) close("Live target changed. Subscribe again.");
  });
  window.addEventListener("pagehide", () => close("Live trace disconnected."));
  panel.hidden = false;
  credentialChanged();
  return { credentialChanged };
}
