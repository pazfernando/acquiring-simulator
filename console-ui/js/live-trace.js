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
    if (!/^[A-Za-z0-9._:-]{1,64}$/.test(transactionId)) {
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
    const seen = new Set();
    const context = { acquirerRef, merchantRef };
    current.addEventListener("open", () => current.send(JSON.stringify({ action: "ready" })));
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
      if (frame.action === "ready" && !epoch && typeof frame.connectionEpoch === "string") {
        epoch = frame.connectionEpoch;
        current.send(JSON.stringify({ version: 1, action: "subscribe", requestId, subscriptionId,
          connectionEpoch: epoch, transactionId, environmentId: config.environment, context }));
        return;
      }
      if (!epoch || frame.connectionEpoch !== epoch || frame.requestId !== requestId
          || frame.subscriptionId !== subscriptionId || frame.transactionId !== transactionId
          || frame.context?.acquirerRef !== acquirerRef || frame.context?.merchantRef !== merchantRef) return;
      if (frame.action === "subscribed" && !generation && Number.isSafeInteger(frame.generation)
          && frame.generation > 0) {
        generation = frame.generation;
        status.textContent = "Live trace subscribed.";
      } else if (frame.action === "event" && generation && generation === frame.generation
          && frame.authority === "RECORDED_EVENT" && Number.isSafeInteger(frame.sourceSequence)
          && frame.sourceSequence > 0 && !seen.has(frame.sourceSequence) && seen.size < 1000
          && frame.record?.transactionId === transactionId
          && typeof frame.record.operationId === "string"
          && /^[A-Za-z0-9._:-]{1,128}$/.test(frame.record.operationId)) {
        seen.add(frame.sourceSequence);
        const row = document.createElement("li");
        row.textContent = `${frame.sourceSequence} · ${transactionId} · ${frame.record.operationId}`;
        events.append(row);
      }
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
