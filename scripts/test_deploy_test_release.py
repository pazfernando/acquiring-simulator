"""Exercise the executable release sequence using only synthetic provider adapters."""
import base64
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from dataclasses import replace
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

import deploy_test_release as release
from cutover_test_release import RunnerSmokeEvidence, SMOKE_CHECKS, SMOKE_WINDOW_SECONDS
from verify_test_release import CONSOLE_SWITCH, CONSOLE_FILES, RELEASE_FUNCTIONS, RELEASE_FUNCTION_NAMES


ACCOUNT = "123456789012"
DIGEST = "a" * 64
COMMIT = "b" * 40
ROLE = f"arn:aws:iam::{ACCOUNT}:role/synthetic-role"
BACKEND = {"bucket": "fixture-state", "key": "test/stack.tfstate", "lineage": "c" * 36,
           "kms_key_arn": f"arn:aws:kms:us-east-2:{ACCOUNT}:key/" + "d" * 36}
POLICY = {"artifact_bucket": "fixture-artifacts", "console_bucket": "fixture-console"}
OLD_CODE = "request.uri = '/auth/callback.html';\nreturn request;"
PREFIX = f"/releases/test/{DIGEST}"
NEW_CODE = (
    f"request.uri = '{PREFIX}/auth/callback.html';\n"
    "if (request.uri !== '/config.json') {\n"
    f"  request.uri = '{PREFIX}' + request.uri;\n"
    "}\nreturn request;"
)


class FakeAdapters:
    def __init__(self, fault=None):
        self.objects = {}
        self.serial = 1
        self.code = OLD_CODE
        self.calls = []
        self.plan = None
        self.saved = None
        self.locked = fault == "occupied lock"
        self.fault = fault
        self.checksum = None

    def aws(self, service, action, *args):
        self.calls.append((service, action))

        def arg(flag):
            return args[args.index(flag) + 1]

        if (service, action) == ("sts", "get-caller-identity"):
            return json.dumps({"Account": ACCOUNT, "Arn":
                               f"arn:aws:sts::{ACCOUNT}:assumed-role/synthetic-role/test-release"})
        if service == "cloudfront":
            Path(args[-1]).write_text(self.code)
            return "{}"
        if service == "ssm":
            assert "--no-with-decryption" in args
            return json.dumps({"ARN": f"arn:aws:ssm:us-east-2:{ACCOUNT}:parameter/test/fixture",
                               "Version": 1, "Type": "SecureString"})
        if service == "lambda":
            if action == "wait":
                return ""
            return json.dumps({"FunctionArn": arg("--function-name"), "State": "Active",
                               "LastUpdateStatus": "Successful",
                               "CodeSha256": self.checksum if self.fault != "Lambda readback" else "wrong"})
        if action == "get-bucket-versioning":
            return '{"Status":"Enabled"}'
        if action == "put-object" and arg("--key").endswith(".test-release"):
            assert arg("--if-none-match") == "*"
            if self.locked:
                raise subprocess.CalledProcessError(1, "fake lock")
            self.locked = True
            return '{"ETag":"fixture-token"}'
        if action == "delete-object":
            assert self.locked and arg("--if-match") == "fixture-token"
            self.locked = False
            return "{}"
        if action == "head-object" and arg("--key").endswith(".test-release"):
            assert self.locked
            return '{"ETag":"fixture-token"}'
        location = (arg("--bucket"), arg("--key"))
        if action == "put-object":
            assert self.locked and arg("--if-none-match") == "*" and location not in self.objects
            body = Path(arg("--body")).read_bytes()
            digest = base64.b64encode(hashlib.sha256(body).digest()).decode()
            assert digest == arg("--checksum-sha256")
            if location[1].endswith("/lambda.zip"):
                self.checksum = digest
            self.objects[location] = {"VersionId": "version-1", "ContentLength": len(body),
                                      "ContentType": arg("--content-type"), "ChecksumSHA256": digest}
            return json.dumps(self.objects[location])
        if action == "head-object":
            obj = self.objects[location]
            if "--version-id" not in args and self.fault == "static bytes":
                obj = obj | {"VersionId": "another-version"}
            return json.dumps(obj)
        raise AssertionError((service, action))

    def command(self, executable, *args, **kwargs):
        assert executable == "terraform"
        operation, *options = args[1:]
        self.calls.append(("tf", operation))
        if operation == "init":
            assert "-backend-config=use_lockfile=true" in options and "-lockfile=readonly" in options
            return b""
        if operation == "state":
            assert options == ["pull"]
            return json.dumps({"lineage": BACKEND["lineage"], "serial": self.serial, "resources": [{
                "module": "module.console", "mode": "managed", "type": "aws_cloudfront_function",
                "name": "spa_fallback", "instances": [{"attributes": {
                    "name": "acq-sim-test-spa-fallback", "publish": True, "code": self.code}}],
            }]}).encode()
        if operation == "plan":
            config = json.loads(Path(next(arg[10:] for arg in options if arg.startswith("-var-file="))).read_text())
            activation = config["test_console_release_sha256"] == DIGEST
            updates = []
            for address, key in RELEASE_FUNCTIONS.items():
                deployed = config[key]
                after = {"function_name": RELEASE_FUNCTION_NAMES[address], "s3_bucket": deployed["bucket"],
                         "s3_key": deployed["key"], "s3_object_version": deployed["version"],
                         "source_code_hash": deployed["sha256_b64"]}
                if self.fault == "wrong target":
                    after["function_name"] = "acq-sim-production-console-api"
                updates.append(self.change(address, "aws_lambda_function",
                                           after if activation else after | {"s3_key": "old"}, after))
            before = {"name": "acq-sim-test-spa-fallback", "publish": True, "code": OLD_CODE}
            updates.append(self.change(CONSOLE_SWITCH, "aws_cloudfront_function", before,
                                       before | ({"code": NEW_CODE} if activation else {})))
            self.plan = {"format_version": "1.2", "errored": False, "complete": True, "applyable": True,
                         "resource_changes": updates}
            if self.fault == "drift":
                self.plan["resource_drift"] = updates[:1]
            if self.fault == "unapproved create":
                updates[0]["change"]["actions"] = ["create"]
            self.saved = Path(next(arg[5:] for arg in options if arg.startswith("-out=")))
            self.saved.write_text(json.dumps(self.plan))
            assert self.saved.parent.stat().st_mode & 0o077 == 0
            return b""
        if operation == "show":
            assert options == ["-json", str(self.saved)]
            raw = self.saved.read_bytes()
            if self.fault == "plan bytes":
                self.saved.write_bytes(raw + b" ")
            if self.fault == "stale state":
                self.serial += 1
            return raw
        if operation == "apply":
            assert options[-1] == str(self.saved) and "-lock-timeout=1m" in options and self.locked
            if self.fault == "apply failure":
                raise subprocess.CalledProcessError(1, "fake apply")
            self.serial += 1
            self.code = self.plan["resource_changes"][-1]["change"]["after"]["code"]
            return b""
        raise AssertionError(operation)

    @staticmethod
    def change(address, resource_type, before, after):
        return {"address": address, "mode": "managed", "type": resource_type, "change": {
            "actions": ["no-op" if before == after else "update"],
            "before": before, "after": after, "after_unknown": {},
        }}

    def main(self):
        if self.fault == "stale main" and ("tf", "show") in self.calls:
            raise ValueError("stale main")

    def smoke(self, request, stage_receipt):
        self.calls.append(("runner", "smoke"))
        assert self.locked and self.code == OLD_CODE
        assert self.calls.count(("tf", "apply")) == 1
        assert ("lambda", "wait") in self.calls
        assert request.stage_receipt_sha256 == hashlib.sha256(stage_receipt).hexdigest()
        if self.fault == "missing smoke":
            return None
        evidence = RunnerSmokeEvidence(request, hashlib.sha256(b"synthetic smoke report").hexdigest(),
                                       dict.fromkeys(SMOKE_CHECKS, True), 1000, 1000)
        if self.fault == "failed smoke":
            return replace(evidence, checks=evidence.checks | {"purchase_outcome": False})
        if self.fault == "wrong smoke candidate":
            return replace(evidence, request=replace(request, candidate_sha256="f" * 64))
        if self.fault == "wrong smoke target":
            return replace(evidence, request=replace(request, account="000000000000"))
        if self.fault == "wrong smoke reservation":
            return replace(evidence, request=replace(request, reservation="other-writer"))
        if self.fault == "predates runtime apply":
            return replace(evidence, started_at=999)
        return evidence


class TestDeployRelease(unittest.TestCase):
    def run_release(self, adapter, *, through_cli=False):
        with TemporaryDirectory() as directory:
            bundle = Path(directory)
            (bundle / "lambda").mkdir()
            (bundle / "lambda/lambda.zip").write_bytes(b"synthetic Lambda package")
            (bundle / "console").mkdir()
            with ZipFile(bundle / "console/console.zip", "w") as archive:
                for name in CONSOLE_FILES:
                    archive.writestr(name, f"synthetic {name}")
            inventory = {"account_id": ACCOUNT, "region": "us-east-2", "apply_role_arn": ROLE,
                         "backend": BACKEND, "dependencies": {}}
            inputs = {"test_acl_identity": {"parameter_name": "/test/fixture", "parameter_version": 1}}
            cutover_time = 1000 + SMOKE_WINDOW_SECONDS if adapter.fault == "expired smoke" else 1001
            with patch.dict(os.environ, {"GITHUB_SHA": COMMIT, "GITHUB_RUN_ID": "1",
                                         "GITHUB_REPOSITORY": "synthetic/repository"}, clear=True), \
                    patch.object(release, "aws", adapter.aws), \
                    patch("stage_test_release.aws", adapter.aws), \
                    patch.object(release, "command", adapter.command), \
                    patch.object(release, "require_current_main", adapter.main), \
                    patch.object(release, "time", side_effect=[1000, cutover_time]):
                if through_cli:
                    with patch.object(release, "load_request", return_value=(DIGEST, inventory, POLICY, inputs)), \
                            patch.object(release, "resolve_smoke_runner", return_value=adapter.smoke), \
                            patch.object(sys, "argv", ["deploy_test_release.py", str(bundle), "inventory", "policy"]):
                        release.main()
                else:
                    release.deploy(bundle, DIGEST, inventory, POLICY, inputs, smoke_runner=adapter.smoke)

    def test_saved_code_plan_and_then_static_plan_are_applied(self):
        adapter = FakeAdapters()
        self.run_release(adapter, through_cli=True)
        self.assertEqual(adapter.code, NEW_CODE)
        self.assertFalse(adapter.locked)
        self.assertEqual([op for service, op in adapter.calls if service == "tf"],
                         ["init", "state", "state", "plan", "show", "state", "apply",
                          "state", "state", "plan", "show", "state", "apply", "state"])
        self.assertEqual(adapter.calls.count(("lambda", "wait")), len(RELEASE_FUNCTIONS))
        self.assertEqual(adapter.calls.count(("runner", "smoke")), 1)
        self.assertFalse(adapter.saved.exists())

    def test_workflow_entrypoint_rejects_missing_failed_mismatched_or_stale_smoke(self):
        for fault in ("missing smoke", "failed smoke", "wrong smoke candidate", "wrong smoke target",
                      "wrong smoke reservation", "predates runtime apply", "expired smoke"):
            with self.subTest(fault=fault):
                adapter = FakeAdapters(fault)
                with patch("sys.stderr"), self.assertRaises(SystemExit) as refused:
                    self.run_release(adapter, through_cli=True)
                self.assertEqual(refused.exception.code, 1)
                self.assertEqual(adapter.calls.count(("runner", "smoke")), 1)
                self.assertEqual(adapter.calls.count(("tf", "apply")), 1)
                self.assertEqual(adapter.code, OLD_CODE)
                self.assertTrue(adapter.locked)
                self.assertFalse(adapter.saved.exists())

    def test_real_unconfigured_runner_refuses_preflight_without_cloud(self):
        with patch.object(sys, "argv", ["deploy_test_release.py", "bundle", "inventory", "policy", "--preflight"]), \
                patch.object(release, "load_request", return_value=(DIGEST, {}, {}, {})), \
                patch.object(release, "aws") as aws, patch("sys.stderr") as stderr, \
                self.assertRaises(SystemExit) as refused:
            release.main()
        self.assertEqual(refused.exception.code, 1)
        self.assertIn("approved staged test smoke runner and identity are unavailable",
                      stderr.write.call_args.args[0])
        aws.assert_not_called()

    def test_preapply_rejections_never_write_state_or_activate(self):
        for fault in ("occupied lock", "wrong target", "static bytes", "plan bytes",
                      "drift", "stale state", "stale main", "unapproved create"):
            with self.subTest(fault=fault):
                adapter = FakeAdapters(fault)
                with self.assertRaises((ValueError, subprocess.CalledProcessError)):
                    self.run_release(adapter)
                self.assertNotIn(("tf", "apply"), adapter.calls)
                self.assertEqual(adapter.code, OLD_CODE)
                self.assertTrue(adapter.locked)

    def test_partial_failure_blocks_activation_and_leaves_durable_marker(self):
        for fault in ("apply failure", "Lambda readback"):
            with self.subTest(fault=fault):
                adapter = FakeAdapters(fault)
                with self.assertRaises((ValueError, subprocess.CalledProcessError)):
                    self.run_release(adapter)
                self.assertEqual(adapter.calls.count(("tf", "apply")), 1)
                self.assertEqual(adapter.code, OLD_CODE)
                self.assertTrue(adapter.locked)
                self.assertFalse(adapter.saved.exists())

    def test_pr_and_rerun_refuse_before_cloud(self):
        for event, attempt in (("pull_request", "1"), ("push", "2")):
            with self.subTest(event=event, attempt=attempt), \
                    patch.dict(os.environ, {"GITHUB_EVENT_NAME": event, "GITHUB_RUN_ATTEMPT": attempt},
                               clear=True), \
                    patch.object(release, "aws") as aws:
                with self.assertRaisesRegex(ValueError, "initial protected main"):
                    release.load_request(Path("unused"), Path("unused"), Path("unused"))
                aws.assert_not_called()
