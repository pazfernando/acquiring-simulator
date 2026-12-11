const RSA = "RSASSA-PKCS1-v1_5";
const TTL_SECONDS = 900;

export async function issuerJson(url, signal, options = {}) {
  const response = await fetch(url, {
    ...options, signal, credentials: "omit", cache: "no-store", redirect: "error",
    referrerPolicy: "no-referrer"
  });
  if (!response.ok) throw new Error("Issuer request failed.");
  return response.json();
}

export async function discoverIssuer(issuer, endpoints, signal) {
  const metadata = await issuerJson(issuer + "/.well-known/openid-configuration", signal);
  if (metadata.issuer !== issuer || metadata.authorization_endpoint !== endpoints.authorize
      || metadata.token_endpoint !== endpoints.token || metadata.jwks_uri !== endpoints.keys
      || !metadata.code_challenge_methods_supported?.includes("S256")
      || !metadata.id_token_signing_alg_values_supported?.includes("RS256")
      || metadata.authorization_response_iss_parameter_supported !== true) {
    throw new Error("Issuer metadata is incompatible.");
  }
}

function decode(part) {
  if (!/^[A-Za-z0-9_-]+$/.test(part)) throw new Error("Invalid token encoding.");
  return Uint8Array.from(atob(part.replace(/-/g, "+").replace(/_/g, "/")), (byte) => byte.charCodeAt(0));
}

async function verifyJwt(token, jwks) {
  if (typeof token !== "string") throw new Error("Missing token.");
  const parts = token.split(".");
  if (parts.length !== 3) throw new Error("Invalid token.");
  const [header, payload, signature] = parts;
  const decoder = new TextDecoder("utf-8", { fatal: true });
  const { alg, kid, crit, b64 } = JSON.parse(decoder.decode(decode(header)));
  if (alg !== "RS256" || typeof kid !== "string" || !kid || crit !== undefined || b64 !== undefined) {
    throw new Error("Invalid token signing header.");
  }
  const matching = jwks.keys.filter((key) => key.kid === kid);
  const [jwk] = matching;
  if (matching.length !== 1 || jwk.kty !== "RSA" || jwk.alg !== alg || jwk.use !== "sig" || jwk.d) {
    throw new Error("Issuer signing key unavailable.");
  }
  const key = await crypto.subtle.importKey("jwk", jwk, { name: RSA, hash: "SHA-256" }, false, ["verify"]);
  if (key.algorithm.modulusLength < 2048 || !await crypto.subtle.verify(
    RSA, key, decode(signature), new TextEncoder().encode(header + "." + payload)
  )) {
    throw new Error("Invalid token signature.");
  }
  return JSON.parse(decoder.decode(decode(payload)));
}

function audienceIs(claim, expected) {
  return claim === expected || (Array.isArray(claim) && claim.length === 1 && claim[0] === expected);
}

function currentClaims(claims, config, now) {
  return claims.iss === config.issuer && claims.azp === config.clientId
    && claims.sub === config.demoSubject
    && Number.isSafeInteger(claims.iat) && Number.isSafeInteger(claims.exp)
    && claims.iat <= now && now < claims.exp && claims.exp > claims.iat
    && (claims.nbf === undefined || (Number.isSafeInteger(claims.nbf) && claims.nbf <= now));
}

export async function exchangeCode(config, endpoints, flow, code) {
  const form = new URLSearchParams({
    grant_type: "authorization_code", code, client_id: config.clientId,
    redirect_uri: config.redirectUri, code_verifier: flow.verifier
  });
  const signal = flow.controller.signal;
  const issued = await issuerJson(endpoints.token, signal, {
    method: "POST",
    headers: { "Content-Type": "application/x-www-form-urlencoded", Accept: "application/json" },
    body: form.toString()
  });
  if (Object.hasOwn(issued, "refresh_token")) return { unexpectedRefresh: true };
  if (issued.token_type !== "Bearer" || !Number.isSafeInteger(issued.expires_in)
      || issued.expires_in <= 0 || issued.expires_in > TTL_SECONDS) {
    throw new Error("Invalid token response.");
  }
  const expiresAt = Date.now() + issued.expires_in * 1000;
  const jwks = await issuerJson(endpoints.keys, signal);
  const [id, access] = await Promise.all([
    verifyJwt(issued.id_token, jwks), verifyJwt(issued.access_token, jwks)
  ]);
  const now = Date.now() / 1000;
  if (!currentClaims(id, config, now) || !audienceIs(id.aud, config.clientId)
      || !flow.nonce || id.nonce !== flow.nonce || id.typ !== "ID") {
    throw new Error("Invalid identity token claims.");
  }
  const scopes = typeof access.scope === "string" ? access.scope.split(" ") : [];
  if (!currentClaims(access, config, now) || !audienceIs(access.aud, flow.resource.audience)
      || access.typ !== "Bearer" || access.exp - access.iat > TTL_SECONDS
      || scopes.filter((scope) => scope === flow.resource.scope).length !== 1
      || scopes.some((scope) => scope !== flow.resource.scope && scope !== "openid")) {
    throw new Error("Invalid resource token claims.");
  }
  return { token: issued.access_token, expiresAt: Math.min(expiresAt, access.exp * 1000) };
}
