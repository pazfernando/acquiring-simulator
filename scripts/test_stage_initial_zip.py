"""Synthetic protected-main CI and object-store responses; no provider calls."""
import base64
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import stage_initial_zip as staging
from verify_test_release import ReleaseRefused
import terraform_test_plan as plan
from test_terraform_test_plan import ACCOUNT, BACKEND
import release_storage
import json
from functools import partial


class InitialZip(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.coords = (plan.release_bucket({"account": ACCOUNT}), "101", "105", "b"*64)
        self.path = self.work / "lambda.zip"
        self.path.write_bytes(b"synthetic verified CI bytes")
        self.digest = base64.b64encode(hashlib.sha256(self.path.read_bytes()).digest()).decode()
        self.calls = []
        self.inspect = partial(staging.stage, role=BACKEND["role"])
        self.enterContext(patch.object(staging, "require_current_main"))
        self.enterContext(patch.object(staging, "candidate_zip", return_value=(self.path, "105", "b"*64)))
        intent = self.inspect(self.store, self.work, ACCOUNT, "a"*40, self.coords, absent=True)
        self.stage = partial(self.inspect, authorized=intent)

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
            "get-bucket-ownership-controls": {"OwnershipControls": {"Rules": [{"ObjectOwnership": "BucketOwnerEnforced"}]}},
            "get-bucket-policy": {"Policy": json.dumps(release_storage.policy(BACKEND))},
            "get-bucket-lifecycle-configuration": release_storage.NO_LIFECYCLE,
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
        receipt = self.stage(self.store, self.work, ACCOUNT, "a"*40, self.coords)
        self.assertTrue(plan.package_valid({k:v for k,v in receipt.items() if k != "size"}))
        self.assertEqual(receipt, self.inspect(self.store, self.work, ACCOUNT, "a"*40, self.coords))
        self.assertEqual(self.calls.count("put-object"), 1)
        self.assertEqual(self.calls[-1], "head-object")

    def test_fail_closed_on_history_privacy_and_readback(self):
        for verb, change in (("get-bucket-versioning", {"Status": "Suspended"}),
                             ("get-bucket-policy", {"Policy": '{"Statement":[]}'}),
                             ("get-bucket-ownership-controls", {"OwnershipControls": {"Rules": []}}),
                             ("get-bucket-lifecycle-configuration", {"Rules": [{"Expiration": {"Days": 1}}]}),
                             ("get-bucket-policy-status", {"PolicyStatus": {"IsPublic": True}}),
                             ("list-object-versions", {"IsTruncated": True}),
                             ("put-object", {"VersionId": "null"}), ("head-object", {"ChecksumSHA256": "wrong"})):
            self.calls.clear()

            def store(service, action, *args):
                actual = self.store(service, action, *args)
                if action != verb:
                    return actual
                return change if actual is release_storage.NO_LIFECYCLE else actual | change

            with self.subTest(verb=verb), self.assertRaises((ReleaseRefused, plan.PlanError)):
                self.stage(store, self.work, ACCOUNT, "a"*40, self.coords)
            self.assertEqual(self.calls.count("put-object"), int(verb in {"put-object", "head-object"}))

    def test_no_lifecycle_requires_exact_owner_bound_service_error(self):
        import subprocess
        from unittest.mock import patch
        import stage_test_release
        args = ("s3api", "get-bucket-lifecycle-configuration", "--bucket", self.coords[0],
                "--expected-bucket-owner", ACCOUNT)
        error = (b"An error occurred (NoSuchLifecycleConfiguration) when calling the "
                 b"GetBucketLifecycleConfiguration operation: The lifecycle configuration does not exist")
        with patch.object(subprocess, "run") as run:
            run.return_value = subprocess.CompletedProcess([], 254, b"", error)
            for read in (partial(plan.aws_json, {}, "Test provisioning readback"), stage_test_release.aws):
                self.assertIs(read(*args), release_storage.NO_LIFECYCLE)
                with self.assertRaises((plan.PlanError, ReleaseRefused)):
                    read(*args[:-1], "999999999999")
                for message in (error + b"\nwarning", b"AccessDenied", b"404"):
                    run.return_value.stderr = message
                    with self.assertRaises((plan.PlanError, ReleaseRefused)):
                        read(*args)
                run.return_value.stderr = error

    def test_rejected_ci_never_reaches_storage(self):
        staging.candidate_zip.side_effect = ReleaseRefused("unverified")
        with self.assertRaises(ReleaseRefused):
            self.inspect(self.store, self.work, ACCOUNT, "a"*40, self.coords)
        self.assertFalse(self.calls)

    def test_conditional_conflict_or_changed_history_never_retries(self):
        for conflict in ("put-object", "list-object-versions"):
            self.calls.clear()

            def race(service, action, *args):
                response = self.store(service, action, *args)
                if action == conflict and "put-object" in self.calls:
                    if action == "put-object":
                        raise plan.PlanError("conditional conflict")
                    response["Versions"][0]["VersionId"] = "competing-version"
                return response

            with self.subTest(conflict=conflict), self.assertRaises((ReleaseRefused, plan.PlanError)):
                self.stage(race, self.work, ACCOUNT, "a"*40, self.coords)
            self.assertEqual(self.calls.count("put-object"), 1)
            self.assertNotIn("head-object", self.calls)

    def test_existing_different_bytes_are_not_replaced(self):
        self.stage(self.store, self.work, ACCOUNT, "a"*40, self.coords)
        self.path.write_bytes(b"changed candidate")
        with self.assertRaisesRegex(ReleaseRefused, "differs"):
            self.inspect(self.store, self.work, ACCOUNT, "a"*40, self.coords)
        self.assertEqual(self.calls.count("put-object"), 1)

    def test_apply_never_republishes(self):
        self.assertIsNone(self.inspect(self.store, self.work, ACCOUNT, "a"*40, self.coords)["version"])
        self.assertNotIn("put-object", self.calls)

    def test_uncertain_completion_requires_readback_and_never_rewrites(self):
        def interrupted(*args):
            result = self.store(*args)
            if args[1] == "put-object":
                raise TimeoutError
            return result
        with self.assertRaises(TimeoutError):
            self.stage(interrupted, self.work, ACCOUNT, "a"*40, self.coords)
        self.inspect(self.store, self.work, ACCOUNT, "a"*40, self.coords)
        self.assertEqual(self.calls.count("put-object"), 1)
        self.assertEqual(self.calls[-1], "head-object")
