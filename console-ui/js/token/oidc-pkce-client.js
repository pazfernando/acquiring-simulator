import { acquireDevStubToken } from "./dev-stub-provider.js";
import { createOidcBrowserFlow } from "./oidc-browser-flow.js";

export const OIDC_MODE = "oidc";
export const DEV_STUB_MODE = "dev-stub";

/** Load and shape runtime configuration. A missing or unreadable config is a hard failure. */
export async function loadRuntimeConfig(url = "/config.json") {
  const response = await fetch(url, { credentials: "omit", cache: "no-store" });
  if (!response.ok) {
    throw new Error("runtime configuration is unavailable (HTTP " + response.status + ")");
  }
  const config = await response.json();
  assertStartable(config);
  return config;
}

/**
 * Refuse to start when the configuration cannot be honoured safely.
 *
 * The refusal that matters is explicit: a real issuer ("oidc" mode) without PKCE is rejected
 * here, before a single request is made.
 */
export function assertStartable(config) {
  if (!config || typeof config !== "object") {
    throw new Error("runtime configuration is not an object");
  }
  if (config.mode !== OIDC_MODE && config.mode !== DEV_STUB_MODE) {
    throw new Error('runtime configuration mode must be "' + OIDC_MODE + '" or "' + DEV_STUB_MODE + '"');
  }
  for (const name of ["issuer", "clientId", "audience", "scope"]) {
    if (typeof config[name] !== "string" || config[name].trim() === "") {
      throw new Error("runtime configuration is missing '" + name + "'");
    }
  }
  if (config.mode === OIDC_MODE) {
    if (!config.issuer.startsWith("https://")) {
      throw new Error("refusing to start: a real issuer must be served over https");
    }
    if (config.pkce !== true) {
      throw new Error(
        "refusing to start: mode \"oidc\" against a real issuer requires PKCE (config.pkce must be true)"
      );
    }
  }
  if (config.mode === DEV_STUB_MODE) {
    // The stub is only reachable when the harness says so in the configuration it served.
    // A production configuration that merely flipped mode to "dev-stub" is refused here.
    if (config.stub !== true) {
      throw new Error("refusing to start: dev-stub mode requires the harness marker stub: true");
    }
    if (config.tokenEndpoint !== "/dev/v1/stub-token") {
      throw new Error("refusing to start: dev-stub mode requires tokenEndpoint /dev/v1/stub-token");
    }
  }
}

export function createTokenClient(config, notify = () => {}) {
  assertStartable(config);
  if (config.mode === OIDC_MODE) return createOidcBrowserFlow(config, notify);

  let accessToken = null;      // memory only
  let expiresAtMillis = null;  // memory only
  let credentialKind = "none";

  function clearCredential() {
    accessToken = null;
    expiresAtMillis = null;
    credentialKind = "none";
  }

  function token() {
    if (accessToken === null) return null;
    if (expiresAtMillis !== null && Date.now() >= expiresAtMillis) {
      clearCredential();
      return null;
    }
    return accessToken;
  }

  async function startDevStub() {
    clearCredential();
    const issued = await acquireDevStubToken(config.tokenEndpoint);
    accessToken = issued.accessToken;
    expiresAtMillis = Date.now() + issued.expiresIn * 1000;
    credentialKind = DEV_STUB_MODE;
    return credentialKind;
  }

  return {
    mode: config.mode,
    start: startDevStub,
    token,
    expiresAtMillis: () => expiresAtMillis,
    credentialKind: () => credentialKind,
    clear: clearCredential
  };
}

/**
 * The persistence APIs this module deliberately does not use. Exported as a reviewable
 * statement, not as runtime behaviour: a reviewer can confirm the token never leaves memory.
 */
export const FORBIDDEN_PERSISTENCE_APIS = Object.freeze([
  "localStorage",
  "sessionStorage",
  "document.cookie",
  "indexedDB"
]);
