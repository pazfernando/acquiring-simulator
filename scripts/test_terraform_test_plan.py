"""Offline workflow, input and backend fixtures. Never invoke AWS or Terraform."""

import copy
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


ACCOUNT = "123456789012"
KEY_ID = "12345678-0000-0000-0000-000000000001"
BINDING = {
    "account": ACCOUNT,
    "role": f"arn:aws:iam::{ACCOUNT}:role/fixture-test-deploy",
    "state_bucket": "fixture-test-state",
    "state_kms": f"arn:aws:kms:us-east-2:{ACCOUNT}:key/{KEY_ID}",
    "policy": f"arn:aws:iam::{ACCOUNT}:policy/fixture-restricted-plan",
    "policy_version": "v3",
}
STACK = delivery.REPO_ROOT / "infra/terraform/envs/stack"


def enrolled():
    values = {
        "availability_zones": ["us-east-2a", "us-east-2b"],
        "connections_ttl_attribute": "expiresAt",
        "dns_zone_id": "ZFIXTURE",
        "console_bucket_name": "fixture-test-console",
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
    return {plan.input_name(key): value if isinstance(value, str) else json.dumps(value)
            for key, value in values.items()}


class InputTests(unittest.TestCase):
    def test_exact_hcl_coverage(self):
        declared = set()
        for path in STACK.glob("*.tf"):
            declared.update(re.findall(r'^variable "([^"]+)"', path.read_text(), re.MULTILINE))
        inputs = plan.stack_inputs(enrolled(), BINDING)
        self.assertEqual(declared, set(inputs) | plan.HCL_DEFAULTS | plan.OPTIONAL)
        self.assertEqual(inputs["github_oidc_subject"], plan.SUBJECT)
        self.assertIs(inputs["create_oidc_provider"], False)
        self.assertEqual(inputs["state_bucket_arn"], "arn:aws:s3:::fixture-test-state")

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
            for field in BINDING:
                self.assertIn(f"missing reviewed test binding: {field}", stderr.getvalue())
            self.assertNotIn(env["TF_TEST_DEMO_SUBJECT"], stderr.getvalue())

    def test_each_required_input_is_checked_and_generic_values_do_not_fill_gaps(self):
        for field in plan.SUPPLIED:
            with self.subTest(field=field):
                env = enrolled()
                env[field.upper()] = env.pop(plan.input_name(field))
                with self.assertRaisesRegex(plan.PlanError, f"missing {plan.input_name(field)}"):
                    plan.stack_inputs(env, BINDING)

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
                    plan.stack_inputs(enrolled() | {plan.input_name(field): value}, BINDING)
                self.assertNotIn("LEAK-MARKER", str(error.exception))
        kms = BINDING["state_kms"].replace(ACCOUNT, "000000000001")
        with self.assertRaisesRegex(plan.PlanError, "invalid reviewed test binding: state_kms"):
            plan.stack_inputs(enrolled(), BINDING | {"state_kms": kms})


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.doc, _ = delivery.load(delivery.DEFAULT_TERRAFORM)

    def test_route_accepts_only_exact_context(self):
        script = self.doc["jobs"]["route"]["steps"][0]["run"]
        good = {
            "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REPOSITORY": "pazfernando/acquiring-simulator",
            "GITHUB_REPOSITORY_ID": "1464183820", "REPOSITORY_OWNER_ID": "819418",
            "GITHUB_REF": "refs/heads/main", "REF_PROTECTED": "true", "TARGET": "test", "OPERATION": "PLAN",
        }
        self.assertEqual(subprocess.run(["bash", "-c", script], env=good, capture_output=True).returncode, 0)
        for key, value in (
            ("GITHUB_EVENT_NAME", "push"), ("GITHUB_REPOSITORY", "fork/acquiring-simulator"),
            ("GITHUB_REPOSITORY_ID", "1"), ("REPOSITORY_OWNER_ID", "1"), ("GITHUB_REF", "refs/heads/Main"),
            ("REF_PROTECTED", "false"), ("TARGET", "production"), ("TARGET", "TEST"),
            ("OPERATION", "APPLY"), ("OPERATION", ""),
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
            lambda doc: job(doc, "plan")["steps"][4]["with"].pop("managed-session-policies"),
            lambda doc: job(doc, "plan")["steps"].append({"run": "terraform apply"}),
            lambda doc: job(doc, "plan")["steps"].reverse(),
        ):
            altered = copy.deepcopy(self.doc)
            mutate(altered)
            self.assertFalse(valid(altered))


class BackendTests(unittest.TestCase):
    def setUp(self):
        self.replies = [
            {"Account": ACCOUNT, "Arn": f"arn:aws:sts::{ACCOUNT}:assumed-role/fixture-test-deploy/{plan.SESSION}"},
            {"Policy": {"DefaultVersionId": BINDING["policy_version"]}},
            {"LocationConstraint": "us-east-2"}, {"Status": "Enabled"},
            {"ServerSideEncryptionConfiguration": {"Rules": [{"ApplyServerSideEncryptionByDefault": {
                "SSEAlgorithm": "aws:kms", "KMSMasterKeyID": BINDING["state_kms"],
            }}]}},
            {"VersionId": "some-version", "ServerSideEncryption": "aws:kms",
             "SSEKMSKeyId": BINDING["state_kms"], "ContentLength": 10},
        ]

    def test_expected_owner_version_encryption_and_exact_lock_scope(self):
        with patch.object(plan, "aws_json", side_effect=self.replies) as aws:
            plan.verify_backend({}, BINDING)
        for call in aws.call_args_list[2:]:
            self.assertIn("--expected-bucket-owner", call.args)
            self.assertIn(ACCOUNT, call.args)
        self.assertEqual(aws.call_args.args[-2:], ("--key", plan.STATE_KEY))
        guard = plan.session_guard(BINDING)
        self.assertEqual(guard["Statement"][0]["NotResource"],
                         f"arn:aws:s3:::{BINDING['state_bucket']}/{plan.STATE_KEY}.tflock")
        self.assertTrue(all(statement["Effect"] == "Deny" for statement in guard["Statement"]))

    def test_backend_mismatch_stops_before_terraform(self):
        for index, bad in (
            (0, {"Account": ACCOUNT, "Arn": "unrelated-role"}),
            (1, {"Policy": {"DefaultVersionId": "v4"}}),
            (2, {"LocationConstraint": "us-east-1"}),
            (3, {"Status": "Suspended"}), (4, {}),
            (5, self.replies[5] | {"SSEKMSKeyId": "wrong-key"}),
            (5, self.replies[5] | {"VersionId": "null"}), (5, plan.PlanError("test state unavailable")),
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
                    invocations.append((args, copy.deepcopy(kwargs)))
                    process = Mock()
                    process.wait.return_value = init if args[1] == "init" else result
                    manager = Mock()
                    manager.__enter__ = Mock(return_value=process)
                    manager.__exit__ = Mock(return_value=False)
                    return manager

                inputs = {"environment": "test", "test_service_subjects": {"acl": "${fixture}"}}
                with (patch.object(plan, "aws_json", side_effect=self.replies),
                      patch.object(plan.subprocess, "Popen", side_effect=popen), redirect_stdout(io.StringIO())):
                    if result in (0, 2):
                        plan.run_plan(self.session(directory), BINDING, inputs)
                    else:
                        with self.assertRaises(plan.PlanError):
                            plan.run_plan(self.session(directory), BINDING, inputs)
                self.assertEqual([args[1] for args, _ in invocations], ["init"] if init else ["init", "plan"])
                self.assertEqual(list(Path(directory).iterdir()), [])
                for args, kwargs in invocations:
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


if __name__ == "__main__":
    unittest.main()
