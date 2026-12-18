"""Offline direct-port contracts for the serving checks."""
import unittest
from base64 import b64encode
from hashlib import sha256
from time import time

from cutover_test_release import RunnerSmokeRequest, check_runner_cutover
from package_candidate import CONSOLE_FILES, LAMBDA_INPUTS
from staged_test_smoke import encoded, acceptance_status
from technical_smoke import technical_runner
from verify_test_release import ReleaseRefused
from test_realm import CONTEXT, realm_document


class TechnicalSmoke(unittest.TestCase):
    def exercise(self, fault=None):
        digest = "f" * 64
        issuer = "https://auth.test.invalid/realms/acq-test"
        settings = dict(mode="oidc", pkce=True, clientId="console-demo", scope="console.demo",
                        liveTraceImplemented=True, environment="test" if fault != "foreign" else "prod",
                        demoContext=CONTEXT | {"currency": "USD"},
                        audience="acq-test-console", apiAudience="acq-test-console",
                        wsAudience="acq-test-observation", demoSubject="acq-test-console-demo",
                        issuer=issuer, redirectUri="https://console.test.invalid/auth/callback",
                        apiBaseUrl="/api", wsUrl="wss://ws.test.invalid",
                        history=dict(mode="http-only", serverReadImplemented=True))

        def location(name):
            return dict(bucket="synthetic", key=f"releases/test/{digest}/{name}", version="v1",
                        sha256_b64=b64encode(sha256(name.encode()).digest()).decode())

        staged = dict(release_sha256=digest, lambda_inputs=dict.fromkeys(LAMBDA_INPUTS, location("lambda.zip")),
                      staged_console={name: location(name) for name in CONSOLE_FILES})
        raw = encoded(staged)
        request = RunnerSmokeRequest("fixture", "7", "held", "123456789012", "us-east-2", "test",
                                     "backend", "lineage", 3, "a"*40, digest, sha256(raw).hexdigest(), int(time()))

        def fetch(host, path, headers=None):
            if host == "acl.test.invalid":
                self.assertEqual(path, "/version")
                if headers is None:
                    return (200 if fault == "public" else 403), b""
                self.assertEqual(headers, {"Authorization": "synthetic"})
                return (403 if fault == "denied" else 200), encoded({"version": "1" if fault == "stale" else "2"})
            if host == "auth.test.invalid":
                if path.endswith("/certs"):
                    return 200, encoded(dict(keys=[] if fault == "keys" else [
                        dict(kid="synthetic", kty="RSA", use="sig", alg="RS256", e="AQAB", n="a"*342)]))
                self.assertEqual(path, "/realms/acq-test/.well-known/openid-configuration")
                prefix = issuer + "/protocol/openid-connect/"
                return 200, encoded(dict(issuer="other" if fault == "issuer" else issuer,
                                         authorization_endpoint=prefix+"auth", token_endpoint=prefix+"token",
                                         jwks_uri=prefix+"certs"))
            self.assertEqual(host, "console.test.invalid")
            if path == "/config.json":
                return 200, encoded(settings | {"pkce": fault != "config"})
            name = {"/": "index.html", "/auth/callback": "auth/callback.html"}.get(path, path[1:])
            self.assertIn(name, CONSOLE_FILES)
            return (302 if fault == "redirect" else 200), b"old" if fault == "old" else name.encode()

        def signed(service, operation, *args):
            if operation == "get-alias":
                return encoded([args[1]+":test", "2", {"1": 0.5} if fault == "split" else None])
            self.assertEqual((service, operation), ("lambda", "get-function-configuration"))
            arn = args[1] + (":2" if "--qualifier" in args else "")
            wrong = fault == "version" or (fault in ("issuer", "network") and arn.endswith("-"+fault+":2"))
            return encoded([arn, "Active", "wrong" if wrong else location("lambda.zip")["sha256_b64"]])

        evidence = technical_runner("test.invalid", fetch, signed,
                                    lambda host: {"Authorization": "synthetic"})(request, raw)
        check_runner_cutover(request, stage_receipt=raw, observed_payloads=staged, smoke=evidence, now=int(time()))

    def test_read_only(self):
        self.exercise()
        for fault in ("foreign", "keys", "public", "denied", "stale", "split", "issuer", "network",
                      "config", "old", "redirect", "version"):
            with self.subTest(fault=fault), self.assertRaises(ReleaseRefused):
                self.exercise(fault)

    def test_no_automatic_acceptance(self):
        self.assertEqual(acceptance_status(False, None, None, None), "NOT_RUN")
        self.assertEqual(acceptance_status(True, None, None, None), "BLOCKED")

    def test_no_service_clients(self):
        realm = realm_document("test.invalid")
        self.assertEqual([c["clientId"] for c in realm["clients"]], ["console-demo"])
        self.assertFalse(realm["clients"][0]["serviceAccountsEnabled"])
        self.assertEqual(realm["clients"][0]["attributes"]["pkce.code.challenge.method"], "S256")
