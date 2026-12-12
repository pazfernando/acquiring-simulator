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
    "state_key": "separately-attested/test-state",
    "state_version": "fixture-version",
    "state_lineage": "12345678-0000-0000-0000-000000000002",
    "control_evidence_sha256": "a" * 64,
}
POLICY = {"Version": "2012-10-17", "Statement": [{
    "Effect": "Allow", "Action": "s3:GetObject",
    "Resource": f"arn:aws:s3:::{BINDING['state_bucket']}/{BINDING['state_key']}",
}]}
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
    binding = BINDING | {"region": plan.REGION}
    return ({plan.input_name(key): value if isinstance(value, str) else json.dumps(value)
             for key, value in values.items()}
            | {name: binding[field] for name, field in plan.BACKEND_VARIABLES.items()})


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
            self.assertIn("missing reviewed inline test session policy", stderr.getvalue())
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
                    "TF_STATE_KMS_KEY_ARN": BINDING["state_kms"].replace(ACCOUNT, "999999999999"),
                }.items()
            ]
            cases.extend((env, policy) for policy in (None, {}, POLICY | {"Id": "x" * 2048}))
            for inputs, policy in cases + [(env, POLICY)]:
                stderr = io.StringIO()
                with (patch.dict(os.environ, inputs, clear=True), patch.object(plan, "APPROVED", BINDING),
                      patch.object(plan, "APPROVED_INLINE_POLICY", policy),
                      patch.object(plan.sys, "argv", ["helper", "bind"]), redirect_stderr(stderr),
                      patch.object(plan.subprocess, "run") as command):
                    self.assertEqual(plan.main(), 0 if inputs == env and policy == POLICY else 1)
                command.assert_not_called()
                if not stderr.getvalue():
                    lines = output.read_text().splitlines()
                    self.assertEqual(lines[:2], [f"role={BINDING['role']}", f"account={ACCOUNT}"])
                    self.assertEqual(json.loads(lines[2].removeprefix("policy=")), POLICY)
                    self.assertEqual(len(lines), 3)
                else:
                    self.assertFalse(output.exists())
                    self.assertNotIn("other-state-bucket", stderr.getvalue())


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
            lambda doc: job(doc, "plan")["steps"][4]["with"].pop("inline-session-policy"),
            lambda doc: job(doc, "plan")["steps"][4]["with"].update(
                {"managed-session-policies": "${{ vars.MUTABLE_POLICY }}"}),
            lambda doc: job(doc, "plan")["steps"][4]["with"].update(
                {"inline-session-policy": "${{ vars.UNREVIEWED_POLICY }}"}),
            lambda doc: job(doc, "plan")["steps"].append({"run": "terraform apply"}),
            lambda doc: job(doc, "plan")["steps"].reverse(),
        ):
            altered = copy.deepcopy(self.doc)
            mutate(altered)
            self.assertFalse(valid(altered))


class BackendTests(unittest.TestCase):
    def setUp(self):
        self.body = json.dumps({"lineage": BINDING["state_lineage"], "payload": "PRIVATE-STATE"}).encode()
        self.head = {"VersionId": BINDING["state_version"], "ServerSideEncryption": "aws:kms",
                     "SSEKMSKeyId": BINDING["state_kms"], "ContentLength": len(self.body)}
        self.replies = [
            {"Account": ACCOUNT, "Arn": f"arn:aws:sts::{ACCOUNT}:assumed-role/fixture-test-deploy/{plan.SESSION}"},
            {"LocationConstraint": "us-east-2"}, {"Status": "Enabled"},
            {"ServerSideEncryptionConfiguration": {"Rules": [{"ApplyServerSideEncryptionByDefault": {
                "SSEAlgorithm": "aws:kms", "KMSMasterKeyID": BINDING["state_kms"],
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

    def test_backend_mismatch_stops_before_terraform(self):
        for index, bad in (
            (0, {"Account": ACCOUNT, "Arn": "unrelated-role"}),
            (1, {"LocationConstraint": "us-east-1"}),
            (2, {"Status": "Suspended"}), (3, {}),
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
                    invocations.append((args, copy.deepcopy(kwargs)))
                    process = Mock()
                    process.wait.return_value = init if args[1] == "init" else result
                    manager = Mock()
                    manager.__enter__ = Mock(return_value=process)
                    manager.__exit__ = Mock(return_value=False)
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
                    else:
                        self.assertIn(f"-backend-config=key={BINDING['state_key']}", args)
                        self.assertIn("-backend-config=use_lockfile=true", args)

    def test_changed_version_or_failed_postcheck_suppresses_success(self):
        changed = self.head | {"VersionId": "changed"}
        for checks, commands in (
            ([changed], []),
            ([self.head, changed], ["init"]),
            ([self.head, self.head, changed], ["init", "plan"]),
            ([self.head, self.head, plan.PlanError("Existing test state request failed")], ["init", "plan"]),
        ):
            with (self.subTest(commands=commands), tempfile.TemporaryDirectory() as directory,
                  patch.object(plan, "aws_json", side_effect=self.responses(*checks)),
                  patch.object(plan.subprocess, "Popen") as terraform,
                  redirect_stdout(io.StringIO()) as stdout):
                terraform.return_value.__enter__.return_value.wait.side_effect = [0, 2]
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


if __name__ == "__main__":
    unittest.main()
