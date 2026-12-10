export const CALLBACK_PATH = "/auth/callback";
const MESSAGE_TYPE = "console-oidc-callback";
const ERRORS = new Set([
  "invalid_request", "unauthorized_client", "access_denied", "unsupported_response_type",
  "invalid_scope", "server_error", "temporarily_unavailable", "interaction_required",
  "login_required", "account_selection_required", "consent_required"
]);

function nonempty(value) {
  return typeof value === "string" && value.length > 0 && !/\s/.test(value);
}

export function isCallbackMessage(message) {
  if (!message || typeof message !== "object" || message.type !== MESSAGE_TYPE) return false;
  const keys = Object.keys(message);
  return keys.length === 4 && ["type", "iss", "state"].every((key) => keys.includes(key))
    && nonempty(message.iss) && nonempty(message.state)
    && ((keys.includes("code") && nonempty(message.code))
      || (keys.includes("error") && ERRORS.has(message.error)));
}

export function relayCallback(child) {
  const { origin, pathname, search, hash, protocol } = child.location;
  const params = new URLSearchParams(search);
  child.history.replaceState(null, "", CALLBACK_PATH);
  if (protocol !== "https:" || pathname !== CALLBACK_PATH || !child.opener || child.opener.closed) {
    return false;
  }

  const entries = [...params];
  const message = { ...Object.fromEntries(entries), type: MESSAGE_TYPE };
  const valid = !hash && entries.length === 3 && isCallbackMessage(message);
  // A malformed redirect can retire the pending flow without forwarding any query content.
  child.opener.postMessage(valid ? message : { type: MESSAGE_TYPE }, origin);
  return valid;
}
