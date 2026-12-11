import { loadRuntimeConfig } from "../../../console-ui/js/token/oidc-pkce-client.js";

// Mirrors ConsoleDevServer.runtimeConfig with inert fixture values.
const devConfig = {
  mode: "dev-stub",
  stub: true,
  issuer: "http://127.0.0.1:8100",
  clientId: "fixture-client",
  audience: "fixture-api",
  scope: "fixture-scope",
  tokenEndpoint: "/dev/v1/stub-token"
};
const hostedConfig = {
  ...devConfig,
  mode: "oidc",
  stub: false,
  issuer: "https://issuer.invalid",
  pkce: true,
  tokenEndpoint: "https://issuer.invalid/token",
  apiBaseUrl: "/api"
};

let fixture;
let configFetches = 0;
const originalFetch = globalThis.fetch;
globalThis.fetch = async (url) => {
  if (url !== "/config.json") {
    throw new Error("Unexpected fetch: " + url);
  }
  configFetches++;
  return { ok: true, json: async () => fixture };
};

async function checkConfig(label, config, expectedError) {
  fixture = config;
  const previousFetches = configFetches;
  const loaded = await loadRuntimeConfig().then(
    (value) => ({ value }),
    (error) => ({ error })
  );
  if (configFetches !== previousFetches + 1) {
    throw new Error(label + ": expected a single fixture config fetch");
  }
  if (expectedError) {
    if (!expectedError.test(loaded.error?.message ?? "")) {
      throw new Error(label + ": expected rejection " + expectedError, { cause: loaded.error });
    }
  } else if (loaded.value !== config) {
    throw new Error(label + ": expected config to load", { cause: loaded.error });
  }
}

try {
  await checkConfig("canonical dev-stub without apiBaseUrl", devConfig);
  for (const tokenEndpoint of [
    "//fixture.invalid/dev/v1/stub-token",
    "/\\fixture.invalid/dev/v1/stub-token",
    "https://fixture.invalid/dev/v1/stub-token",
    "/dev/v1/other",
    "/dev/v1/stub-token/",
    "/dev/v1/stub-token?fixture=1",
    "/dev/v1/stub-token#fixture",
    "/dev/v1/./stub-token",
    "/dev/v1/%73tub-token",
    "/dev/v1/stub-token ",
    undefined,
    1
  ]) {
    await checkConfig(
      "dev-stub tokenEndpoint " + JSON.stringify(tokenEndpoint),
      { ...devConfig, tokenEndpoint },
      /dev-stub mode requires .*tokenEndpoint/
    );
  }
  await checkConfig("unmarked dev-stub", { ...devConfig, stub: false }, /stub: true/);
  await checkConfig("hosted OIDC", hostedConfig);
  await checkConfig("hosted OIDC without PKCE", { ...hostedConfig, pkce: false }, /requires PKCE/);
  console.log(`${configFetches} runtime config fixture cases passed`);
} finally {
  globalThis.fetch = originalFetch;
}
