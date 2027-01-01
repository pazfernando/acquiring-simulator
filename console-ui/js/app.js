/*
 * Console entry point.
 *
 * Wires the C1 form, credential client and response renderer to the configured console route.
 * Sign-in does not submit the form. Credentials are used only in memory and never rendered.
 */

import { loadRuntimeConfig, createTokenClient, OIDC_MODE } from "./token/oidc-pkce-client.js";
import { applyDemoContext, fillDefaultReferences, readSubmission } from "./form.js";
import { classifyResponse, isProvisionalAcknowledgement, prettyJson, shortOutcome } from "./render.js";
import { createSessionHistory, localTime } from "./session-history.js";
import { mountServerHistory } from "./server-history.js";
import { mountLiveTrace } from "./live-trace.js";

const SUBMISSION_PATH = "/console/v1/authorizations";
const API_BASE_PATH = "/api";

const history = createSessionHistory();

const ui = {
  badge: document.getElementById("credential-badge"),
  detail: document.getElementById("credential-detail"),
  connect: document.getElementById("connect-button"),
  forget: document.getElementById("forget-button"),
  form: document.getElementById("authorization-form"),
  formError: document.getElementById("form-error"),
  submit: document.getElementById("submit-button"),
  globalNotice: document.getElementById("global-notice"),
  resultEmpty: document.getElementById("result-empty"),
  resultPanel: document.getElementById("result-panel"),
  resultBadge: document.getElementById("result-badge"),
  resultSummary: document.getElementById("result-summary"),
  resultNotice: document.getElementById("result-notice"),
  resultJson: document.getElementById("result-json"),
  resultMeta: document.getElementById("result-meta"),
  historyEmpty: document.getElementById("history-empty"),
  historyWrap: document.getElementById("history-wrap"),
  historyBody: document.getElementById("history-body"),
  clearHistory: document.getElementById("clear-history-button")
};

let tokenClient = null;
let serverHistory = null;
let liveTrace = null;
let httpCredential = null;
let loginGeneration = 0;
let pendingPurchase = null;
let interruptedReference = null;

start().catch((error) => {
  showGlobal("error", "The console could not start: " + messageOf(error));
});

async function start() {
  const config = await loadRuntimeConfig();
  const apiBasePath = config.mode === OIDC_MODE ? API_BASE_PATH : "";
  if (config.mode === OIDC_MODE && config.apiBaseUrl !== API_BASE_PATH) {
    throw new Error("OIDC runtime configuration requires apiBaseUrl to be /api");
  }
  const submissionPath = apiBasePath + SUBMISSION_PATH;
  tokenClient = createTokenClient(config, (message) => {
    updateCredentialState();
    showGlobal("info", message + (interruptedReference === null ? ""
      : " Purchase outcome unknown. Check authorized history; do not resubmit."));
  });
  if (config.history?.mode === "http-only" && config.history.serverReadImplemented === true) {
    serverHistory = mountServerHistory(tokenClient, apiBasePath);
    if (config.mode === OIDC_MODE && config.liveTraceImplemented === true) {
      liveTrace = mountLiveTrace(config, tokenClient);
    }
  }

  applyDemoContext(ui.form, config.demoContext);
  fillDefaultReferences(ui.form);

  if (config.mode === OIDC_MODE) {
    window.addEventListener("pagehide", updateCredentialState);
    ui.form.addEventListener("input", () => {
      if (interruptedReference !== null && pendingPurchase === null) {
        ui.submit.disabled = ui.form.elements.namedItem("paymentRef").value.trim() === interruptedReference;
      }
    });
    document.getElementById("session-title").textContent = "1. Demo sign-in";
    document.getElementById("credential-label").textContent = "memory only";
    document.getElementById("credential-description").textContent =
      "Sign in through the issuer in a separate window. Sign-in never submits a purchase.";
    ui.connect.textContent = "Sign in";
    ui.forget.textContent = "Sign out";
  } else {
    document.getElementById("dev-banner").hidden = false;
  }
  ui.connect.addEventListener("click", acquireCredential);
  ui.observation = document.getElementById("observation-button");
  ui.observation.addEventListener("click", () => tokenClient.startObservation());
  ui.forget.addEventListener("click", () => {
    if (tokenClient.mode === OIDC_MODE) {
      tokenClient.logout();
      return;
    }
    tokenClient.clear();
    updateCredentialState();
    showGlobal("info", "The in-memory credential was discarded.");
  });
  ui.form.addEventListener("submit", (event) => {
    event.preventDefault();
    submitAuthorization(submissionPath);
  });
  ui.clearHistory.addEventListener("click", () => {
    history.clear();
    renderHistory();
  });

  updateCredentialState();
  renderHistory();
  window.setInterval(updateCredentialState, 1000);
}

async function acquireCredential() {
  hideFormError();
  if (tokenClient.mode === OIDC_MODE) {
    tokenClient.start();
    return;
  }
  ui.connect.disabled = true;
  try {
    await tokenClient.start();
    updateCredentialState();
    showGlobal("ok", "Dev stub credential acquired. It is unsigned and proves nothing.");
  } catch (error) {
    updateCredentialState();
    showGlobal("error", "The dev stub token endpoint refused: " + messageOf(error));
  } finally {
    ui.connect.disabled = false;
  }
}

async function submitAuthorization(submissionPath) {
  if (ui.submit.disabled) return;
  hideFormError();

  if (!ui.form.checkValidity()) {
    ui.form.reportValidity();
    return;
  }

  const token = tokenClient ? tokenClient.token() : null;
  if (!token) {
    showFormError(tokenClient.mode === OIDC_MODE ? "Sign in before submitting an authorization."
      : "Acquire the dev stub credential first; without it the route refuses with 401.");
    return;
  }

  let submission;
  try {
    submission = readSubmission(ui.form);
  } catch (error) {
    showFormError(messageOf(error));
    return;
  }

  const hosted = tokenClient.mode === OIDC_MODE;
  const generation = loginGeneration;
  const deadline = tokenClient.expiresAtMillis();
  const current = () => !hosted || (tokenClient.token() === token
    && generation === loginGeneration && Date.now() < deadline);
  if (!current() || submission.paymentRef === interruptedReference) return;
  pendingPurchase = submission.paymentRef;
  ui.submit.disabled = true;
  let status = 0;
  let body = null;
  let transportError = null;

  try {
    const response = await fetch(submissionPath, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Accept: "application/json",
        Authorization: "Bearer " + token
      },
      body: JSON.stringify(submission),
      credentials: "omit",
      cache: "no-store",
      redirect: "error"
    });
    if (!current()) return;
    status = response.status;
    if (hosted && (status === 401 || status === 403)) {
      // Clear while the reference is still pending, even if the body never arrives.
      tokenClient.clear();
      return;
    }
    const text = await response.text();
    if (text !== "") {
      try {
        body = JSON.parse(text);
      } catch (parseFailure) {
        body = text;
      }
    }
  } catch (error) {
    transportError = messageOf(error);
  }

  if (!current()) return;
  pendingPurchase = null;
  ui.submit.disabled = false;
  if (transportError !== null) {
    showGlobal("error", "Network failure: " + transportError + ". Nothing can be concluded.");
  } else {
    const authorization = authorizationDisplay(body);
    renderResult(status, body, authorization);
    history.add({
      paymentRef: submission.paymentRef,
      status,
      outcome: shortOutcome(status, body),
      reference: authorization.value
    });
    renderHistory();
  }

  if (!hosted && (status === 401 || status === 403) && tokenClient.token() === token) {
    tokenClient.clear();
    updateCredentialState();
    showGlobal(
      "error",
      "The route refused the credential (HTTP " + status + "). The in-memory token was discarded. "
        + "Acquire a new dev stub credential to continue."
    );
  }
}

function authorizationDisplay(body) {
  if (isProvisionalAcknowledgement(body)) {
    const reference = body.authorizationReference;
    return {
      label: "Provisional authorization reference",
      value: typeof reference === "string" && reference.trim() ? reference : "—"
    };
  }
  const id = body?.contractVersion === "1" ? body.authorizationId : null;
  return {
    label: "Authorization ID",
    value: typeof id === "string" && /^[A-Za-z0-9._:-]{1,128}$/.test(id) ? id : "—"
  };
}

function renderResult(status, body, authorization) {
  const view = classifyResponse(status, body, null);

  ui.resultEmpty.hidden = true;
  ui.resultPanel.hidden = false;

  ui.resultBadge.textContent = view.badge;
  ui.resultBadge.className = "badge " + badgeClass(view.tone);

  ui.resultSummary.textContent = view.headline;
  ui.resultJson.textContent = prettyJson(body) || "(empty body)";

  if (view.provisional) {
    ui.resultNotice.hidden = false;
    ui.resultNotice.className = "notice notice-warn";
    ui.resultNotice.textContent =
      "This is the provisional acknowledgement {authorizationReference, correlationId, outcome}, "
      + "not the closed C3 envelope. The service does not yet expose the committed business "
      + "version, identifiers or rejection reason this screen would need to render C3.";
  } else {
    ui.resultNotice.hidden = true;
    ui.resultNotice.textContent = "";
  }

  const fields = [
    ["HTTP status", String(status)],
    ["Outcome", body && typeof body === "object" && body.outcome ? body.outcome : "—"],
    [authorization.label, authorization.value],
    ["Correlation ID",
      body && typeof body === "object" && body.correlationId ? body.correlationId : "—"]
  ];
  const nodes = fields.map(([term, value]) => {
    const wrapper = document.createElement("div");
    const dt = document.createElement("dt");
    dt.textContent = term;
    const dd = document.createElement("dd");
    dd.textContent = value;
    wrapper.append(dt, dd);
    return wrapper;
  });
  ui.resultMeta.replaceChildren(...nodes);
}

function renderHistory() {
  const entries = history.entries();
  const empty = entries.length === 0;

  ui.historyEmpty.hidden = !empty;
  ui.historyWrap.hidden = empty;
  ui.clearHistory.disabled = empty;

  const rows = entries.map((entry) => {
    const row = document.createElement("tr");

    const time = document.createElement("td");
    time.textContent = localTime(entry.at);

    const payment = document.createElement("td");
    payment.className = "mono";
    payment.textContent = entry.paymentRef;

    const status = document.createElement("td");
    status.textContent = String(entry.status);

    const outcome = document.createElement("td");
    outcome.textContent = entry.outcome;

    const reference = document.createElement("td");
    reference.className = "mono";
    reference.textContent = entry.reference || "—";

    row.append(time, payment, status, outcome, reference);
    return row;
  });
  ui.historyBody.replaceChildren(...rows);
}

function updateCredentialState() {
  if (!tokenClient) return;
  const token = tokenClient.token();
  if (tokenClient.mode === OIDC_MODE && token !== httpCredential) {
    httpCredential = token;
    loginGeneration++;
    history.clear();
    renderHistory();
    hideFormError();
    ui.resultEmpty.hidden = true;
    ui.resultPanel.hidden = true;
    ui.resultMeta.replaceChildren();
    for (const field of [ui.resultBadge, ui.resultSummary, ui.resultNotice, ui.resultJson]) {
      field.textContent = "";
    }
    if (pendingPurchase !== null) {
      // Preserve the original reference for recovery. A late completion cannot unlock a resend.
      interruptedReference = pendingPurchase;
      pendingPurchase = null;
      ui.submit.disabled = true;
    }
  }
  serverHistory?.credentialChanged(token);
  liveTrace?.credentialChanged();
  const oidc = tokenClient.mode === OIDC_MODE;
  const pending = oidc && tokenClient.pending();
  if (oidc) {
    ui.connect.disabled = pending || Boolean(token);
    const observation = tokenClient.observationStatus();
    ui.observation.hidden = observation !== "interactive" && observation !== "retry";
    ui.observation.textContent = observation === "interactive" ? "Sign in for observation" : "Retry observation";
  }

  if (token) {
    const expiresAt = tokenClient.expiresAtMillis();
    ui.badge.textContent = oidc ? "Signed in · memory only" : "dev stub credential · memory only";
    ui.badge.className = "badge badge-ok";
    ui.detail.textContent = expiresAt
      ? "Held in memory; expires at " + new Date(expiresAt).toLocaleTimeString() + "."
      : "Held in memory.";
    ui.forget.disabled = false;
  } else {
    ui.badge.textContent = "No credential";
    ui.badge.className = "badge badge-neutral";
    ui.detail.textContent = "Not acquired.";
    ui.forget.disabled = !pending;
  }
}

function showFormError(message) {
  ui.formError.textContent = message;
  ui.formError.hidden = false;
}

function hideFormError() {
  ui.formError.hidden = true;
  ui.formError.textContent = "";
}

function showGlobal(tone, message) {
  ui.globalNotice.hidden = false;
  ui.globalNotice.className = "notice " + noticeClass(tone);
  ui.globalNotice.textContent = message;
}

function noticeClass(tone) {
  switch (tone) {
    case "ok": return "notice-ok";
    case "error": return "notice-danger";
    case "warn": return "notice-warn";
    default: return "notice-info";
  }
}

function badgeClass(tone) {
  switch (tone) {
    case "ok": return "badge-ok";
    case "warn": return "badge-warn";
    case "danger": return "badge-danger";
    default: return "badge-neutral";
  }
}

function messageOf(error) {
  return error && error.message ? error.message : String(error);
}
