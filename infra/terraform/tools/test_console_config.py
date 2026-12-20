"""Evaluate the shipped console config without a backend or AWS provider."""
import json
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest


CONSOLE = Path(__file__).resolve().parents[1] / "modules/console"
INPUTS = {
    "issuer_url": "https://auth.example.test",
    "console_client_id": "fixture",
    "console_fqdn": "console.example.test",
    "console_audience": "console",
    "ws_fqdn": "ws.example.test",
    "ws_subprotocol": "fixture-v1",
}


class ConsoleConfigTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.terraform = shutil.which("terraform")
        if not cls.terraform:
            raise RuntimeError("Terraform is required for console configuration tests")
        main = (CONSOLE / "main.tf").read_text()
        variables = (CONSOLE / "variables.tf").read_text()
        # Require unique matches so source drift cannot silently test a substitute.
        oidc, = re.findall(r'^variable "test_oidc" \{.*?^\}', variables, re.M | re.S)
        base, = re.findall(r'^  console_config = \{.*?^  \}', main, re.M | re.S)
        config, = re.findall(r'^resource "aws_s3_object" "config" \{(.*?)^\}', main, re.M | re.S)
        content, = re.findall(r'^  content = .*?(?=^  tags = )', config, re.M | re.S)
        defaults = "\n".join(f'variable "{k}" {{ default = {json.dumps(v)} }}' for k, v in INPUTS.items())
        cls.fixture = f"{defaults}\n{oidc}\nlocals {{\n{base}\n{content}\n}}\n"

    def evaluate(self, oidc):
        with TemporaryDirectory() as work:
            Path(work, "main.tf").write_text(self.fixture)
            Path(work, "terraform.tfvars.json").write_text(json.dumps({"test_oidc": oidc}))
            return subprocess.run(
                [self.terraform, "console", "-no-color"], cwd=work, input="local.content\n",
                env={"HOME": work, "CHECKPOINT_DISABLE": "1"}, capture_output=True, text=True,
            )

    def test_runtime_json(self):
        base = {
            "issuer": INPUTS["issuer_url"], "clientId": "fixture",
            "redirectUri": "https://console.example.test/auth/callback", "apiBaseUrl": "/api",
            "apiAudience": "console", "wsUrl": "wss://ws.example.test",
            "wsSubprotocol": "fixture-v1", "accessTokenTtlSeconds": 900,
        }
        login = {"subject": "demo", "ws_audience": "stream"}
        oidc = base | {
            "mode": "oidc", "audience": "console", "wsAudience": "stream", "demoSubject": "demo",
            "scope": "console.demo", "pkce": True,
            "history": {"mode": "http-only", "serverReadImplemented": True},
        }
        context = {"acquirerRef": "a", "merchantRef": "m", "terminalRef": "t", "currency": "USD"}
        live = oidc | {"environment": "test", "liveTraceImplemented": True, "demoContext": context}
        for mode, value, expected in (
            ("non-test", None, base),
            ("omitted", login, oidc),
            ("disabled", login | {"live_context": None}, oidc),
            ("live", login | {"live_context": context}, live),
        ):
            with self.subTest(mode=mode):
                result = self.evaluate(value)
                # Console can emit diagnostics even on a zero exit.
                self.assertEqual(result.returncode, 0)
                self.assertEqual(result.stderr, "")
                actual = json.loads(json.loads(result.stdout))
                # JSON comparison distinguishes true from 1 and missing keys from null.
                self.assertEqual(json.dumps(actual, sort_keys=True), json.dumps(expected, sort_keys=True))

    def test_incomplete_context_rejected(self):
        result = self.evaluate({"subject": "demo", "ws_audience": "stream", "live_context": {}})
        self.assertIn("Invalid value for input variable", result.stderr)
        self.assertIn("terminalRef", result.stderr)
