"""Synthetic owner dispatch and object-store responses; no provider calls."""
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
        self.coords = ("fixture-artifacts", "101", "105", "b"*64)
        event = self.work / "event"
        event.write_text(json.dumps({"sender": {"id": 819418, "type": "User"}}))
        self.env = enrolled() | {
            "AUTHORIZATION": "STAGE:test:" + ":".join(self.coords),
            "GITHUB_RUN_ID": "202", "GITHUB_ACTOR_ID": "819418", "GITHUB_ACTOR": "pazfernando",
            "GITHUB_EVENT_PATH": str(event), "PRIVATE_BUCKET": "fixture-private",
            "OUTSIDE_SCOPE": json.dumps(plan.outside_scope(dict.fromkeys(plan.scoped_names(True), ""), True)),
        }
        self.path = self.work / "lambda.zip"
        self.path.write_bytes(b"synthetic verified CI bytes")
        self.digest = base64.b64encode(hashlib.sha256(self.path.read_bytes()).digest()).decode()
        self.calls = []
        self.enterContext(patch.object(staging, "verify_source"))
        self.enterContext(patch.object(staging, "require_current_main"))
        self.enterContext(patch.object(staging, "candidate_zip", return_value=(self.path, *self.coords[2:])))

    def test_owner_scope_and_exclusions_before_identity(self):
        del self.env["CONSOLE_BUCKET_NAME"]
        self.assertEqual(staging.authorize(self.env)[1], self.coords)
        for delta in ({"GITHUB_ACTOR_ID": "2"}, {"AUTHORIZATION": "PLAN"}, {"OUTSIDE_SCOPE": "{}"},
                      {"LEGACY_STATE_BUCKET_NAMES": '["fixture-artifacts"]'},
                      {"LEGACY_STATE_BUCKET_NAMES": ""}, {"PRIVATE_BUCKET": "fixture-artifacts"},
                      {"TF_STATE_BUCKET": "fixture-artifacts"}, {"CONSOLE_BUCKET_NAME": "fixture-artifacts"},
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
        return {
            "get-bucket-location": {"LocationConstraint": plan.REGION},
            "get-bucket-versioning": {"Status": "Enabled"},
            "get-bucket-encryption": {"ServerSideEncryptionConfiguration": {"Rules": [
                {"ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}]}},
            "get-public-access-block": {"PublicAccessBlockConfiguration": dict.fromkeys(
                ("BlockPublicAcls", "IgnorePublicAcls", "BlockPublicPolicy", "RestrictPublicBuckets"), True)},
            "get-bucket-policy-status": {"PolicyStatus": {"IsPublic": False}},
            "list-object-versions": {"Name": self.coords[0], "Prefix": f"releases/test/{self.coords[3]}/lambda.zip",
                                     "IsTruncated": False},
            "put-object": {"ServerSideEncryption": "AES256", "ChecksumSHA256": self.digest, "VersionId": "fixture-v1"},
            "head-object": {"ServerSideEncryption": "AES256", "ChecksumSHA256": self.digest,
                            "ContentLength": self.path.stat().st_size, "VersionId": "fixture-v1"},
        }[action]

    def test_single_verified_write_produces_consumable_receipt(self):
        receipt = staging.stage(self.store, self.work, ACCOUNT, "a"*40, self.coords)
        self.assertTrue(plan.package_valid(receipt))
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
