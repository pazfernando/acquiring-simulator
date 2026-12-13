"""Synthetic dispatch and first-provisioning checks. No live providers."""
import base64
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
import io
import json
import os
from pathlib import Path
import subprocess
import sys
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
            return json.dumps(rendered)

        def apply(plan, root, env):
            calls.append("apply")
            self.assertEqual(plan.read_bytes(), b"approved")
            self.assertTrue(attempted)

        with (TemporaryDirectory() as directory, patch.object(provision, "aws_json", aws),
              patch.object(provision, "apply_process", apply),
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


class FirstDispatch(unittest.TestCase):
    """Exercise bind and execute with synthetic tool responses and private storage."""

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        event = self.work / "event"
        event.write_text(json.dumps({"sender": {"type": "User", "id": 819418}}))
        self.env = enrolled() | dict(
            RUNNER_TEMP=temp.name, GITHUB_EVENT_PATH=str(event), GITHUB_OUTPUT=str(self.work / "output"),
            PATH="/offline", HOME=temp.name, GH_TOKEN="fixture", GITHUB_ACTIONS="true",
            GITHUB_REF_PROTECTED="true", GITHUB_EVENT_NAME="workflow_dispatch", GITHUB_RUN_ATTEMPT="1",
            GITHUB_REPOSITORY=provision.TEST_REPOSITORY, GITHUB_REF="refs/heads/main", GITHUB_SHA="a"*40,
            GITHUB_RUN_ID="202", GITHUB_ACTOR="planner", GITHUB_ACTOR_ID="17", OPERATION="FIRST_PLAN",
            CANDIDATE_RUN="101", CANDIDATE_ARTIFACT="105", CANDIDATE_MANIFEST="b"*64,
            LAMBDA_OBJECT_VERSION="pinned", ACL_CODE_SHA256="c"*64, PROCESSOR_CODE_SHA256="d"*64,
            TF_TEST_PRIVATE_BUCKET="private-test", OUTSIDE_PRIVATE=provision.scope_digest(""),
            AWS_ACCESS_KEY_ID="fixture", AWS_SECRET_ACCESS_KEY="fixture", AWS_SESSION_TOKEN="fixture",
            ACTIONS_ID_TOKEN_REQUEST_TOKEN="private", ACTIONS_ID_TOKEN_REQUEST_URL="private",
            TEST_STACK_INPUTS="private")
        self.objects, self.verbs, self.downloads, self.main_checks = {}, [], [], []
        self.planner = 17
        self.failure = None
        self.denied = set()
        self.enterContext(patch.object(provision.subprocess, "run", self.tool))
        self.enterContext(patch.object(provision.subprocess, "Popen", self.apply))
        self.enterContext(patch.object(provision, "aws_json", self.aws))
        for name in ("verify_absent_bucket", "verify_private_bucket", "verify_dependencies"):
            self.enterContext(patch.object(provision, name))
        self.enterContext(patch.object(provision, "verify_bundle", return_value="b"*64))
        self.enterContext(patch.object(provision, "verify_artifact", return_value=ARTIFACT))
        self.addCleanup(os.umask, os.umask(0o077))

    def aws(self, env, stage, service, action, *args):
        if service == "sts":
            return {"Account": BACKEND["account"], "Arn": "arn:aws:sts::" + BACKEND["account"]
                    + ":assumed-role/FixtureWriter/" + provision.SESSION}
        bucket = args[args.index("--bucket")+1]
        if action == "list-object-versions":
            prefix = args[args.index("--prefix")+1] if "--prefix" in args else ""
            return {"IsTruncated": False, "Versions": [{"Key": key} for b, key in self.objects
                                                       if b == bucket and key.startswith(prefix)]}
        key = bucket, args[args.index("--key")+1]
        receipt = {"VersionId": "v1", "ServerSideEncryption": "AES256"}
        if action == "get-object":
            Path(args[-1]).write_bytes(self.objects[key])
            return receipt
        self.assertEqual(action, "put-object")
        self.assertEqual(args[args.index("--if-none-match")+1], "*")
        self.assertEqual(args[args.index("--server-side-encryption")+1], "AES256")
        if bucket in self.denied and key[1].endswith("errored.tfstate"):
            raise provision.PlanError("private diagnostic")
        self.assertNotIn(key, self.objects)
        self.objects[key] = Path(args[args.index("--body")+1]).read_bytes()
        return receipt | {"ChecksumSHA256": args[-1]}

    def tool(self, args, *, env, **kwargs):
        def result(value):
            data = value if isinstance(value, bytes) else json.dumps(value).encode()
            return subprocess.CompletedProcess(args, 0, stdout=data)

        if args[0] in ("git", "gh"):
            keys = {"PATH", "HOME", "GH_TOKEN"} if args[0] == "gh" else {"PATH", "HOME"}
            self.assertEqual(env, {k: self.env[k] for k in keys})
            if args[0] == "git":
                return result(self.env["GITHUB_SHA"].encode())
            if args[2].endswith("/branches/main"):
                self.main_checks.append(os.environ["GITHUB_RUN_ID"])
                return result({"protected": True, "commit": {"sha": self.env["GITHUB_SHA"]}})
            if args[1] == "run":
                self.downloads.append(args[3])
                return result(b"")
            if args[2].endswith("/artifacts"):
                return result(b"105")
            run = int(args[2].split("/")[-1])
            repo = {"id": 1464183820}
            return result(dict(id=run, event="push" if run == 101 else "workflow_dispatch",
                               path=".github/workflows/" + ("ci.yml" if run == 101 else "terraform.yml"),
                               head_sha=self.env["GITHUB_SHA"], head_branch="main", run_attempt=1,
                               status="completed", conclusion="success", repository=repo,
                               head_repository=repo, actor={"id": self.planner}))
        self.assertEqual(args[0], "terraform")
        self.verbs.append(args[2])
        if args[2] == "plan":
            Path(args[-1].removeprefix("-out=")).write_bytes(b"reviewed")
        if args[2] == "show":
            if self.prefix.endswith("/bootstrap/"):
                return result(saved_plan([change(a, {"bucket": BACKEND["state_bucket"]})
                                          for a in provision.BOOTSTRAP_CREATES]))
            code = dict(s3_bucket=ARTIFACT["bucket"], s3_key=ARTIFACT["key"],
                        s3_object_version=ARTIFACT["version"], source_code_hash=ARTIFACT["sha256_b64"])
            return result(saved_plan([change(a, code, "aws_lambda_function") for a in provision.RELEASE_FUNCTIONS]
                                     + [change(provision.CONSOLE_SWITCH, {"code": "inactive"})]))
        return result(b"")

    def apply(self, args, **kwargs):
        self.verbs.append(args[1])
        self.assertIn("-lock=true", args)
        self.assertEqual(kwargs["stdout"], subprocess.DEVNULL)
        self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
        self.assertEqual(Path(args[-1]).read_bytes(), b"reviewed")
        self.assertTrue(self.objects["private-test", self.prefix+"attempt"].startswith(b"303:"))
        manager = MagicMock()
        process = manager.__enter__.return_value

        def wait(timeout):
            if not self.failure:
                return 0
            if isinstance(self.failure, (KeyboardInterrupt, subprocess.TimeoutExpired)):
                if timeout == 600:
                    raise self.failure
                process.send_signal.assert_called_once_with(provision.signal.SIGINT)
            (kwargs["cwd"] / "errored.tfstate").write_bytes(b"private emergency state")
            return 1

        process.wait.side_effect = wait
        return manager

    prefix = "first-test/fixture-test-state/stack/"

    def dispatch(self, mode, expected=0, **delta):
        out = io.StringIO()
        with (patch.dict(os.environ, self.env | delta, clear=True), patch.object(sys, "argv", ["script", mode]),
              redirect_stdout(out), redirect_stderr(out)):
            status = provision.main()
        self.assertNotIn("private emergency state", out.getvalue())
        self.assertNotIn("private diagnostic", out.getvalue())
        self.assertEqual(status, expected, out.getvalue())
        return out.getvalue()

    def plan(self):
        self.dispatch("bind")
        ref = self.dispatch("execute").split("Private review reference: ")[1].strip()
        phase = provision.PHASES[self.env["OPERATION"]]
        self.assertRegex(ref, rf"^test:{phase}:202:[a-f0-9]{{64}}$")
        self.assertEqual(self.objects, {("private-test", self.prefix+"plans/202.tfplan"): b"reviewed"})
        self.env.update(OPERATION="APPLY", GITHUB_RUN_ID="303", GITHUB_ACTOR_ID="819418",
                        GITHUB_ACTOR="pazfernando", APPROVAL="APPROVE:"+ref)

    def test_stack_exact_plan_three_runs_and_provenance_environments(self):
        self.plan()
        self.dispatch("bind")
        self.dispatch("execute")
        self.assertEqual(self.main_checks, ["202"]*3 + ["303"]*3)
        self.assertEqual(self.downloads, ["101", "101"])
        self.assertIn("previous apply", self.dispatch("execute", 1))
        self.assertEqual(self.verbs, ["init", "plan", "show", "init", "show", "apply"])
        self.assertEqual(len(self.objects), 2)

    def test_approval_tampering_fails_before_reservation(self):
        self.plan()
        approval = self.env["APPROVAL"]
        self.dispatch("bind", 1, APPROVAL=approval.replace(":202:", ":101:"), CANDIDATE_RUN="202")
        self.planner = 819418
        self.dispatch("bind", 1)
        self.planner = 17
        for delta in (dict(CANDIDATE_RUN="202"), dict(ACL_CODE_SHA256="e"*64),
                      dict(APPROVAL=approval.rsplit(":", 1)[0]+":"+"0"*64)):
            self.dispatch("execute", 1, **delta)
        self.objects["private-test", self.prefix+"plans/202.tfplan"] = b"altered"
        self.assertIn("saved plan", self.dispatch("execute", 1))
        self.assertEqual(len(self.objects), 1)
        self.assertNotIn("apply", self.verbs)

    def test_custody_exclusions_before_credentials_or_writes(self):
        for phase in ("BOOTSTRAP_PLAN", "FIRST_PLAN"):
            for mode in ("bind", "execute"):
                for field, value in (("LEGACY_STATE_BUCKET_NAMES", '["private-test"]'),
                                     ("LEGACY_STATE_BUCKET_NAMES", ""), ("LEGACY_STATE_BUCKET_NAMES", "{}"),
                                     ("ACL_TRUSTSTORE_URI", "s3://private-test/acl.pem"),
                                     ("PROCESSOR_TRUSTSTORE_URI", "s3://private-test/processor.pem"),
                                     ("CONSOLE_BUCKET_NAME", "private-test"),
                                     ("RELEASE_ARTIFACT_BUCKET_NAME", "private-test")):
                    self.dispatch(mode, 1, OPERATION=phase, **{"TF_TEST_"+field: value})
        self.assertFalse((self.work / "output").exists())
        self.assertFalse(self.objects or self.verbs)
        self.dispatch("bind", OPERATION="BOOTSTRAP_PLAN", TF_TEST_LEGACY_STATE_BUCKET_NAMES="[]")

    def test_emergency_state_private_and_attempt_retained(self):
        self.plan()
        self.failure = provision.ReleaseRefused("private diagnostic")
        self.assertIn("incident 303", self.dispatch("execute", 1))
        self.assertEqual(self.objects["private-test", self.prefix+"incidents/303/errored.tfstate"],
                         b"private emergency state")
        self.assertIn("previous apply", self.dispatch("execute", 1))
        self.assertEqual(self.verbs.count("apply"), 1)

    def test_bootstrap_emergency_survives_backend_failure(self):
        self.env["OPERATION"] = "BOOTSTRAP_PLAN"
        self.prefix = "first-test/fixture-test-state/bootstrap/"
        self.plan()
        self.failure = True
        self.assertIn("private custody", self.dispatch("execute", 1))
        self.assertEqual(self.objects["private-test", self.prefix+"incidents/303/errored.tfstate"],
                         b"private emergency state")
        self.assertFalse(list(self.work.rglob("errored.tfstate")))
        self.assertIn("previous apply", self.dispatch("execute", 1))

    def test_bootstrap_never_writes_recovery_to_unverified_new_bucket(self):
        self.env["OPERATION"] = "BOOTSTRAP_PLAN"
        self.prefix = "first-test/fixture-test-state/bootstrap/"
        self.plan()
        self.failure = True
        self.denied.add("private-test")

        def only_custody(read, args):
            if args[1] == BACKEND["state_bucket"]:
                raise provision.PlanError("private diagnostic")

        provision.verify_private_bucket.side_effect = only_custody
        self.assertIn("runner only", self.dispatch("execute", 1))
        self.assertEqual(len(self.objects), 2)
        state, = self.work.rglob("errored.tfstate")
        self.assertEqual(state.read_bytes(), b"private emergency state")

    def test_timeout_falls_back_to_verified_state_bucket(self):
        self.plan()
        self.failure = subprocess.TimeoutExpired("terraform", 600)
        self.denied.add("private-test")
        self.assertIn("test state bucket", self.dispatch("execute", 1))
        self.assertEqual(self.objects[BACKEND["state_bucket"], self.prefix+"incidents/303/errored.tfstate"],
                         b"private emergency state")

    def test_interruption_with_both_writes_denied_preserves_local_copy(self):
        self.plan()
        self.failure = KeyboardInterrupt()
        self.denied.update(("private-test", BACKEND["state_bucket"]))
        self.assertIn("runner only", self.dispatch("execute", 1))
        state, = self.work.rglob("errored.tfstate")
        self.assertEqual(state.read_bytes(), b"private emergency state")
        self.assertEqual(state.stat().st_mode & 0o777, 0o600)
        self.assertEqual(state.parent.stat().st_mode & 0o777, 0o700)
        self.assertFalse(list(self.work.rglob("review.tfplan")))
        self.assertIn("previous apply", self.dispatch("execute", 1))
