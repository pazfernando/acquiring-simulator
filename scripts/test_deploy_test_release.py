"""Exercise the executable release sequence using only synthetic provider adapters."""
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
from dataclasses import replace
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

import deploy_test_release as release
import package_candidate as candidate
import prepare_test_release_inputs as prepare
import provision_test as provision
from terraform_test_plan import SUBJECT as MANUAL_TEST_SUBJECT
from cutover_test_release import RunnerSmokeEvidence, SMOKE_CHECKS, SMOKE_WINDOW_SECONDS
from verify_test_release import (
    CONSOLE_SWITCH, CONSOLE_FILES, DEPENDENCIES, RELEASE_FUNCTIONS, RELEASE_FUNCTION_NAMES, ReleaseRefused, sha256,
)


ACCOUNT = "123456789012"
DIGEST = "a" * 64
COMMIT = "b" * 40
REPOSITORY = "pazfernando/acquiring-simulator"
IMMUTABLE_SUBJECT = "repo:pazfernando@819418/acquiring-simulator@1464183820:environment:test"
ROLE = f"arn:aws:iam::{ACCOUNT}:role/acq-sim-test-github-deploy"
BACKEND = {"bucket": "fixture-state", "key": "acq-sim/test/stack/terraform.tfstate", "lineage": "c" * 36}
ACL_KEY = f"arn:aws:kms:us-east-2:{ACCOUNT}:key/dddddddd-dddd-dddd-dddd-dddddddddddd"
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
                               f"arn:aws:sts::{ACCOUNT}:assumed-role/acq-sim-test-github-deploy/test-release"})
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
        if action == "get-bucket-location":
            assert arg("--expected-bucket-owner") == ACCOUNT and arg("--bucket") == BACKEND["bucket"]
            return json.dumps({"LocationConstraint": "us-east-1" if self.fault == "backend region" else "us-east-2"})
        if action == "get-bucket-encryption":
            assert arg("--expected-bucket-owner") == ACCOUNT
            algorithm = "aws:kms" if self.fault == "bucket KMS" else "AES256"
            return json.dumps({"ServerSideEncryptionConfiguration": {"Rules": [
                {"ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": algorithm}}
            ]}})
        if action == "put-object" and arg("--key").endswith(".test-release"):
            assert arg("--if-none-match") == "*" and arg("--server-side-encryption") == "AES256"
            assert "--ssekms-key-id" not in args and arg("--expected-bucket-owner") == ACCOUNT
            if self.locked:
                raise subprocess.CalledProcessError(1, "fake lock")
            self.locked = True
            return '{"ETag":"fixture-token","ServerSideEncryption":"AES256"}'
        if action == "delete-object":
            assert self.locked and arg("--if-match") == "fixture-token"
            self.locked = False
            return "{}"
        if action == "head-object" and arg("--key").endswith(".test-release"):
            assert self.locked
            return json.dumps({"ETag": "other" if self.fault == "marker ETag" else "fixture-token",
                               "ServerSideEncryption": "aws:kms" if self.fault == "marker KMS" else "AES256"})
        if action == "head-object" and arg("--key") == BACKEND["key"]:
            assert arg("--expected-bucket-owner") == ACCOUNT
            obj = {"VersionId": "state-v1", "ContentLength": 200, "ServerSideEncryption": "AES256"}
            if self.fault == "state KMS":
                obj["ServerSideEncryption"] = "aws:kms"
            if self.fault == "state missing encryption":
                del obj["ServerSideEncryption"]
            if self.fault == "state encryption conflict":
                obj["SSEKMSKeyId"] = ACL_KEY
            return json.dumps(obj)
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
            assert "-backend-config=encrypt=true" in options
            assert f'-backend-config=allowed_account_ids=["{ACCOUNT}"]' in options
            assert not any("kms_key_id" in option for option in options)
            assert "AWS_SSE_CUSTOMER_KEY" not in kwargs["env"]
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


class TestReleaseInputs(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        work = Path(directory.name)
        provenance = {
            "source_commit": COMMIT, "source_ref": "refs/heads/main", "workflow_run_id": "1",
            "workflow_run_attempt": "1", "repository": REPOSITORY,
            "workflow_ref": f"{REPOSITORY}/.github/workflows/ci.yml@refs/heads/main",
        }
        self.bundle = work / "bundle"
        shutil.copytree(candidate.ROOT / "console-ui", work / "console-ui")
        mapping = candidate.handlers(candidate.ROOT)
        for handler in mapping.values():
            member = work / "target/lambda" / (handler.split("::")[0].replace(".", "/") + ".class")
            member.parent.mkdir(parents=True, exist_ok=True)
            member.write_bytes(b"synthetic class contents")
        with patch.object(candidate, "handlers", return_value=mapping), patch.object(candidate, "validate_lambda"):
            candidate.package_release(self.bundle, provenance, work)

        self.inventory = work / "test-release-inventory.json"
        self.policy = work / "test-stage-policy.json"
        self.policy.write_text(json.dumps(POLICY))
        inputs = {
            "environment": "test", "aws_account_id": ACCOUNT, "aws_region": "us-east-2",
            "console_bucket_name": POLICY["console_bucket"], "state_bucket_arn": "arn:aws:s3:::fixture-state",
            "state_key": BACKEND["key"], "release_artifact_bucket_name": POLICY["artifact_bucket"],
            "legacy_state_bucket_names": ["fixture-historical-state"],
            "create_oidc_provider": False,
            "existing_oidc_provider_arn": f"arn:aws:iam::{ACCOUNT}:oidc-provider/token.actions.githubusercontent.com",
            "acl_truststore_uri": "s3://fixture-truststores/acl.pem",
            "processor_truststore_uri": "s3://fixture-truststores/processor.pem",
            "github_oidc_subject": IMMUTABLE_SUBJECT,
            "enable_test_live_trace": True,
            "test_live_demo_context": {"acquirerRef": "fixture-acquirer", "merchantRef": "fixture-merchant",
                                       "terminalRef": "fixture-terminal", "currency": "USD"},
            "test_service_subjects": {"console": "fixture-console", "acl": "fixture-acl"},
            **{f"{domain}_fqdn": f"{domain}.test.example" for domain in provision.DOMAINS},
            "test_acl_identity": {
                "parameter_name": "/test/fixture", "parameter_version": 1,
                "kms_key_arn": ACL_KEY, "assertion_key_id": "fixture",
                "extension_arn": "arn:aws:lambda:us-east-2:590474943231:layer:"
                                 "AWS-Parameters-and-Secrets-Lambda-Extension-Arm64:1",
            },
        }
        dependencies = {}
        for name, scope in DEPENDENCIES.items():
            arn = f"arn:aws:lambda:us-east-2:{ACCOUNT}:function:{name}-fixture:1"
            dependencies[name] = {"function_arn": arn, "scope": scope, "code_sha256": DIGEST,
                                  "owner_ref": "fixture"}
            inputs[f"{name}_backend_lambda_name"] = f"{name}-fixture"
            inputs[f"{name}_backend_lambda_invoke_arn"] = (
                f"arn:aws:apigateway:us-east-2:lambda:path/2015-03-31/functions/{arn}/invocations")
        raw = json.dumps(inputs)
        self.inventory.write_text(json.dumps({
            "schema_version": 1, "environment": "test", "region": "us-east-2", "account_id": ACCOUNT,
            "apply_role_arn": ROLE, "backend": BACKEND, "dependencies": dependencies,
            "stack_inputs_sha256": hashlib.sha256(raw.encode()).hexdigest(),
        }))
        self.env = {
            **{key.upper(): value for key, value in provenance.items()},
            "GITHUB_EVENT_NAME": "push", "GITHUB_REF": "refs/heads/main", "GITHUB_REF_PROTECTED": "true",
            "GITHUB_RUN_ATTEMPT": "1", "GITHUB_REPOSITORY": REPOSITORY, "GITHUB_RUN_ID": "1",
            "GITHUB_SHA": COMMIT, "EXPECTED_MANIFEST_SHA256": sha256(self.bundle / "release-manifest.json"),
            "APPROVED_TEST_INVENTORY_SHA256": sha256(self.inventory), "APPROVED_TEST_STAGE_SHA256": sha256(self.policy),
            "OUTSIDE_TEST_NAMES": "none", "AWS_ACCOUNT_ID": ACCOUNT,
            "EXPECTED_ARTIFACT_ID": "10",
            "TEST_STACK_INPUTS": raw,
        }
        self.branch = {"protected": True, "commit": {"sha": COMMIT}}
        command = patch.object(release, "command", side_effect=self.local_readback)
        command.start()
        self.addCleanup(command.stop)
        self.args = (self.bundle, self.inventory, self.policy)

    def local_readback(self, *args):
        if args == ("git", "rev-parse", "HEAD"):
            return COMMIT.encode()
        if args == ("git", "status", "--porcelain"):
            return b""
        self.assertEqual(args, ("gh", "api", f"repos/{REPOSITORY}/branches/main"))
        return json.dumps(self.branch).encode()

    def preparation_files(self):
        root = self.bundle.parent
        inventory = json.loads(self.inventory.read_bytes())
        del inventory["stack_inputs_sha256"]
        draft = root / "inventory-draft.json"
        draft.write_text(json.dumps(inventory), encoding="utf-8")
        private = root / "private-stack.json"
        private.write_bytes(self.env["TEST_STACK_INPUTS"].encode() + b"\r\n")
        return draft, private, root / "review"

    def run_preparation(self, draft, private, output, *, policy=None, account=ACCOUNT, umask=-1):
        return subprocess.run([
            sys.executable, "-B", prepare.__file__, "--inventory", str(draft),
            "--stage-policy", str(policy or self.policy), "--stack-inputs", str(private),
            "--output-dir", str(output), "--test-account", account,
        ], capture_output=True, text=True, timeout=10, umask=umask)

    def test_preparation_generates_exact_deterministic_inputs_for_public_and_writer_validators(self):
        draft, private, output = self.preparation_files()
        inventory_draft = json.loads(draft.read_bytes())
        inventory_draft["dependencies"]["acl"]["owner_ref"] = "ACL-123"
        draft.write_text(json.dumps(inventory_draft))
        private.write_bytes(private.read_bytes().rstrip()[:-1] + b', "finite": [{"number": 1e300}]}\r\n')
        result = self.run_preparation(draft, private, output, umask=0o022)
        self.assertEqual(result.returncode, 0, result.stderr)
        inventory, policy = output / prepare.INVENTORY, output / prepare.POLICY
        self.assertEqual({p.name for p in output.iterdir()}, {prepare.INVENTORY, prepare.POLICY})
        env = self.env | {
            "APPROVED_TEST_INVENTORY_SHA256": sha256(inventory),
            "APPROVED_TEST_STAGE_SHA256": sha256(policy),
        }
        self.assertIn(f"APPROVED_TEST_INVENTORY_SHA256={sha256(inventory)}", result.stdout)
        self.assertIn(f"APPROVED_TEST_STAGE_SHA256={sha256(policy)}", result.stdout)
        with patch.dict(os.environ, env, clear=True):
            del os.environ["TEST_STACK_INPUTS"]
            _, approved_inventory, approved_policy = release.load_approved_release(self.bundle, inventory, policy)
            self.assertEqual(approved_inventory["stack_inputs_sha256"], sha256(private))
            self.assertEqual(approved_inventory["dependencies"], inventory_draft["dependencies"])
            self.assertEqual(approved_policy, POLICY)
            os.environ["TEST_STACK_INPUTS"] = private.read_bytes().decode()
            _, _, _, config = release.load_request(self.bundle, inventory, policy)
            self.assertEqual(config["finite"], [{"number": 1e300}])
            os.environ["TEST_STACK_INPUTS"] = self.env["TEST_STACK_INPUTS"]
            with self.assertRaisesRegex(ValueError, "differs from the approved inventory"):
                release.load_request(self.bundle, inventory, policy)
        second = output.with_name("second")
        self.assertEqual(self.run_preparation(draft, private, second, umask=0o077).stdout, result.stdout)
        for directory in (output, second):
            self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)
            for path in (inventory, policy):
                candidate_file = directory / path.name
                self.assertEqual(stat.S_IMODE(candidate_file.stat().st_mode), 0o600)
                self.assertEqual(candidate_file.read_bytes(), path.read_bytes())
        self.assertNotEqual(self.run_preparation(draft, private, output).returncode, 0)
        self.assertEqual(sha256(inventory), env["APPROVED_TEST_INVENTORY_SHA256"])
        self.assertEqual(sha256(policy), env["APPROVED_TEST_STAGE_SHA256"])

    def test_preparation_and_release_reject_invalid_public_owner_ids(self):
        draft, private, output = self.preparation_files()
        inventory = json.loads(self.inventory.read_bytes())
        stack_pin = inventory.pop("stack_inputs_sha256")
        sentinel = "private-fixture-do-not-echo"
        for owner_ref in (
            "", 123, "A" * 33, f"private reference {sentinel}", f"https://example.invalid/{sentinel}",
            f"ACL-123\n{sentinel}", "ACL-é", "ACL_123", "ACL--123", "ExamplePassword=fixture",
            "AKIA" + "0" * 16,
        ):
            with self.subTest(owner_ref=owner_ref):
                inventory["dependencies"]["acl"]["owner_ref"] = owner_ref
                draft.write_text(json.dumps(inventory))
                result = self.run_preparation(draft, private, output)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("dependency owner_ref must be a short public ID", result.stderr)
                self.assertNotIn(sentinel, result.stdout + result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertFalse(output.exists())
                self.inventory.write_text(json.dumps(inventory | {"stack_inputs_sha256": stack_pin}))
                env = self.env | {"APPROVED_TEST_INVENTORY_SHA256": sha256(self.inventory)}
                with patch.dict(os.environ, env, clear=True), self.assertRaisesRegex(
                    ValueError, r"dependency owner_ref must be a short public ID$"
                ):
                    release.load_approved_release(*self.args)

    def test_preparation_and_writer_reject_nonfinite_nested_stack_numbers(self):
        draft, private, output = self.preparation_files()
        inventory = json.loads(self.inventory.read_bytes())
        raw = private.read_bytes().rstrip()
        sentinel = "private-fixture-do-not-echo"
        for number in ("1e400", "-1e400", "NaN", "Infinity", "-Infinity"):
            with self.subTest(number=number):
                invalid = raw[:-1] + f', "{sentinel}": [{{"number": {number}}}]}}\r\n'.encode()
                private.write_bytes(invalid)
                result = self.run_preparation(draft, private, output)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("invalid TEST_STACK_INPUTS JSON", result.stderr)
                self.assertNotIn(sentinel, result.stdout + result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertFalse(output.exists())
                self.inventory.write_text(json.dumps(inventory | {"stack_inputs_sha256": sha256(private)}))
                env = self.env | {"APPROVED_TEST_INVENTORY_SHA256": sha256(self.inventory),
                                  "TEST_STACK_INPUTS": invalid.decode()}
                with patch.dict(os.environ, env, clear=True), self.assertRaisesRegex(
                    ValueError, r"^invalid TEST_STACK_INPUTS JSON$"
                ):
                    release.load_request(*self.args)

    def test_preparation_rejects_wrong_bindings_and_never_echoes_private_data(self):
        draft, private, output = self.preparation_files()
        good = json.loads(private.read_bytes())
        sentinel = "private-fixture-do-not-echo"
        for delta, reason in (
            ({"github_oidc_subject": sentinel}, "identity, backend or publication policy"),
            ({"release_artifact_bucket_name": sentinel}, "identity, backend or publication policy"),
            ({"legacy_state_bucket_names": [BACKEND["bucket"]]}, "bucket bindings must be separate"),
            ({"state_kms_key_arn": sentinel}, "obsolete test state CMK"),
            ({"acl_backend_lambda_invoke_arn": sentinel}, "different synthetic dependency"),
            ({"test_console_release_sha256": sentinel}, "release coordinates"),
            ({"test_acl_identity": good["test_acl_identity"] | {"parameter_name": [sentinel]}},
             "missing or invalid test_acl_identity"),
        ):
            with self.subTest(reason=reason):
                private.write_text(json.dumps(good | delta), encoding="utf-8")
                result = self.run_preparation(draft, private, output)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(reason, result.stderr)
                self.assertNotIn(sentinel, result.stdout + result.stderr)
                self.assertFalse(output.exists())
        private.write_text(f'{{"secret":"{sentinel}","secret":', encoding="utf-8")
        result = self.run_preparation(draft, private, output)
        self.assertIn("invalid TEST_STACK_INPUTS JSON", result.stderr)
        self.assertNotIn(sentinel, result.stdout + result.stderr)
        self.assertFalse(output.exists())

    def test_first_stack_and_update_require_the_same_live_trace_inputs(self):
        good = json.loads(self.env["TEST_STACK_INPUTS"])
        inventory = json.loads(self.inventory.read_bytes())
        target = {"account_id": ACCOUNT, "state_bucket": BACKEND["bucket"],
                  "console_bucket": POLICY["console_bucket"], "artifact_bucket": POLICY["artifact_bucket"]}
        root = candidate.ROOT / "infra/terraform/envs/stack"
        variables = set().union(*(re.findall(r'^variable "([^"]+)"', file.read_text(), re.M)
                                  for file in root.glob("*.tf")))
        invalid = (
            ("enable_test_live_trace", False),
            ("enable_test_live_trace", "true"),
            ("test_live_demo_context", {"acquirerRef": "fixture-acquirer"}),
            ("test_service_subjects", good["test_service_subjects"] | {"acl": ""}),
            ("test_acl_identity", good["test_acl_identity"] | {"parameter_version": True}),
            ("test_acl_identity", good["test_acl_identity"] | {"parameter_name": ["/test/fixture"]}),
            ("test_acl_identity", good["test_acl_identity"] | {"kms_key_arn": ACL_KEY.replace(ACCOUNT, "000000000000")}),
        )
        cases = [(None, good)]
        cases.extend((key, {k: v for k, v in good.items() if k != key}) for key in (
            "enable_test_live_trace", "test_live_demo_context", "test_service_subjects", "test_acl_identity",
        ))
        cases.extend((key, good | {key: value}) for key, value in invalid)
        directory = TemporaryDirectory(dir="/tmp")
        self.addCleanup(directory.cleanup)
        private = Path(directory.name).resolve() / "first-stack-inputs.json"
        private.touch(mode=0o600)
        for key, inputs in cases:
            with self.subTest(key=key, missing=key not in inputs):
                raw = json.dumps(inputs) + "\r\n"
                private.write_bytes(raw.encode())
                reviewed_digest = sha256(private)
                self.inventory.write_text(json.dumps(inventory | {"stack_inputs_sha256": reviewed_digest}))
                initial_inputs = provision.read_pinned(private, reviewed_digest)
                env = self.env | {"TEST_STACK_INPUTS": raw,
                                  "APPROVED_TEST_INVENTORY_SHA256": sha256(self.inventory)}
                with patch.dict(os.environ, env, clear=True):
                    if key is None:
                        provision.verify_stack_inputs(initial_inputs, target, variables)
                        prepare.check_stack(initial_inputs, inventory, POLICY)
                        self.assertEqual(release.load_request(*self.args)[3], initial_inputs)
                    else:
                        with self.assertRaisesRegex(ReleaseRefused, key):
                            provision.verify_stack_inputs(initial_inputs, target, variables)
                        with self.assertRaisesRegex(ReleaseRefused, key):
                            prepare.check_stack(initial_inputs, inventory, POLICY)
                        with self.assertRaisesRegex(ReleaseRefused, key):
                            release.load_request(*self.args)

    def test_preparation_rejects_examples_and_wrong_independent_account(self):
        draft, private, output = self.preparation_files()
        examples = candidate.ROOT / "infra/terraform/examples"
        inventory_example = examples / "test-release-inventory.example.json"
        policy_example = examples / "test-stage-policy.example.json"
        for result in (
            self.run_preparation(inventory_example, private, output),
            self.run_preparation(draft, private, output, policy=policy_example),
        ):
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Replace all placeholders", result.stderr)
        wrong_account = self.run_preparation(draft, private, output, account="000000000000")
        self.assertNotEqual(wrong_account.returncode, 0)
        self.assertIn("unknown test account", wrong_account.stderr)
        self.assertFalse(output.exists())

    def test_valid_public_inputs_then_writer_stops_before_identity_without_smoke(self):
        public_env = self.env.copy()
        del public_env["TEST_STACK_INPUTS"]
        with patch.dict(os.environ, public_env, clear=True):
            digest, inventory, policy = release.load_approved_release(*self.args)
        self.assertEqual((digest, inventory["account_id"], policy),
                         (self.env["EXPECTED_MANIFEST_SHA256"], ACCOUNT, POLICY))
        with patch.dict(os.environ, self.env, clear=True):
            _, _, _, inputs = release.load_request(*self.args)
        self.assertEqual(inputs["github_oidc_subject"], MANUAL_TEST_SUBJECT)

        output = self.bundle.parent / "step-output"
        argv = ["deploy_test_release.py", *map(str, self.args), "--preflight"]
        with patch.dict(os.environ, self.env | {"GITHUB_OUTPUT": str(output)}, clear=True), \
                patch.object(release, "download_run_bundle"), \
                patch.object(sys, "argv", argv), patch.object(release, "deploy") as deploy, \
                patch("sys.stderr") as stderr, self.assertRaises(SystemExit) as error:
            release.main()
        self.assertEqual(error.exception.code, 1)
        self.assertIn("approved staged test smoke runner and identity are unavailable",
                      stderr.write.call_args.args[0])
        self.assertFalse(output.exists())
        deploy.assert_not_called()

    def test_public_entrypoint_verifies_downloaded_bytes_without_stack_or_aws(self):
        env = self.env.copy()
        del env["TEST_STACK_INPUTS"]
        for altered in (False, True):
            bundle = self.bundle.parent / f"download-{altered}"

            def download(*args):
                if args[:2] == ("gh", "api") and args[-1].endswith("| .id"):
                    return b"10\n"
                if args[:3] == ("gh", "run", "download"):
                    self.assertEqual(args[-1], str(bundle))
                    shutil.copytree(self.bundle, bundle)
                    if altered:
                        manifest = bundle / "release-manifest.json"
                        manifest.write_bytes(manifest.read_bytes() + b"\n")
                    return b""
                return self.local_readback(*args)

            argv = ["deploy_test_release.py", str(bundle), str(self.inventory), str(self.policy),
                    "--public-preflight"]
            with self.subTest(altered=altered), patch.dict(os.environ, env, clear=True), \
                    patch.object(release, "command", side_effect=download), patch.object(sys, "argv", argv), \
                    patch.object(release, "aws") as aws, patch("sys.stdout") as stdout, patch("sys.stderr") as stderr:
                if altered:
                    with self.assertRaises(SystemExit) as refused:
                        release.main()
                    self.assertEqual(refused.exception.code, 1)
                    self.assertIn("manifest differs from the trusted producer", stderr.write.call_args.args[0])
                else:
                    release.main()
                    self.assertIn("Verified local release manifest", stdout.write.call_args_list[0].args[0])
                aws.assert_not_called()

    def test_writer_rejects_changed_stack_bytes_without_printing_them(self):
        private_input = "unapproved private fixture"
        with patch.dict(os.environ, self.env | {"TEST_STACK_INPUTS": private_input}, clear=True), \
                self.assertRaisesRegex(ValueError, "TEST_STACK_INPUTS differs") as refused:
            release.load_request(*self.args)
        self.assertNotIn(private_input, str(refused.exception))

    def test_writer_refuses_repinned_state_and_identity_mismatches(self):
        for change, message in (
            ({"state_key": "test/different.tfstate"}, "approved test target"),
            ({"release_artifact_bucket_name": "different-artifacts"}, "approved test target"),
            ({"create_oidc_provider": True}, "reuse the approved test OIDC provider"),
            ({"legacy_state_bucket_names": None}, "must be separate"),
            ({"legacy_state_bucket_names": [BACKEND["bucket"]]}, "must be separate"),
            ({"legacy_state_bucket_names": [POLICY["console_bucket"]]}, "must be separate"),
            ({"legacy_state_bucket_names": [POLICY["artifact_bucket"]]}, "must be separate"),
            ({"legacy_state_bucket_names": ["fixture-truststores"]}, "must be separate"),
        ):
            with self.subTest(change=change):
                raw = json.dumps(json.loads(self.env["TEST_STACK_INPUTS"]) | change)
                inventory = json.loads(self.inventory.read_text())
                self.inventory.write_text(json.dumps(inventory | {
                    "stack_inputs_sha256": hashlib.sha256(raw.encode()).hexdigest(),
                }))
                with patch.dict(os.environ, self.env | {
                    "TEST_STACK_INPUTS": raw, "APPROVED_TEST_INVENTORY_SHA256": sha256(self.inventory),
                }, clear=True), patch.object(release, "aws") as aws_call, \
                        self.assertRaisesRegex(ValueError, message):
                    release.load_request(*self.args)
                aws_call.assert_not_called()

    def test_rejects_noncanonical_repinned_stack_subject(self):
        inventory = json.loads(self.inventory.read_text())
        inputs = json.loads(self.env["TEST_STACK_INPUTS"])
        for subject in (
            "repo:pazfernando/acquiring-simulator:environment:test",
            IMMUTABLE_SUBJECT.replace("acquiring-simulator", "other-repository"),
            IMMUTABLE_SUBJECT.replace("pazfernando", "other-owner"),
            IMMUTABLE_SUBJECT.replace("@819418/", "@1/"),
            IMMUTABLE_SUBJECT.replace("@1464183820:", "@1:"),
            IMMUTABLE_SUBJECT.replace(":environment:test", ":environment:production"),
            IMMUTABLE_SUBJECT.replace(":environment:test", ":ref:refs/heads/main"),
        ):
            raw = json.dumps(inputs | {"github_oidc_subject": subject})
            self.inventory.write_text(json.dumps(inventory | {
                "stack_inputs_sha256": hashlib.sha256(raw.encode()).hexdigest(),
            }))
            with self.subTest(subject=subject), patch.dict(os.environ, self.env | {
                "TEST_STACK_INPUTS": raw, "APPROVED_TEST_INVENTORY_SHA256": sha256(self.inventory),
            }, clear=True), self.assertRaisesRegex(ValueError, "canonical immutable test environment"):
                release.load_request(*self.args)

    def test_legacy_values_cannot_change_verified_writer_outputs(self):
        output = self.bundle.parent / "step-output"
        obsolete = dict.fromkeys(("AWS_ROLE_ARN", "AWS_REGION", "ENVIRONMENT", "OIDC_SUBJECT",
                                  "TF_STATE_BUCKET", "TF_STATE_KEY"), "conflicting legacy value")
        argv = ["deploy_test_release.py", *map(str, self.args), "--preflight"]
        with patch.dict(os.environ, self.env | obsolete | {"GITHUB_OUTPUT": str(output)}, clear=True), \
                patch.object(release, "download_run_bundle") as download, \
                patch.object(release, "resolve_smoke_runner", return_value=lambda: None), \
                patch.object(release, "aws") as aws, patch.object(sys, "argv", argv):
            release.main()
        download.assert_called_once_with(self.bundle)
        aws.assert_not_called()
        self.assertEqual(output.read_text(), f"account_id={ACCOUNT}\nrole_arn={ROLE}\nregion=us-east-2\n")

    def test_download_requires_exact_unexpired_producer_id_in_current_run(self):
        destination = self.bundle.parent / "download"
        with patch.dict(os.environ, self.env, clear=True):
            with patch.object(release, "command", side_effect=[b"10\n", b""]) as command:
                release.download_run_bundle(destination)
                lookup, download = [call.args for call in command.call_args_list]
                self.assertEqual(lookup[:4], ("gh", "api", f"repos/{REPOSITORY}/actions/runs/1/artifacts",
                                              "--paginate"))
                self.assertIn(f'.name == "bundle-{COMMIT}-1" and .expired == false', lookup[-1])
                self.assertEqual(download, ("gh", "run", "download", "1", "--repo", REPOSITORY, "--name",
                                            f"bundle-{COMMIT}-1", "--dir", str(destination)))
            for ids in (b"", b"11\n", b"10\n10\n"):
                with self.subTest(ids=ids), patch.object(release, "command", return_value=ids) as command:
                    with self.assertRaisesRegex(ValueError, "differs from the trusted producer"):
                        release.download_run_bundle(destination)
                    command.assert_called_once()
            with patch.dict(os.environ, {"EXPECTED_ARTIFACT_ID": "10\nextra"}), \
                    patch.object(release, "command") as command:
                with self.assertRaisesRegex(ValueError, "invalid producer artifact ID"):
                    release.download_run_bundle(destination)
                command.assert_not_called()

    def test_rejects_obsolete_state_key_inputs(self):
        with patch.dict(os.environ, self.env | {"TF_STATE_KMS_KEY_ARN": ACL_KEY}, clear=True):
            with self.assertRaisesRegex(ValueError, "obsolete test variable"):
                release.load_request(*self.args)
        inventory = json.loads(self.inventory.read_text())
        raw = json.dumps(json.loads(self.env["TEST_STACK_INPUTS"]) | {"state_kms_key_arn": ACL_KEY})
        self.inventory.write_text(json.dumps(inventory | {
            "stack_inputs_sha256": hashlib.sha256(raw.encode()).hexdigest(),
        }))
        with patch.dict(os.environ, self.env | {"TEST_STACK_INPUTS": raw,
                        "APPROVED_TEST_INVENTORY_SHA256": sha256(self.inventory)}, clear=True):
            with self.assertRaisesRegex(ValueError, "obsolete test stack state CMK input"):
                release.load_request(*self.args)

    def test_rejects_non_main_release_even_with_canonical_environment_subject(self):
        with patch.dict(os.environ, self.env | {"GITHUB_REF": "refs/heads/other"}, clear=True):
            with self.assertRaisesRegex(ValueError, "initial protected main"):
                release.load_request(*self.args)

    def test_missing_inputs_report_together_without_values(self):
        self.inventory.unlink()
        self.policy.unlink()
        env = self.env | {"APPROVED_TEST_INVENTORY_SHA256": "", "APPROVED_TEST_STAGE_SHA256": "bad-digest",
                          "AWS_ACCOUNT_ID": "", "TEST_STACK_INPUTS": ""}
        with patch.dict(os.environ, env, clear=True), self.assertRaises(ValueError) as error:
            release.load_approved_release(*self.args, writer=True)
        for name in ("APPROVED_TEST_INVENTORY_SHA256", "APPROVED_TEST_STAGE_SHA256", "AWS_ACCOUNT_ID",
                     "TEST_STACK_INPUTS", str(self.inventory), str(self.policy)):
            self.assertIn(name, str(error.exception))
        self.assertNotIn("bad-digest", str(error.exception))

    def test_rejects_missing_files_or_unapproved_bytes_independently(self):
        for path in (self.inventory, self.policy):
            original = path.read_bytes()
            with self.subTest(path=path), patch.dict(os.environ, self.env, clear=True):
                path.unlink()
                with self.assertRaisesRegex(ValueError, f"missing reviewed file .*{path.name}"):
                    release.load_approved_release(*self.args)
                path.write_bytes(original + b"\n")
                with self.assertRaisesRegex(ValueError, f"{path.name}: unapproved"):
                    release.load_approved_release(*self.args)
                path.write_bytes(original)
        self.policy.write_text(json.dumps(POLICY | {"console_bucket": POLICY["artifact_bucket"]}))
        with patch.dict(os.environ, self.env | {"APPROVED_TEST_STAGE_SHA256": sha256(self.policy)}, clear=True):
            with self.assertRaisesRegex(ValueError, "invalid or overlapping publication buckets"):
                release.load_approved_release(*self.args)

    def test_rejects_wrong_account_and_missing_scope_evidence(self):
        for overrides, message in (
            ({"AWS_ACCOUNT_ID": "222222222222"}, "unknown test account"),
            ({"OUTSIDE_TEST_NAMES": ""}, "invalid repository/organization variable scope check"),
        ):
            with self.subTest(message=message), patch.dict(os.environ, self.env | overrides, clear=True):
                with self.assertRaisesRegex(ValueError, message):
                    release.load_request(*self.args)

    def test_rejects_collisions_for_all_retained_names_regardless_of_value(self):
        for name in ("AWS_ACCOUNT_ID", "APPROVED_TEST_INVENTORY_SHA256", "APPROVED_TEST_STAGE_SHA256"):
            for value in (self.env[name], "different"):
                with self.subTest(name=name, value=value), patch.dict(
                    os.environ, self.env | {"OUTSIDE_TEST_NAMES": name, name: value}, clear=True
                ), self.assertRaisesRegex(ValueError, f"variable collisions: {name}") as refused:
                    release.load_request(*self.args)
                self.assertNotIn(value, str(refused.exception).split("variable collisions:")[-1])

    def test_rejects_wrong_role_and_crossed_pins(self):
        pins = {"APPROVED_TEST_INVENTORY_SHA256": sha256(self.policy),
                "APPROVED_TEST_STAGE_SHA256": sha256(self.inventory)}
        for name, value in pins.items():
            with self.subTest(name=name), patch.dict(os.environ, self.env | {name: value}, clear=True):
                with self.assertRaisesRegex(ValueError, "unapproved"):
                    release.load_request(*self.args)
        inventory = json.loads(self.inventory.read_text())
        self.inventory.write_text(json.dumps(inventory | {"apply_role_arn": ROLE + "-other"}))
        with patch.dict(os.environ, self.env | {"APPROVED_TEST_INVENTORY_SHA256": sha256(self.inventory)}, clear=True):
            with self.assertRaisesRegex(ValueError, "missing test role"):
                release.load_request(*self.args)

    def test_rejects_other_artifact_run_and_attempt(self):
        manifest = self.bundle / "release-manifest.json"
        original = manifest.read_bytes()
        for key in ("workflow_run_id", "workflow_run_attempt"):
            with self.subTest(key=key):
                manifest.write_text(json.dumps(json.loads(original) | {key: "2"}))
                with patch.dict(os.environ, self.env | {"EXPECTED_MANIFEST_SHA256": sha256(manifest)}, clear=True):
                    with self.assertRaisesRegex(ValueError, "release producer mismatch"):
                        release.load_approved_release(*self.args)

    def test_rejects_unprotected_or_moved_main(self):
        with patch.dict(os.environ, self.env, clear=True):
            for branch in ({"protected": False, "commit": {"sha": COMMIT}},
                           {"protected": True, "commit": {"sha": "f" * 40}}):
                with self.subTest(branch=branch):
                    self.branch = branch
                    with self.assertRaisesRegex(ValueError, "no longer current protected main"):
                        release.load_approved_release(*self.args)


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
                patch.object(release, "download_run_bundle"), \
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
                      "drift", "stale state", "stale main", "unapproved create", "marker ETag", "marker KMS"):
            with self.subTest(fault=fault):
                adapter = FakeAdapters(fault)
                with self.assertRaises((ValueError, subprocess.CalledProcessError)):
                    self.run_release(adapter)
                self.assertNotIn(("tf", "apply"), adapter.calls)
                self.assertEqual(adapter.code, OLD_CODE)
                self.assertTrue(adapter.locked)

    def test_non_sse_s3_or_wrong_target_is_refused_before_init(self):
        for fault in ("backend region", "bucket KMS", "state KMS", "state missing encryption",
                      "state encryption conflict"):
            with self.subTest(fault=fault):
                adapter = FakeAdapters(fault)
                with self.assertRaises(ValueError):
                    self.run_release(adapter)
                self.assertNotIn(("tf", "init"), adapter.calls)
                self.assertNotIn(("s3api", "put-object"), adapter.calls)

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
