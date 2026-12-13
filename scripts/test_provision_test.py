"""Synthetic first-provisioning and lifecycle checks; no provider subprocesses."""
from argparse import Namespace
from copy import deepcopy
from datetime import datetime, timezone
from io import BytesIO
import json
from pathlib import Path
import tarfile
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, patch

import provision_test as provision
from test_lifecycle import PENDING, READY, read_mode
from verify_test_release import ReleaseRefused, sha256


ACCOUNT = "123456789012"
TARGET = {
    "environment": "test", "region": "us-east-2", "account_id": ACCOUNT,
    "state_bucket": "fixture-test-state", "artifact_bucket": "fixture-test-artifacts",
    "console_bucket": "fixture-test-console", "source_commit": "a" * 40,
    "bootstrap_role": f"arn:aws:iam::{ACCOUNT}:role/FixtureBootstrap",
    "provision_role": f"arn:aws:iam::{ACCOUNT}:role/FixtureProvision",
    "manifest_sha256": "b" * 64, "run_id": "42", "artifact_id": "17",
    "artifact_version": "fixture-version", "dependency_code_sha256": {"acl": "c" * 64, "processor": "d" * 64},
}
ARTIFACT = {"bucket": TARGET["artifact_bucket"], "key": "test.zip",
            "version": "fixture-version", "sha256_b64": "fixture-code-digest"}


def change(address, after, kind="aws_s3_bucket"):
    return {"address": address, "mode": "managed", "type": kind,
            "change": {"before": None, "actions": ["create"], "after": after}}


def saved_plan(changes):
    return {"format_version": "1.2", "terraform_version": "1.17.2",
            "applyable": True, "complete": True, "errored": False, "resource_changes": changes}


class ProvisioningChecks(unittest.TestCase):
    def test_lifecycle_exact_values(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "mode"
            with self.assertRaises(FileNotFoundError):
                read_mode(path)
            for accepted in (PENDING, READY):
                path.write_text(accepted + "\n")
                self.assertEqual(read_mode(path), accepted)
            for rejected in ("", "READY\n", "ready", "ready\npending-first-provisioning\n"):
                path.write_text(rejected)
                with self.assertRaises(ValueError):
                    read_mode(path)
            path.write_text(READY + "\n")
            linked = path.with_name("symlink")
            linked.symlink_to(path)
            with self.assertRaises(ValueError):
                read_mode(linked)

    def test_production_and_wrong_identity_refused(self):
        provision.validate_target(TARGET)
        for update in ({"environment": "production"}, {"region": "us-east-1"},
                       {"provision_role": provision.test_deploy_role_arn(ACCOUNT)}):
            with self.assertRaises(ReleaseRefused):
                provision.validate_target(TARGET | update)
        for identity in (
            {"Account": "000000000000", "Arn": f"arn:aws:sts::{ACCOUNT}:assumed-role/FixtureProvision/operator"},
            {"Account": ACCOUNT, "Arn": f"arn:aws:sts::{ACCOUNT}:assumed-role/acq-sim-test-github-deploy/writer"},
        ):
            with self.assertRaises(ReleaseRefused):
                provision.verify_identity(MagicMock(return_value=identity), TARGET, "stack")

    @patch.object(provision, "verify_private_bucket")
    def test_fresh_backend_uses_positive_list_and_refuses_partial_history_or_denial(self, _bucket):
        read = MagicMock(return_value={})
        provision.verify_fresh_backend(read, TARGET)
        read.assert_called_once_with("s3api", "list-object-versions", "--bucket", TARGET["state_bucket"],
                                     "--expected-bucket-owner", ACCOUNT)
        lock = provision.STATE_KEY + ".tflock"
        read.return_value = {"Versions": [{"Key": lock, "IsLatest": False}],
                             "DeleteMarkers": [{"Key": lock, "IsLatest": True}]}
        provision.verify_fresh_backend(read, TARGET)
        for listing in (
            {"Versions": [{"Key": lock, "IsLatest": True}]},
            {"Versions": [{"Key": provision.STATE_KEY + ".test-release", "IsLatest": True}]},
            {"DeleteMarkers": [{"Key": provision.STATE_KEY, "IsLatest": True}]},
            {"IsTruncated": True}, {"NextToken": "unread"},
        ):
            read.return_value = listing
            with self.subTest(listing=listing), self.assertRaises(ReleaseRefused):
                provision.verify_fresh_backend(read, TARGET)
        read.side_effect = provision.PlanError("denied")
        with self.assertRaises(provision.PlanError):
            provision.verify_fresh_backend(read, TARGET)

    def test_existing_console_bucket_or_dns_refuses_plan(self):
        read = MagicMock(return_value={"Buckets": [{"Name": TARGET["console_bucket"]}]})
        with self.assertRaisesRegex(ReleaseRefused, "already exists"):
            provision.verify_prerequisites(read, {}, TARGET, set())
        read.side_effect = [{"Buckets": []}, {"ResourceRecordSets": [{"Name": "console.test.example."}]}]
        with self.assertRaisesRegex(ReleaseRefused, "DNS names"):
            provision.verify_prerequisites(read, {"dns_zone_id": "fixture"}, TARGET, {"console.test.example"})

    def test_fresh_create_only_stack_pins_every_function_and_disables_activation(self):
        code = {"s3_bucket": ARTIFACT["bucket"], "s3_key": ARTIFACT["key"],
                "s3_object_version": ARTIFACT["version"], "source_code_hash": ARTIFACT["sha256_b64"]}
        plan = saved_plan([change(address, code, "aws_lambda_function") for address in provision.RELEASE_FUNCTIONS]
                          + [change(provision.CONSOLE_SWITCH, {"code": "return request;"}, "aws_cloudfront_function")])
        plan["prior_state"] = {"values": {"root_module": {"resources": [{"mode": "data"}]}}}
        self.assertEqual(len(provision.check_create_plan(plan, "stack", ARTIFACT)), 6)
        for index, update in (
            (0, {"actions": ["update"]}), (0, {"actions": ["delete", "create"]}),
            (0, {"importing": {"id": "existing"}}),
            (1, {"after": code | {"s3_object_version": "wrong"}}),
            (-1, {"after": {"code": "/releases/test/digest"}}),
        ):
            unsafe = deepcopy(plan)
            unsafe["resource_changes"][index]["change"].update(update)
            with self.assertRaises(ReleaseRefused):
                provision.check_create_plan(unsafe, "stack", ARTIFACT)
        plan["prior_state"]["values"]["root_module"]["resources"].append({"mode": "managed"})
        with self.assertRaises(ReleaseRefused):
            provision.check_create_plan(plan, "stack", ARTIFACT)

    def test_bootstrap_approval_binds_exact_plan_and_invalid_approval_precedes_cloud(self):
        with TemporaryDirectory() as directory:
            work = Path(directory).resolve()
            plan = work / "bootstrap.tfplan"
            plan.touch(0o600)
            evidence = work / "evidence.json"
            receipt = work / "bootstrap.review.json"
            now = datetime.now(timezone.utc)
            inventory = {
                "phase": "bootstrap", "target_sha256": "a" * 64, "inputs_sha256": None,
                "checked_at": now.isoformat(), "checks": {
                    name: {"result": "clear", "evidence_sha256": "1" * 64}
                    for name in provision.COVERAGE["bootstrap"]
                },
            }
            provision.write_json(evidence, inventory)
            provision.write_json(receipt, {
                "phase": "bootstrap", "target_sha256": "a" * 64, "inventory_sha256": sha256(evidence),
                "inputs_sha256": None, "plan_sha256": sha256(plan), "creates": ["aws_s3_bucket.state"],
            })
            evidence.chmod(0o600)
            receipt.chmod(0o600)
            args = Namespace(operation="bootstrap-apply", inputs=None, inputs_sha256=None,
                             target_sha256="a" * 64, inventory=evidence, inventory_sha256=sha256(evidence),
                             approved_review_sha256="0" * 64)
            with patch.object(provision, "command") as command:
                with self.assertRaisesRegex(ReleaseRefused, "independently reviewed SHA-256"):
                    provision.execute_phase(args, TARGET, work, work, work)
                args.approved_review_sha256 = sha256(receipt)
                plan.write_text("changed saved plan")
                with self.assertRaisesRegex(ReleaseRefused, "exact saved plan"):
                    provision.execute_phase(args, TARGET, work, work, work)
                command.assert_not_called()
            inventory["checks"]["state-bucket-and-history"]["result"] = "ambiguous"
            with self.assertRaises(ReleaseRefused):
                provision.check_inventory(inventory, "bootstrap", "a" * 64, None, now)

    def test_first_bootstrap_uses_saved_plan_after_approval_and_refuses_replay(self):
        with TemporaryDirectory() as directory:
            work = Path(directory).resolve()
            archive = BytesIO()
            with tarfile.open(fileobj=archive, mode="w"):
                pass
            evidence = work / "evidence.json"
            provision.write_json(evidence, {
                "phase": "bootstrap", "target_sha256": "a" * 64, "inputs_sha256": None,
                "checked_at": datetime.now(timezone.utc).isoformat(), "checks": {
                    name: {"result": "clear", "evidence_sha256": "1" * 64}
                    for name in provision.COVERAGE["bootstrap"]
                },
            })
            evidence.chmod(0o600)
            args = Namespace(operation="bootstrap-plan", inputs=None, inputs_sha256=None,
                             target_sha256="a" * 64, inventory=evidence, inventory_sha256=sha256(evidence),
                             approved_review_sha256=None)
            calls = []

            def command(*argv, **_kwargs):
                if argv[:2] == ("git", "archive"):
                    return archive.getvalue()
                calls.append(argv[2:])
                if argv[2] == "plan":
                    output = Path(argv[-1].removeprefix("-out="))
                    output.write_bytes(b"synthetic saved plan")
                    output.chmod(0o600)
                if argv[2] == "show":
                    return json.dumps(saved_plan([change("aws_s3_bucket.state", {})])).encode()
                return b""

            scratch = work / "scratch"
            scratch.mkdir()
            following = work / "following"
            following.mkdir()
            with (patch.object(provision, "command", side_effect=command),
                  patch.object(provision, "aws_environment", return_value={}),
                  patch.object(provision, "verify_identity"),
                  patch.object(provision, "owned_bucket_absent"),
                  patch.object(provision, "verify_source"),
                  patch.object(provision, "verify_fresh_backend") as fresh):
                provision.execute_phase(args, TARGET, work, scratch, work)
                self.assertEqual([call[0] for call in calls], ["init", "plan", "show"])
                args.operation = "bootstrap-apply"
                args.approved_review_sha256 = sha256(work / "bootstrap.review.json")
                (work / "bootstrap.review.json").chmod(0o600)
                provision.execute_phase(args, TARGET, work, following, work)
                self.assertEqual([call[0] for call in calls], ["init", "plan", "show", "init", "show", "apply"])
                self.assertEqual(calls[-1][-1], str(work / "bootstrap.tfplan"))
                fresh.assert_called_once()
                with self.assertRaisesRegex(ReleaseRefused, "previous apply attempt"):
                    provision.execute_phase(args, TARGET, work, following, work)


if __name__ == "__main__":
    unittest.main()
