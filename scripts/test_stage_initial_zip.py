"""Synthetic protected-main CI and object-store responses; no provider calls."""
import base64
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import stage_initial_zip as staging
import terraform_test_plan as plan
from test_terraform_test_plan import ACCOUNT, enrolled


class InitialZip(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.coords = (plan.release_bucket({"account": ACCOUNT}), "101")
        event = self.work / "event"
        event.write_text(json.dumps({"workflow_run": dict(id=101, event="push", conclusion="success",
            head_branch="main", head_sha="a"*40, head_repository={"id": 1464183820}, run_attempt=1)}))
        self.env = enrolled() | {
            "GITHUB_SHA": "a"*40, "GITHUB_RUN_ID": "202", "GITHUB_ACTOR_ID": "17",
            "GITHUB_EVENT_PATH": str(event), "PRIVATE_BUCKET": "fixture-private",
            "OUTSIDE_SCOPE": json.dumps(plan.outside_scope(dict.fromkeys(plan.scoped_names(True), ""), True)),
        }
        self.path = self.work / "lambda.zip"
        self.path.write_bytes(b"synthetic verified CI bytes")
        self.digest = base64.b64encode(hashlib.sha256(self.path.read_bytes()).digest()).decode()
        self.calls = []
        self.enterContext(patch.object(staging, "verify_source"))
        self.enterContext(patch.object(staging, "require_current_main"))
        self.enterContext(patch.object(staging, "review_baseline"))
        self.enterContext(patch.object(staging, "candidate_run", return_value="101"))
        self.enterContext(patch.object(staging, "candidate_zip", return_value=(self.path, "105", "b"*64)))

    def test_owner_scope_and_exclusions_before_identity(self):
        for name in ("CONSOLE_BUCKET_NAME", "ACL_TRUSTSTORE_URI", "PROCESSOR_TRUSTSTORE_URI"):
            del self.env[name]
        bucket = self.coords[0]
        self.assertEqual(staging.authorize(self.env)[1], self.coords)
        with patch.object(staging, "candidate_run", return_value="999"), self.assertRaises(staging.ReleaseRefused):
            staging.authorize(self.env)
        for delta in ({"GITHUB_ACTOR_ID": "819418"}, {"GITHUB_SHA": "c"*40}, {"OUTSIDE_SCOPE": "{}"},
                      {"LEGACY_STATE_BUCKET_NAMES": json.dumps([bucket])},
                      {"LEGACY_STATE_BUCKET_NAMES": ""}, {"PRIVATE_BUCKET": bucket},
                      {"TF_STATE_BUCKET": bucket}, {"CONSOLE_BUCKET_NAME": bucket},
                      {"ACL_TRUSTSTORE_URI": "s3://fixture-artifacts/ca.pem"}):
            with self.subTest(delta=delta), self.assertRaises((staging.ReleaseRefused, plan.PlanError)):
                staging.authorize(self.env | delta)

    def store(self, service, action, *args):
        self.assertEqual(service, "s3api")
        self.assertEqual(args[:4], ("--bucket", self.coords[0], "--expected-bucket-owner", ACCOUNT))
        self.calls.append(action)
        if action == "put-object":
            self.assertEqual(args[args.index("--if-none-match")+1], "*")
            self.assertEqual(args[args.index("--checksum-sha256")+1], self.digest)
        if action == "head-object":
            self.assertEqual(args[args.index("--version-id")+1], "fixture-v1")
        key = "releases/test/" + "b"*64 + "/lambda.zip"
        return {
            "get-bucket-location": {"LocationConstraint": plan.REGION},
            "get-bucket-versioning": {"Status": "Enabled"},
            "get-bucket-encryption": {"ServerSideEncryptionConfiguration": {"Rules": [
                {"ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}]}},
            "get-public-access-block": {"PublicAccessBlockConfiguration": dict.fromkeys(
                ("BlockPublicAcls", "IgnorePublicAcls", "BlockPublicPolicy", "RestrictPublicBuckets"), True)},
            "get-bucket-policy-status": {"PolicyStatus": {"IsPublic": False}},
            "list-object-versions": {"Name": self.coords[0], "Prefix": key, "IsTruncated": False,
                                     "Versions": [{"Key": key, "VersionId": "fixture-v1", "IsLatest": True}]
                                     if "put-object" in self.calls else []},
            "put-object": {"ServerSideEncryption": "AES256", "ChecksumSHA256": self.digest, "VersionId": "fixture-v1"},
            "head-object": {"ServerSideEncryption": "AES256", "ChecksumSHA256": self.digest,
                            "ContentLength": self.path.stat().st_size, "VersionId": "fixture-v1"},
        }[action]

    def test_single_verified_write_produces_consumable_receipt(self):
        receipt = staging.stage(self.store, self.work, ACCOUNT, "a"*40, self.coords)
        self.assertTrue(plan.package_valid(receipt))
        self.assertEqual(receipt, staging.stage(self.store, self.work, ACCOUNT, "a"*40, self.coords))
        self.assertEqual(self.calls.count("put-object"), 1)
        self.assertEqual(self.calls[-1], "head-object")

    def test_fail_closed_on_history_privacy_and_readback(self):
        for verb, change in (("get-bucket-versioning", {"Status": "Suspended"}),
                             ("get-bucket-policy-status", {"PolicyStatus": {"IsPublic": True}}),
                             ("list-object-versions", {"IsTruncated": True}),
                             ("put-object", {"VersionId": "null"}), ("head-object", {"ChecksumSHA256": "wrong"})):
            self.calls.clear()

            def store(service, action, *args):
                return self.store(service, action, *args) | (change if action == verb else {})

            with self.subTest(verb=verb), self.assertRaises((staging.ReleaseRefused, plan.PlanError)):
                staging.stage(store, self.work, ACCOUNT, "a"*40, self.coords)
            self.assertEqual(self.calls.count("put-object"), int(verb in {"put-object", "head-object"}))

    def test_rejected_ci_never_reaches_storage(self):
        staging.candidate_zip.side_effect = staging.ReleaseRefused("unverified")
        with self.assertRaises(staging.ReleaseRefused):
            staging.stage(self.store, self.work, ACCOUNT, "a"*40, self.coords)
        self.assertFalse(self.calls)

    def test_uncertain_completion_requires_readback_and_never_rewrites(self):
        def interrupted(*args):
            result = self.store(*args)
            if args[1] == "put-object":
                raise TimeoutError
            return result
        with self.assertRaises(TimeoutError):
            staging.stage(interrupted, self.work, ACCOUNT, "a"*40, self.coords)
        staging.stage(self.store, self.work, ACCOUNT, "a"*40, self.coords)
        self.assertEqual(self.calls.count("put-object"), 1)
        self.assertEqual(self.calls[-1], "head-object")
