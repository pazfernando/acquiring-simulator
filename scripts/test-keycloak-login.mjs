// Local Keycloak only. Never print a response, password, redirect URL or token.
import { randomBytes, createHash } from "node:crypto";
import { relayCallback } from "../console-ui/js/token/oidc-callback.js";

const base = process.argv[2];
const check = (ok, phase) => { if (!ok) throw new Error(phase); };
check(/^http:\/\/127\.0\.0\.1:\d+$/.test(base), "loopback only");
async function post(url, fields, cookie = "") {
  check(new URL(url).origin === base, "unexpected form origin");
  return fetch(url, {method: "POST", redirect: "manual", headers: {cookie}, body: new URLSearchParams(fields)});
}
const admin = await post(base + "/realms/master/protocol/openid-connect/token", {
  grant_type: "password", client_id: "admin-cli", username: process.env.KC_BOOTSTRAP_ADMIN_USERNAME,
  password: process.env.KC_BOOTSTRAP_ADMIN_PASSWORD
});
check(admin.status === 200 && (await admin.json()).access_token, "bootstrap admin login");
const issuer = base + "/realms/acq-test";
const protocol = issuer + "/protocol/openid-connect";
const redirect_uri = "https://console.test.invalid/auth/callback";
const client_id = "console-demo";
for (const [scope, audience] of [["console.demo","acq-test-console"], ["ws.observe","acq-test-observation"]]) {
  const verifier = randomBytes(32).toString("base64url");
  const state = randomBytes(18).toString("hex");
  const params = new URLSearchParams({client_id, redirect_uri, response_type:"code", state,
    scope:"openid " + scope, code_challenge_method:"S256",
    code_challenge:createHash("sha256").update(verifier).digest("base64url")});
  const form = await fetch(protocol + "/auth?" + params, {redirect:"manual"});
  const action = (await form.text()).match(/<form[^>]*action="([^"]+)"/)?.[1]?.replaceAll("&amp;", "&");
  check(form.status === 200 && action, "login form");
  const cookies = form.headers.getSetCookie().map(c => c.split(";")[0]).join("; ");
  const login = await post(action, {username:"acq-test-console-demo", password:process.env.ACQ_DEMO_PASSWORD}, cookies);
  check(login.status === 302, "presenter login");
  let message;
  const dest = new URL(login.headers.get("location"));
  check(dest.origin === new URL(redirect_uri).origin, "unexpected required action or redirect");
  check(relayCallback({location:dest, history:{replaceState(){}},
    opener:{postMessage(m, target){ if (target === new URL(redirect_uri).origin) message = m; }}}) &&
    message?.state === state && message.iss === issuer && message.code, "browser rejected callback");
  const response = await post(protocol + "/token", {client_id, redirect_uri, code:message.code,
    grant_type:"authorization_code", code_verifier:verifier});
  check(response.status === 200, "PKCE exchange");
  const tokens = await response.json();
  const claims = JSON.parse(Buffer.from(tokens.access_token.split(".")[1], "base64url"));
  check(!tokens.refresh_token && claims.sub === "acq-test-console-demo" && claims.iss === issuer &&
    claims.aud === audience && claims.scope.split(" ").includes(scope), "presenter token contract");
}
console.log("Keycloak admin, presenter, browser callback and both PKCE grants passed");
