import json
from dataclasses import replace
from hashlib import sha256
import unittest

from cutover_test_release import Approval, ApplyRequest, ReleaseBinding, SmokeEvidence, check_apply, check_cutover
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
        binding = ReleaseBinding("000000000001", "us-east-2", "test", "synthetic/test.tfstate",
                                 "test-lineage", 5, 9, "b" * 40, candidate, "c" * 64, "9" * 64, "d" * 64,
                                 sha256(self.receipt).hexdigest())
        self.plan = b"synthetic saved plan"
        self.summary = b"synthetic plan summary"
        self.request = ApplyRequest(binding, "writer", sha256(self.plan).hexdigest(),
                                    sha256(self.summary).hexdigest(), "synthetic-plan-version", 120)
        self.approval = Approval(self.request, "reviewer", True, 90)
        self.apply = dict(reviewers={"reviewer", "writer"}, writer="writer", now=100, observed=binding,
                          protected_main=binding.source_commit, plan_bytes=self.plan,
                          plan_version=self.request.plan_version, summary_bytes=self.summary,
                          lock_owner="writer", drift_free=True, prior_attempt=False)
        smoke = SmokeEvidence(self.request, "e" * 64, dict.fromkeys((
            "login", "purchase_outcome", "redacted_live_trace", "http_recovery_during_outage",
            "continuation", "same_authorized_context", "zero_additional_claims_and_sends"), True))
        self.cutover = dict(writer="writer", lock_owner="writer", applied_request=self.request,
                            apply_succeeded=True, protected_main=binding.source_commit,
                            observed=replace(binding, serial=6), stage_receipt=self.receipt,
                            observed_payloads=self.payloads, smoke=smoke)

    def test_matching_synthetic_receipts(self):
        check_apply(self.request, self.approval, **self.apply)
        check_cutover(self.request, **self.cutover)

    def test_stale_or_untrusted_apply_facts(self):
        binding = self.request.binding
        for change in (
            {"now": 120}, {"lock_owner": "other"}, {"drift_free": False}, {"prior_attempt": True},
            {"protected_main": "e" * 40}, {"observed": replace(binding, serial=6)},
            {"observed": replace(binding, generation=10)}, {"observed": replace(binding, environment="production")},
            {"observed": replace(binding, inventory_sha256="f" * 64)},
            {"plan_bytes": b"replacement"}, {"summary_bytes": b"replacement"}, {"plan_version": "another"},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                check_apply(self.request, self.approval, **(self.apply | change))

    def test_missing_wrong_or_self_approval(self):
        for approval in (None, replace(self.approval, reviewer="writer"),
                         replace(self.approval, reviewer="outside"), replace(self.approval, approved=False),
                         replace(self.approval, request=replace(self.request, expires_at=121))):
            with self.subTest(approval=approval), self.assertRaises(ValueError):
                check_apply(self.request, approval, **self.apply)

    def test_partial_apply_readback_or_smoke_holds_cutover(self):
        smoke = self.cutover["smoke"]
        for change in (
            {"apply_succeeded": False}, {"lock_owner": "other"},
            {"applied_request": replace(self.request, expires_at=121)},
            {"observed": replace(self.cutover["observed"], config_sha256="f" * 64)},
            {"stage_receipt": self.receipt + b" "}, {"observed_payloads": {}}, {"smoke": None},
            {"smoke": replace(smoke, request=replace(self.request, expires_at=121))},
            {"smoke": replace(smoke, checks=smoke.checks | {"zero_additional_claims_and_sends": False})},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                check_cutover(self.request, **(self.cutover | change))


if __name__ == "__main__":
    unittest.main()
