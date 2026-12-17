// Server history uses explicit HTTP reads, independent of submission and live observation.
export function mountServerHistory(tokenClient, apiBasePath = "") {
  const panel = document.getElementById("server-history");
  const target = document.getElementById("history-transaction");
  const read = document.getElementById("history-read");
  const next = document.getElementById("history-next");
  const status = document.getElementById("history-read-status");
  const coverage = document.getElementById("history-coverage");
  const events = document.getElementById("history-events");

  let credential = null;
  let selectedTarget = target.value.trim();
  let pending = null;
  let more = false;
  let bytes = 0;
  let scopeKey = null;
  const seen = new Map();
  const sequences = new Map();
  let initialAfter = 0;
  let coveredThrough = 0;
  let resumeAfter = 0;

  function updateButtons() {
    read.disabled = !credential || Boolean(pending);
    next.disabled = read.disabled || !more;
  }

  function reset(message, after = 0) {
    pending?.abort();
    pending = null;
    more = false;
    bytes = 0;
    scopeKey = null;
    seen.clear();
    sequences.clear();
    initialAfter = after;
    coveredThrough = after;
    resumeAfter = after;
    status.textContent = message;
    coverage.textContent = "";
    events.replaceChildren();
    updateButtons();
  }

  function credentialChanged(token) {
    if (token === credential) return;
    credential = token;
    reset(token ? "No history loaded." : "Acquire a credential to read history.");
  }

  function targetChanged() {
    const id = target.value.trim();
    if (id === selectedTarget) return;
    selectedTarget = id;
    reset("No history loaded.");
  }

  async function load(continuing) {
    credentialChanged(tokenClient.token());
    targetChanged();
    const id = selectedTarget;
    if (!credential || pending || (continuing && !more)) return;
    if (!/^[A-Za-z0-9._:-]{1,64}$/.test(id) || id === "." || id === "..") {
      reset("Enter a synthetic transaction ID.");
      return;
    }
    const after = continuing ? coveredThrough : resumeAfter;
    if (after > 0 && tokenClient.expiresAtMillis?.() - Date.now() <= 5000) {
      status.textContent = "Last observed history. Sign in again before reading another page.";
      return;
    }
    if (!continuing) reset("Reading history…", resumeAfter);
    const request = new AbortController();
    pending = request;
    updateButtons();

    const limit = after === 0 && document.getElementById("history-first-limit")?.value === "1" ? 1 : 100;
    const query = `after=${after}&limit=${limit}`;
    try {
      const response = await fetch(`${apiBasePath}/console/v1/transactions/${encodeURIComponent(id)}/events?${query}`, {
        method: "GET",
        headers: { Accept: "application/json", Authorization: "Bearer " + credential },
        cache: "no-store",
        credentials: "omit",
        redirect: "error",
        signal: request.signal
      });
      const page = response.ok ? await response.json() : null;
      credentialChanged(tokenClient.token());
      targetChanged();
      if (pending !== request) return;
      if (!response.ok) {
        if (response.status === 401 || response.status === 403) {
          tokenClient.clear();
          credentialChanged(null);
          status.textContent = `History read refused (HTTP ${response.status}).`;
          return;
        }
        if (response.status === 410) {
          reset("Retention changed. Read history again.", coveredThrough);
        } else if (response.status >= 500) {
          status.textContent = "History unavailable. Last observed data only; retry explicitly.";
        } else {
          reset(`History read refused (HTTP ${response.status}).`);
        }
        return;
      }
      if (page?.version !== 1 || page.transactionId !== id || !Array.isArray(page.events)
          || page.events.length > limit || !Number.isSafeInteger(page.snapshotHead)
          || !Array.isArray(page.gapRanges) || !Array.isArray(page.expiredRanges)
          || ![...page.expiredRanges, ...page.gapRanges].every((range) =>
            Array.isArray(range) && range.length === 2 && range.every(Number.isSafeInteger)
            && range[0] > 0 && range[1] >= range[0] && range[1] <= page.snapshotHead)) {
        reset("Unexpected history response. Read history again.");
        return;
      }
      const verifiedThrough = contiguousThrough(page, after);
      const size = new TextEncoder().encode(JSON.stringify(page)).length;
      if (verifiedThrough > page.snapshotHead || verifiedThrough !== page.coveredThrough
          || size > 256 * 1024 || page.events.some(({ sourceSequence: n }, i) =>
            !Number.isSafeInteger(n) || n > verifiedThrough || n < 1
            || (i && n < page.events[i - 1].sourceSequence)
            || page.expiredRanges.some(([a, b]) => a <= n && n <= b))) {
        reset("Unexpected history coverage. Read history again.");
        return;
      }
      if (bytes + size > 1024 * 1024 || sequences.size + page.events.length > 1000) {
        more = false;
        resumeAfter = after;
        status.textContent = "Partial coverage. Read history again to resync.";
        return;
      }
      for (const [n, observation] of sequences) {
        if (page.expiredRanges.some(([a, b]) => a <= n && n <= b)) observation.row.remove();
      }
      const rows = [];
      for (const entry of page.events) {
        const { sourceSequence: n, event, eventSha256: hash } = entry;
        const key = JSON.stringify([event.producerId, event.eventId]);
        const scope = JSON.stringify([event.acquirerRef, event.merchantRef]);
        if (event.transactionId !== id || !event.producerId || !event.eventId || !hash
            || (scopeKey && scopeKey !== scope)) {
          reset("History context changed. Read history again.");
          return;
        }
        scopeKey = scope;
        if (sequences.has(n) || seen.has(key) || n <= after) {
          if (sequences.get(n)?.hash === hash && seen.get(key) === n) continue;
          more = false;
          resumeAfter = 0;
          coverage.textContent = `Coverage incomplete. Integrity gap at ${n}.`;
          status.textContent = "Last observed history. Read again to resync.";
          return;
        }
        const row = document.createElement("li");
        sequences.set(n, { hash, row });
        seen.set(key, n);
        row.textContent = `${n} · ${JSON.stringify(event)}`;
        rows.push(row);
      }
      bytes += size;
      const gaps = rangeLabel(page.gapRanges);
      const expired = rangeLabel(page.expiredRanges);
      const complete = page.completeThroughSnapshot === true
        && verifiedThrough === page.snapshotHead && !gaps;
      coveredThrough = verifiedThrough;
      more = !gaps && verifiedThrough > after && verifiedThrough < page.snapshotHead;
      resumeAfter = !more && !complete ? coveredThrough : 0;
      events.append(...rows);
      status.textContent = `History through head ${page.snapshotHead} read via HTTP.`;
      const scope = initialAfter > 0 ? `Resumed after ${initialAfter}. ` : "";
      coverage.textContent = scope + `Covered through ${coveredThrough} of ${page.snapshotHead}. `
        + (complete ? "Requested interval covered." : "Coverage incomplete.")
        + (gaps ? ` Source gaps: ${gaps}.` : "")
        + (expired ? ` Expired ranges: ${expired}.` : "");
    } catch {
      // Keep the last successful page and position for an explicit HTTP retry only.
      credentialChanged(tokenClient.token());
      targetChanged();
      if (pending === request) {
        status.textContent = continuing
          ? "History read interrupted. Last observed data only. Read the next page again to retry."
          : "History read interrupted. Read history again to retry.";
      }
    } finally {
      if (pending === request) {
        pending = null;
        updateButtons();
      }
    }
  }

  globalThis.addEventListener?.("pagehide", () => credentialChanged(null));
  target.addEventListener("input", targetChanged);
  read.addEventListener("click", () => load(false));
  next.addEventListener("click", () => load(true));
  panel.hidden = false;
  updateButtons();
  return { credentialChanged };
}

function contiguousThrough(page, after) {
  const firstGap = page.gapRanges.reduce((first, [start]) => Math.min(first, start), Infinity);
  const ranges = [...page.expiredRanges,
    ...page.events.map(({ sourceSequence }) => [sourceSequence, sourceSequence])]
    .sort(([left], [right]) => left - right);
  let through = after;
  for (const [start, end] of ranges) {
    if (start > through + 1 || start >= firstGap) break;
    through = Math.max(through, Math.min(end, firstGap - 1));
  }
  return through;
}

function rangeLabel(ranges) {
  return ranges.map(([start, end]) => `${start}–${end}`).join(", ");
}
