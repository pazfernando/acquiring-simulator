"""Synthetic dispatch and saved-plan checks. No live providers."""
import base64
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from copy import deepcopy
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, patch

import check_delivery_workflows as delivery
import provision_test as provision
from test_lifecycle import PENDING, READY, read_mode
from test_terraform_test_plan import BACKEND, enrolled, workload_fixture
from test_terraform_root import guard_state, guard_plan
from verify_test_release import DEPENDENCIES, ReleaseRefused

ARTIFACT = {"bucket": "fixture-artifacts", "key": "releases/test/" + "b"*64 + "/lambda.zip",
            "version": "fixture-version", "sha256_b64": "A"*43 + "="}


def change(address, after, kind="aws_s3_bucket"):
    return {"address": address, "mode": "managed", "type": kind,
            "change": {"before": None, "actions": ["create"], "after": after}}


def saved_plan(changes):
    return {"format_version": "1.2", "terraform_version": "1.17.2",
            "applyable": True, "complete": True, "errored": False, "resource_changes": changes}


class ProvisioningChecks(unittest.TestCase):
    def test_legacy_enrollment_cannot_replace_product_pins(self):
        from test_terraform_test_plan import OPTIONAL_FIXTURE
        with self.assertRaisesRegex(ReleaseRefused, "regional extension"):
            provision.product_release(workload_fixture() | OPTIONAL_FIXTURE)

    def test_resolve_single_publication_without_package_receipt(self):
        run = {"total_count": 1, "workflow_runs": [{"id": 101}]}
        published = {"Key": ARTIFACT["key"], "VersionId": ARTIFACT["version"], "IsLatest": True}
        inputs = {"release_artifact_bucket_name": ARTIFACT["bucket"]}
        with (patch.object(provision, "github", return_value=run),
              patch.object(provision, "candidate_zip", return_value=(Path("lambda.zip"), "105", "b"*64)),
              patch.object(provision, "history", return_value=([published], [])) as history,
              patch.object(provision, "verify_artifact", return_value=ARTIFACT) as verify):
            def resolve():
                return provision.resolve_package(None, None, BACKEND, inputs, "a"*40)
            self.assertEqual(resolve(), (ARTIFACT, ["101", "105"]))
            verify.assert_called_once()
            for invalid in (([], []), ([published, published], []), ([published], [published])):
                history.return_value = invalid
                with self.assertRaisesRegex(ReleaseRefused, "immutable publication"):
                    resolve()
            run["total_count"] = 2
            with self.assertRaisesRegex(ReleaseRefused, "ambiguous initial CI"):
                resolve()

    def test_lifecycle_exact_values(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "mode"
            with self.assertRaises(FileNotFoundError):
                read_mode(path)
            for accepted in (PENDING, READY):
                path.write_text(accepted + "\n")
                self.assertEqual(read_mode(path), accepted)
            for rejected in ("", "READY\n", "ready", "ready\npending-saved-plan\n"):
                path.write_text(rejected)
                with self.assertRaises(ValueError):
                    read_mode(path)
            path.write_text(READY + "\n")
            linked = path.with_name("symlink")
            linked.symlink_to(path)
            with self.assertRaises(ValueError):
                read_mode(linked)

    def test_fresh_create_only_stack_pins_every_function_and_disables_activation(self):
        inputs = dict.fromkeys(provision.RELEASE_FUNCTIONS.values(), ARTIFACT)
        code = {"s3_bucket": ARTIFACT["bucket"], "s3_key": ARTIFACT["key"],
                "s3_object_version": ARTIFACT["version"], "source_code_hash": ARTIFACT["sha256_b64"]}
        plan = saved_plan([change(address, code, "aws_lambda_function") for address in provision.RELEASE_FUNCTIONS]
                          + [change(provision.CONSOLE_SWITCH, {"code": "return request;"}, "aws_cloudfront_function")])
        plan["prior_state"] = {"values": {"root_module": {"resources": [{"mode": "data"}]}}}
        self.assertEqual(len(provision.check_plan(plan, BACKEND, inputs, True, None, {})), 5)
        with self.assertRaisesRegex(ReleaseRefused, "inconsistent"):
            provision.check_plan(plan, BACKEND, inputs, False, None, {})
        provider = change("module.identity.aws_iam_openid_connect_provider.github[0]", {},
                          "aws_iam_openid_connect_provider")
        with self.assertRaisesRegex(provision.PlanError, "deployment identity"):
            provision.check_plan(saved_plan(plan["resource_changes"] + [provider]), BACKEND, inputs, True, None, {})
        for index, update in (
            (0, {"actions": ["update"]}), (0, {"actions": ["delete", "create"]}),
            (0, {"importing": {"id": "existing"}}),
            (1, {"after": code | {"s3_object_version": "wrong"}}),
            (-1, {"after": {"code": "/releases/test/digest"}}),
        ):
            unsafe = deepcopy(plan)
            unsafe["resource_changes"][index]["change"].update(update)
            with self.assertRaises(ReleaseRefused):
                provision.check_plan(unsafe, BACKEND, inputs, True, None, {})

    def test_update_code_and_denied_changes(self):
        inputs = dict.fromkeys(provision.RELEASE_FUNCTIONS.values(), ARTIFACT)
        code = {field: ARTIFACT[key] for field, key in provision.CODE_FIELDS.items()}
        changes = [change(a, code, "aws_lambda_function") for a in provision.RELEASE_FUNCTIONS]
        changes.append(change(provision.CONSOLE_SWITCH, {"code": "inactive"}, "aws_cloudfront_function"))
        for item in changes:
            item["change"].update(before=item["change"]["after"].copy(), actions=["no-op"])
        changes[0]["change"].update(actions=["update"], before=code | {"s3_object_version": "old"})
        plan = saved_plan(changes)

        def check(candidate):
            return provision.check_plan(candidate, BACKEND | {"state": {"serial": 2}}, inputs, False, None, {})

        self.assertEqual(check(plan), [ARTIFACT])
        changes[0]["change"]["before"] = code | {"timeout": 1}
        self.assertEqual(check(plan), [])
        for actions in (["delete"], ["delete", "create"], ["forget"]):
            unsafe = deepcopy(plan)
            unsafe["resource_changes"][0]["change"]["actions"] = actions
            with self.assertRaises(ReleaseRefused):
                check(unsafe)
        for field, value in (("previous_address", "old"), ("deposed", "old")):
            unsafe = deepcopy(plan)
            unsafe["resource_changes"][0][field] = value
            with self.assertRaises(ReleaseRefused):
                check(unsafe)
        with self.assertRaises(ReleaseRefused):
            check(plan | {"resource_drift": [{}]})
        changes[-1]["change"].update(actions=["update"], after={"code": "/releases/test/new"})
        with self.assertRaises(ReleaseRefused):
            check(plan)

    def test_protected_backend_in_prior_state_and_both_change_sides(self):
        for kind in ("aws_s3_bucket", "aws_s3_bucket_policy", "aws_s3_bucket_versioning", "aws_s3_object"):
            values = {"bucket": BACKEND["state_bucket"]}
            resource = change(f"module.console.{kind}.console", values, kind)
            args = BACKEND["role"], ReleaseRefused, BACKEND["state_bucket"]
            with self.assertRaises(ReleaseRefused):
                guard_state({"resources": [dict(resource, instances=[{"attributes": values}])]}, *args)
            with self.assertRaises(ReleaseRefused):
                guard_plan(saved_plan([resource]), *args)
            resource["change"].update(before=values, after={})
            with self.assertRaises(ReleaseRefused):
                guard_plan(saved_plan([resource]), *args)
            with self.assertRaises(ReleaseRefused):
                guard_plan({"prior_state": {"values": {"root_module": {
                    "resources": [dict(resource, values=values)]}}}}, *args)
        guard_plan(saved_plan([change("module.api.aws_iam_role.console", {"name": "runtime"}, "aws_iam_role")]),
                   *args)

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
        bucket = ("--bucket", BACKEND["state_bucket"])
        listing = {"Name": bucket[1], "Prefix": key, "IsTruncated": False}
        read = MagicMock(return_value=listing)
        self.assertIsNone(provision.observe_backend(read, {}, None, BACKEND, bucket))
        lock = {"Key": key + ".tflock", "IsLatest": True, "VersionId": "new"}
        read.return_value = listing | {"Versions": [lock | {"IsLatest": False, "VersionId": "old"}],
                             "DeleteMarkers": [lock]}
        self.assertIsNone(provision.observe_backend(read, {}, None, BACKEND, bucket))
        for bad in ({"Versions": [lock]}, {"Versions": [lock | {"Key": key, "IsLatest": False}]},
                    {"DeleteMarkers": [lock | {"Key": key}]},
                    {"DeleteMarkers": [lock | {"Key": key + ".test-release"}]},
                    {"Versions": [lock | {"Key": key}, lock | {"Key": key, "IsLatest": False}]},
                    {"Versions": [lock | {"Key": key + ".test-release"}]},
                    {"Prefix": "wrong"}, {"Name": "wrong"}, {"NextToken": "unread"},
                    {"IsTruncated": True}, {"IsTruncated": None}):
            read.return_value = listing | bad
            with self.assertRaises(ReleaseRefused):
                provision.observe_backend(read, {}, None, BACKEND, bucket)
        read.side_effect = provision.PlanError("denied")
        with self.assertRaises(provision.PlanError):
            provision.observe_backend(read, {}, None, BACKEND, bucket)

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
        responses = []
        for name, pin in pins.items():
            responses.append({"FunctionArn": f"arn:aws:lambda:us-east-2:{BACKEND['account']}:function:test-{name}:3",
                              "CodeSha256": base64.b64encode(bytes.fromhex(pin)).decode(), "State": "Active"})
        inputs["aws_account_id"] = BACKEND["account"]
        builds = {name: dict(function_arn=r["FunctionArn"], code_sha256=pins[name],
                             scope=DEPENDENCIES[name], owner_ref="Fixture") for name, r in zip(pins, responses)}
        with self.assertRaises(ReleaseRefused):
            provision.dependencies(MagicMock(side_effect=responses), inputs)
        self.assertEqual(provision.dependencies(MagicMock(side_effect=responses), inputs, builds),
                         {name: response["CodeSha256"] for name, response in zip(pins, responses)})
        for index, delta in ((0, {"State": "Pending"}), (0, {"FunctionArn": "unversioned"}),
                             (1, {"CodeSha256": "A"*43 + "="}), (0, {"CodeSha256": "A"*43 + "="})):
            bad = deepcopy(responses)
            bad[index].update(delta)
            with self.assertRaises(ReleaseRefused):
                provision.dependencies(MagicMock(side_effect=bad), inputs, builds)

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


class StackDispatch(unittest.TestCase):
    """Exercise bind and execute with synthetic tool responses and private storage."""

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        event = self.work / "event"
        self.actor = dict(type="User", id=17, login="planner", node_id="planner-node",
                          site_admin=False, user_view_type="public")
        event.write_text(json.dumps({"sender": self.actor}))
        owner = dict(type="User", id=819418, login="pazfernando", node_id="owner-node",
                     avatar_url="https://example.invalid/avatar", site_admin=False,
                     user_view_type="public", gravatar_id="")
        gate = {"id": 42, "name": "test"}
        self.gate = gate | {
            "can_admins_bypass": False,
            "deployment_branch_policy": {"protected_branches": True, "custom_branch_policies": False},
            "protection_rules": [
                {"type": "required_reviewers", "id": 76, "prevent_self_review": True,
                 "reviewers": [{"type": "User", "reviewer": owner}]},
                {"type": "branch_policy", "id": 77},
            ],
        }
        self.review = dict(state="approved", environments=[gate], user=owner.copy(), comment="Reviewed")
        self.history = [self.review]
        self.env = enrolled(dict.fromkeys(provision.RELEASE_FUNCTIONS.values(), ARTIFACT)) | dict(
            RUNNER_TEMP=temp.name, GITHUB_EVENT_PATH=str(event), GITHUB_OUTPUT=str(self.work / "output"),
            PATH="/offline", HOME=temp.name, GH_TOKEN="fixture", GITHUB_ACTIONS="true",
            GITHUB_REF_PROTECTED="true", GITHUB_EVENT_NAME="workflow_dispatch", GITHUB_RUN_ATTEMPT="1",
            GITHUB_REPOSITORY=provision.TEST_REPOSITORY, GITHUB_REF="refs/heads/main", GITHUB_SHA="a"*40,
            GITHUB_WORKFLOW_REF=provision.TEST_REPOSITORY + "/.github/workflows/deploy-product.yml@refs/heads/main",
            GITHUB_RUN_ID="202", GITHUB_ACTOR="planner", GITHUB_ACTOR_ID="17", OPERATION="PLAN",
            GITHUB_JOB="plan", GITHUB_STEP_SUMMARY=str(self.work / "summary"),
            TEST_BUDGET_START=str(int(provision.time.clock_gettime(provision.time.CLOCK_BOOTTIME))),
            AWS_ACCESS_KEY_ID="fixture", AWS_SECRET_ACCESS_KEY="fixture", AWS_SESSION_TOKEN="fixture",
            ACTIONS_ID_TOKEN_REQUEST_TOKEN="private", ACTIONS_ID_TOKEN_REQUEST_URL="private",
            TEST_STACK_INPUTS="private")
        self.objects, self.verbs, self.downloads, self.main_checks = {}, [], [], []
        for key in list(self.env):
            if key == "AVAILABILITY_ZONES" or key.endswith("_CERTIFICATE_ARN"):
                del self.env[key]
        builds = {name: dict(function_arn=workload_fixture()[name+"_backend_lambda_invoke_arn"].split("/")[3],
                             code_sha256="0"*64, scope=DEPENDENCIES[name], owner_ref="Fixture")
                  for name in provision.BACKENDS}
        # Exercise lower-level custody/recovery using historical package fixtures,
        # without accepting any of these operator inputs in a workflow.
        configure = provision.configure
        self.configure_product = configure

        def fixture_inputs(env, binding):
            if not env.get("LAMBDA_PACKAGE") and not env.get("KEYCLOAK_IMAGE_DIGEST"):
                return configure(env, binding)
            else:
                manual = env.get("LAMBDA_PACKAGE")
                inputs = provision.stack_inputs(env, binding, discover_package=not manual, discover_network=True)
                binding["builds"] = builds
                binding.update(discover_network=True, base_domain=inputs["base_domain"], dns_zone_id=inputs["dns_zone_id"])
                binding["custody"] = provision.custody_bucket(env, binding, inputs)
                if manual:
                    package = provision.strict_json(manual)
                    binding["candidate"] = [package.get("run"), package.get("artifact_id")]
                    provision.require(all(inputs[field]["bucket"] == inputs["release_artifact_bucket_name"]
                                for field in provision.RELEASE_FUNCTIONS.values()), "unexpected Lambda artifact bucket")
            return inputs

        self.legacy_fixtures = self.enterContext(ExitStack())
        self.legacy_fixtures.enter_context(patch.object(provision, "configure", fixture_inputs))
        self.attribution = provision.require_job_attribution
        self.legacy_fixtures.enter_context(patch.object(provision, "require_job_attribution"))
        discover = provision.test_preview.discover
        self.legacy_fixtures.enter_context(patch.object(provision.test_preview, "discover", side_effect=lambda read, inputs, state:
            discover(read, inputs, state) if "environment" not in inputs else inputs | {
                "availability_zones": ["us-east-2a", "us-east-2b"], "existing_certificate": None}))
        self.state = None
        self.code_update = False
        self.version = "v1"
        self.expiration = 'expiry-date="Fri, 01 Jan 2100 00:00:00 GMT", rule-id="fixture"'
        self.rule = {"Status": "Enabled", "Filter": {"Prefix": "plans/test/"},
                     "Expiration": {"Days": 1}, "NoncurrentVersionExpiration": {"NoncurrentDays": 1}}
        self.extra_rules = []
        self.dns = {"allow_overwrite": False}
        self.unknown = {}
        self.noop = False
        self.planner = 17
        self.failure = None
        self.denied = set()
        self.local_process = subprocess.Popen
        self.enterContext(patch.object(provision.subprocess, "run", self.tool))
        self.enterContext(patch.object(provision.subprocess, "Popen", self.locked))
        self.enterContext(patch.object(provision, "aws_json", self.aws))
        for name in ("verify_absent_bucket", "verify_private_bucket"):
            self.legacy_fixtures.enter_context(patch.object(provision, name))
        self.legacy_fixtures.enter_context(patch.object(provision, "verify_bundle", return_value="b"*64))
        self.legacy_fixtures.enter_context(patch.object(provision, "verify_artifact", return_value=ARTIFACT))
        self.addCleanup(os.umask, os.umask(0o077))

    def aws(self, env, stage, service, action, *args, **kwargs):
        if stage == "Test state recovery":
            self.assertEqual(kwargs["timeout"], 12)
        if service == "sts":
            return {"Account": BACKEND["account"], "Arn": "arn:aws:sts::" + BACKEND["account"]
                    + ":assumed-role/FixtureWriter/" + provision.SESSION}
        if service == "route53":
            return {"ResourceRecordSets": []}
        if service == "ssm":
            self.assertIn("--no-with-decryption", args)
            return dict(ARN=f"arn:aws:ssm:us-east-2:{BACKEND['account']}:parameter/test/fixture-identity",
                        Version=3, Type="SecureString")
        if service == "lambda":
            return {"FunctionArn": args[-1], "State": "Active", "CodeSha256": "A"*43 + "="}
        bucket = args[args.index("--bucket")+1]
        if action == "get-bucket-location":
            self.assertEqual(args[args.index("--expected-bucket-owner")+1], BACKEND["account"])
            return {"LocationConstraint": None}
        if bucket == BACKEND["state_bucket"]:
            self.assertEqual(args[args.index("--region")+1], "us-east-1")
        if action == "get-bucket-lifecycle-configuration":
            return {"Rules": [self.rule, *self.extra_rules]}
        if action == "list-object-versions":
            prefix = args[args.index("--prefix")+1] if "--prefix" in args else ""
            listing = {"Name": bucket, "Prefix": prefix, "IsTruncated": False}
            if prefix == BACKEND["state_key"]:
                states = [] if not self.state else [
                    {"Key": BACKEND["state_key"], "IsLatest": True, "VersionId": self.state}]
                return listing | {"Versions": states}
            return listing | {"Versions": [{"Key": key, "VersionId": self.version, "IsLatest": True}
                                           for b, key in self.objects if b == bucket and key.startswith(prefix)]}
        key = bucket, args[args.index("--key")+1]
        receipt = {"VersionId": self.version, "ServerSideEncryption": "AES256"}
        if action == "head-object":
            if bucket == "fixture-test-truststores":
                return {"VersionId": "truststore-v1", "ChecksumSHA256": "A"*43 + "="}
            return receipt | {"Expiration": self.expiration}
        if action in ("delete-object", "get-object"):
            self.assertEqual(args[args.index("--version-id")+1], self.version)
            self.assertEqual(key, ("fixture-test-state", "plans/test/202.tfplan"))
        if action == "delete-object":
            del self.objects[key]
            return {"VersionId": self.version}
        if action == "get-object":
            Path(args[-1]).write_bytes(self.objects[key])
            return receipt | {"ChecksumSHA256": base64.b64encode(hashlib.sha256(self.objects[key]).digest()).decode()}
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
            if args[2] == f"repos/{provision.TEST_REPOSITORY}/environments/test":
                return result(self.gate)
            if args[2].endswith("/approvals"):
                self.assertEqual(args[2], f"repos/{provision.TEST_REPOSITORY}/actions/runs/{os.environ['GITHUB_RUN_ID']}/approvals")
                return result(self.history)
            run = int(args[2].split("/")[-1])
            repo = {"id": 1464183820}
            return result(dict(id=run, event="push" if run == 101 else "workflow_dispatch",
                               path=".github/workflows/" + ("ci.yml" if run == 101 else "deploy-product.yml"),
                               head_sha=self.env["GITHUB_SHA"], head_branch="main", run_attempt=1,
                               status="completed" if run == 101 else "in_progress",
                               conclusion="success" if run == 101 else None, repository=repo,
                               head_repository=repo, actor=self.actor | {"id": self.planner}))
        self.assertEqual(args[0], "terraform")
        self.assertTrue(args[1].endswith("/envs/stack"))
        if args[2] == "init":
            self.assertIn("-backend-config=bucket=" + BACKEND["state_bucket"], args)
            self.assertIn("-backend-config=use_lockfile=true", args)
            self.assertIn("-backend-config=region=us-east-1", args)
        self.verbs.append(args[2])
        if args[2] == "output":
            return result({k: dict(type="string", sensitive=False, value=v)
                           for k, v in self.deployed_outputs.items()})
        if args[2] == "show":
            code = dict(s3_bucket=ARTIFACT["bucket"], s3_key=ARTIFACT["key"],
                        s3_object_version=ARTIFACT["version"], source_code_hash=ARTIFACT["sha256_b64"])
            changes = [change(a, code, "aws_lambda_function") for a in provision.RELEASE_FUNCTIONS]
            changes.append(change(provision.CONSOLE_SWITCH, {"code": "inactive"}, "aws_cloudfront_function"))
            changes.append(change("module.console.aws_s3_bucket.console",
                                  {"bucket": workload_fixture()["console_bucket_name"]}))
            changes.append(change("aws_route53_record.console_a",
                                  {"name": "console.test.example", "type": "A", "zone_id": "ZFIXTURE"} | self.dns,
                                  "aws_route53_record"))
            changes[-1]["change"]["after_unknown"] = self.unknown
            if self.state:
                for item in changes:
                    item["change"].update(before=item["change"]["after"].copy(), actions=["no-op"])
                if not self.noop:
                    changes[-2]["change"].update(actions=["update"])
                    changes[-2]["change"]["after"]["tags"] = {"test": "updated"}
                if self.code_update:
                    changes[0]["change"]["before"]["s3_object_version"] = "old"
                    changes[0]["change"]["actions"] = ["update"]
            return result(saved_plan(changes) | {"applyable": not self.noop, "prior_state": {
                "values": {"root_module": {"resources": [{"mode": "managed", "type": "random_password",
                                                           "address": "random_password.origin_verify",
                                                           "values": {"result": "private diagnostic"}}]}}}})
        return result(b"")

    def locked(self, args, **kwargs):
        self.verbs.append(args[1])
        self.assertIn("-lock=true", args)
        if "-json" not in args:
            self.assertEqual(kwargs["stdout"], subprocess.DEVNULL)
        self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
        manager = MagicMock()
        process = manager.__enter__.return_value
        if args[1] == "plan":
            self.assertEqual(kwargs["cwd"].relative_to(kwargs["env"]["HOME"]), Path("envs/stack"))
            self.assertIn("-detailed-exitcode", args)
            if "-json" in args:
                if not self.noop:
                    kwargs["stdout"].write(b'{"type":"planned_change","change":{"action":"create"}}\n')
                kwargs["stdout"].write(json.dumps({"type": "change_summary", "changes": {
                    "operation": "plan", "add": int(not self.noop), "change": 0, "remove": 0}}).encode())
                self.assertFalse(any(arg.startswith("-out") for arg in args))
                process.wait.return_value = 0 if self.noop else 2
                return manager
            Path(args[-1].removeprefix("-out=")).write_bytes(self.plan_bytes)
            process.wait.return_value = 0 if self.noop else 2
            return manager
        self.assertEqual(args[1], "apply")
        self.assertNotIn(("fixture-test-state", "plans/test/202.tfplan"), self.objects)
        self.assertEqual(Path(args[-1]).read_bytes(), self.plan_bytes)
        self.assertTrue(self.objects["fixture-test-state", self.prefix+"attempts/202/start"].startswith(b"202:"))

        def wait(timeout):
            if not self.failure:
                return 0
            if isinstance(self.failure, (KeyboardInterrupt, subprocess.TimeoutExpired)):
                if timeout == provision.APPLY_TIMEOUT:
                    raise self.failure
                self.assertEqual(timeout, provision.APPLY_GRACE)
                process.send_signal.assert_called_once_with(provision.signal.SIGINT)
            (kwargs["cwd"] / "errored.tfstate").write_bytes(b"private emergency state")
            return 1

        process.wait.side_effect = wait
        return manager

    prefix = "first-test/fixture-test-state/stack/"
    audit_prefix = "first-test/fixture-test-state/"
    plan_bytes = b"reviewed private diagnostic"

    def dispatch(self, mode, expected=0, **delta):
        out = io.StringIO()
        with (patch.dict(os.environ, self.env | delta, clear=True), patch.object(sys, "argv", ["script", mode]),
              redirect_stdout(out), redirect_stderr(out)):
            status = provision.main()
        self.assertNotIn("private emergency state", out.getvalue())
        self.assertNotIn("private diagnostic", out.getvalue())
        self.assertEqual(status, expected, out.getvalue())
        return out.getvalue()

    def diagnostic_workflow(self, config):
        caller, _ = delivery.load(delivery.DEFAULT_TERRAFORM.with_name("deploy-product.yml"))
        workflow, _ = delivery.load(delivery.DEFAULT_TERRAFORM)
        route, job = (workflow["jobs"][name] for name in ("route", "plan"))
        self.assertNotIn("environment", route)
        self.assertEqual(job["needs"], ["route", "static"])
        self.assertNotIn("if", job)
        steps = {s["id"]: s for s in job["steps"] if "id" in s}
        scope = next(s for s in route["steps"] if s.get("id") == "scope")

        def resolve(mapping, values):
            return {key: values[expression] for key, expression in mapping.items()}

        def variables(values):
            return {"${{ vars." + name + " }}": values[name] for name in config.TEST_VARIABLES}

        outside = dict.fromkeys(config.TEST_VARIABLES, "other") | {"AWS_REGION": "us-east-2", "BASE_DOMAIN": ""}
        proof = self.work / "outside"
        self.assertEqual(scope["run"], "python3 -B scripts/terraform_test_plan.py scope")
        with self.local_process([sys.executable, *scope["run"].split()[1:]], cwd=Path(__file__).resolve().parents[1],
                                env=resolve(scope["env"], variables(outside)) | {"GITHUB_OUTPUT": str(proof)}) as proc:
            self.assertEqual(proc.wait(), 0)
        outputs = {"${{ steps.scope.outputs." + key + " }}": value for key, value in
                   (line.split("=", 1) for line in proof.read_text().splitlines())}
        context = {"${{ needs.route.outputs." + key + " }}": value
                   for key, value in resolve(route["outputs"], outputs).items()}
        defaults = {"${{ inputs." + key + " }}": item["default"]
                    for key, item in delivery.dispatch_inputs(caller).items()}
        defaults["${{ needs.candidate.outputs.candidate }}"] = ""
        inputs = resolve(caller["jobs"]["infrastructure"]["with"], defaults)
        context.update({"${{ inputs." + key + " }}": value for key, value in inputs.items()})
        self.assertEqual(context[job["environment"]], "test")
        context.update({"${{ github.token }}": "fixture", "${{ github.ref_protected }}": "true"})
        context.update(variables(self.env))
        for step, mode in (("binding", "bind"), ("stack", "execute")):
            self.assertEqual(steps[step]["run"], "python3 -B scripts/provision_test.py " + mode)
        self.assertEqual(steps["binding"]["env"], steps["stack"]["env"])
        self.env.update(resolve(steps["binding"]["env"], context))
        self.actor = self.review["user"]
        self.planner = self.actor["id"]
        self.env.update(GITHUB_ACTOR=self.actor["login"], GITHUB_ACTOR_ID=str(self.planner))
        Path(self.env["GITHUB_EVENT_PATH"]).write_text(json.dumps({"sender": self.actor}))
        self.gate["protection_rules"] = []
        self.history = []

    def test_seven_input_unsaved_plan_and_update(self):
        import terraform_test_plan as config
        self.legacy_fixtures.close()
        self.diagnostic_workflow(config)
        del self.env["TEST_STACK_INPUTS"]
        for field in config.SUPPLIED | config.OPTIONAL | config.DERIVED:
            if field not in {"base_domain", "dns_zone_id"}:
                self.env.pop(config.input_name(field), None)
        self.assertFalse(provision.BACKEND_REVIEWS)
        self.env.update(ACL_FQDN="acl.production.example.org", ENABLE_LIVE_TRACE="true",
                        HISTORY_CURSOR="ignored", CURSOR_CONFIGURED="true", LAMBDA_PACKAGE="ignored")
        read = self.aws
        placements = []
        arn = "arn:aws:s3:::" + BACKEND["state_bucket"]
        policy = [
            dict(Effect="Deny", Principal="*", Action="s3:*", Resource=[arn, arn+"/*"],
                 Condition={"Bool": {"aws:SecureTransport": "false"}}),
            dict(Effect="Deny", Principal={"AWS": BACKEND["role"]}, Action=["s3:GetObject", "s3:GetObjectVersion"],
                 Resource=arn+"/first-test/*"),
        ]

        def lookup(env, stage, service, action, *args, **kwargs):
            if service == "s3api":
                self.assertEqual(args[args.index("--expected-bucket-owner")+1], BACKEND["account"])
                if "--region" in args:
                    self.assertEqual(args[args.index("--region")+1], "us-east-1")
            if action == "get-bucket-versioning":
                return {"Status": "Enabled"}
            if action == "get-bucket-encryption":
                return {"ServerSideEncryptionConfiguration": {"Rules": [
                    {"ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}]}}
            if action == "get-public-access-block":
                return {"PublicAccessBlockConfiguration": dict.fromkeys(
                    ("BlockPublicAcls", "IgnorePublicAcls", "BlockPublicPolicy", "RestrictPublicBuckets"), True)}
            if action == "get-bucket-policy-status":
                return {"PolicyStatus": {"IsPublic": False}}
            if action == "get-bucket-policy":
                return {"Policy": json.dumps({"Statement": policy})}
            if action == "list-object-versions":
                self.assertIn(args[args.index("--prefix")+1], (BACKEND["state_key"], self.audit_prefix))
                if placements and BACKEND["state_key"] in args:
                    lock = BACKEND["state_key"] + ".tflock"
                    listing = read(env, stage, service, action, *args)
                    ids = range(len(placements), 0, -1)
                    listing["Versions"].extend(dict(Key=lock, VersionId=f"held{i}", IsLatest=False,
                                                    LastModified=f"2026-12-14T10:{i:02}:00+00:00") for i in ids)
                    listing["DeleteMarkers"] = [dict(Key=lock, VersionId=f"released{i}",
                                                     LastModified=f"2026-12-14T10:{i:02}:0{i % 2}.000Z",
                                                     IsLatest=i == len(placements)) for i in ids]
                    return listing
            if action == "get-hosted-zone":
                return {"HostedZone": {"Id": "/hostedzone/ZFIXTURE", "Name": "test.example.",
                                       "Config": {"PrivateZone": False}}}
            if action == "list-resource-record-sets":
                return {"ResourceRecordSets": [], "IsTruncated": False}
            if action == "list-certificates":
                return {"CertificateSummaryList": []}
            if action == "describe-availability-zones":
                return {"AvailabilityZones": [
                    dict(RegionName="us-east-2", ZoneName="us-east-2"+suffix, State="available",
                         ZoneType="availability-zone", OptInStatus="opted-in") for suffix in "cba"]}
            self.assertIn(action, ("get-caller-identity", "get-bucket-location", "list-object-versions"))
            return read(env, stage, service, action, *args, **kwargs)

        def plan(args, **kwargs):
            self.assertEqual(args[1], "plan")
            self.assertIn("-json", args)
            self.assertIn("-lock=true", args)
            self.assertFalse(any(arg.startswith("-out") for arg in args))
            root = kwargs["cwd"]
            self.assertTrue((root / "certificate.tf").exists())
            self.assertTrue((root / "cursor.tf").exists())
            values = json.loads((root.parents[1] / "inputs.tfvars.json").read_text())
            self.assertIsNone(values["existing_certificate"])
            self.assertIsNone(values["viewer_certificate"])
            self.assertIsNone(values["external_validation"])
            placements.append(values["availability_zones"])
            self.assertNotIn("test_history_cursor", values)
            self.assertNotIn("legacy_state_bucket_names", values)
            action = "update" if self.state else "create"
            kwargs["stdout"].write(json.dumps({"type": "planned_change", "change": {"action": action},
                                               "@message": "private diagnostic"}).encode() + b"\n")
            kwargs["stdout"].write(json.dumps({"type": "change_summary", "changes": {
                "operation": "plan", "add": int(not self.state), "change": int(bool(self.state)), "remove": 0}}).encode())
            manager = MagicMock()
            manager.__enter__.return_value.wait.return_value = 2
            return manager

        with patch.object(provision, "aws_json", lookup), patch.object(provision.subprocess, "Popen", plan):
            self.check_diagnostic_refusals(lookup, policy)
            with patch.object(provision.subprocess, "Popen") as cancelled:
                process = cancelled.return_value.__enter__.return_value
                process.wait.side_effect = [KeyboardInterrupt, 1]
                with self.assertRaises(KeyboardInterrupt):
                    self.dispatch("execute")
                process.send_signal.assert_called_once_with(provision.signal.SIGINT)
                self.assertFalse(self.objects)
            for run in ("203", "204"):
                self.env["GITHUB_RUN_ID"] = run
                self.dispatch("bind")
                self.assertIn("Diagnostic only", self.dispatch("execute"))

            def changed_history(env, stage, service, action, *args, **kwargs):
                nonlocal corrupt_at
                listing = lookup(env, stage, service, action, *args, **kwargs)
                if action == "list-object-versions" and BACKEND["state_key"] in args and len(placements) == corrupt_at:
                    corrupt_at = None
                    if lose_pair:
                        listing["Versions"].pop()
                        listing["DeleteMarkers"].pop()
                    else:
                        listing["Versions"][-1]["LastModified"] = "2026-12-14T10:01:00.500Z"
                return listing

            with patch.object(provision, "aws_json", changed_history):
                for run, lose_pair in (("205", True), ("207", False)):
                    corrupt_at = len(placements) + 1
                    self.assertIn("unexpected native lock history", self.dispatch("execute", 1, GITHUB_RUN_ID=run))
                self.state = "v1"
                self.env["GITHUB_RUN_ID"] = "206"
                self.dispatch("bind")
                corrupt_at = len(placements) + 1
                lose_pair = True
                self.check_cursor_admission(config)
        self.assertEqual({line.split("=")[0] for line in (self.work / "output").read_text().splitlines()},
                         {"role", "account", "region"})
        self.assertFalse(self.downloads)
        self.assertFalse((self.work / "summary").exists())
        self.assertEqual(placements, [["us-east-2a", "us-east-2b"]] * 4 + [["us-east-2c", "us-east-2a"]] * 4)
        self.assertEqual(self.objects, {})
        for invalid in ({"OPERATION": "APPLY"}, {"CANDIDATE": "unexpected"}, {"GITHUB_WORKFLOW_REF": "terraform.yml"},
                        {"DNS_ZONE_ID": ""}, {"BASE_DOMAIN": ""}, {"AWS_REGION": "us-east-1"}, {"AWS_REGION": ""},
                        {"GITHUB_REF_PROTECTED": "false"}, {"GITHUB_RUN_ATTEMPT": "2"}, {"GITHUB_JOB": "apply"}):
            self.dispatch("bind", expected=1, **invalid)

    def check_diagnostic_refusals(self, lookup, policy):
        key = BACKEND["state_key"]
        lock = dict(Key=key+".tflock", VersionId="lock", IsLatest=True, LastModified="2026-12-14T10:00:00Z")
        incident = dict(lock, Key=self.prefix+"incidents/9/errored.tfstate")

        def history_delta(first, release, second, latest):
            def entry(version, stamp):
                item = dict(lock, VersionId=version, IsLatest=version == "end")
                if stamp is None:
                    del item["LastModified"]
                else:
                    item["LastModified"] = "2026-12-14T10:00:" + stamp
                return item
            return {"Versions": [entry("a", second), entry("z", first)],
                    "DeleteMarkers": [entry("end", latest), entry("start", release)]}

        invalid = [
            ("00Z", "02Z", "01Z", "03Z"),  # overlapping acquisitions
            ("01Z", "00Z", "02Z", "03Z"),
            ("02Z", "01Z", "00Z", "03Z"),
            ("00Z", "03Z", "02Z", "01Z"),
            ("00Z", "01Z", "01.000+00:00", "02Z"),
            ("00Z", "00Z", "00Z", "00Z"),
            ("00Z", "01Z", "02.900Z", "02.100Z"),
        ]
        invalid.extend(("00Z", stamp, "02Z", "03Z") for stamp in
                       (None, "01", "01.1234567Z", "01+00:60", "01-00:00", "60Z"))
        for operation, delta in (
            *(("list-object-versions", history_delta(*times)) for times in invalid),
            ("get-caller-identity", {"Account": "999999999999"}),
            ("get-bucket-location", {"LocationConstraint": "us-west-2"}),
            ("get-bucket-versioning", {"Status": "Suspended"}),
            ("get-bucket-encryption", {"ServerSideEncryptionConfiguration": {}}),
            ("get-bucket-policy-status", {"PolicyStatus": {"IsPublic": True}}),
            ("get-public-access-block", {"PublicAccessBlockConfiguration": {}}),
            ("get-bucket-policy", {"Policy": json.dumps({"Statement": policy[:1]})}),
            ("get-bucket-policy", {"Policy": json.dumps({"Statement": policy[1:]})}),
            ("list-object-versions", None),
            ("list-object-versions", {"IsTruncated": True}),
            ("list-object-versions", {"KeyMarker": key}),
            ("list-object-versions", {"DeleteMarkers": [dict(lock, Key=key)]}),
            ("list-object-versions", {"Versions": [lock]}),
            ("list-object-versions", {"Versions": [dict(lock, IsLatest=False)]}),
            ("list-object-versions", {"Versions": [dict(lock, IsLatest=False)], "DeleteMarkers": [lock]}),
            ("list-object-versions", {"Versions": [dict(lock, IsLatest=False), dict(lock, IsLatest=False, VersionId="old")],
                                      "DeleteMarkers": [dict(lock, VersionId="retired")]}),
            ("list-object-versions", {"Versions": [dict(lock, Key=key+".test-release", IsLatest=False)],
                                      "DeleteMarkers": [dict(lock, Key=key+".test-release", VersionId="retired")]}),
            ("list-object-versions", {"Versions": [dict(lock, Key=key+".test-release")]}),
            ("list-object-versions", {"Versions": [incident]}),
        ):
            def conflict(env, stage, service, action, *args, **kwargs):
                result = lookup(env, stage, service, action, *args, **kwargs)
                if action != operation or (action == "get-bucket-location" and "--region" not in args):
                    return result
                if delta is None:
                    raise provision.PlanError("denied")
                if delta == {"Versions": [incident]} and key in args:
                    return result
                if operation == "list-object-versions" and key not in args and delta != {"Versions": [incident]}:
                    return result
                return result | delta

            with self.subTest(operation=operation, delta=delta), patch.object(provision, "aws_json", conflict):
                self.dispatch("execute", 1)
                self.assertFalse(self.verbs or self.objects)

    def check_cursor_admission(self, config):
        account = BACKEND["account"]
        name = "/acq-sim/test/history-cursor"
        arn = f"arn:aws:secretsmanager:us-east-2:{account}:secret:{name}-ABC123"
        key = "terraform-" + "1"*26
        secret = dict(name=name, id=arn, arn=arn)
        version = dict(arn=arn, id=arn+"|"+key, secret_id=arn, version_id=key, version_stages=["AWSCURRENT"],
                       secret_string_wo_version=1, secret_string=None, secret_binary=None, secret_string_wo=None)

        def resource(kind, attrs, index=0, **extra):
            return dict(mode="managed", type=kind, name="history_cursor",
                        instances=[dict(index_key=index, attributes=attrs)]) | extra

        journal = resource("aws_dynamodb_table",
                           {"arn": f"arn:aws:dynamodb:us-east-2:{account}:table/acq-sim-test-journal"},
                           "journal", module="module.data", name="this")
        subnets = [resource("aws_subnet", {"availability_zone": "us-east-2"+suffix}, i,
                            module="module.network", name="public") for i, suffix in enumerate("ca")]
        meta = resource("aws_secretsmanager_secret", secret)
        current = resource("aws_secretsmanager_secret_version", version)

        def attempt(pair, valid=False, *, drift=False, lost=False):
            body = json.dumps(dict(version=4, serial=7, lineage="12345678-1234-1234-1234-123456789012",
                                   resources=[journal, *subnets, *pair])).encode()
            head = dict(ContentLength=len(body), VersionId=self.state, ServerSideEncryption="AES256")

            def state_read(env, stage, service, action, *args, **kwargs):
                for flag, field in (("--expected-bucket-owner", account), ("--region", "us-east-1"),
                                    ("--key", BACKEND["state_key"])):
                    self.assertEqual(args[args.index(flag)+1], field)
                if action == "head-object":
                    return head
                self.assertEqual(action, "get-object")
                self.assertEqual(args[args.index("--version-id")+1], self.state)
                with open(args[-1], "wb") as output:
                    output.write(body.replace(b"12345678-", b"12345679-") if drift and self.verbs else body)
                return head | {"ContentRange": f"bytes 0-{len(body)-1}/{len(body)}"}

            self.verbs.clear()
            with patch.object(config, "aws_json", state_read):
                result = self.dispatch("execute", expected=0 if valid and not drift and not lost else 1)
            self.assertEqual(self.verbs, ["init"] if valid else [])
            self.assertIn("unexpected native lock history" if lost else
                          "backend changed" if drift else "Diagnostic only" if valid else "cursor state", result)
            self.assertNotIn(arn, result)
            self.assertNotIn(key, result)

        def consumer(cursor_arn, cursor_key):
            variables = dict(HISTORY_CURSOR_SECRET_ARN=cursor_arn, HISTORY_CURSOR_KEY_ID=cursor_key)
            return resource("aws_lambda_function", dict(environment=[dict(variables=variables)]), name="console")

        attempt([], True, lost=True)
        attempt([], True)
        attempt([], True, drift=True)
        attempt([meta, current, consumer(arn, key)], True)
        attempt([meta, current, consumer(arn, "2"*36)])
        attempt([meta, current, consumer(arn+"x", key)])
        attempt([consumer(arn, key)])
        attempt([resource("random_password", dict(result="private diagnostic"), name="cursor")])
        for pair in ([meta], [current], [meta, meta, current], [meta, current, current],
                     [meta | {"module": "module.other"}, current], [meta, current | {"instances": []}],
                     [resource(meta["type"], secret, False), current],
                     [resource(meta["type"], secret | {"name": "/other"}), current]):
            attempt(pair)
        for foreign in (arn.replace(name, "/other"), arn.replace(account, "999999999999"),
                        arn.replace("east-2", "east-1"), arn[:-1]):
            attempt([resource(meta["type"], secret | dict(id=foreign, arn=foreign)),
                     resource(current["type"], version | dict(arn=foreign, secret_id=foreign, id=foreign+"|"+key))])
        for delta in (dict(arn=arn+"x"), dict(secret_id=arn+"x"), dict(id=arn+"|other"),
                      dict(version_id="bad", id=arn+"|bad"), dict(version_stages=["AWSPREVIOUS"]),
                      dict(secret_string_wo_version=True), dict(secret_string_wo_version=2),
                      dict(secret_string_wo_version=None), dict(secret_string="private diagnostic"),
                      dict(secret_binary="private diagnostic"), dict(secret_string_wo="private diagnostic")):
            attempt([meta, resource(current["type"], version | delta)])

    def plan(self):
        self.env.update(OPERATION="APPLY")
        self.dispatch("bind")
        self.dispatch("execute")
        output = dict(line.split("=", 1) for line in (self.work / "output").read_text().splitlines())
        self.assertEqual(output["apply_ready"], "true")
        summary = (self.work / "summary").read_text()
        self.assertIn(output["review_digest"], summary)
        self.assertTrue(output["plan_review"].startswith("1:42:"))
        self.history.append(deepcopy(self.review))
        self.assertIn(hashlib.sha256(self.plan_bytes).hexdigest(), summary)
        self.assertNotIn("private", summary)
        self.assertEqual(self.objects["fixture-test-state", "plans/test/202.tfplan"], self.plan_bytes)
        self.env.update(GITHUB_JOB="apply", REVIEW_DIGEST=output["review_digest"], PLAN_REVIEW=output["plan_review"])

    def test_stack_exact_plan_same_run_and_provenance_environments(self):
        self.assertEqual(read_mode(), PENDING)
        self.plan()
        self.dispatch("bind")
        self.dispatch("execute")
        self.assertEqual(self.main_checks, ["202"]*6)
        self.assertEqual(self.downloads, ["101", "101"])
        self.assertIn("previous apply", self.dispatch("execute", 1))
        self.assertEqual(self.verbs, ["init", "plan", "show", "init", "show", "apply"])
        self.assertEqual(len(self.objects), 2)
        self.history.pop()
        self.dispatch("execute", OPERATION="PLAN", GITHUB_JOB="plan", GITHUB_RUN_ID="404")
        self.assertIn("Run: `404`", (self.work / "summary").read_text())

    def product_route(self):
        from test_deploy_product import IDS, environment, profile_fixture
        from terraform_test_plan import input_name, SUPPLIED, OPTIONAL, DERIVED
        for field in SUPPLIED | OPTIONAL | DERIVED:
            self.env.pop(input_name(field), None)
        self.env.update(environment())
        profile_fixture(self)
        self.deployed_outputs = IDS | {"console_bucket_name": workload_fixture()["console_bucket_name"]}
        self.enterContext(patch.object(provision, "configure", self.configure_product))
        self.enterContext(patch.object(provision, "candidate_run", return_value="101"))
        publication = self.enterContext(patch("stage_initial_zip.stage",
            return_value=ARTIFACT | dict(run="101", artifact_id="105")))

        def state(env, binding, work):
            return dict(version=self.state, lineage="fixture", serial=2) | (
                {"resources": IDS} if binding.get("release_outputs") else {})

        self.enterContext(patch.object(provision, "read_state", state))
        return publication

    def test_foreign_plan_prefix_content_blocks_publication_without_cleanup(self):
        publication = self.product_route()
        key = (BACKEND["state_bucket"], "plans/test/unrelated")
        self.objects[key] = b"preserve"
        self.assertIn("unexpected temporary prefix", self.dispatch("execute", 1))
        publication.assert_not_called()
        self.assertEqual(self.objects, {key: b"preserve"})
        self.assertFalse(self.verbs)

    def test_unreviewed_backend_region_stops_before_init(self):
        publication = self.product_route()
        def changed(env, stage, service, action, *args):
            if action == "get-bucket-location":
                return {"LocationConstraint": "us-west-2"}
            return self.aws(env, stage, service, action, *args)
        with patch.object(provision, "aws_json", changed):
            self.assertIn("unreviewed backend location", self.dispatch("execute", 1))
        publication.assert_not_called()
        self.assertFalse(self.verbs or self.objects)

    def test_product_noop_uses_deployed_outputs_without_apply(self):
        self.product_route()
        self.state, self.noop = "v2", True
        self.dispatch("execute")
        output = dict(line.split("=", 1) for line in (self.work / "output").read_text().splitlines())
        self.assertEqual(set(output), {"outcome", "release"})
        self.assertEqual(json.loads(output["release"])["outcome"], "unchanged")
        self.assertEqual(self.verbs, ["init", "plan", "show", "output"])
        self.deployed_outputs.pop("acl_api_id")
        self.dispatch("execute", 1)

    def test_product_changed_requires_apply_then_post_state(self):
        publication = self.product_route()
        self.plan()
        output = self.work / "output"
        self.assertNotIn("release=", output.read_text())
        publication.return_value = ARTIFACT | dict(run="101", artifact_id="105")
        apply = provision.apply_saved

        def installed(*args):
            apply(*args)
            self.state = "v2"

        with patch.object(provision, "verified_runtime"), patch.object(provision, "apply_saved", installed):
            self.dispatch("execute")
        fields = dict(line.split("=", 1) for line in output.read_text().splitlines())
        self.assertEqual(json.loads(fields["release"])["review"], self.env["REVIEW_DIGEST"])
        self.assertEqual(self.verbs, ["init", "plan", "show", "init", "show", "apply", "output"])
        self.assertEqual([c.kwargs["publish"] for c in publication.call_args_list], [True, False])

    def test_diagnostic_cannot_apply(self):
        self.rule = {}
        self.assertIn("Diagnostic only", self.dispatch("execute", PRIVATE_BUCKET=""))
        self.assertFalse(self.objects)
        self.dispatch("execute", OPERATION="APPLY", PRIVATE_BUCKET="")
        self.assertFalse((self.work / "output").exists())
        self.dispatch("bind", 1, GITHUB_JOB="apply", OPERATION="APPLY", PRIVATE_BUCKET="")

    def test_apply_planning_requires_independent_protection(self):
        self.env.update(OPERATION="APPLY")
        for self.history in ([], [self.review]*2, [self.review | {"bypassed": True}]):
            self.dispatch("bind", 1)
            self.dispatch("execute", 1)
        self.assertFalse(self.verbs)
        self.history = [self.review]
        self.gate["protection_rules"] = []
        self.assertIn("missing native reviewer", self.dispatch("bind", 1))

    def test_diagnostic_rejects_cancelled_or_foreign_run(self):
        self.legacy_fixtures.close()
        github = provision.github
        for delta in ({"status": "completed", "conclusion": "cancelled"}, {"path": "other.yml"},
                      {"actor": self.actor | {"id": 18}}, {"head_sha": "b"*40}):
            def read(path):
                return github(path) | delta

            with self.subTest(delta=delta), patch.object(provision, "github", read):
                for mode in ("bind", "execute"):
                    self.assertIn("invalid current run", self.dispatch(mode, 1))
        self.assertFalse(self.verbs or self.objects)

    def test_both_routes_require_human_and_apply_requires_independence(self):
        for action in ("PLAN", "APPLY"):
            for actor in (self.review["user"], self.actor | {"type": "Bot"}):
                if action == "PLAN" and actor["type"] == "User":
                    continue
                Path(self.env["GITHUB_EVENT_PATH"]).write_text(json.dumps({"sender": actor}))
                env = self.env | dict(OPERATION=action, GITHUB_ACTOR=actor["login"], GITHUB_ACTOR_ID=str(actor["id"]))
                with patch.object(provision, "github") as lookup, \
                        self.assertRaisesRegex(ReleaseRefused, "independent planner|human sender"):
                    provision.operation(env)
                lookup.assert_not_called()

    def test_terminal_no_change_needs_attributed_plan_not_just_one_review(self):
        with patch.dict(os.environ, self.env | {"OPERATION": "APPLY"}, clear=True):
            with patch.object(provision, "require_job_attribution", self.attribution):
                with self.assertRaisesRegex(ReleaseRefused, "native PLAN job attribution unavailable"):
                    provision.operation(os.environ, terminal_plan=True)
            self.assertEqual(provision.operation(os.environ, terminal_plan=True), ("202", None))
            provision.require_job_attribution.assert_called_once_with("202", self.history, jobs=("plan",))
            self.history.append(deepcopy(self.review))
            with self.assertRaisesRegex(ReleaseRefused, "ambiguous"):
                provision.operation(os.environ, terminal_plan=True)

    def test_no_job_attribution_even_if_rows_look_different(self):
        self.plan()
        with patch.object(provision, "require_job_attribution", self.attribution):
            for comment in ("Reviewed", "Apply"):
                self.history[1]["comment"] = comment
                self.assertIn("attribution unavailable", self.dispatch("bind", 1))
                self.dispatch("execute", 1)
        self.assertNotIn("apply", self.verbs)

    def test_changed_apply_needs_one_plan_review_before_saving(self):
        avatar = self.review | {"user": self.review["user"] | {"avatar_url": "changed"}}
        for self.history in ([], [self.review]*2, [self.review, avatar], [self.review | {"state": "rejected"}]):
            self.dispatch("execute", 1, OPERATION="APPLY")
        self.assertFalse(self.objects)
        self.history = [self.review]
        self.dispatch("execute")
        self.assertTrue(self.objects)
        self.assertFalse((self.work / "output").exists())

    def test_plan_review_alone_never_authorizes_apply(self):
        self.plan()
        self.history.pop()
        self.dispatch("bind", 1)
        self.dispatch("execute", 1)
        self.assertEqual(len(self.objects), 1)
        self.assertNotIn("apply", self.verbs)

    def test_metadata_cannot_create_or_invalidate_an_approval(self):
        self.plan()
        second = self.history.pop()
        self.history[0]["user"]["avatar_url"] = "changed"
        self.dispatch("bind", 1)
        self.history[0]["comment"] = "Different"
        self.dispatch("bind", 1)
        self.history.append(second)
        self.history.reverse()
        self.dispatch("bind")
        self.dispatch("bind", 1, PLAN_REVIEW="")
        self.dispatch("bind", 1, PLAN_REVIEW="0" + self.env["PLAN_REVIEW"][1:])
        self.dispatch("execute")

    def test_missing_or_changed_native_policy_blocks_apply(self):
        self.plan()
        rule = self.gate["protection_rules"][0]
        for delta in ({"protection_rules": []}, {"can_admins_bypass": True}, {"id": 43},
                      {"deployment_branch_policy": {"protected_branches": False}}):
            with patch.dict(self.gate, delta):
                self.dispatch("bind", 1)
        for delta in ({"id": 78}, {"prevent_self_review": False}, {"reviewers": []}):
            with patch.dict(rule, delta):
                self.dispatch("bind", 1)
        del self.gate["can_admins_bypass"]
        self.dispatch("execute", 1)
        self.assertNotIn("apply", self.verbs)

    def test_native_review_required_before_identity(self):
        self.plan()
        invalid = (
            {"state": "pending"}, {"state": "rejected"}, {"state": "bypassed"}, {"bypassed": True},
            {"user": self.review["user"] | {"id": 17}}, {"user": self.review["user"] | {"type": "Bot"}},
            {"environments": [{"id": 42, "name": "production"}]}, {"environments": []},
            {"environments": [{"id": 43, "name": "test"}]},
        )
        for history in [[], [self.review]*3, {}, b"invalid"] + [[self.review, self.review | delta] for delta in invalid]:
            self.history = history
            self.dispatch("bind", 1)
        self.history = [self.review, self.review | {"comment": "Apply"}]
        self.dispatch("bind", 1, GITHUB_RUN_ATTEMPT="2")
        with patch.object(provision, "github", side_effect=subprocess.TimeoutExpired("gh", 90)):
            self.dispatch("bind", 1)
        with patch.object(provision, "github", side_effect=PermissionError):
            self.dispatch("bind", 1)
        Path(self.env["GITHUB_EVENT_PATH"]).write_text(json.dumps({"sender": self.review["user"]}))
        self.dispatch("bind", 1, GITHUB_JOB="plan", GITHUB_ACTOR_ID="819418")

    def test_nested_bypass_blocks_native_review(self):
        self.plan()
        self.history[1]["user"] = self.review["user"] | {"bypassed": True}
        self.dispatch("bind", 1)

    def test_review_cannot_transfer_between_runs_or_attempts(self):
        self.plan()
        github = provision.github
        for delta in ({"id": 201}, {"event": "push"}, {"head_sha": "b"*40}, {"run_attempt": 2},
                      {"path": ".github/workflows/terraform.yml"},
                      {"status": "completed"}, {"head_repository": {"id": 123}},
                      {"id": 202.0}, {"repository": {"id": 1464183820.0}},
                      {"head_repository": {"id": 1464183820.0}},
                      {"actor": self.actor | {"type": "Bot"}}, {"actor": self.actor | {"id": 17.0}},
                      {"actor": self.actor | {"login": "another-user"}}):
            def read(path):
                record = github(path)
                return record | delta if path == "actions/runs/202" else record

            with self.subTest(delta=delta), patch.object(provision, "github", read):
                self.assertIn("invalid current run", self.dispatch("bind", 1))

    def test_review_lost_before_reservation(self):
        self.plan()
        github = provision.github
        reviews = iter([self.history, []])

        def read(path):
            return next(reviews) if path.endswith("/approvals") else github(path)

        with patch.object(provision, "github", read):
            self.assertIn("ambiguous native review", self.dispatch("execute", 1))
        self.assertEqual(len(self.objects), 1)
        self.assertNotIn("apply", self.verbs)

    def test_fresh_install_without_provenance_cannot_save(self):
        self.assertIn("independent CI", self.dispatch("execute", 1, LAMBDA_PACKAGE=json.dumps(ARTIFACT)))
        self.assertFalse(self.objects or self.downloads)

    def test_plan_timeout_allows_lock_cleanup_without_custody_write(self):
        with patch.object(provision.subprocess, "Popen") as popen:
            process = popen.return_value.__enter__.return_value
            process.wait.side_effect = [subprocess.TimeoutExpired("terraform", 600), 1]
            self.dispatch("execute", 1)
            process.send_signal.assert_called_once_with(provision.signal.SIGINT)
            process.wait.assert_called_with(timeout=provision.LOCK_CLEANUP_TIMEOUT)
        self.assertFalse(self.objects)

    def test_cleanup_only_accepts_exact_temporary_plan_versions(self):
        read = MagicMock()
        for key in (BACKEND["state_key"], BACKEND["state_key"] + ".tflock", self.prefix + "attempts/202/start",
                    self.prefix + "incidents/202/errored.tfstate", "plans/test/../202.tfplan", "plans/test/202.tfplan.bak"):
            with self.assertRaises(ReleaseRefused):
                provision.remove_plan(read, (), key, "v1")
        read.assert_not_called()

    def test_unconfirmed_removal_blocks_apply(self):
        self.plan()

        def ambiguous(env, stage, service, action, *args):
            if action == "delete-object":
                return {"DeleteMarker": True, "VersionId": "v1"}
            return self.aws(env, stage, service, action, *args)

        with patch.object(provision, "aws_json", ambiguous):
            self.assertIn("cleanup unconfirmed", self.dispatch("execute", 1))
        self.assertNotIn("apply", self.verbs)
        self.assertIn("previous apply incident", self.dispatch("execute", 1))

    def test_expiry_removes_version_without_apply(self):
        self.plan()
        with patch.object(provision.time, "time", return_value=4102444800):
            output = self.dispatch("execute", 1)
        self.assertIn("expired", output)
        self.assertIn("empty history verified", output)
        self.assertNotIn("apply", self.verbs)
        self.assertFalse(self.objects)

    def test_expired_replacement_is_never_deleted(self):
        publication = self.product_route()
        self.expiration = 'expiry-date="Fri, 01 Jan 2027 00:00:00 GMT", rule-id="fixture"'
        with patch.object(provision.time, "time", return_value=1797290100):
            self.plan()
        key = ("fixture-test-state", "plans/test/202.tfplan")
        for at_read in (1, 2, 3):
            for content in (self.plan_bytes, b"other"):
                with self.subTest(at_read=at_read, identical=content == self.plan_bytes):
                    self.version, self.objects[key] = "v1", self.plan_bytes
                    publication.return_value = ARTIFACT | dict(run="101", artifact_id="105")
                    reads = 0

                    def replace(env, stage, service, action, *args):
                        nonlocal reads
                        if action == "list-object-versions" and key[1] in args:
                            reads += 1
                            if reads == at_read:
                                self.version, self.objects[key] = "v2", content
                        return self.aws(env, stage, service, action, *args)

                    with (patch.object(provision, "aws_json", replace), patch.object(provision, "verified_runtime"),
                          patch.object(provision.time, "time", side_effect=lambda: 1798761600 if reads >= at_read else 1797290100)):
                        output = self.dispatch("execute", 1)
                    self.assertEqual(self.objects[key], content)
                    self.assertEqual(len(self.objects), 2 if at_read == 3 else 1)
                    self.assertEqual(reads, at_read)
                    self.assertNotIn("removed", output)
                    self.assertNotIn("apply", self.verbs)
                    if at_read == 3:
                        self.assertIn((key[0], self.prefix+"attempts/202/start"), self.objects)
                        self.objects.clear()

    def test_conflicting_upload_readback_requires_reconciliation(self):
        def conflict(env, stage, service, action, *args):
            result = self.aws(env, stage, service, action, *args)
            if action == "head-object" and "plans/test/202.tfplan" in args:
                return result | {"VersionId": "unexpected"}
            return result

        with patch.object(provision, "aws_json", conflict):
            output = self.dispatch("execute", 1)
        self.assertIn("reconcile privately", output)
        self.assertEqual(self.objects, {(BACKEND["state_bucket"], "plans/test/202.tfplan"): self.plan_bytes})
        self.assertFalse((self.work / "summary").exists())

    def test_missing_object_expiry_removes_upload_without_reference(self):
        self.expiration = ""
        output = self.dispatch("execute", 1)
        self.assertIn("empty history verified", output)
        self.assertNotIn("review reference", output)
        self.assertFalse(self.objects or list(self.work.rglob("review.tfplan")))

    def test_extra_plan_version_blocks_approval(self):
        self.plan()

        def conflict(env, stage, service, action, *args):
            result = self.aws(env, stage, service, action, *args)
            if action == "list-object-versions" and result["Prefix"].endswith(".tfplan"):
                result["Versions"].append({"Key": result["Prefix"], "VersionId": "old", "IsLatest": False})
            return result

        with patch.object(provision, "aws_json", conflict):
            self.assertIn("ambiguous saved plan", self.dispatch("execute", 1))
        self.assertNotIn("apply", self.verbs)
        self.assertEqual(len(self.objects), 1)

    @patch.object(provision, "read_state")
    def test_state_changes_during_approval_preflight(self, state):
        self.state = "v2"
        current = {"version": "v2", "serial": 2, "lineage": "first"}
        state.return_value = current
        self.plan()
        state.side_effect = [current, current | {"version": "v3", "serial": 3}]
        self.assertIn("backend changed", self.dispatch("execute", 1))
        self.assertEqual(len(self.objects), 1)
        self.assertNotIn("apply", self.verbs)

    @patch.object(provision, "read_state", return_value={"version": "v2", "serial": 1, "lineage": "fixture"})
    def test_code_update_requires_ci_before_reservation(self, state):
        self.state = "v2"
        self.code_update = True
        self.plan()
        self.assertIn("reviewed inputs changed", self.dispatch("execute", 1, LAMBDA_PACKAGE=json.dumps(ARTIFACT)))
        self.assertEqual(len(self.objects), 1)
        self.dispatch("execute")
        self.assertEqual(self.downloads, ["101", "101"])

    def test_unverified_retention_is_diagnostic_only(self):
        rule = self.rule
        for delta in ({"Status": "Disabled"}, {"Filter": {"Prefix": ""}}, {"Expiration": {}},
                      {"NoncurrentVersionExpiration": {"NoncurrentDays": 1, "NewerNoncurrentVersions": 1}}):
            self.rule = rule | delta
            self.assertIn("Diagnostic only", self.dispatch("execute"))
        self.assertFalse(self.objects)
        self.rule = rule
        self.plan()
        self.rule = {}
        self.assertIn("APPLY unavailable", self.dispatch("execute", 1))

    def test_overlapping_expiry_prevents_custody(self):
        for scope in ({"Prefix": "plans/"}, {"Prefix": "plans/test/"}, {"Prefix": "plans/test/sub/"},
                      {"Prefix": BACKEND["state_key"]}, {"Prefix": BACKEND["state_key"] + ".tflock"},
                      {"Prefix": "first-test/fixture-test-state/product/attempts/"},
                      {"Filter": {"Prefix": self.prefix}}, {"Prefix": ""},
                      {"Prefix": self.prefix + "attempt"},
                      {"Filter": {"Prefix": self.prefix + "attempts/202/start"}},
                      {"Filter": {"And": {"Prefix": self.prefix + "incidents/202/",
                                          "ObjectSizeGreaterThan": 0}}},
                      {"Filter": {"Prefix": self.prefix, "And": {"Prefix": "other/"}}},
                      {"Filter": {"Tag": {"Key": "scope", "Value": "fixture"}}},
                      {"Filter": {}}, {}):
            with self.subTest(scope=scope):
                self.extra_rules = [{"Status": "Enabled", "Expiration": {"Days": 1}, **scope}]
                self.assertIn("Diagnostic only", self.dispatch("execute"))
                self.assertFalse(self.objects)

    def test_new_noncurrent_expiry_blocks_apply_before_reservation(self):
        self.plan()
        before = self.objects.copy()
        self.extra_rules = [{"Status": "Enabled", "Prefix": self.prefix + "incidents/",
                             "NoncurrentVersionExpiration": {"NoncurrentDays": 1}}]
        self.assertIn("APPLY unavailable", self.dispatch("execute", 1))
        self.assertEqual(self.objects, before)
        self.assertEqual(self.verbs, ["init", "plan", "show"])

    def test_safe_extra_rules_allow_exact_plan_and_apply(self):
        self.extra_rules = [
            self.rule | {"Status": "Disabled", "Filter": {}},
            self.rule | {"Filter": {"Prefix": "unrelated/"}},
            {"Status": "Enabled", "Filter": {}, "AbortIncompleteMultipartUpload": {"DaysAfterInitiation": 1}},
        ]
        self.plan()
        self.dispatch("execute")
        self.assertEqual(self.verbs[-1], "apply")

    def test_absent_or_denied_state_bucket_never_reaches_init(self):
        for reason in ("NoSuchBucket", "AccessDenied"):
            provision.verify_private_bucket.side_effect = provision.PlanError(reason)
            self.dispatch("execute", 1, PRIVATE_BUCKET="")
        self.assertFalse(self.verbs or self.objects)

    def test_unexpected_role_stops_before_backend_access(self):
        self.dispatch("execute", 1, AWS_ROLE_ARN=BACKEND["role"].replace("FixtureWriter", "Other"))
        provision.verify_private_bucket.assert_not_called()
        self.assertFalse(self.verbs)

    def test_dns_collision_blocks_creation(self):
        original = self.aws

        def occupied(env, stage, service, action, *args):
            if service == "route53":
                return {"ResourceRecordSets": [{"Name": "Console.test.example.", "Type": kind}]}
            return original(env, stage, service, action, *args)

        with patch.object(provision, "aws_json", occupied):
            for kind in ("A", "CNAME"):
                self.assertIn("DNS collision", self.dispatch("execute", 1))
        self.assertFalse(self.objects)

    def test_dns_requires_known_false(self):
        for self.dns, self.unknown in (({}, {}), ({"allow_overwrite": True}, {}),
                                       ({"allow_overwrite": False}, {"allow_overwrite": True}),
                                       ({"allow_overwrite": False}, {"name": True})):
            self.assertIn("DNS overwrite", self.dispatch("execute", 1))
        self.assertFalse(self.objects)

    @patch.object(provision, "read_state")
    def test_existing_update_and_noop(self, state):
        self.env["LAMBDA_PACKAGE"] = json.dumps(ARTIFACT)
        self.state = "v2"
        state.return_value = {"version": "v2", "serial": 2, "lineage": "fixture"}
        with patch.object(provision, "plan_retention", return_value=False):
            self.assertIn("Changes detected", self.dispatch("execute"))
        self.noop = True
        self.assertIn("No changes", self.dispatch("execute", OPERATION="APPLY"))
        self.assertFalse((self.work / "output").exists())
        self.assertFalse(self.objects)
        self.noop = False
        self.plan()
        self.assertIn("empty history verified", self.dispatch("execute"))
        self.assertEqual(self.verbs[-3:], ["init", "show", "apply"])
        self.assertFalse(self.downloads)
        provision.verify_absent_bucket.assert_not_called()
        self.assertFalse(list(self.work.rglob("review.tfplan")))

    @patch.object(provision, "read_state")
    def test_state_and_private_version_bound_before_rendering(self, state):
        self.state = "v2"
        original = {"version": "v2", "lineage": "first", "serial": 2}
        state.return_value = original
        self.plan()
        for delta in ({"version": "v3"}, {"lineage": "other"}, {"serial": 3}):
            state.return_value = original | delta
            self.assertIn("saved plan", self.dispatch("execute", 1))
        state.return_value = original
        self.version = "different"
        self.assertIn("saved plan", self.dispatch("execute", 1))
        self.assertEqual(self.verbs.count("show"), 1)
        self.assertEqual(len(self.objects), 1)

    @patch.object(provision, "observe_backend", side_effect=[None, {"version": "new"}])
    def test_concurrent_change_after_unlock_discards_plan(self, observe):
        self.assertIn("backend changed", self.dispatch("execute", 1))
        self.assertFalse(self.objects)

    @patch.object(provision, "read_state", return_value={"version": "v2"})
    def test_no_inventory_is_diagnostic_only(self, state):
        del self.env["LEGACY_STATE_BUCKET_NAMES"]
        del self.env["TEST_STACK_INPUTS"]
        for self.state in (None, "v2"):
            self.dispatch("bind")
            self.assertIn("Diagnostic only", self.dispatch("execute"))
        self.assertEqual(self.verbs, ["init", "plan"]*2)
        self.assertFalse(self.objects)
        self.dispatch("bind", 1, OPERATION="APPLY")
        self.dispatch("bind", PRIVATE_BUCKET=BACKEND["state_bucket"])

    def test_slow_preflight_and_slow_reservation(self):
        self.plan()
        start = int(self.env["TEST_BUDGET_START"])
        for clock in ([start+121], [start, start+211]):
            with patch.object(provision.time, "clock_gettime", side_effect=clock):
                self.assertIn("budget", self.dispatch("execute", 1))
            self.assertEqual(len(self.objects), 1)
            self.assertNotIn("apply", self.verbs)

    def test_approval_tampering_fails_before_reservation(self):
        self.plan()
        self.dispatch("bind", 1, REVIEW_DIGEST="")
        self.planner = 819418
        self.dispatch("bind", 1)
        self.planner = 17
        for delta in (dict(LAMBDA_PACKAGE=json.dumps(ARTIFACT)), dict(BASE_DOMAIN="different.example"),
                      dict(TF_STATE_KEY="test/other.tfstate"), dict(GITHUB_SHA="c"*40),
                      dict(REVIEW_DIGEST="0"*64)):
            self.dispatch("execute", 1, **delta)
        self.objects["fixture-test-state", "plans/test/202.tfplan"] = b"altered"
        self.assertIn("saved plan", self.dispatch("execute", 1))
        self.assertEqual(len(self.objects), 1)
        self.assertNotIn("apply", self.verbs)

    def test_custody_exclusions_before_credentials_or_writes(self):
        for phase in ("PLAN", "APPLY"):
            for mode in ("bind", "execute"):
                for field, value in (("LEGACY_STATE_BUCKET_NAMES", '["fixture-test-state"]'),
                                     ("LEGACY_STATE_BUCKET_NAMES", "null"), ("LEGACY_STATE_BUCKET_NAMES", "{}"),
                                     ("ACL_TRUSTSTORE_URI", "s3://fixture-test-state/acl.pem"),
                                     ("PROCESSOR_TRUSTSTORE_URI", "s3://fixture-test-state/processor.pem"),
                                     ("LAMBDA_PACKAGE", json.dumps(ARTIFACT | {"bucket": "fixture-test-state"}))):
                    self.dispatch(mode, 1, OPERATION=phase, **{field: value})
        self.assertFalse((self.work / "output").exists())
        self.assertFalse(self.objects or self.verbs)
        self.dispatch("bind", LEGACY_STATE_BUCKET_NAMES="[]")

    def test_emergency_state_private_and_attempt_retained(self):
        self.plan()
        self.failure = provision.ReleaseRefused("private diagnostic")
        self.assertIn("incident 202", self.dispatch("execute", 1))
        self.history.pop()
        self.assertIn("previous apply incident", self.dispatch(
            "execute", 1, GITHUB_RUN_ID="404", OPERATION="PLAN", GITHUB_JOB="plan"))
        self.assertEqual(self.objects["fixture-test-state", self.prefix+"incidents/202/errored.tfstate"],
                         b"private emergency state")
        self.history.append(deepcopy(self.review))
        self.assertIn("previous apply", self.dispatch("execute", 1))
        self.assertEqual(self.verbs.count("apply"), 1)

    def test_never_writes_recovery_to_unverified_backend(self):
        self.plan()
        self.failure = True
        provision.verify_private_bucket.side_effect = [None, None, provision.PlanError("denied")]
        self.assertIn("runner only", self.dispatch("execute", 1))
        self.assertEqual(len(self.objects), 1)
        state, = self.work.rglob("errored.tfstate")
        self.assertEqual(state.read_bytes(), b"private emergency state")

    def test_timeout_falls_back_to_verified_state_bucket(self):
        self.plan()
        self.failure = subprocess.TimeoutExpired("terraform", 600)
        self.assertIn("test state bucket", self.dispatch("execute", 1))
        self.assertEqual(self.objects[BACKEND["state_bucket"], self.prefix+"incidents/202/errored.tfstate"],
                         b"private emergency state")

    def test_interruption_with_recovery_denied_preserves_local_copy(self):
        self.plan()
        self.failure = KeyboardInterrupt()
        self.denied.add(BACKEND["state_bucket"])
        self.assertIn("runner only", self.dispatch("execute", 1))
        state, = self.work.rglob("errored.tfstate")
        self.assertEqual(state.read_bytes(), b"private emergency state")
        self.assertEqual(state.stat().st_mode & 0o777, 0o600)
        self.assertEqual(state.parent.stat().st_mode & 0o777, 0o700)
        self.assertFalse(list(self.work.rglob("review.tfplan")))
        self.assertIn("previous apply", self.dispatch("execute", 1))
