"""Offline workflow, input and backend fixtures. Never invoke AWS or Terraform."""

import copy
import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import Mock, patch

import check_delivery_workflows as delivery
import terraform_test_plan as plan
from test_aws_binding import scope_digest


ACCOUNT = "123456789012"
KEY_ID = "12345678-0000-0000-0000-000000000001"
BACKEND = {
    "account": ACCOUNT,
    "role": f"arn:aws:iam::{ACCOUNT}:role/ci/project/FixtureWriter",
    "region": "us-east-2",
    "state_bucket": "fixture-test-state",
    "state_key": "separately-attested/test/stack.tfstate",
}
STATE_EVIDENCE = {
    "state_version": "fixture-version",
    "state_lineage": "12345678-0000-0000-0000-000000000002",
}
BINDING = BACKEND | STATE_EVIDENCE


def plan_process(args, **kwargs):
    process = Mock()
    process.wait.return_value = 2 if args[1] == "plan" else 0
    if args[1] == "show":
        kwargs["stdout"].write(b'{"resource_changes":[]}')
    manager = Mock()
    manager.__enter__ = Mock(return_value=process)
    manager.__exit__ = Mock(return_value=False)
    return manager


POLICY = {"Version": "2012-10-17", "Statement": [{
    "Effect": "Allow", "Action": "s3:GetObject",
    "Resource": f"arn:aws:s3:::{BINDING['state_bucket']}/{BINDING['state_key']}",
}]}
STACK = delivery.REPO_ROOT / "infra/terraform/envs/stack"


def workload_fixture():
    values = {
        "availability_zones": ["us-east-2a", "us-east-2b"],
        "connections_ttl_attribute": "expiresAt",
        "dns_zone_id": "ZFIXTURE",
        "console_bucket_name": "fixture-test-console",
        "release_artifact_bucket_name": "fixture-artifacts",
        "legacy_state_bucket_names": ["fixture-historical-state"],
        "demo_subject": "synthetic-test-subject",
        "keycloak_image_digest": f"fixture.invalid/keycloak@sha256:{'a' * 64}",
        "test_history_cursor": {"key_id": "fixture", "key_b64": "A" * 43 + "="},
    }
    for domain in plan.DOMAINS:
        region = "us-east-1" if domain == "console" else "us-east-2"
        values[f"{domain}_fqdn"] = f"{domain}.test.example"
        values[f"{domain}_certificate_arn"] = f"arn:aws:acm:{region}:{ACCOUNT}:certificate/{KEY_ID}"
    for audience in plan.AUDIENCES:
        values[f"{audience}_audience"] = f"test-{audience}"
    for artifact in plan.ARTIFACTS:
        values[f"{artifact}_artifact"] = {
            "bucket": "fixture-artifacts", "key": f"{artifact}.zip",
            "version": "artifact-v1", "sha256_b64": "A" * 43 + "=",
        }
    for backend in plan.BACKENDS:
        name = f"test-{backend}"
        values[f"{backend}_backend_lambda_name"] = name
        values[f"{backend}_backend_lambda_invoke_arn"] = (
            f"arn:aws:apigateway:us-east-2:lambda:path/2015-03-31/functions/"
            f"arn:aws:lambda:us-east-2:{ACCOUNT}:function:{name}:3/invocations"
        )
        values[f"{backend}_truststore_uri"] = f"s3://fixture-test-truststores/{backend}.pem"
        values[f"{backend}_truststore_version"] = "truststore-v1"
    return values


def enrolled(overrides=None):
    values = workload_fixture() | (overrides or {})
    return ({plan.input_name(key): value if isinstance(value, str) else json.dumps(value)
             for key, value in values.items()}
            | {name: BACKEND[field] for name, field in plan.BACKEND_VARIABLES.items()}
            | {"OUTSIDE_AWS_ACCOUNT_ID": scope_digest("999999999999"),
               "OUTSIDE_AWS_ROLE_ARN": scope_digest("arn:aws:iam::999999999999:role/OtherWriter")})


OPTIONAL_FIXTURE = {
    "bootstrap_admin_secret_arn": f"arn:aws:secretsmanager:us-east-2:{ACCOUNT}:secret:fixture-admin",
    "alarm_topic_arn": f"arn:aws:sns:us-east-2:{ACCOUNT}:fixture-alarms",
    "test_service_subjects": {"console": "fixture-console", "acl": "fixture-acl"},
    "test_acl_identity": {
        "parameter_name": "/test/fixture-identity",
        "parameter_version": 3,
        "kms_key_arn": f"arn:aws:kms:us-east-2:{ACCOUNT}:key/{KEY_ID}",
        "extension_arn": ("arn:aws:lambda:us-east-2:590474943231:"
                          "layer:AWS-Parameters-and-Secrets-Lambda-Extension-Arm64:1"),
        "assertion_key_id": "fixture-key",
    },
    "enable_test_live_trace": False,
    "test_live_demo_context": {
        "acquirerRef": "fixture-acquirer", "merchantRef": "fixture-merchant",
        "terminalRef": "fixture-terminal", "currency": "USD",
    },
    "test_console_release_sha256": "b" * 64,
}


def reviewed_fixture(**optional):
    # Build the pin from the separate synthetic inventory, never from the
    # environment passed to the helper or by calling its verifier.
    values = workload_fixture()
    del values["test_history_cursor"]
    values.update(dict.fromkeys(OPTIONAL_FIXTURE))
    values.update(optional)
    declarations = {
        name: hashlib.sha256((STACK / name).read_bytes()).hexdigest()
        for name in ("variables.tf", "variables_inputs.tf")
    }
    payload = json.dumps({
        "environment": "test", "backend": BACKEND, "inputs": values, "variable_files": declarations,
    }, sort_keys=True, separators=(",", ":")).encode("ascii")
    return STATE_EVIDENCE | {"workload_sha256": hashlib.sha256(payload).hexdigest()}


class InputTests(unittest.TestCase):
    def test_backend_accepts_custom_role_and_refuses_scope_fallback(self):
        self.assertEqual(plan.backend_binding(enrolled())["role"], BACKEND["role"])
        for override in (
            {"AWS_ROLE_ARN": BACKEND["role"].replace(ACCOUNT, "999999999999")},
            {"OUTSIDE_AWS_ROLE_ARN": ""},
            {"OUTSIDE_AWS_ROLE_ARN": scope_digest(BACKEND["role"].upper())},
        ):
            with self.subTest(override=override), self.assertRaisesRegex(plan.PlanError, "AWS_ROLE_ARN"):
                plan.backend_binding(enrolled() | override)

    def test_backend_rejects_keys_that_cannot_be_reserved(self):
        for overrides in (
            {"TF_STATE_KEY": "test/" + "a" * 999 + ".tfstate"},
            {"TF_STATE_KEY": "é" * 511},
        ):
            with self.subTest(fields=list(overrides)), self.assertRaises(plan.PlanError):
                plan.backend_binding(enrolled() | overrides)
        key = "test/" + "a" * 998 + ".tfstate"
        self.assertEqual(plan.backend_binding(enrolled() | {"TF_STATE_KEY": key})["state_key"], key)

    def test_historical_buckets_cannot_overlap_state_or_application_buckets(self):
        for bucket in ("fixture-test-state", "fixture-test-console", "fixture-artifacts",
                       "fixture-test-truststores"):
            with self.subTest(bucket=bucket), self.assertRaisesRegex(plan.PlanError, "must be separate"):
                plan.stack_inputs(enrolled({"legacy_state_bucket_names": [bucket]}), BACKEND)
        self.assertEqual(plan.stack_inputs(enrolled({"legacy_state_bucket_names": []}), BACKEND)
                         ["legacy_state_bucket_names"], [])

    def test_exact_hcl_coverage(self):
        declared = set()
        for path in STACK.glob("*.tf"):
            declared.update(re.findall(r'^variable "([^"]+)"', path.read_text(), re.MULTILINE))
        inputs = plan.stack_inputs(enrolled(), BACKEND)
        self.assertEqual(declared - {"github_oidc_subject", "create_oidc_provider", "existing_oidc_provider_arn"},
                         set(inputs) | plan.HCL_DEFAULTS | plan.OPTIONAL)
        self.assertEqual(plan.OPTIONAL, set(OPTIONAL_FIXTURE))
        self.assertNotIn("github_oidc_subject", inputs)
        self.assertNotIn("create_oidc_provider", inputs)
        self.assertEqual(inputs["state_bucket_arn"], "arn:aws:s3:::fixture-test-state")
        self.assertEqual(inputs["state_key"], BACKEND["state_key"])

    def test_missing_bindings_report_fields_and_do_not_emit_action_outputs(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "outputs"
            env = enrolled() | {"GITHUB_OUTPUT": str(output)}
            stderr = io.StringIO()
            with (patch.dict(os.environ, env, clear=True), patch.object(plan.sys, "argv", ["helper", "bind"]),
                  redirect_stderr(stderr), patch.object(plan.subprocess, "run") as command):
                self.assertEqual(plan.main(), 1)
            self.assertFalse(output.exists())
            command.assert_not_called()
            for field in reviewed_fixture():
                self.assertIn(f"missing reviewed test binding: {field}", stderr.getvalue())
            self.assertIn("missing reviewed inline test session policy", stderr.getvalue())
            self.assertNotIn(env["TF_TEST_DEMO_SUBJECT"], stderr.getvalue())

    def test_each_required_input_is_checked_and_generic_values_do_not_fill_gaps(self):
        for field in plan.SUPPLIED:
            with self.subTest(field=field):
                env = enrolled()
                env[field.upper()] = env.pop(plan.input_name(field))
                with self.assertRaisesRegex(plan.PlanError, f"missing {plan.input_name(field)}"):
                    plan.stack_inputs(env, BACKEND)

    def test_rejects_bad_sensitive_and_account_bound_data(self):
        cases = {
            "test_history_cursor": '{"key_id":"LEAK-MARKER","key_b64":"not valid b64"}',
            "console_api_artifact": '{"bucket":"first","bucket":"second"}',
            "processor_truststore_version": "latest",
            "api_fqdn": "execute-api.test.example",
            "ws_audience": "test-console",
            "connections_ttl_attribute": "invalid ttl",
            "api_certificate_arn": f"arn:aws:acm:us-east-2:000000000001:certificate/{KEY_ID}",
            "processor_backend_lambda_name": "unmatched",
            "enable_test_live_trace": "true",
        }
        for field, value in cases.items():
            with self.subTest(field=field):
                with self.assertRaises(plan.PlanError) as error:
                    plan.stack_inputs(enrolled() | {plan.input_name(field): value}, BACKEND)
                self.assertNotIn("LEAK-MARKER", str(error.exception))

    def test_bind_rejects_well_formed_fallbacks_and_bad_policy_before_outputs(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "outputs"
            env = enrolled() | {"GITHUB_OUTPUT": str(output)}
            cases = [
                (env | {name: value}, POLICY)
                for name, value in {
                    "AWS_ACCOUNT_ID": "999999999999",
                    "AWS_ROLE_ARN": f"arn:aws:iam::{ACCOUNT}:role/other-role",
                    "AWS_REGION": "us-east-1",
                    "TF_STATE_BUCKET": "other-state-bucket",
                    "TF_STATE_KEY": "other/state",
                    "TF_STATE_KMS_KEY_ARN": f"arn:aws:kms:us-east-2:{ACCOUNT}:key/{KEY_ID}",
                }.items()
            ]
            cases.extend((env, policy) for policy in (None, {}, POLICY | {"Id": "x" * 2048}))
            for inputs, policy in cases + [(env, POLICY)]:
                stderr = io.StringIO()
                with (patch.dict(os.environ, inputs, clear=True),
                      patch.object(plan, "REVIEWED_EVIDENCE", reviewed_fixture()),
                      patch.object(plan, "APPROVED_INLINE_POLICY", policy),
                      patch.object(plan.sys, "argv", ["helper", "bind"]), redirect_stderr(stderr),
                      patch.object(plan.subprocess, "run") as command):
                    self.assertEqual(plan.main(), 0 if inputs == env and policy == POLICY else 1)
                command.assert_not_called()
                if not stderr.getvalue():
                    lines = output.read_text().splitlines()
                    self.assertEqual(lines[:3], [f"role={BACKEND['role']}", f"account={ACCOUNT}", "region=us-east-2"])
                    self.assertEqual(json.loads(lines[3].removeprefix("policy=")), POLICY)
                    self.assertEqual(len(lines), 4)
                else:
                    self.assertFalse(output.exists())
                    self.assertNotIn("other-state-bucket", stderr.getvalue())

    def invoke(self, mode, env, evidence, *, succeeds, diagnostic=None):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "outputs"
            env = env | {"GITHUB_OUTPUT": str(output)}
            stderr = io.StringIO()
            with (patch.dict(os.environ, env, clear=True), patch.object(plan, "REVIEWED_EVIDENCE", evidence),
                  patch.object(plan, "APPROVED_INLINE_POLICY", POLICY),
                  patch.object(plan.sys, "argv", ["helper", mode]), redirect_stderr(stderr),
                  patch.object(plan, "run_plan") as run, patch.object(plan.subprocess, "run") as command):
                self.assertEqual(plan.main(), 0 if succeeds else 1, stderr.getvalue())
                command.assert_not_called()
                if mode == "plan" and succeeds:
                    run.assert_called_once()
                    self.assertEqual(run.call_args.args[1], BINDING)
                    self.assertEqual(run.call_args.args[2], plan.stack_inputs(env, BACKEND))
                else:
                    run.assert_not_called()
            if succeeds:
                self.assertEqual(stderr.getvalue(), "")
            else:
                self.assertIn(diagnostic, stderr.getvalue())
            self.assertEqual(output.exists(), mode == "bind" and succeeds)
            return stderr.getvalue()

    def test_missing_or_malformed_direct_variables_stop_bind_and_plan(self):
        malformed = {
            "AWS_ACCOUNT_ID": "1234",
            "AWS_ROLE_ARN": f"arn:aws:iam::{ACCOUNT}:user/wrong-type",
            "AWS_REGION": "us-east-1",
            "TF_STATE_BUCKET": "bad..bucket",
            "TF_STATE_KEY": "path/../state",
        }
        original = enrolled()
        evidence = reviewed_fixture()
        for name, value in malformed.items():
            for mode in ("check", "bind", "plan"):
                with self.subTest(name=name, mode=mode):
                    missing = original.copy()
                    del missing[name]
                    self.invoke(mode, missing, evidence, succeeds=False,
                                diagnostic=f"missing test variable: {name}")
                    self.invoke(mode, original | {name: value}, evidence, succeeds=False,
                                diagnostic=f"invalid test variable: {name}")

    def test_coherent_production_fallback_and_stale_backend_both_fail(self):
        original = enrolled()
        production = {
            name: value.replace(ACCOUNT, "999999999999").replace("test", "production")
            if name != "TF_TEST_TEST_HISTORY_CURSOR" else value
            for name, value in original.items()
        }
        production["AWS_ROLE_ARN"] = BACKEND["role"].replace(ACCOUNT, "999999999999")
        # Check a backend-only substitution in the same account as well.
        # The workload values and defaults alone cannot detect this case.
        other_backend = original | {
            "TF_STATE_BUCKET": "fixture-production-state",
            "TF_STATE_KEY": "other/test/stack.tfstate",
        }
        evidence = reviewed_fixture()
        for mode in ("check", "bind", "plan"):
            self.invoke(mode, production, evidence, succeeds=False, diagnostic="cannot prove test Environment scope")
            diagnostic = self.invoke(mode, other_backend, evidence, succeeds=False,
                                     diagnostic="do not match the reviewed test binding")
            self.assertNotIn(other_backend["TF_STATE_BUCKET"], diagnostic)

    def test_workload_substitutions_rejected_before_credentials(self):
        artifact = workload_fixture()["console_api_artifact"] | {"bucket": "other-artifacts"}
        replacements = {
            "api_certificate_arn": f"arn:aws:acm:us-east-2:{ACCOUNT}:certificate/{KEY_ID[:-1]}9",
            "api_fqdn": "other-api.test.example",
            "console_api_artifact": artifact,
            "acl_truststore_uri": "s3://other-truststores/acl.pem",
            "dns_zone_id": "ZOTHER",
        }
        for field, value in replacements.items():
            with self.subTest(field=field):
                drifted = enrolled({field: value})
                # Show the replacement passes the existing shape checks.
                self.assertEqual(plan.stack_inputs(drifted, BACKEND)[field], value)
                stderr = self.invoke("bind", drifted, reviewed_fixture(), succeeds=False,
                                     diagnostic="do not match the reviewed test binding")
                self.assertNotIn(str(value), stderr)

    def test_all_phases_revalidate_independent_workload_pin(self):
        binding = reviewed_fixture()
        original = enrolled()
        drifted = enrolled({"dns_zone_id": "ZOTHER"})
        for mode in ("check", "bind", "plan"):
            with self.subTest(mode=mode):
                self.invoke(mode, original, binding, succeeds=True)
                self.invoke(mode, drifted, binding, succeeds=False,
                            diagnostic="do not match the reviewed test binding")
        for missing in (None, "", "invalid"):
            with self.subTest(pin=missing):
                self.invoke("bind", original, binding | {"workload_sha256": missing}, succeeds=False,
                            diagnostic="reviewed test binding: workload_sha256")
        without_zone = original.copy()
        del without_zone["TF_TEST_DNS_ZONE_ID"]
        self.invoke("bind", without_zone, binding, succeeds=False, diagnostic="missing TF_TEST_DNS_ZONE_ID")

    def test_every_optional_input_presence_is_bound_in_both_directions(self):
        for field, value in OPTIONAL_FIXTURE.items():
            with self.subTest(field=field):
                opted_in = enrolled({field: value})
                approved = reviewed_fixture(**{field: value})
                self.invoke("bind", opted_in, approved, succeeds=True)
                self.invoke("bind", opted_in, reviewed_fixture(), succeeds=False,
                            diagnostic="do not match the reviewed test binding")
                self.invoke("plan", enrolled(), approved, succeeds=False,
                            diagnostic="do not match the reviewed test binding")

    def test_reviewed_hcl_default_drift_stops_plan(self):
        binding = reviewed_fixture()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            stack = root / STACK.relative_to(delivery.REPO_ROOT)
            stack.mkdir(parents=True)
            for name in plan.STACK_VARIABLE_FILES:
                (stack / name).write_bytes((STACK / name).read_bytes())
            declarations = stack / "variables_inputs.tf"
            before = declarations.read_bytes()
            after = re.sub(
                rb'(variable "enable_test_live_trace" \{[^}]*default\s*=\s*)false',
                rb"\g<1>true", before, count=1,
            )
            self.assertNotEqual(before, after)
            declarations.write_bytes(after)
            with patch.object(plan, "__file__", str(root / "scripts/terraform_test_plan.py")):
                self.invoke("plan", enrolled(), binding, succeeds=False,
                            diagnostic="do not match the reviewed test binding")

    def test_structured_formatting_and_secret_rotation_do_not_change_workload_pin(self):
        artifact = workload_fixture()["console_api_artifact"]
        env = enrolled({"test_history_cursor": {"key_id": "rotated", "key_b64": "B" * 42 + "A="}})
        env["TF_TEST_CONSOLE_API_ARTIFACT"] = json.dumps(dict(reversed(list(artifact.items()))), indent=2)
        self.invoke("plan", env, reviewed_fixture(), succeeds=True)


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.doc, _ = delivery.load(delivery.DEFAULT_TERRAFORM)

    def test_route_accepts_only_exact_context(self):
        script = self.doc["jobs"]["route"]["steps"][0]["run"]
        good = {
            "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REPOSITORY": "pazfernando/acquiring-simulator",
            "GITHUB_REPOSITORY_ID": "1464183820", "REPOSITORY_OWNER_ID": "819418",
            "GITHUB_REF": "refs/heads/main", "REF_PROTECTED": "true", "TARGET": "test", "GITHUB_RUN_ATTEMPT": "1",
        }
        self.assertEqual(subprocess.run(["bash", "-c", script], env=good, capture_output=True).returncode, 0)
        for key, value in (
            ("GITHUB_EVENT_NAME", "push"), ("GITHUB_REPOSITORY", "fork/acquiring-simulator"),
            ("GITHUB_REPOSITORY_ID", "1"), ("REPOSITORY_OWNER_ID", "1"), ("GITHUB_REF", "refs/heads/Main"),
            ("REF_PROTECTED", "false"), ("TARGET", "production"), ("TARGET", "TEST"),
            ("GITHUB_RUN_ATTEMPT", "2"),
        ):
            with self.subTest(key=key, value=value):
                result = subprocess.run(["bash", "-c", script], env=good | {key: value}, capture_output=True)
                self.assertNotEqual(result.returncode, 0)

    def test_checker_rejects_workflow_shortcuts(self):
        def job(doc, name):
            return doc["jobs"][name]

        def valid(doc):
            with redirect_stdout(io.StringIO()):
                report = delivery.Report("fixture")
                delivery.check_terraform(doc, report)
                return report.emit()

        self.assertTrue(valid(self.doc))
        for mutate in (
            lambda doc: job(doc, "plan").update(environment="production"),
            lambda doc: job(doc, "plan").update(needs=["route", "readiness"]),
            lambda doc: job(doc, "plan").update({"if": "${{ always() }}"}),
            lambda doc: job(doc, "readiness").update(permissions={"id-token": "write"}),
            lambda doc: job(doc, "plan")["steps"][2]["env"].update(TF_TEST_DNS_ZONE_ID="${{ vars.DNS_ZONE_ID }}"),
            lambda doc: job(doc, "plan")["steps"][2]["env"].update(
                AWS_ROLE_ARN="${{ vars.AWS_ROLE_ARN || vars.PRODUCTION_ROLE }}"),
            lambda doc: job(doc, "plan")["steps"][5]["with"].update(
                {"role-to-assume": "${{ vars.AWS_ROLE_ARN }}"}),
            lambda doc: job(doc, "plan")["steps"][5]["with"].update(
                {"aws-region": "${{ vars.AWS_REGION }}"}),
            lambda doc: job(doc, "plan")["steps"][5]["with"].pop("inline-session-policy"),
            lambda doc: job(doc, "plan")["steps"][5]["with"].update(
                {"managed-session-policies": "${{ vars.MUTABLE_POLICY }}"}),
            lambda doc: job(doc, "plan")["steps"][5]["with"].update(
                {"inline-session-policy": "${{ vars.UNREVIEWED_POLICY }}"}),
            lambda doc: job(doc, "plan")["steps"][6].update(run="terraform plan"),
            lambda doc: job(doc, "plan")["steps"][7]["with"].update(
                {"role-to-assume": "${{ vars.PRODUCTION_ROLE }}"}),
            lambda doc: job(doc, "route")["steps"][3].update(run="true"),
            lambda doc: job(doc, "plan")["steps"].append({"run": "terraform apply"}),
            lambda doc: job(doc, "plan")["steps"].reverse(),
        ):
            altered = copy.deepcopy(self.doc)
            mutate(altered)
            self.assertFalse(valid(altered))


class BackendTests(unittest.TestCase):
    def setUp(self):
        self.body = json.dumps({"lineage": BINDING["state_lineage"], "resources": [],
                                "payload": "PRIVATE-STATE"}).encode()
        self.head = {"VersionId": BINDING["state_version"], "ServerSideEncryption": "AES256",
                     "ContentLength": len(self.body)}
        self.replies = [
            {"Account": ACCOUNT, "Arn": f"arn:aws:sts::{ACCOUNT}:assumed-role/FixtureWriter/{plan.SESSION}"},
            {"LocationConstraint": "us-east-2"}, {"Status": "Enabled"},
            {"ServerSideEncryptionConfiguration": {"Rules": [{"ApplyServerSideEncryptionByDefault": {
                "SSEAlgorithm": "AES256",
            }}]}},
            self.head,
        ]

    def get_object(self, *args, pass_fds):
        (fd,) = pass_fds
        self.assertEqual(args[-1], f"/proc/self/fd/{fd}")
        with open(args[-1], "wb") as file:
            file.write(self.body)
        return self.head | {"ContentRange": f"bytes 0-{len(self.body) - 1}/{len(self.body)}"}

    def responses(self, *after_read):
        replies = iter([*self.replies, self.get_object, *after_read])

        def respond(*args, **kwargs):
            reply = next(replies)
            if isinstance(reply, Exception):
                raise reply
            return reply(*args, **kwargs) if callable(reply) else reply

        return respond

    def test_expected_owner_version_encryption_and_exact_state_read(self):
        with (tempfile.TemporaryDirectory() as directory,
              patch.object(plan, "aws_json", side_effect=self.responses()) as aws):
            plan.verify_backend({}, BINDING, directory)
            self.assertEqual(list(Path(directory).iterdir()), [])
        for call in aws.call_args_list[1:]:
            self.assertIn("--expected-bucket-owner", call.args)
            self.assertIn(ACCOUNT, call.args)
        self.assertEqual(aws.call_args.args[-7:-1], (
            "--key", BINDING["state_key"], "--version-id", BINDING["state_version"],
            "--range", f"bytes=0-{len(self.body) - 1}",
        ))

    def test_main_plans_with_direct_variables_and_independent_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            env = enrolled() | self.session(directory)
            stdout = io.StringIO()
            with (patch.dict(os.environ, env, clear=True),
                  patch.object(plan, "REVIEWED_EVIDENCE", reviewed_fixture()),
                  patch.object(plan, "APPROVED_INLINE_POLICY", POLICY),
                  patch.object(plan.sys, "argv", ["helper", "plan"]),
                  patch.object(plan, "aws_json", side_effect=self.responses(*([self.head] * 3))),
                  patch.object(plan.subprocess, "Popen", side_effect=plan_process) as terraform,
                  redirect_stdout(stdout)):
                self.assertEqual(plan.main(), 0)
            self.assertEqual(stdout.getvalue(), "Test plan succeeded: changes proposed.\n")
            init, planning, show = terraform.call_args_list
            self.assertEqual(show.args[0][1:3], ["show", "-json"])
            self.assertIn(f"-backend-config=bucket={BACKEND['state_bucket']}", init.args[0])
            self.assertIn("-backend-config=use_lockfile=true", init.args[0])
            self.assertIn("-backend-config=encrypt=true", init.args[0])
            self.assertFalse(any("kms_key_id" in arg for arg in init.args[0]))
            self.assertEqual(planning.args[0][1], "plan")
            self.assertEqual(planning.kwargs["env"]["TF_VAR_environment"], "test")
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_backend_mismatch_stops_before_terraform(self):
        for index, bad in (
            (0, {"Account": ACCOUNT, "Arn": "unrelated-role"}),
            (1, {"LocationConstraint": "us-east-1"}),
            (2, {"Status": "Suspended"}), (3, {}),
            (3, {"ServerSideEncryptionConfiguration": {"Rules": [None]}}),
            (3, {"ServerSideEncryptionConfiguration": {"Rules": [{"ApplyServerSideEncryptionByDefault": {
                "SSEAlgorithm": "aws:kms",
            }}]}}),
            (4, {key: value for key, value in self.head.items() if key != "ServerSideEncryption"}),
            (4, self.head | {"ServerSideEncryption": "aws:kms"}),
            (4, self.head | {"SSECustomerAlgorithm": "AES256"}),
            (4, self.head | {"SSEKMSKeyId": "wrong-key"}),
            (4, self.head | {"ContentLength": plan.MAX_STATE_BYTES + 1}),
            (4, self.head | {"VersionId": "null"}), (4, plan.PlanError("test state unavailable")),
        ):
            with self.subTest(index=index, bad=bad), tempfile.TemporaryDirectory() as directory:
                replies = self.replies.copy()
                replies[index] = bad
                with (patch.object(plan, "aws_json", side_effect=replies) as aws,
                      patch.object(plan.subprocess, "Popen") as terraform, self.assertRaises(plan.PlanError)):
                    plan.run_plan(self.session(directory), BINDING, {})
                self.assertEqual(aws.call_count, index + 1)
                terraform.assert_not_called()
                self.assertEqual(list(Path(directory).iterdir()), [])

    def test_versioned_get_must_also_report_sse_s3(self):
        respond = self.responses()

        def wrong_encryption(*args, **kwargs):
            metadata = respond(*args, **kwargs)
            return metadata | {"ServerSideEncryption": "aws:kms"} if "get-object" in args else metadata

        with (tempfile.TemporaryDirectory() as directory,
              patch.object(plan, "aws_json", side_effect=wrong_encryption),
              patch.object(plan.subprocess, "Popen") as terraform):
            with self.assertRaisesRegex(plan.PlanError, "versioned test state read did not match"):
                plan.run_plan(self.session(directory), BINDING, {})
            terraform.assert_not_called()
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_valid_metadata_wrong_lineage_suppresses_state_and_stops_before_init(self):
        self.body = self.body.replace(BINDING["state_lineage"].encode(), b"a" * 36)
        with (tempfile.TemporaryDirectory() as directory,
              patch.object(plan, "aws_json", side_effect=self.responses()),
              patch.object(plan.subprocess, "Popen") as terraform):
            with self.assertRaisesRegex(plan.PlanError, "^test state lineage does not match the reviewed lineage$"):
                plan.run_plan(self.session(directory), BINDING, {})
            terraform.assert_not_called()
            self.assertEqual(list(Path(directory).iterdir()), [])

    @staticmethod
    def session(directory):
        return {"PATH": "/usr/bin", "RUNNER_TEMP": directory, "AWS_ACCESS_KEY_ID": "fixture",
                "AWS_SECRET_ACCESS_KEY": "fixture", "AWS_SESSION_TOKEN": "fixture",
                "TF_CLI_ARGS": "-lock=false", "TF_WORKSPACE": "other", "AWS_ENDPOINT_URL": "https://example.invalid"}

    def test_plan_exit_codes_suppression_and_cleanup(self):
        for init, result in ((0, 0), (0, 2), (0, 1), (1, None)):
            with self.subTest(init=init, result=result), tempfile.TemporaryDirectory() as directory:
                # Snapshot the command env before subsequent operations mutate it.
                invocations = []

                def popen(args, **kwargs):
                    invocations.append((args, kwargs))
                    manager = plan_process(args, **kwargs)
                    if args[1] != "show":
                        manager.__enter__.return_value.wait.return_value = init if args[1] == "init" else result
                    return manager

                inputs = {"environment": "test", "test_service_subjects": {"acl": "${fixture}"}}
                with (patch.object(plan, "aws_json", side_effect=self.responses(*([self.head] * 3))),
                      patch.object(plan.subprocess, "Popen", side_effect=popen),
                      redirect_stdout(io.StringIO()) as stdout):
                    if result in (0, 2):
                        plan.run_plan(self.session(directory), BINDING, inputs)
                    else:
                        with self.assertRaises(plan.PlanError):
                            plan.run_plan(self.session(directory), BINDING, inputs)
                self.assertEqual(stdout.getvalue(), {
                    0: "Test plan succeeded: no changes.\n", 2: "Test plan succeeded: changes proposed.\n",
                }.get(result, ""))
                expected = ["init"] if init else ["init", "plan"]
                if result in (0, 2):
                    expected.append("show")
                self.assertEqual([args[1] for args, _ in invocations], expected)
                self.assertEqual(list(Path(directory).iterdir()), [])
                for args, kwargs in invocations:
                    if args[1] != "show":
                        self.assertEqual(kwargs["stdout"], subprocess.DEVNULL)
                    self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
                    self.assertEqual(kwargs["env"]["TF_WORKSPACE"], "default")
                    self.assertNotIn("TF_CLI_ARGS", kwargs["env"])
                    self.assertNotIn("AWS_ENDPOINT_URL", kwargs["env"])
                    self.assertFalse({"-out", "-migrate-state", "-reconfigure"} & set(args))
                    if args[1] == "plan":
                        self.assertIn("-detailed-exitcode", args)
                        self.assertIn("-lock=true", args)
                        self.assertEqual(kwargs["env"]["TF_VAR_test_service_subjects"], '{"acl":"$${fixture}"}')
                    elif args[1] == "init":
                        self.assertIn(f"-backend-config=key={BINDING['state_key']}", args)
                        self.assertIn("-backend-config=use_lockfile=true", args)

    def test_changed_version_or_failed_postcheck_suppresses_success(self):
        changed = self.head | {"VersionId": "changed"}
        for checks, commands in (
            ([changed], []),
            ([self.head, changed], ["init"]),
            ([self.head, self.head, changed], ["init", "plan", "show"]),
            ([self.head, self.head, plan.PlanError("Existing test state request failed")], ["init", "plan", "show"]),
        ):
            with (self.subTest(commands=commands), tempfile.TemporaryDirectory() as directory,
                  patch.object(plan, "aws_json", side_effect=self.responses(*checks)),
                  patch.object(plan.subprocess, "Popen", side_effect=plan_process) as terraform,
                  redirect_stdout(io.StringIO()) as stdout):
                with self.assertRaises(plan.PlanError):
                    plan.run_plan(self.session(directory), BINDING, {})
                self.assertEqual([call.args[0][1] for call in terraform.call_args_list], commands)
                self.assertEqual(stdout.getvalue(), "")
                self.assertEqual(list(Path(directory).iterdir()), [])

    def test_timeout_interrupts_terraform_for_native_lock_cleanup(self):
        with (tempfile.TemporaryDirectory() as directory,
              patch.object(plan, "aws_json", side_effect=self.responses(self.head, self.head)),
              patch.object(plan.subprocess, "Popen") as terraform,
              redirect_stdout(io.StringIO()) as stdout):
            process = terraform.return_value.__enter__.return_value
            process.wait.side_effect = [0, subprocess.TimeoutExpired("terraform", plan.PLAN_TIMEOUT), 1]
            with self.assertRaisesRegex(plan.PlanError, "test Terraform plan timed out"):
                plan.run_plan(self.session(directory), BINDING, {})
            process.send_signal.assert_called_once_with(plan.signal.SIGINT)
            process.wait.assert_called_with(timeout=plan.LOCK_CLEANUP_TIMEOUT)
            self.assertEqual(stdout.getvalue(), "")
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_session_and_job_leave_cleanup_budget(self):
        total = 9 * plan.AWS_TIMEOUT + plan.INIT_TIMEOUT + plan.PLAN_TIMEOUT + 2 * plan.LOCK_CLEANUP_TIMEOUT
        self.assertGreaterEqual(plan.SESSION_SECONDS - total, 120)
        self.assertGreaterEqual(plan.JOB_MINUTES * 60 - plan.SESSION_SECONDS, 180)

    def test_expired_aws_credentials_hide_raw_cli_response(self):
        expired = subprocess.CompletedProcess([], 255, stdout=b'{"private":"PRIVATE-STATE"}')
        with patch.object(plan.subprocess, "run", return_value=expired) as aws:
            with self.assertRaisesRegex(plan.PlanError, "^Existing test state request failed$"):
                plan.verify_current_state({}, BINDING)
        self.assertEqual(aws.call_args.kwargs["stderr"], subprocess.DEVNULL)

    def test_hosted_update_requires_reviewed_manual_plan_version_renewal(self):
        next_version = "fixture-version-after-hosted-update"
        next_head = self.head | {"VersionId": next_version}
        with patch.object(plan, "aws_json", side_effect=[self.head, next_head, next_head]):
            self.assertEqual(plan.verify_current_state({}, BINDING), self.head["ContentLength"])
            with self.assertRaisesRegex(plan.PlanError, "reviewed version"):
                plan.verify_current_state({}, BINDING)
            reviewed = BINDING | {"state_version": next_version}
            self.assertEqual(plan.verify_current_state({}, reviewed), next_head["ContentLength"])


if __name__ == "__main__":
    unittest.main()
