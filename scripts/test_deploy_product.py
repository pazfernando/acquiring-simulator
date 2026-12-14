"""Synthetic workflow, state and release contracts; no provider clients."""
from copy import deepcopy
from contextlib import ExitStack
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import check_delivery_workflows as policy
import deploy_product as product
import provision_test as stack
import terraform_test_plan as tf
from test_terraform_test_plan import BACKEND, enrolled
from verify_test_release import ReleaseRefused


IDS = dict(acl_api_id="a123456789", processor_api_id="b123456789", console_distribution_id="E123456789")


def environment():
    env = enrolled()
    for field in tf.SUPPLIED | tf.DERIVED | tf.OPTIONAL:
        if field not in ("base_domain", "dns_zone_id", "legacy_state_bucket_names"):
            env.pop(tf.input_name(field), None)
    return env | dict(CANDIDATE="101:105:" + "b"*64, GITHUB_SHA="a"*40, OPERATION="APPLY",
                      GITHUB_RUN_ID="202", GITHUB_RUN_ATTEMPT="1", PRIVATE_BUCKET="private-test",
                      GITHUB_WORKFLOW_REF=stack.TEST_REPOSITORY + "/.github/workflows/deploy-product.yml@refs/heads/main")


class ProductGate(unittest.TestCase):
    def test_real_graph_and_conditions(self):
        path = policy.DEFAULT_TERRAFORM
        infra, _ = policy.load(path)
        caller, _ = policy.load(path.with_name("deploy-product.yml"))
        self.assertFalse(path.with_name("stage-initial-zip.yml").exists())
        self.assertNotIn("test-stage", policy.load(policy.DEFAULT_CI)[0]["jobs"])

        def valid(doc, tfdoc):
            report = policy.Report("TEST")
            policy.check_terraform(tfdoc, report)
            policy.check_product(doc, tfdoc, report)
            return all(ok for _, ok, _ in report.rows)

        self.assertTrue(valid(caller, infra))
        for job, delta in [
            ("infrastructure", {"uses": "other.yml"}), ("infrastructure", {"concurrency": caller["concurrency"]}),
            ("result", {"if": "always()"}), ("result", {"outputs": {"release": "ready"}}),
            ("apply", {"if": "success()"}), ("apply", {"continue-on-error": True}),
            ("product", {"if": "!cancelled()"}), ("product", {"needs": ["candidate"]}),
            ("product", {"permissions": {"contents": "write"}}), ("product", {"environment": "other"}),
        ]:
            a, b = deepcopy(caller), deepcopy(infra)
            (a if job in a["jobs"] else b)["jobs"][job].update(delta)
            self.assertFalse(valid(a, b), job)

    def test_exit_requires_consistent_rendered_actions(self):
        for changed in (True, False):
            plan = {"applyable": changed, "resource_changes": [
                {"change": {"actions": ["update" if changed else "no-op"]}}]}
            installs = [] if changed else None
            stack.validate_exit(2 if changed else 0, plan, installs)
            for status in (None, 1, 3, False, 0 if changed else 2):
                with self.assertRaises(ReleaseRefused):
                    stack.validate_exit(status, plan, installs)
            with self.assertRaises(ReleaseRefused):
                stack.validate_exit(2 if changed else 0, plan | {"output_changes": {"id": {"actions": ["delete"]}}},
                                    installs)

    def test_exact_two_branches_and_stale_or_ambiguous_handoff(self):
        env = environment()
        review = "c"*64
        state = {"resources": IDS, "serial": 1234, "lineage": "private", "version": "hidden"}
        noop = product.receipt(env, state, "unchanged", "", {"version": "v1"})
        applied = product.receipt(env, state, "applied", review, {"version": "v1"})
        for raw, fields in [
            (noop, dict(OUTCOME="unchanged", APPLY_RESULT="skipped", PLAN_RELEASE=noop,
                        APPLY_RELEASE="", READY="", REVIEW="", BASELINE="")),
            (applied, dict(OUTCOME="changed", APPLY_RESULT="success", PLAN_RELEASE="", APPLY_RELEASE=applied,
                           READY="true", REVIEW=review, BASELINE="1:42:" + "d"*64)),
        ]:
            case = env | fields
            self.assertEqual(product.result(case), raw)
            self.assertNotIn("private", raw)
            for k, v in fields.items():
                with self.assertRaises((ValueError, ReleaseRefused)):
                    product.result(case | {k: "" if v else "unexpected"})
            for bad in ("failure", "cancelled", "unknown", "skipped" if raw == applied else "success"):
                with self.assertRaises(ReleaseRefused):
                    product.result(case | {"APPLY_RESULT": bad})
            for delta in ({"GITHUB_RUN_ID": "other"}, {"GITHUB_RUN_ATTEMPT": "2"},
                          {"GITHUB_SHA": "e"*40}, {"CANDIDATE": "101:106:" + "b"*64}):
                with self.assertRaises(ReleaseRefused):
                    product.validate(case | delta, raw)
            for delta in ({"issued": 0}, {"issued": 10**12}, {"outcome": "diagnostic"},
                          {"extra": "not allowed"}, {"acl_api_id": IDS["processor_api_id"]}):
                with self.assertRaises(ReleaseRefused):
                    product.validate(case, json.dumps(json.loads(raw) | delta))

    def test_actual_outputs_only(self):
        snapshot = {"outputs": {}, "resources": []}
        for field, value in (IDS | {"console_bucket_name": tf.console_bucket(BACKEND)}).items():
            snapshot["outputs"][field] = dict(value=value, type="string", sensitive=False)
            api = field.endswith("_api_id")
            snapshot["resources"].append(dict(
                module="module.mtls_" + field.split("_")[0] if api else "module.console",
                mode="managed", name="this" if api else "console",
                type="aws_api_gateway_rest_api" if api else (
                    "aws_s3_bucket" if "bucket" in field else "aws_cloudfront_distribution"),
                instances=[dict(attributes={"id": value})]))
            if api:
                name = field.split("_")[0]
                snapshot["resources"][-1]["instances"][0]["attributes"].update(
                    name=f"acq-sim-test-{name}-mtls", disable_execute_api_endpoint=True)
                snapshot["resources"].append(dict(module="module.mtls_" + name, mode="managed",
                    type="aws_api_gateway_integration", name="proxy", instances=[dict(attributes=dict(
                        rest_api_id=value, type="AWS_PROXY", uri=tf.backend_uri(BACKEND["account"], name)))]))
        self.assertEqual(tf.release_outputs(snapshot, BACKEND), IDS)
        for field in snapshot["outputs"]:
            for delta in (dict(sensitive=True), dict(value="mismatch"), dict(type="number")):
                bad = deepcopy(snapshot)
                bad["outputs"][field].update(delta)
                with self.assertRaises(tf.PlanError):
                    tf.release_outputs(bad, BACKEND)
        snapshot["resources"][1]["instances"][0]["attributes"]["uri"] = "foreign"
        with self.assertRaises(tf.PlanError):
            tf.release_outputs(snapshot, BACKEND)

    def test_full_route_never_uses_foundation_or_manual_inputs(self):
        env = environment()
        with self.assertRaisesRegex(ReleaseRefused, "extension"):
            stack.configure(env, BACKEND.copy())
        for delta in ({"CANDIDATE": ""}, {"PRIVATE_BUCKET": ""}, {"LEGACY_STATE_BUCKET_NAMES": ""},
                      {"LAMBDA_PACKAGE": "{}"}, {"ACL_BACKEND_LAMBDA_INVOKE_ARN": "manual"},
                      {"GITHUB_WORKFLOW_REF": "terraform.yml"}):
            with self.assertRaises((ReleaseRefused, tf.PlanError)):
                stack.configure(env | delta, BACKEND.copy())
        settings = {k: v for k, v in enrolled().items() if "TRUSTSTORE" in k or k == "KEYCLOAK_IMAGE_DIGEST"}
        with patch.object(stack, "product_release", return_value={"settings": settings}):
            binding = BACKEND.copy()
            inputs = stack.configure(env, binding)
            self.assertEqual(binding["product"], env["CANDIDATE"])
            self.assertNotIn("preview", binding)
            for name in tf.BACKENDS:
                self.assertTrue(inputs[name + "_backend_lambda_invoke_arn"].endswith(f"{name}:test/invocations"))
        with TemporaryDirectory() as tmp:
            root = stack.materialize(Path(tmp))
            self.assertIn("module.mtls_acl.api_id", (root / "product.tf").read_text())
            self.assertNotIn('resource "aws_lambda_permission" "backend"', (Path(tmp)/"modules/mtls/main.tf").read_text())

    def test_backend_create_and_revision_guarded_update(self):
        account = BACKEND["account"]
        arn = f"arn:aws:lambda:us-east-1:{account}:function:acq-sim-test-acl"
        config = dict(Role=f"arn:aws:iam::{account}:role/test-acl", Handler="fixture", Runtime="java25")
        package = dict(bucket="artifacts", key="immutable", version="v1", sha256_b64="checksum")
        for new in (True, False):
            calls = []
            spec = dict(configuration=config, new=new, version="1", previous_sha256_b64="previous",
                        sha256_b64="checksum")

            def call(service, action, *args):
                self.assertEqual(service, "lambda")
                calls.append(action)
                if action == "get-function-configuration":
                    published = "--qualifier" in args
                    return config | dict(State="Active", LastUpdateStatus="Successful", RevisionId="code",
                                         FunctionArn=arn + (":2" if published else ""),
                                         CodeSha256="checksum" if published else "previous")
                if action == "get-alias":
                    return dict(AliasArn=arn + ":test", RevisionId="alias",
                                FunctionVersion="2" if new or "update-alias" in calls else "1")
                if action == "get-policy":
                    source = f"arn:aws:execute-api:us-east-1:{account}:{IDS['acl_api_id']}/*/*"
                    return dict(Policy=json.dumps({"Statement": [dict(Sid="AllowBackendInvoke", Effect="Allow",
                        Principal={"Service": "apigateway.amazonaws.com"}, Action="lambda:InvokeFunction",
                        Resource=arn + ":test", Condition={"ArnLike": {"AWS:SourceArn": source}})]}))
                if action.startswith("update"):
                    self.assertIn("--revision-id", args)
                return {"Version": "2"}

            product.install(call, account, IDS["acl_api_id"], "acl", spec, package)
            self.assertIn("create-function" if new else "update-function-code", calls)
            self.assertIn("add-permission" if new else "update-alias", calls)
            with self.assertRaises(ReleaseRefused):
                product.install(call, account, IDS["acl_api_id"], "acl", spec, package | {"sha256_b64": "other"})

    def test_product_sequence_stops_on_state_lambda_console_or_smoke_failure(self):
        env = environment()
        state = dict(resources=IDS, serial=2, lineage="fixture", version="one")
        package = {"version": "zip-version"}
        env["RELEASE"] = product.receipt(env, state, "unchanged", "", package)
        data = product.validate(env, env["RELEASE"])
        runtime = {"backends": {"acl": {}, "processor": {}}}

        def aws(service, action, *args):
            if service == "sts":
                return json.dumps({"Account": BACKEND["account"], "Arn":
                    f"arn:aws:sts::{BACKEND['account']}:assumed-role/FixtureWriter/test-release"})
            self.assertEqual((service, action), ("cloudfront", "get-distribution"))
            self.assertEqual(args[-1], IDS["console_distribution_id"])
            return json.dumps({"Distribution": {"Id": args[-1], "Status": "Deployed",
                "DistributionConfig": {"Aliases": {"Items": ["console.test.example"]}}}})

        sequence = ["processor", "acl", "console", "smoke", "verified"]
        for failure in [None, "state", *sequence]:
            events = []

            def record(name):
                events.append(name)
                if failure == name:
                    raise ReleaseRefused("fixture failure")

            def install(call, account, api, backend, spec, artifact):
                self.assertEqual(api, IDS[backend + "_api_id"])
                self.assertEqual(artifact, package)
                record(backend)

            with self.subTest(failure=failure), TemporaryDirectory() as tmp, ExitStack() as mocks:
                def mock(module, name, **kwargs):
                    return mocks.enter_context(patch.object(module, name, **kwargs))

                mock(product, "aws", side_effect=aws)
                mock(stack, "verify_private_bucket")
                mock(stack, "check_attempts")
                mock(stack, "candidate_run", return_value="101")
                mock(stack, "require_current_main")
                mock(stack, "observe_backend", return_value=state | {"serial": 3} if failure == "state" else state)
                mock(product, "stage", return_value=package | {"run": "101", "artifact_id": "105"})
                marker = mock(stack, "put_once", return_value={"VersionId": "immutable"})
                mock(product, "install", side_effect=install)
                mock(product, "stage_console", side_effect=lambda *args: record("console"))
                mock(product, "check_payloads")
                mock(product, "check_staged_payloads")
                mock(product, "check_runner_cutover", side_effect=lambda *args, **kwargs: record("verified"))
                args = (env, BACKEND, data, runtime, lambda *args: record("smoke"), Path(tmp))
                if failure:
                    with self.assertRaises(ReleaseRefused):
                        product.deploy(*args)
                    self.assertEqual(events, [] if failure == "state" else sequence[:sequence.index(failure)+1])
                    self.assertEqual(marker.call_count, 0 if failure == "state" else 1)
                else:
                    product.deploy(*args)
                    self.assertEqual(events, sequence)
                    self.assertTrue(marker.call_args.args[2].endswith("/success"))
