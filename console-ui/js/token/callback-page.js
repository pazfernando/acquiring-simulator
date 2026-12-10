import { relayCallback } from "./oidc-callback.js";

try {
  if (!relayCallback(window)) {
    document.body.textContent = "Authentication unavailable. Return to the original window.";
  }
} catch {
  document.body.textContent = "Authentication unavailable. Return to the original window.";
}
