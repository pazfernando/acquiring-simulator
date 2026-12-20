"""Offline workflow, input and backend fixtures. Never invoke AWS or Terraform."""

import copy
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

import check_delivery_workflows as delivery
from installation import prerequisite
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
BINDING = BACKEND | STATE_EVIDENCE | {"backend_region": "us-east-1"}


STACK = delivery.REPO_ROOT / "infra/terraform/envs/stack"


def workload_fixture():
    values = {
        "availability_zones": ["us-east-2a", "us-east-2b"],
        "connections_ttl_attribute": "expiresAt",
        "dns_zone_id": "ZFIXTURE",
        "console_bucket_name": f"acq-sim-test-console-{ACCOUNT}-us-east-2",
        "release_artifact_bucket_name": "fixture-artifacts",
        "legacy_state_bucket_names": ["fixture-historical-state"],
        "demo_subject": "acq-test-console-demo",
        "keycloak_image_digest": "quay.io/keycloak/keycloak@sha256:95de2c5998d1992acdaea863aa4c71054cce7ee2e07db80936c8785564308c4e",
    }
    for domain in plan.DOMAINS:
        region = "us-east-1" if domain == "console" else "us-east-2"
        values[f"{domain}_fqdn"] = f"{domain}.test.example"
        values[f"{domain}_certificate_arn"] = f"arn:aws:acm:{region}:{ACCOUNT}:certificate/{KEY_ID}"
    for audience in plan.AUDIENCES:
        values[f"{audience}_audience"] = "acq-test-" + ("observation" if audience == "ws" else audience)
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
    return values


def enrolled(overrides=None):
    values = workload_fixture() | (overrides or {})
    values["base_domain"] = "test.example"
    values["lambda_package"] = values["console_api_artifact"] | {
        "key": "releases/test/" + "b"*64 + "/lambda.zip", "run": "101", "artifact_id": "105"}
    return ({plan.input_name(key): value if isinstance(value, str) else json.dumps(value)
             for key, value in values.items() if key in plan.SUPPLIED | plan.OPTIONAL | plan.DERIVED}
            | {name: BACKEND[field] for name, field in plan.BACKEND_VARIABLES.items()}
            | {"OUTSIDE_SCOPE": json.dumps(plan.outside_scope(dict.fromkeys(plan.TEST_VARIABLES, ""))),
               "OUTSIDE_AWS_ACCOUNT_ID": scope_digest(""),
               "OUTSIDE_AWS_ROLE_ARN": scope_digest("")})


OPTIONAL_FIXTURE = {
    "legacy_state_bucket_names": ["fixture-historical-state"],
    "bootstrap_admin_secret_arn": f"arn:aws:secretsmanager:us-east-2:{ACCOUNT}:secret:fixture-admin",
    "alarm_topic_arn": f"arn:aws:sns:us-east-2:{ACCOUNT}:fixture-alarms",
    "enable_test_live_trace": False,
    "test_live_demo_context": {
        "acquirerRef": "fixture-acquirer", "merchantRef": "fixture-merchant",
        "terminalRef": "fixture-terminal", "currency": "USD",
    },
    "test_console_release_sha256": "b" * 64,
}


class InputTests(unittest.TestCase):
    def test_only_reviewed_keycloak_platform_digest(self):
        from test_terraform_root import supply
        image = workload_fixture()["keycloak_image_digest"]
        for value in (image.replace("quay.io", "other.invalid"), image.split("@")[0]+":26.8.3",
                      image.split("@")[0]+"@"+supply()["keycloak"]["index"],
                      image.split("@")[0]+"@sha256:"+"a"*64):
            with self.subTest(value=value), self.assertRaises(plan.PlanError):
                plan.stack_inputs(enrolled() | {"KEYCLOAK_IMAGE_DIGEST":value}, BACKEND)

    def test_derived_bindings_without_legacy_overrides(self):
        env = enrolled()
        for key in plan.DERIVED:
            del env[plan.input_name(key)]
        inputs = plan.stack_inputs(env, BACKEND)
        self.assertEqual({key: inputs[key] for key in plan.DERIVED},
                         {key: workload_fixture()[key] for key in plan.DERIVED})
        for base in ("*.example.org", "127.0.0.1", "bad..example", "a"*64 + ".test", "a.test."):
            with self.assertRaises(plan.PlanError):
                plan.stack_inputs(env | {"BASE_DOMAIN": base}, BACKEND)

    def test_retired_repository_settings_never_enter_scope_or_derived_hosts(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "proof"
            retired = {"HISTORY_CURSOR": "synthetic-marker", "ACL_FQDN": "acl.production.example.org",
                       "CURSOR_OUTSIDE": "true", "DEMO_SUBJECT": "foreign"}
            names = {"AWS_ACCOUNT_ID", "AWS_ROLE_ARN", "AWS_REGION", "TF_STATE_BUCKET",
                     "TF_STATE_KEY", "BASE_DOMAIN", "DNS_ZONE_ID"}
            env = dict.fromkeys(names, "") | retired | {"GITHUB_OUTPUT": str(output)}
            result = subprocess.run([sys.executable, "-B", plan.__file__, "scope"],
                                    env=env, capture_output=True, text=True, check=True)
            proof = output.read_text()
            for name, value in retired.items():
                for token in (name, value, scope_digest(value)):
                    self.assertNotIn(token, proof + result.stdout + result.stderr)
            effective = enrolled() | retired | {"OUTSIDE_SCOPE": proof.split("outside_scope=")[1]}
            self.assertEqual(set(json.loads(effective["OUTSIDE_SCOPE"])), names)
            plan.check_scope(effective)
            self.assertEqual(plan.derived_inputs(effective, BACKEND), plan.derived_inputs(enrolled(), BACKEND))

    def test_only_pinned_ohio_can_share_an_outside_value(self):
        env = enrolled(OPTIONAL_FIXTURE)
        other = dict.fromkeys(plan.TEST_VARIABLES, "other")
        proof = plan.outside_scope(other)
        env.update(OUTSIDE_AWS_ACCOUNT_ID=proof["AWS_ACCOUNT_ID"], OUTSIDE_AWS_ROLE_ARN=proof["AWS_ROLE_ARN"])
        plan.check_scope(env | {"OUTSIDE_SCOPE": json.dumps(proof)})
        self.assertNotIn("HISTORY_CURSOR", proof)
        for job, operation, candidate in (("plan", "PLAN", ""), ("plan", "APPLY", "ci"),
                                          ("apply", "APPLY", "ci"), ("plan", "PLAN", "ci")):
            for field in proof:
                collision = proof | {field: scope_digest(env[field])}
                effective = env | dict(GITHUB_JOB=job, OPERATION=operation, CANDIDATE=candidate,
                                       OUTSIDE_SCOPE=json.dumps(collision))
                with self.subTest(job=job, operation=operation, candidate=candidate, field=field):
                    if field == "AWS_REGION":
                        plan.check_scope(effective)
                    else:
                        with self.assertRaisesRegex(plan.PlanError, field):
                            plan.check_scope(effective)
        for malformed in ("", "{}", "null", json.dumps(proof | {"ACL_FQDN": "broken"}),
                          json.dumps(proof | {"AWS_REGION": "broken"})):
            with self.assertRaises(plan.PlanError):
                plan.check_scope(env | {"OUTSIDE_SCOPE": malformed})

    def test_package_and_versioned_names(self):
        env = enrolled()
        package = json.loads(env["LAMBDA_PACKAGE"])
        inputs = plan.stack_inputs(env, BACKEND)
        for name in plan.ARTIFACTS:
            self.assertEqual(inputs[name+"_artifact"], {k: package[k] for k in ("bucket","key","version","sha256_b64")})
        for backend in plan.BACKENDS:
            self.assertEqual(inputs[backend+"_backend_lambda_name"], "test-"+backend)
        for delta in ({"key": "latest.zip"}, {"version": "null"}, {"version": "latest"}, {"run": 1},
                      {"sha256_b64": "A"*42+"B="}, {"bucket": inputs["console_bucket_name"]}, {"extra": "value"}):
            with self.subTest(delta=delta), self.assertRaises(plan.PlanError):
                plan.stack_inputs(env | {"LAMBDA_PACKAGE": json.dumps(package | delta)}, BACKEND)
        arn = env["ACL_BACKEND_LAMBDA_INVOKE_ARN"]
        for bad in (arn.replace(":3/", ":alias/"), arn.replace(":3/", "/"), arn.replace(ACCOUNT,"9"*12),
                    arn.replace("test-acl", "a"*65), env["PROCESSOR_BACKEND_LAMBDA_INVOKE_ARN"]):
            with self.assertRaises(plan.PlanError):
                plan.stack_inputs(env | {"ACL_BACKEND_LAMBDA_INVOKE_ARN": bad}, BACKEND)

    def test_absent_history_does_not_prove_bucket_separation(self):
        env = enrolled()
        del env["LEGACY_STATE_BUCKET_NAMES"]
        inputs = plan.stack_inputs(env, BACKEND)
        self.assertNotIn("legacy_state_bucket_names", inputs)
        self.assertFalse(plan.valid_bucket_separation(inputs, BACKEND["state_bucket"]))
        for field in ("LAMBDA_PACKAGE", "ACL_TRUSTSTORE_URI"):
            value = BACKEND["state_bucket"]
            if field == "LAMBDA_PACKAGE":
                value = json.dumps(json.loads(env[field]) | {"bucket": value})
            if field.endswith("_URI"):
                value = f"s3://{value}/trust.pem"
            with self.assertRaises(plan.PlanError):
                plan.stack_inputs(env | {field: value}, BACKEND)

    def test_backend_accepts_custom_role_and_refuses_scope_fallback(self):
        self.assertEqual(plan.backend_binding(enrolled())["role"], BACKEND["role"])
        for override in (
            {"AWS_ROLE_ARN": ""},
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
            {"TF_STATE_KEY": "plans/test/live.tfstate"},
            {"TF_STATE_KEY": "first-test/test/live.tfstate"},
            {"TF_STATE_KEY": "plans/test"},
            {"TF_STATE_KEY": "first-test/fixture-test-state/product/attempts/202/start"},
        ):
            with self.subTest(fields=list(overrides)), self.assertRaises(plan.PlanError):
                plan.backend_binding(enrolled() | overrides)
        key = "test/" + "a" * 998 + ".tfstate"
        self.assertEqual(plan.backend_binding(enrolled() | {"TF_STATE_KEY": key})["state_key"], key)

    def test_historical_buckets_cannot_overlap_state_or_application_buckets(self):
        for bucket in ("fixture-test-state", workload_fixture()["console_bucket_name"], "fixture-artifacts"):
            with self.subTest(bucket=bucket), self.assertRaisesRegex(plan.PlanError, "must be separate"):
                plan.stack_inputs(enrolled({"legacy_state_bucket_names": [bucket]}), BACKEND)
        self.assertEqual(plan.stack_inputs(enrolled({"legacy_state_bucket_names": []}), BACKEND)
                         ["legacy_state_bucket_names"], [])

    def test_exact_hcl_coverage(self):
        declared = set()
        for path in STACK.glob("*.tf"):
            declared.update(re.findall(r'^variable "([^"]+)"', path.read_text(), re.MULTILINE))
        inputs = plan.stack_inputs(enrolled(), BACKEND)
        shared_only = {f"{name}_truststore_{suffix}" for name in plan.BACKENDS for suffix in ("uri", "version")}
        shared_only.update({"test_acl_identity", "test_service_subjects", "mtls_authorizer_artifact",
                            "acl_audience", "simulator_audience"})
        self.assertEqual(declared - shared_only - {"github_oidc_subject", "create_oidc_provider", "existing_oidc_provider_arn"},
                         set(inputs) | plan.HCL_DEFAULTS | plan.OPTIONAL)
        self.assertEqual(plan.OPTIONAL, set(OPTIONAL_FIXTURE))
        self.assertNotIn("github_oidc_subject", inputs)
        self.assertNotIn("create_oidc_provider", inputs)
        self.assertEqual(inputs["state_bucket_arn"], "arn:aws:s3:::fixture-test-state")
        self.assertEqual(inputs["state_key"], BACKEND["state_key"])

    def test_each_required_input_is_checked_and_generic_values_do_not_fill_gaps(self):
        for field in plan.SUPPLIED:
            with self.subTest(field=field):
                env = enrolled()
                env["TF_TEST_"+field.upper()] = env.pop(plan.input_name(field))
                with self.assertRaisesRegex(plan.PlanError, f"missing {plan.input_name(field)}"):
                    plan.stack_inputs(env, BACKEND)

    def test_retired_overrides_cannot_change_stack_inputs(self):
        env = enrolled()
        retired = dict(HISTORY_CURSOR="LEAK-MARKER", API_FQDN="execute-api.test.example",
                       WS_AUDIENCE="test-console", CONNECTIONS_TTL_ATTRIBUTE="invalid ttl",
                       CONSOLE_BUCKET_NAME=BACKEND["state_bucket"])
        self.assertEqual(plan.stack_inputs(env | retired, BACKEND), plan.stack_inputs(env, BACKEND))

    def test_rejects_bad_sensitive_and_account_bound_data(self):
        cases = {
            "lambda_package": '{"bucket":"first","bucket":"LEAK-MARKER"}',
            "base_domain": "execute-api.test.example",
            "api_certificate_arn": f"arn:aws:acm:us-east-2:000000000001:certificate/{KEY_ID}",
            "processor_backend_lambda_invoke_arn": "unmatched",
            "enable_test_live_trace": "true",
        }
        for field, value in cases.items():
            with self.subTest(field=field):
                with self.assertRaises(plan.PlanError) as error:
                    plan.stack_inputs(enrolled() | {plan.input_name(field): value}, BACKEND)
                self.assertNotIn("LEAK-MARKER", str(error.exception))


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.doc, _ = delivery.load(delivery.DEFAULT_TERRAFORM)

    def test_route_accepts_only_exact_context(self):
        script = self.doc["jobs"]["route"]["steps"][0]["run"]
        good = {
            "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REPOSITORY": "pazfernando/acquiring-simulator",
            "GITHUB_REPOSITORY_ID": "1464183820", "REPOSITORY_OWNER_ID": "819418",
            "GITHUB_REF": "refs/heads/main", "REF_PROTECTED": "true", "TARGET": "test", "GITHUB_RUN_ATTEMPT": "1", "OPERATION": "PLAN",
        }
        good["CANDIDATE"] = "101:105:" + "a"*64
        for operation, candidate, status in (("PLAN", "", 1), ("PLAN", good["CANDIDATE"], 0), ("APPLY", good["CANDIDATE"], 0),
                                             ("PLAN", "unexpected", 1), ("APPLY", "", 1)):
            result = subprocess.run(["bash", "-c", script], env=good | {"OPERATION": operation, "CANDIDATE": candidate},
                                    capture_output=True)
            self.assertEqual(result.returncode, status)
        for key, value in (
            ("GITHUB_EVENT_NAME", "push"), ("GITHUB_REPOSITORY", "fork/acquiring-simulator"),
            ("GITHUB_REPOSITORY_ID", "1"), ("REPOSITORY_OWNER_ID", "1"), ("GITHUB_REF", "refs/heads/Main"),
            ("REF_PROTECTED", "false"), ("TARGET", "production"), ("TARGET", "TEST"),
            ("GITHUB_RUN_ATTEMPT", "2"), ("OPERATION", "BOOTSTRAP_PLAN"), ("OPERATION", "FIRST_PLAN"),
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
        for old, new in (("ready apply", "true"), ("-lock=true", "-lock=false"),
                         ("-lock-timeout=60s", "-lock-timeout=0s"), ("export -n", "export"),
                         ("terraform validate", "# terraform validate"), ("-json", "-no-color"),
                         ("finish validation", "exit 0"), ('>"$work/plan.out"', "| tee /dev/stderr"),
                         ("setsid terraform apply", "timeout -s INT -k 60 720 terraform apply"),
                         ("setsid terraform", "terraform"), ("--default-signal=INT", ""),
                         ('kill -INT "$child"', "true"), ('kill -KILL -- "-$child"', "true"),
                         ('"$work/review.tfplan" 7', "-auto-approve 7")):
            altered = copy.deepcopy(self.doc)
            stack = job(altered, "plan")["steps"][6]
            self.assertIn(old, stack["run"])
            stack["run"] = stack["run"].replace(old, new)
            self.assertFalse(valid(altered), old)
        for mutate in (
            lambda doc: job(doc, "plan").update({"timeout-minutes": 25}),
            lambda doc: job(doc, "apply").update({"timeout-minutes": 59}),
            lambda doc: delivery.on_block(doc).update(workflow_dispatch=None),
            lambda doc: job(doc, "route")["steps"][-1]["env"].update(ACL_FQDN="${{ vars.ACL_FQDN }}"),
            lambda doc: job(doc, "plan")["steps"][3]["env"].update(HISTORY_CURSOR="${{ secrets.HISTORY_CURSOR }}"),
            lambda doc: doc["jobs"].update(approval={"environment": "test"}),
            lambda doc: job(doc, "apply").update(environment="production"),
            lambda doc: doc["jobs"].update(storage_apply=job(doc, "apply")),
            lambda doc: job(doc, "apply")["env"].update(REVIEW_DIGEST="${{ inputs.candidate }}"),
            lambda doc: next(s for s in job(doc, "apply")["steps"] if s.get("run") == "sleep 905").update(run="sleep 1"),
            lambda doc: next(s for s in job(doc, "plan")["steps"] if s.get("id") == "terminal").update({"if": "always()"}),
            lambda doc: job(doc, "apply")["env"].update(REVIEW_DIGEST="${{ needs.continued_plan.outputs.review_digest }}"),
            lambda doc: job(doc, "apply").update(needs=["route"]),
            lambda doc: job(doc, "apply").update({"if": "always()"}),
            lambda doc: job(doc, "apply")["env"].update(REVIEW_DIGEST="${{ inputs.approval }}"),
            lambda doc: job(doc, "apply")["env"].pop("REVIEW_DIGEST"),
            lambda doc: job(doc, "plan")["outputs"].pop("review_digest"),
            lambda doc: job(doc, "apply").pop("concurrency"),
            lambda doc: job(doc, "plan")["outputs"].update(apply_ready="true"),
            lambda doc: job(doc, "plan").update(environment="production"),
            lambda doc: job(doc, "plan").pop("environment"),
            lambda doc: job(doc, "plan")["steps"][3]["env"].update(OPERATION="PLAN"),
            lambda doc: job(doc, "plan")["steps"][8].update({"if": "always()"}),
            lambda doc: job(doc, "plan").update(needs=["static"]),
            lambda doc: job(doc, "plan").update({"if": "${{ always() }}"}),
            lambda doc: job(doc, "plan")["steps"].pop(0),
            lambda doc: job(doc, "plan")["steps"][3]["env"].update(DNS_ZONE_ID="${{ vars.TF_TEST_DNS_ZONE_ID }}"),
            lambda doc: job(doc, "plan")["steps"][3]["env"].update(
                AWS_ROLE_ARN="${{ vars.AWS_ROLE_ARN || vars.PRODUCTION_ROLE }}"),
            lambda doc: job(doc, "plan")["steps"][5]["with"].update(
                {"role-to-assume": "${{ vars.AWS_ROLE_ARN }}"}),
            lambda doc: job(doc, "plan")["steps"][5]["with"].update(
                {"aws-region": "${{ vars.AWS_REGION }}"}),
            lambda doc: job(doc, "plan")["steps"][5]["with"].pop("allowed-account-ids"),
            lambda doc: job(doc, "plan")["steps"][5]["with"].update(
                {"managed-session-policies": "${{ vars.MUTABLE_POLICY }}"}),
            lambda doc: job(doc, "plan")["steps"][5]["with"].update(
                {"inline-session-policy": "${{ vars.UNREVIEWED_POLICY }}"}),
            lambda doc: job(doc, "plan")["steps"][6].update(run="terraform plan"),
            lambda doc: job(doc, "plan")["steps"][3].update({"if": "false"}),
            lambda doc: job(doc, "route")["steps"][3].update(run="true"),
            lambda doc: job(doc, "plan")["steps"].append({"run": "terraform apply"}),
            lambda doc: job(doc, "plan")["steps"].reverse(),
        ):
            altered = copy.deepcopy(self.doc)
            mutate(altered)
            self.assertFalse(valid(altered))

    def test_unguarded_mutation_paths_are_detected(self):
        for label, name in (("fixture.yml", "approval"), ("terraform.yml", "other")):
            doc = {"jobs": {name: {"environment": "${{ inputs.target }}"}}}
            with redirect_stdout(io.StringIO()):
                report = delivery.Report("fixture")
                delivery.check_environments({label: (doc, "")}, report)
                self.assertFalse(report.emit())
        for command in ('terraform -chdir="$work/bootstrap-sse-s3" plan', "terraform apply",
                        "python3 -B scripts/provision_test.py  execute"):
            doc = {"jobs": {"unguarded": {"steps": [{"run": command}]}}}
            with self.subTest(command=command), redirect_stdout(io.StringIO()):
                report = delivery.Report("fixture")
                delivery.check_environments({"fixture.yml": (doc, command)}, report)
                self.assertFalse(report.emit())


class ReadbackTests(unittest.TestCase):
    def test_direct_operation_survives_prerequisite_translation(self):
        pair = ("s3api", "get-bucket-ownership-controls")
        self.check_failure(b"", "request failed", code=254, pair=pair,
                           label=" (s3api get-bucket-ownership-controls)")
        for action in ("get-bucket-location", "get-bucket-ownership-controls", "get-bucket-policy-status"):
            for outcome in (subprocess.CompletedProcess([], 254, b"", b"PRIVATE"),
                            subprocess.TimeoutExpired("PRIVATE", 30)):
                with (patch.object(plan.subprocess, "run", side_effect=[outcome]),
                      self.assertRaises(plan.PlanError) as error, prerequisite("check storage")):
                    plan.aws_json({}, "Test provisioning readback", "s3api", action, "--bucket", "PRIVATE")
                self.assertEqual(str(error.exception), f"TEST prerequisite unverified (s3api {action}): check storage")
        with self.assertRaises(plan.PlanError) as error, prerequisite("check storage"):
            raise plan.PlanError("PRIVATE", operation="s3api get-object\n::error::PRIVATE")
        self.assertEqual(str(error.exception), "TEST prerequisite unverified: check storage")

    def check_failure(self, output, reason, *, code=0, pair=("sts", "get-caller-identity"),
                      label=" (sts get-caller-identity)", stage="Test provisioning readback"):
        result = subprocess.CompletedProcess([], code, stdout=output, stderr=b"private-stderr")
        logs = io.StringIO()
        with (patch.object(plan.subprocess, "run", return_value=result) as run,
              redirect_stdout(logs), redirect_stderr(logs), self.assertRaises(plan.PlanError) as error):
            plan.aws_json({"TOKEN": "private-token"}, stage, *pair, "--key", "private-key")
        self.assertEqual(str(error.exception), f"{stage}{label} {reason}")
        self.assertEqual(logs.getvalue(), "")
        run.assert_called_once()
        self.assertEqual(run.call_args.kwargs["stderr"], subprocess.DEVNULL)

    def test_response_classes_and_strict_parsing(self):
        for output in (b"", b" \t\r\n"):
            self.check_failure(output, "returned blank output")
        for output in (b"private-output", b"\xff", b'{"x":1,"x":2}', b'{"x":NaN}',
                       b'{"x":Infinity}', b'{"x":-Infinity}', b'{"x":1e999}'):
            self.check_failure(output, "returned invalid JSON")
        for output in (b'["private-output"]', b'"private-output"', b"null", b"false", b"42"):
            self.check_failure(output, "returned non-object JSON")

    def test_decoder_recursion_is_sanitized_only_for_readback(self):
        with patch.object(plan, "strict_json", side_effect=RecursionError("private-detail")):
            self.check_failure(b"private-output", "returned invalid JSON")
            with (patch.object(plan.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, b"{}")),
                  self.assertRaises(RecursionError)):
                plan.aws_json({}, "Test state recovery", "sts", "get-caller-identity")

    def test_nonzero_precedes_output_and_only_exact_pairs_are_named(self):
        for output in (b"", b"private-output", b"{}"):
            self.check_failure(output, "request failed", code=1, pair=("s3api", "put-object"),
                               label=" (s3api put-object)")
        for pair in (("sts", "get-caller-identity\n::error::private"), ("private", "get-object"),
                     ("s3api", "get-caller-identity"), ("sts get-caller-identity",)):
            self.check_failure(b"private-output", "returned invalid JSON", pair=pair, label=" (unknown operation)")
            self.check_failure(b"", "request failed", code=1, pair=pair, label=" (unknown operation)")

    def test_valid_objects_preserved(self):
        for obj in ({}, {"LocationConstraint": None}, {"LocationConstraint": "eu-west-1"}):
            result = subprocess.CompletedProcess([], 0, stdout=json.dumps(obj).encode())
            with patch.object(plan.subprocess, "run", return_value=result):
                self.assertEqual(plan.aws_json({}, "Test provisioning readback", "s3api", "get-bucket-location"), obj)

    def test_blank_versioning_configuration_is_not_a_failed_read(self):
        args = ({}, "Test provisioning readback", "s3api", "get-bucket-versioning")
        result = subprocess.CompletedProcess([], 0, stdout=b" \n")
        with patch.object(plan.subprocess, "run", return_value=result):
            self.assertEqual(plan.aws_json(*args), {})
            result.stderr = b"AccessDenied"
            with self.assertRaisesRegex(plan.PlanError, "request failed"):
                plan.aws_json(*args)
            result.stderr = b""
            for action in ("put-object", "head-object", "get-object", "list-object-versions"):
                with self.assertRaisesRegex(plan.PlanError, "blank output"):
                    plan.aws_json(*args[:-1], action)
            result.returncode = 254
            with self.assertRaisesRegex(plan.PlanError, "request failed"):
                plan.aws_json(*args)

    def test_empty_delete_only_for_successful_conditional_cleanup(self):
        args = ({}, "Test provisioning readback", "s3api", "delete-object", "--key", "plans/test/1.tfplan")
        result = subprocess.CompletedProcess([], 0, stdout=b"")
        with patch.object(plan.subprocess, "run", return_value=result):
            self.assertEqual(plan.aws_json(*args, "--if-match", '"plan"'), {})
            with self.assertRaisesRegex(plan.PlanError, "blank output"):
                plan.aws_json(*args, "--version-id", "v1")
            result.returncode = 254
            with self.assertRaisesRegex(plan.PlanError, "request failed"):
                plan.aws_json(*args, "--if-match", '"plan"')

    def test_other_stages_keep_generic_errors(self):
        for stage in ("Test state recovery", "Existing test state", "Test state read"):
            for output in (b"", b"private-output", b"[]"):
                self.check_failure(output, "returned invalid metadata", stage=stage, label="")
            self.check_failure(b"{}", "request failed", code=1, stage=stage, label="")


class BackendTests(unittest.TestCase):
    def setUp(self):
        self.body = json.dumps({"version": 4, "serial": 3, "lineage": BINDING["state_lineage"], "resources": [{
            "module": "module.data", "mode": "managed", "type": "aws_dynamodb_table", "name": "this",
            "instances": [{"index_key": "journal", "attributes": {
                "arn": f"arn:aws:dynamodb:us-east-2:{ACCOUNT}:table/acq-sim-test-journal"}}]}],
                                "payload": "PRIVATE-STATE"}).encode()
        self.head = {"VersionId": BINDING["state_version"], "ServerSideEncryption": "AES256",
                     "ContentLength": len(self.body)}
        self.replies = [
            {"Account": ACCOUNT, "Arn": f"arn:aws:sts::{ACCOUNT}:assumed-role/FixtureWriter/{plan.SESSION}"},
            {"LocationConstraint": plan.REGION}, {"Status": "Enabled"},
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
        replies = iter([self.head, self.get_object, *after_read])

        def respond(*args, **kwargs):
            reply = next(replies)
            if isinstance(reply, Exception):
                raise reply
            return reply(*args, **kwargs) if callable(reply) else reply

        return respond

    def test_expected_owner_version_encryption_and_exact_state_read(self):
        with (tempfile.TemporaryDirectory() as directory,
              patch.object(plan, "aws_json", side_effect=self.responses()) as aws):
            self.assertEqual(plan.read_state({}, BINDING, directory),
                             {"lineage": BINDING["state_lineage"], "version": "fixture-version", "serial": 3})
            self.assertEqual(list(Path(directory).iterdir()), [])
        for call in aws.call_args_list:
            self.assertIn("--expected-bucket-owner", call.args)
            self.assertEqual(call.args[call.args.index("--region") + 1], BINDING["backend_region"])
            self.assertIn(ACCOUNT, call.args)
        self.assertEqual(aws.call_args.args[-7:-1], (
            "--key", BINDING["state_key"], "--version-id", BINDING["state_version"],
            "--range", f"bytes=0-{len(self.body) - 1}",
        ))

    def test_backend_region_independent_and_pinned(self):
        binding = BACKEND.copy()
        for value, expected in ((None, "us-east-1"), ("us-west-2", "us-west-2"), ("EU", "eu-west-1")):
            def read(*args):
                self.assertEqual(args[2:], ("--bucket", BACKEND["state_bucket"], "--expected-bucket-owner", ACCOUNT))
                return {"LocationConstraint": value}
            self.assertEqual(plan.backend_args(read, BACKEND.copy())[-1], expected)
            if value is None:
                plan.backend_args(read, binding)
            else:
                with self.assertRaises(plan.PlanError):
                    plan.backend_args(read, binding)
        self.assertEqual(binding["region"], "us-east-2")

    def test_bucket_region_requires_positive_evidence(self):
        for value in (None, "us-east-1"):
            replies = iter([{"LocationConstraint": value}, *self.replies[2:4]])
            plan.verify_bucket(lambda *args: next(replies), (), "us-east-1", plan.PlanError)
        with self.assertRaises(plan.PlanError):
            plan.verify_bucket(lambda *args: {"LocationConstraint": None}, (), "us-east-2", plan.PlanError)

    def test_existing_state_requires_unambiguous_test_identity(self):
        state = json.loads(self.body)
        for resources in ([], state["resources"] * 2,
                          json.loads(self.body.replace(b"us-east-2", b"us-east-1"))["resources"],
                          json.loads(self.body.replace(b"sim-test", b"sim-prod"))["resources"]):
            with self.assertRaises(plan.PlanError):
                plan.guard_state({"resources": resources}, BACKEND["role"], plan.PlanError)

    def test_state_region_exception_is_limited_to_edge_resources(self):
        resources = json.loads(self.body)["resources"]
        viewer = dict(mode="managed", type="aws_acm_certificate", name="viewer", instances=[{"attributes": {
            "region": "us-east-1", "arn": f"arn:aws:acm:us-east-1:{ACCOUNT}:certificate/{KEY_ID}"}}])
        plan.guard_state({"resources": resources + [viewer]}, BACKEND["role"], plan.PlanError)
        for delta in (dict(name="test"), dict(type="aws_lambda_function"), dict(module="module.api")):
            with self.assertRaises(plan.PlanError):
                plan.guard_state({"resources": resources + [viewer | delta]}, BACKEND["role"], plan.PlanError)

    def test_backend_mismatch_stops_before_terraform(self):
        for index, bad in (
            (1, {"LocationConstraint": None}), (1, {}), (1, None),
            (1, {"LocationConstraint": ""}), (1, {"LocationConstraint": "null"}),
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
                with patch.object(plan, "aws_json", side_effect=replies[index:]), self.assertRaises(plan.PlanError):
                    if index == 4:
                        plan.read_state({}, BINDING, directory)
                    else:
                        plan.verify_bucket(lambda *args: replies.pop(1), (), plan.REGION, plan.PlanError)
                self.assertEqual(list(Path(directory).iterdir()), [])

    def test_object_bucket_key_is_not_a_default_preference(self):
        self.assertTrue(plan.is_sse_s3(self.head | {"BucketKeyEnabled": False}))
        for extra in ({"BucketKeyEnabled": True}, {"BucketKeyEnabled": 0}, {"BucketKeyEnabled": None},
                      {"SSEKMSEncryptionContext": "synthetic"}, {"SSECustomerKeyMD5": ""}):
            with self.subTest(extra=extra):
                self.assertFalse(plan.current_matches(self.head | extra, self.head["VersionId"]))

    def test_versioned_get_must_also_report_sse_s3(self):
        respond = self.responses()

        def wrong_encryption(*args, **kwargs):
            metadata = respond(*args, **kwargs)
            return metadata | {"ServerSideEncryption": "aws:kms"} if "get-object" in args else metadata

        with (tempfile.TemporaryDirectory() as directory,
              patch.object(plan, "aws_json", side_effect=wrong_encryption),
              patch.object(plan.subprocess, "Popen") as terraform):
            with self.assertRaisesRegex(plan.PlanError, "test state read did not match"):
                plan.read_state({}, BINDING, directory)
            terraform.assert_not_called()
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_valid_metadata_wrong_lineage_suppresses_state_and_stops_before_init(self):
        self.body = self.body.replace(BINDING["state_lineage"].encode(), b"a" * 36)
        with (tempfile.TemporaryDirectory() as directory,
              patch.object(plan, "aws_json", side_effect=self.responses()),
              patch.object(plan.subprocess, "Popen") as terraform):
            with self.assertRaisesRegex(plan.PlanError, "invalid test state"):
                plan.read_state({}, BINDING, directory)
            terraform.assert_not_called()
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_null_state_conditional_read_and_races(self):
        identity = {"etag": '"fixture"', "size": len(self.body)}
        binding = BINDING | {"state_version": identity}
        self.head.pop("VersionId")
        self.head["ETag"] = identity["etag"]
        with tempfile.TemporaryDirectory() as work:
            with patch.object(plan, "aws_json", side_effect=self.responses()) as aws:
                result = plan.read_state({}, binding, work)
                self.assertEqual(len(result["version"]["sha256"]), 64)
                self.assertIn("--if-match", aws.call_args.args)
                self.assertNotIn("--version-id", aws.call_args.args)
            for delta in (dict(ETag='"changed"'), dict(VersionId="v2"), dict(VersionId=None),
                          dict(DeleteMarker=True), dict(ContentLength=1), dict(ServerSideEncryption="aws:kms")):
                def race(*args, **kwargs):
                    return self.head if "head-object" in args else self.get_object(*args, **kwargs) | delta

                with self.subTest(delta=delta), patch.object(plan, "aws_json", side_effect=race), self.assertRaises(plan.PlanError):
                    plan.read_state({}, binding, work)

    def test_corrupt_state_is_never_absence(self):
        for raw in (b"{", b"null", b"{}", b'{"version":4,"serial":0,"lineage":"bad","resources":[]}'):
            self.body = raw
            self.head["ContentLength"] = len(raw)
            with (tempfile.TemporaryDirectory() as work, patch.object(plan, "aws_json", side_effect=self.responses()),
                  self.assertRaises(plan.PlanError)):
                plan.read_state({}, BINDING, work)

    def test_expired_aws_credentials_hide_raw_cli_response(self):
        expired = subprocess.CompletedProcess([], 255, stdout=b'{"private":"PRIVATE-STATE"}')
        with patch.object(plan.subprocess, "run", return_value=expired) as aws:
            with self.assertRaisesRegex(plan.PlanError, "^Existing test state request failed$"):
                plan.verify_current_state({}, BINDING)
        self.assertEqual(aws.call_args.kwargs["stderr"], subprocess.DEVNULL)
