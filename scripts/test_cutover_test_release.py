import json
from dataclasses import replace
from hashlib import sha256
import unittest

from cutover_test_release import RunnerSmokeRequest, RunnerSmokeEvidence, SMOKE_CHECKS, check_runner_cutover
from package_candidate import CONSOLE_FILES, LAMBDA_INPUTS


class TestCutoverContract(unittest.TestCase):
    def setUp(self):
        candidate = "a" * 64

        def location(suffix):
            return {"bucket": "synthetic", "key": f"releases/test/{candidate}/{suffix}",
                    "version": "synthetic-v1", "sha256_b64": "A" * 43 + "="}

        self.payloads = {"release_sha256": candidate,
                         "lambda_inputs": {name: location("lambda.zip") for name in LAMBDA_INPUTS},
                         "staged_console": {name: location(name) for name in CONSOLE_FILES}}
        self.receipt = json.dumps(self.payloads, sort_keys=True).encode()
        self.request = RunnerSmokeRequest("fixture", "42", "000000000001", "us-east-2", "test",
            "synthetic/test.tfstate", "lineage", 5, "b" * 40, candidate, sha256(self.receipt).hexdigest(), 100)
        self.smoke = RunnerSmokeEvidence(self.request, "c" * 64, dict.fromkeys(SMOKE_CHECKS, True), 101, 102)

    def test_exact_request_and_technical_smoke(self):
        def check(**changes):
            check_runner_cutover(self.request, **(dict(stage_receipt=self.receipt, observed_payloads=self.payloads,
                                                       smoke=self.smoke, now=103) | changes))
        check()
        for delta in (dict(now=700), dict(stage_receipt=b"{}"), dict(observed_payloads={}), dict(smoke=None),
                      dict(smoke=replace(self.smoke, started_at=99)), dict(smoke=replace(self.smoke, checks={}))):
            with self.assertRaises(ValueError):
                check(**delta)
        for field in vars(self.request):
            other = replace(self.request, **{field: "other"})
            with self.subTest(field=field), self.assertRaises(ValueError):
                check(smoke=replace(self.smoke, request=other))
