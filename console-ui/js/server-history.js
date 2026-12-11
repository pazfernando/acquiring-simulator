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
  let cursor = null;
  let snapshot = null;
  let snapshotAfter = 0;
  let coveredThrough = 0;
  let resumeAfter = 0;

  function updateButtons() {
    read.disabled = !credential || Boolean(pending);
    next.disabled = read.disabled || !cursor;
  }

  function reset(message, after = 0) {
    pending?.abort();
    pending = null;
    cursor = null;
    snapshot = null;
    snapshotAfter = after;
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
    reset(token ? "No snapshot loaded." : "Acquire a credential to read history.");
  }

  function targetChanged() {
    const id = target.value.trim();
    if (id === selectedTarget) return;
    selectedTarget = id;
    reset("No snapshot loaded.");
  }

  async function load(continuing) {
    credentialChanged(tokenClient.token());
    targetChanged();
    const id = selectedTarget;
    if (!credential || pending || (continuing && !cursor)) return;
    if (!/^[A-Za-z0-9._:-]{1,64}$/.test(id) || id === "." || id === "..") {
      reset("Enter a synthetic transaction ID.");
      return;
    }
    if (!continuing) reset("Reading snapshot…", resumeAfter);
    const request = new AbortController();
    pending = request;
    updateButtons();

    const query = continuing
      ? `cursor=${encodeURIComponent(cursor)}`
      : `snapshot=new&after=${snapshotAfter}`;
    try {
      const response = await fetch(`${apiBasePath}/console/v1/transactions/${encodeURIComponent(id)}/events?${query}`, {
        method: "GET",
        headers: { Accept: "application/json", Authorization: "Bearer " + credential },
        cache: "no-store",
        credentials: "omit",
        redirect: "error",
        signal: request.signal
      });
      const page = await response.json();
      credentialChanged(tokenClient.token());
      targetChanged();
      if (pending !== request) return;
      if (!response.ok) {
        if (response.status === 401) {
          tokenClient.clear();
          credentialChanged(null);
          return;
        }
        if (response.status === 410) {
          reset("Snapshot no longer available. Read a new snapshot.", coveredThrough);
        } else {
          reset(`History read refused (HTTP ${response.status}).`);
        }
        return;
      }
      const bounds = [page.snapshotHead, page.expiryRevision, page.firstRetainedSequence].join("/");
      if (page.version !== 1 || page.transactionId !== id || (continuing && snapshot !== bounds)) {
        reset("Unexpected history response. Read a new snapshot.");
        return;
      }

      const verifiedThrough = contiguousThrough(page, coveredThrough);
      if (!Number.isSafeInteger(page.snapshotHead) || verifiedThrough > page.snapshotHead
          || verifiedThrough !== page.coveredThrough
          || page.events.some((entry) => entry.sourceSequence > verifiedThrough)) {
        reset("Unexpected history coverage. Read a new snapshot.", coveredThrough);
        return;
      }
      const rows = page.events.map((entry) => {
        const row = document.createElement("li");
        row.textContent = `${entry.sourceSequence} · ${JSON.stringify(entry.event)}`;
        return row;
      });
      const gaps = rangeLabel(page.gapRanges);
      const expired = rangeLabel(page.expiredRanges);
      const complete = page.completeThroughSnapshot === true
        && verifiedThrough === page.snapshotHead && !gaps;
      snapshot = bounds;
      coveredThrough = verifiedThrough;
      cursor = complete || gaps ? null : page.nextCursor;
      resumeAfter = !cursor && !complete ? coveredThrough : 0;
      events.append(...rows);
      status.textContent = `Fixed snapshot ${page.snapshotHead} loaded via HTTP.`;
      const scope = snapshotAfter > 0 ? `Resumed after ${snapshotAfter}. ` : "";
      coverage.textContent = scope + `Covered through ${coveredThrough} of ${page.snapshotHead}. `
        + (complete ? "Coverage accounted for through snapshot." : "Coverage incomplete.")
        + (gaps ? ` Source gaps: ${gaps}.` : "")
        + (expired ? ` Expired ranges: ${expired}.` : "");
    } catch {
      // Keep the last successful page and cursor for an explicit HTTP retry only.
      credentialChanged(tokenClient.token());
      targetChanged();
      if (pending === request) {
        status.textContent = continuing
          ? "History read interrupted. Read the next page again to retry."
          : "History read interrupted. Read a new snapshot to retry.";
      }
    } finally {
      if (pending === request) {
        pending = null;
        updateButtons();
      }
    }
  }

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
