"""Synthetic dispatch and first-provisioning checks. No live providers."""
import base64
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, patch

import provision_test as provision
from test_lifecycle import PENDING, READY, read_mode
from test_terraform_test_plan import BACKEND, enrolled, workload_fixture
from test_terraform_root import guard_state, guard_plan
from verify_test_release import ReleaseRefused

ARTIFACT = {"bucket": "fixture-artifacts", "key": "test.zip",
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

    def test_fresh_create_only_stack_pins_every_function_and_disables_activation(self):
        code = {"s3_bucket": ARTIFACT["bucket"], "s3_key": ARTIFACT["key"],
                "s3_object_version": ARTIFACT["version"], "source_code_hash": ARTIFACT["sha256_b64"]}
        plan = saved_plan([change(address, code, "aws_lambda_function") for address in provision.RELEASE_FUNCTIONS]
                          + [change(provision.CONSOLE_SWITCH, {"code": "return request;"}, "aws_cloudfront_function")])
        plan["prior_state"] = {"values": {"root_module": {"resources": [{"mode": "data"}]}}}
        self.assertEqual(len(provision.check_create_plan(plan, "stack", BACKEND, ARTIFACT)), 6)
        provider = change("module.identity.aws_iam_openid_connect_provider.github[0]", {},
                          "aws_iam_openid_connect_provider")
        with self.assertRaisesRegex(provision.PlanError, "deployment identity"):
            provision.check_create_plan(saved_plan(plan["resource_changes"] + [provider]), "stack", BACKEND, ARTIFACT)
        for index, update in (
            (0, {"actions": ["update"]}), (0, {"actions": ["delete", "create"]}),
            (0, {"importing": {"id": "existing"}}),
            (1, {"after": code | {"s3_object_version": "wrong"}}),
            (-1, {"after": {"code": "/releases/test/digest"}}),
        ):
            unsafe = deepcopy(plan)
            unsafe["resource_changes"][index]["change"].update(update)
            with self.assertRaises(ReleaseRefused):
                provision.check_create_plan(unsafe, "stack", BACKEND, ARTIFACT)
        plan["prior_state"]["values"]["root_module"]["resources"].append({"mode": "managed"})
        with self.assertRaises(ReleaseRefused):
            provision.check_create_plan(plan, "stack", BACKEND, ARTIFACT)

    def test_pending_stack_does_not_need_release_enrollment(self):
        env = {k: v for k, v in enrolled().items() if not k.endswith("_ARTIFACT")}
        env.update(GITHUB_SHA="a"*40, CANDIDATE_RUN="12", CANDIDATE_ARTIFACT="23",
                   CANDIDATE_MANIFEST="b"*64, LAMBDA_OBJECT_VERSION="pinned",
                   ACL_CODE_SHA256="c"*64, PROCESSOR_CODE_SHA256="d"*64)
        inputs = provision.candidate_inputs(env, BACKEND)[-1]
        self.assertNotIn("test_console_release_sha256", inputs)
        self.assertEqual(inputs["console_api_artifact"]["version"], "pinned")
        for field in ("CANDIDATE_RUN", "CANDIDATE_ARTIFACT", "ACL_CODE_SHA256", "LAMBDA_OBJECT_VERSION"):
            with self.assertRaises(ReleaseRefused):
                provision.candidate_inputs(env | {field: ""}, BACKEND)
        with self.assertRaises(provision.PlanError):
            provision.candidate_inputs(env | {"TF_TEST_ENABLE_TEST_LIVE_TRACE": "true"}, BACKEND)

    @patch.object(provision.subprocess, "run")
    def test_only_explicit_bucket_absence_is_fresh(self, run):
        result = run.return_value
        result.returncode = 254
        result.stderr = b"An error occurred (NoSuchBucket) when calling the GetBucketLocation operation: absent"
        provision.verify_absent_bucket({}, ())
        for status, message in ((0, b""), (254, b"AccessDenied"), (1, result.stderr)):
            result.returncode, result.stderr = status, message
            with self.assertRaises(ReleaseRefused):
                provision.verify_absent_bucket({}, ())

    @patch.object(provision, "verify_private_bucket")
    def test_fresh_requires_complete_history_and_no_current_lock(self, _private):
        key = BACKEND["state_key"]
        read = MagicMock(return_value={"IsTruncated": False})
        provision.verify_fresh_backend(read, (), key)
        lock = {"Key": key + ".tflock", "IsLatest": True}
        read.return_value = {"IsTruncated": False, "Versions": [lock | {"IsLatest": False}],
                             "DeleteMarkers": [lock]}
        provision.verify_fresh_backend(read, (), key)
        for bad in ({"Versions": [lock]}, {"Versions": [{"Key": key, "IsLatest": False}]},
                    {"DeleteMarkers": [{"Key": key, "IsLatest": True}]},
                    {"NextToken": "unread"}, {"IsTruncated": True}, {"IsTruncated": None}):
            read.return_value = {"IsTruncated": False} | bad
            with self.assertRaises(ReleaseRefused):
                provision.verify_fresh_backend(read, (), key)
        read.side_effect = provision.PlanError("denied")
        with self.assertRaises(provision.PlanError):
            provision.verify_fresh_backend(read, (), key)

    def test_identity_state_and_plan_refuse_existing_or_imported_ownership(self):
        role = BACKEND["role"]
        for kind in ("aws_iam_role", "aws_iam_policy", "aws_iam_role_policy_attachment",
                     "aws_iam_openid_connect_provider"):
            item = change(f"module.identity.{kind}.deploy", {}, kind)
            with self.assertRaises(ReleaseRefused):
                guard_plan(saved_plan([item]), role, ReleaseRefused)
            with self.assertRaises(ReleaseRefused):
                guard_state({"resources": [dict(item, module="module.identity", name="deploy",
                                                instances=[])]}, role, ReleaseRefused)
        item = change("module.api.aws_iam_role_policy_attachment.runtime",
                      {"role": "FixtureWriter"}, "aws_iam_role_policy_attachment")
        with self.assertRaises(ReleaseRefused):
            guard_plan(saved_plan([item]), role, ReleaseRefused)

    def test_versioned_dependencies_match_both_arns_and_code(self):
        inputs = workload_fixture()
        pins = {"acl": "b"*64, "processor": "c"*64}
        responses = [{"ResourceRecordSets": []}]
        for name, pin in pins.items():
            responses.append({"FunctionArn": f"arn:aws:lambda:us-east-2:{BACKEND['account']}:function:test-{name}:3",
                              "CodeSha256": base64.b64encode(bytes.fromhex(pin)).decode(), "State": "Active"})
        provision.verify_dependencies(MagicMock(side_effect=responses), inputs, pins)
        for index, delta in ((0, {"ResourceRecordSets": [{"Name": "console.test.example."}]}),
                             (1, {"State": "Pending"}), (1, {"FunctionArn": "unversioned"}),
                             (2, {"CodeSha256": "changed"})):
            bad = deepcopy(responses)
            bad[index].update(delta)
            with self.assertRaises(ReleaseRefused):
                provision.verify_dependencies(MagicMock(side_effect=bad), inputs, pins)

    @patch.object(provision, "verify_private_bucket")
    def test_first_object_requires_verified_zip_bytes_and_version(self, _private):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "lambda.zip"
            path.write_bytes(b"fixture")
            checksum = base64.b64encode(bytes.fromhex(provision.sha256(path))).decode()
            receipt = dict(ChecksumSHA256=checksum, ContentLength=7, ServerSideEncryption="AES256",
                           VersionId=ARTIFACT["version"])
            read = MagicMock(return_value=receipt)
            self.assertEqual(provision.verify_artifact(read, path, ARTIFACT, BACKEND["account"])["sha256_b64"],
                             checksum)
            for bad in ({"VersionId": "other"}, {"ContentLength": 8}, {"ChecksumSHA256": "changed"},
                        {"ServerSideEncryption": "aws:kms"}, {"DeleteMarker": True}):
                read.return_value = receipt | bad
                with self.assertRaises(ReleaseRefused):
                    provision.verify_artifact(read, path, ARTIFACT, BACKEND["account"])

    @patch.object(provision, "command")
    def test_approval_must_follow_independent_success_on_current_revision(self, command):
        with TemporaryDirectory() as directory:
            event = Path(directory) / "event"
            event.write_text(json.dumps({"sender": {"id": 819418, "type": "User"}}))
            env = dict(OPERATION="APPLY", GITHUB_ACTOR_ID="819418", GITHUB_ACTOR="pazfernando",
                       GITHUB_EVENT_PATH=str(event), GITHUB_SHA="a"*40, GITHUB_RUN_ID="13",
                       TF_TEST_PRIVATE_BUCKET="private-test", APPROVAL="APPROVE:test:bootstrap:12:"+"b"*64)
            repo = {"id": 1464183820}
            record = dict(id=12, event="workflow_dispatch", head_branch="main", head_sha=env["GITHUB_SHA"],
                          path=".github/workflows/terraform.yml", run_attempt=1, status="completed",
                          conclusion="success", repository=repo, head_repository=repo, actor={"id": 7})
            command.return_value = json.dumps(record)
            self.assertEqual(provision.operation(env), ("bootstrap", "12", "b"*64))
            for delta in ({"APPROVAL": ""}, {"GITHUB_ACTOR_ID": "7"}, {"TF_TEST_PRIVATE_BUCKET": ""},
                          {"GITHUB_RUN_ID": "12"}, {"APPROVAL": env["APPROVAL"].replace("test", "production")}):
                with self.assertRaises(ReleaseRefused):
                    provision.operation(env | delta)
            for delta in ({"actor": {"id": 819418}}, {"conclusion": "failure"}, {"run_attempt": 2},
                          {"head_sha": "c"*40}, {"event": "push"}):
                command.return_value = json.dumps(record | delta)
                with self.assertRaises(ReleaseRefused):
                    provision.operation(env)

    def test_bootstrap_consumes_exact_bytes_once_without_replanning(self):
        binding = BACKEND | {"custody": "private-test"}
        env = dict(PATH="/offline", AWS_ACCESS_KEY_ID="fixture", AWS_SECRET_ACCESS_KEY="fixture",
                   AWS_SESSION_TOKEN="fixture", GITHUB_SHA="a"*40, GITHUB_RUN_ID="13")
        rendered = saved_plan([change(address, {"bucket": binding["state_bucket"]})
                               for address in provision.BOOTSTRAP_CREATES])
        calls = []
        attempted = []

        def aws(_env, _stage, service, action, *args):
            if service == "sts":
                return {"Account": binding["account"], "Arn": "arn:aws:sts::" + binding["account"]
                        + ":assumed-role/FixtureWriter/" + provision.SESSION}
            if action == "list-object-versions":
                return {"IsTruncated": False, "Versions": attempted}
            if action == "get-object":
                Path(args[-1]).write_bytes(b"approved")
                return {"VersionId": "v1", "ServerSideEncryption": "AES256"}
            self.assertEqual(action, "put-object")
            self.assertIn("--if-none-match", args)
            attempted.append({"Key": args[args.index("--key")+1]})
            return {"VersionId": "v2", "ServerSideEncryption": "AES256", "ChecksumSHA256": args[-1]}

        def tf(_tool, _root, verb, *args, **kwargs):
            calls.append(verb)
            if verb == "apply":
                self.assertEqual(Path(args[-1]).read_bytes(), b"approved")
                self.assertIn("-lock=true", args)
                self.assertTrue(attempted)
            return json.dumps(rendered)

        with (TemporaryDirectory() as directory, patch.object(provision, "aws_json", aws),
              patch.object(provision, "verify_private_bucket"), patch.object(provision, "verify_absent_bucket"),
              patch.object(provision, "require_current_main"), patch.object(provision, "command", tf),
              patch.object(provision, "operation") as operation):
            env["RUNNER_TEMP"] = directory
            plan = Path(directory) / "original"
            plan.write_bytes(b"approved")
            digest = provision.review_digest("bootstrap", "12", env["GITHUB_SHA"], binding, None, plan)
            operation.return_value = ("bootstrap", "12", digest)
            args = (env, binding, "bootstrap", None, "12")
            with self.assertRaises(ReleaseRefused):
                provision.run_phase(*args, "c"*64)
            self.assertFalse(attempted)
            provision.run_phase(*args, digest)
            with self.assertRaisesRegex(ReleaseRefused, "previous apply"):
                provision.run_phase(*args, digest)
            self.assertEqual(calls, ["init", "init", "show", "apply"])
