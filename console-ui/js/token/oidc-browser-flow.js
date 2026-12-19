import { CALLBACK_PATH, isCallbackMessage } from "./oidc-callback.js";
import { discoverIssuer, exchangeCode } from "./oidc-issuer.js";

const DEADLINE_MS = 120_000;
const HTTP_SCOPE = "console.demo";
const WS_SCOPE = "ws.observe";

function randomValue(bytes) {
  return base64url(crypto.getRandomValues(new Uint8Array(bytes)));
}

function base64url(bytes) {
  return btoa(String.fromCharCode(...bytes)).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

export function createOidcBrowserFlow(runtimeConfig, notify) {
  const config = { ...runtimeConfig };
  const origin = window.location.origin;
  const issuer = new URL(config.issuer);
  if (issuer.protocol !== "https:" || issuer.username || issuer.password || issuer.search
      || issuer.hash || issuer.href !== config.issuer || issuer.pathname.endsWith("/")
      || window.location.protocol !== "https:" || config.redirectUri !== origin + CALLBACK_PATH
      || config.clientId !== "console-demo" || config.scope !== HTTP_SCOPE
      || typeof config.wsAudience !== "string" || !config.wsAudience.trim()
      || typeof config.demoSubject !== "string" || !config.demoSubject.trim()
      || new Set([config.clientId, config.audience, config.wsAudience]).size !== 3) {
    throw new Error("Authentication unavailable: invalid browser sign-in configuration.");
  }
  const base = config.issuer + "/protocol/openid-connect/";
  const endpoints = {
    authorize: base + "auth", token: base + "token", keys: base + "certs", logout: base + "logout"
  };
  const httpResource = { scope: HTTP_SCOPE, audience: config.audience };
  const wsResource = { scope: WS_SCOPE, audience: config.wsAudience };

  let epoch = 0;
  let pending = null;
  let http = null;
  let ws = null;
  let expiryTimer;
  let observation = "disconnected";

  function retire(flow) {
    pending = null;
    window.removeEventListener("message", receive);
    window.clearInterval(flow.timer);
    flow.controller.abort();
    flow.child.close();
    flow.state = flow.nonce = flow.verifier = null;
  }

  function clear() {
    epoch++;
    window.clearTimeout(expiryTimer);
    http = ws = null;
    observation = "disconnected";
    if (pending) retire(pending);
  }

  function scheduleExpiry() {
    window.clearTimeout(expiryTimer);
    if (!http) return;
    const deadline = Math.min(http.expiresAt, ws?.expiresAt ?? Infinity);
    expiryTimer = window.setTimeout(() => {
      expire();
      scheduleExpiry();
    }, Math.max(0, deadline - Date.now()));
  }

  function expire() {
    const now = Date.now();
    if (http && now >= http.expiresAt) {
      clear();
      notify("Sign-in expired. Sign in again.");
    } else if (ws && now >= ws.expiresAt) {
      ws = null;
      observation = "retry";
      notify("Observation credential expired. Observation is disconnected.");
    }
  }

  function fail(flow, message = "Authentication unavailable. Try again.") {
    if (pending !== flow) return;
    retire(flow);
    if (flow.resource === wsResource) {
      observation = "retry";
      notify(message + " Observation is disconnected.");
    } else {
      notify(message);
    }
  }

  function active(flow) {
    expire();
    if (pending !== flow || flow.epoch !== epoch) return false;
    if (flow.child.closed || Date.now() >= flow.deadline) {
      fail(flow);
      return false;
    }
    return true;
  }

  async function navigate(flow, silent) {
    try {
      const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(flow.verifier));
      await discoverIssuer(config.issuer, endpoints, flow.controller.signal);
      if (!active(flow)) return;
      const query = new URLSearchParams({
        response_type: "code", response_mode: "query", client_id: config.clientId,
        redirect_uri: config.redirectUri, scope: "openid " + flow.resource.scope,
        state: flow.state, nonce: flow.nonce, code_challenge: base64url(new Uint8Array(digest)),
        code_challenge_method: "S256"
      });
      if (silent) query.set("prompt", "none");
      flow.ready = true;
      flow.child.location.replace(endpoints.authorize + "?" + query);
    } catch {
      fail(flow);
    }
  }

  function begin(resource, silent = false) {
    if (pending) return;
    let child;
    try {
      child = window.open("", "_blank", "popup");
    } catch {
      // Treat a browser refusal like a blocked popup.
    }
    if (!child || child.closed) {
      if (resource === wsResource) observation = "retry";
      notify(resource === wsResource
        ? "Authentication unavailable: popup blocked. Observation is disconnected."
        : "Authentication unavailable: popup blocked.");
      return;
    }
    const flow = {
      child, resource, epoch, deadline: Date.now() + DEADLINE_MS, controller: new AbortController(),
      state: randomValue(32), nonce: randomValue(32), verifier: randomValue(32),
      ready: false
    };
    pending = flow;
    if (resource === wsResource) observation = "pending";
    window.addEventListener("message", receive);
    flow.timer = window.setInterval(() => active(flow), 250);
    notify(resource === wsResource ? "Obtaining observation credential…" : "Sign-in in progress…");
    void navigate(flow, silent);
  }

  async function receive(event) {
    const flow = pending;
    if (!flow || event.source !== flow.child || !flow.ready || !active(flow)) return;
    const message = event.data;
    if (event.origin !== origin || !isCallbackMessage(message)
        || message.iss !== config.issuer || message.state !== flow.state) {
      fail(flow);
      return;
    }

    // Consume before any asynchronous work; a duplicate cannot trigger another exchange.
    flow.ready = false;
    flow.state = null;
    window.removeEventListener("message", receive);
    if (message.error) {
      if (message.error === "login_required" && flow.resource === wsResource) {
        retire(flow);
        observation = "interactive";
        notify("Observation is disconnected. Sign in for observation to continue.");
      } else {
        fail(flow);
      }
      return;
    }

    try {
      const credential = await exchangeCode(config, endpoints, flow, message.code);
      if (!active(flow)) return;
      if (credential.unexpectedRefresh) {
        fail(flow, "Authentication unavailable: issuer returned an unexpected refresh token.");
        return;
      }
      if (Date.now() >= credential.expiresAt) {
        fail(flow);
        return;
      }
      retire(flow);
      if (flow.resource === httpResource) {
        http = credential;
        scheduleExpiry();
        begin(wsResource, true);
      } else {
        ws = credential;
        scheduleExpiry();
        observation = "credential-ready";
        notify("Signed in. Observation credential is ready; observation is disconnected.");
      }
    } catch {
      fail(flow);
    }
  }

  window.addEventListener("pagehide", clear);
  window.addEventListener("pageshow", (event) => {
    if (event.persisted) {
      clear();
      notify("Sign in again after restoring this page.");
    }
  });

  return {
    mode: "oidc",
    start() {
      expire();
      if (!pending && !http) begin(httpResource);
    },
    startObservation() {
      expire();
      if (http && (observation === "interactive" || observation === "retry")) {
        begin(wsResource, observation === "retry");
      }
    },
    token() {
      expire();
      return http?.token ?? null;
    },
    observationToken() {
      expire();
      return ws?.token ?? null;
    },
    observationStatus: () => observation,
    expiresAtMillis: () => http?.expiresAt ?? null,
    credentialKind: () => http ? "oidc" : "none",
    pending: () => pending !== null,
    clear() {
      clear();
      notify("Local credentials cleared. Sign in again.");
    },
    logout() {
      clear();
      const query = new URLSearchParams({ client_id: config.clientId });
      try {
        const child = window.open("", "_blank", "popup");
        if (!child || child.closed) throw new Error();
        child.opener = null;
        child.location.replace(endpoints.logout + "?" + query);
        notify("Local credentials cleared. Complete issuer logout in the new window; revocation is unconfirmed.");
      } catch {
        notify("Local credentials cleared. Issuer logout could not be opened; revocation is unconfirmed.");
      }
    }
  };
}
