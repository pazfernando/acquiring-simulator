"""Synthetic first-provisioning and lifecycle checks; no provider subprocesses."""
from argparse import Namespace
import base64
from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256 as digest_bytes
from io import BytesIO
import json
import os
from pathlib import Path
import tarfile
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, patch

import provision_test as provision
from test_lifecycle import PENDING, READY, read_mode
from test_terraform_test_plan import OPTIONAL_FIXTURE
from verify_test_release import ReleaseRefused, sha256


ACCOUNT = "123456789012"
MANAGER = "123456789013"
READER = f"arn:aws:iam::{MANAGER}:role/FixtureReader"
POLICY_ID = "p-fixture01"
POLICY_CONTENT = json.dumps({
    "Version": "2012-10-17", "Statement": [{
        "Effect": "Deny", "Action": "*", "Resource": "*",
        "Condition": {"ArnEquals": {"aws:PrincipalArn": provision.test_deploy_role_arn(ACCOUNT)}},
    }],
})
TARGET = {
    "environment": "test", "region": "us-east-2", "account_id": ACCOUNT,
    "state_bucket": "fixture-test-state", "artifact_bucket": "fixture-test-artifacts",
    "console_bucket": "fixture-test-console", "source_commit": "a" * 40,
    "bootstrap_role": f"arn:aws:iam::{ACCOUNT}:role/FixtureBootstrap",
    "provision_role": f"arn:aws:iam::{ACCOUNT}:role/FixtureProvision",
    "manifest_sha256": "b" * 64, "run_id": "42", "artifact_id": "17",
    "artifact_version": "fixture-version", "dependency_code_sha256": {"acl": "c" * 64, "processor": "d" * 64},
    "writer_freeze": {"reader_role": READER, "policy_id": POLICY_ID,
                      "content_sha256": digest_bytes(POLICY_CONTENT.encode()).hexdigest()},
}
ARTIFACT = {"bucket": TARGET["artifact_bucket"], "key": "test.zip",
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

    def test_production_and_wrong_identity_refused(self):
        provision.validate_target(TARGET)
        for update in ({"environment": "production"}, {"region": "us-east-1"},
                       {"provision_role": provision.test_deploy_role_arn(ACCOUNT)}):
            with self.assertRaises(ReleaseRefused):
                provision.validate_target(TARGET | update)
        for identity in (
            {"Account": "000000000000", "Arn": f"arn:aws:sts::{ACCOUNT}:assumed-role/FixtureProvision/operator"},
            {"Account": ACCOUNT, "Arn": f"arn:aws:sts::{ACCOUNT}:assumed-role/acq-sim-test-github-deploy/writer"},
        ):
            with self.assertRaises(ReleaseRefused):
                provision.verify_identity(MagicMock(return_value=identity), TARGET["provision_role"])

    def test_writer_freeze_requires_independent_exact_live_scp(self):
        responses = [
            {"Account": MANAGER, "Arn": f"arn:aws:sts::{MANAGER}:assumed-role/FixtureReader/operator"},
            {"Organization": {"FeatureSet": "ALL", "MasterAccountId": MANAGER}},
            {"Roots": [{"PolicyTypes": [{"Type": "SERVICE_CONTROL_POLICY", "Status": "ENABLED"}]}]},
            {"Policies": [{"Id": POLICY_ID}]},
            {"Policy": {"PolicySummary": {"Id": POLICY_ID, "Type": "SERVICE_CONTROL_POLICY",
                                          "AwsManaged": False}, "Content": POLICY_CONTENT}},
        ]
        read = MagicMock(side_effect=responses)
        provision.verify_writer_freeze(read, TARGET)
        read.assert_any_call("organizations", "list-policies-for-target", "--target-id", ACCOUNT,
                             "--filter", "SERVICE_CONTROL_POLICY")
        for index, replacement in (
            (0, {"Account": ACCOUNT, "Arn": responses[0]["Arn"]}),
            (1, {"Organization": {"FeatureSet": "ALL", "MasterAccountId": ACCOUNT}}),
            (2, {"Roots": [{"PolicyTypes": [{"Type": "SERVICE_CONTROL_POLICY", "Status": "PENDING_ENABLE"}]}]}),
            (3, {"Policies": []}),
            (3, {"Policies": [{"Id": POLICY_ID}], "NextToken": "incomplete"}),
            (4, {"Policy": responses[4]["Policy"] | {"Content": POLICY_CONTENT + "\n"}}),
        ):
            with self.subTest(index=index, replacement=replacement), self.assertRaises(ReleaseRefused):
                changed = responses.copy()
                changed[index] = replacement
                provision.verify_writer_freeze(MagicMock(side_effect=changed), TARGET)
        wrong_policy = POLICY_CONTENT.replace('"Action": "*"', '"Action": "s3:PutObject"')
        wrong_pin = TARGET["writer_freeze"] | {"content_sha256": digest_bytes(wrong_policy.encode()).hexdigest()}
        responses[4]["Policy"]["Content"] = wrong_policy
        with self.assertRaisesRegex(ReleaseRefused, "scoped deny"):
            provision.verify_writer_freeze(MagicMock(side_effect=responses), TARGET | {"writer_freeze": wrong_pin})

    def test_provenance_does_not_inherit_aws_or_terraform_environment(self):
        session = {key: f"fixture-{key}" for key in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN")}
        reader_session = {f"ACQ_FREEZE_READER_{key}": "reader-" + value for key, value in session.items()}
        with (patch.dict(os.environ, session | reader_session | {"GH_TOKEN": "fixture-gh", "TF_VAR_test": "private"}),
              patch.object(provision.subprocess, "run") as run):
            run.return_value.returncode = 0
            for tool in ("git", "gh"):
                provision.command(tool, "fixture")
                env = run.call_args.kwargs["env"]
                self.assertFalse(env.keys() & (session.keys() | reader_session.keys() | {"TF_VAR_test"}))
                self.assertEqual(env.get("GH_TOKEN"), "fixture-gh" if tool == "gh" else None)
            env = provision.aws_environment("/private")
            self.assertEqual(env["AWS_SESSION_TOKEN"], session["AWS_SESSION_TOKEN"])
            reader_env = provision.aws_environment("/private", prefix="ACQ_FREEZE_READER_")
            self.assertEqual(reader_env["AWS_SESSION_TOKEN"], reader_session["ACQ_FREEZE_READER_AWS_SESSION_TOKEN"])
            self.assertNotIn("GH_TOKEN", reader_env)

    def test_six_canonical_dns_names_and_reused_oidc_provider(self):
        provider = f"arn:aws:iam::{ACCOUNT}:oidc-provider/{provision.OIDC}"
        inputs = {
            "environment": "test", "aws_account_id": ACCOUNT, "aws_region": TARGET["region"],
            "github_oidc_subject": provision.TEST_OIDC_SUBJECT, "state_key": provision.STATE_KEY,
            "state_bucket_arn": "arn:aws:s3:::" + TARGET["state_bucket"],
            "console_bucket_name": TARGET["console_bucket"], "release_artifact_bucket_name": TARGET["artifact_bucket"],
            "create_oidc_provider": False, "existing_oidc_provider_arn": provider, "legacy_state_bucket_names": [],
            "acl_truststore_uri": "s3://fixture-test-truststores/acl.pem",
            "processor_truststore_uri": "s3://fixture-test-truststores/processor.pem",
            "enable_test_live_trace": True,
            "test_live_demo_context": OPTIONAL_FIXTURE["test_live_demo_context"],
            "test_service_subjects": OPTIONAL_FIXTURE["test_service_subjects"],
            "test_acl_identity": OPTIONAL_FIXTURE["test_acl_identity"],
            **{f"{domain}_fqdn": f"{domain}.test.example" for domain in provision.DOMAINS},
        }
        self.assertEqual(provision.verify_stack_inputs(inputs, TARGET, inputs.keys()),
                         {f"{domain}.test.example" for domain in provision.DOMAINS})
        for update in (
            {"create_oidc_provider": True, "existing_oidc_provider_arn": None},
            {"existing_oidc_provider_arn": provider.replace(ACCOUNT, MANAGER)},
            *({"processor_fqdn": name} for name in ("acl.test.example", "ACL.test.example", "acl.test.example.")),
            *({f"{domain}_fqdn": "not-a-fqdn"} for domain in provision.DOMAINS),
        ):
            with self.subTest(update=update), self.assertRaises(ReleaseRefused):
                provision.verify_stack_inputs(inputs | update, TARGET, inputs.keys())

    @patch.object(provision, "verify_private_bucket")
    def test_fresh_backend_uses_positive_list_and_refuses_partial_history_or_denial(self, _bucket):
        read = MagicMock(return_value={})
        provision.verify_fresh_backend(read, TARGET)
        read.assert_called_once_with("s3api", "list-object-versions", "--bucket", TARGET["state_bucket"],
                                     "--expected-bucket-owner", ACCOUNT)
        lock = provision.STATE_KEY + ".tflock"
        read.return_value = {"Versions": [{"Key": lock, "IsLatest": False}],
                             "DeleteMarkers": [{"Key": lock, "IsLatest": True}]}
        provision.verify_fresh_backend(read, TARGET)
        for listing in (
            {"Versions": [{"Key": lock, "IsLatest": True}]},
            {"Versions": [{"Key": provision.STATE_KEY + ".test-release", "IsLatest": True}]},
            {"DeleteMarkers": [{"Key": provision.STATE_KEY, "IsLatest": True}]},
            {"IsTruncated": True}, {"NextToken": "unread"},
        ):
            read.return_value = listing
            with self.subTest(listing=listing), self.assertRaises(ReleaseRefused):
                provision.verify_fresh_backend(read, TARGET)
        read.side_effect = provision.PlanError("denied")
        with self.assertRaises(provision.PlanError):
            provision.verify_fresh_backend(read, TARGET)

    def test_existing_console_bucket_or_dns_refuses_plan(self):
        read = MagicMock(return_value={"Buckets": [{"Name": TARGET["console_bucket"]}]})
        with self.assertRaisesRegex(ReleaseRefused, "already exists"):
            provision.verify_prerequisites(read, {}, TARGET, set())
        read.side_effect = [{"Buckets": []}, {"ResourceRecordSets": [{"Name": "console.test.example."}]}]
        with self.assertRaisesRegex(ReleaseRefused, "DNS names"):
            provision.verify_prerequisites(read, {"dns_zone_id": "fixture"}, TARGET, {"console.test.example"})

    def test_external_oidc_provider_is_present_with_the_enrollment_audience(self):
        arn = f"arn:aws:iam::{ACCOUNT}:oidc-provider/{provision.OIDC}"
        inputs = {"dns_zone_id": "fixture", "existing_oidc_provider_arn": arn}
        responses = [{"Buckets": []}, {"ResourceRecordSets": []}, {"Roles": []}]
        with self.assertRaisesRegex(ReleaseRefused, "must exist"):
            provision.verify_prerequisites(
                MagicMock(side_effect=responses + [{"OpenIDConnectProviderList": []}]), inputs, TARGET, set())
        responses.append({"OpenIDConnectProviderList": [{"Arn": arn}]})
        provider = {"Url": provision.OIDC, "ClientIDList": ["sts.amazonaws.com"]}
        with self.assertRaisesRegex(ReleaseRefused, "issuer and audience"):
            provision.verify_prerequisites(
                MagicMock(side_effect=responses + [provider | {"ClientIDList": []}]), inputs, TARGET, set())
        responses.append(provider)
        for name, digest in TARGET["dependency_code_sha256"].items():
            function = f"arn:aws:lambda:{TARGET['region']}:{ACCOUNT}:function:{name}:3"
            inputs[f"{name}_backend_lambda_name"] = name
            inputs[f"{name}_backend_lambda_invoke_arn"] = (
                f"arn:aws:apigateway:{TARGET['region']}:lambda:path/2015-03-31/functions/{function}/invocations")
            responses.append({"FunctionArn": function, "State": "Active",
                              "CodeSha256": base64.b64encode(bytes.fromhex(digest)).decode("ascii")})
        read = MagicMock(side_effect=responses)
        provision.verify_prerequisites(read, inputs, TARGET, set())
        read.assert_any_call("iam", "get-open-id-connect-provider", "--open-id-connect-provider-arn", arn)

    def test_fresh_create_only_stack_pins_every_function_and_disables_activation(self):
        code = {"s3_bucket": ARTIFACT["bucket"], "s3_key": ARTIFACT["key"],
                "s3_object_version": ARTIFACT["version"], "source_code_hash": ARTIFACT["sha256_b64"]}
        plan = saved_plan([change(address, code, "aws_lambda_function") for address in provision.RELEASE_FUNCTIONS]
                          + [change(provision.CONSOLE_SWITCH, {"code": "return request;"}, "aws_cloudfront_function")])
        plan["prior_state"] = {"values": {"root_module": {"resources": [{"mode": "data"}]}}}
        self.assertEqual(len(provision.check_create_plan(plan, "stack", ARTIFACT)), 6)
        provider = change("module.identity.aws_iam_openid_connect_provider.github[0]", {},
                          "aws_iam_openid_connect_provider")
        with self.assertRaisesRegex(ReleaseRefused, "separately custodied OIDC"):
            provision.check_create_plan(saved_plan(plan["resource_changes"] + [provider]), "stack", ARTIFACT)
        for index, update in (
            (0, {"actions": ["update"]}), (0, {"actions": ["delete", "create"]}),
            (0, {"importing": {"id": "existing"}}),
            (1, {"after": code | {"s3_object_version": "wrong"}}),
            (-1, {"after": {"code": "/releases/test/digest"}}),
        ):
            unsafe = deepcopy(plan)
            unsafe["resource_changes"][index]["change"].update(update)
            with self.assertRaises(ReleaseRefused):
                provision.check_create_plan(unsafe, "stack", ARTIFACT)
        plan["prior_state"]["values"]["root_module"]["resources"].append({"mode": "managed"})
        with self.assertRaises(ReleaseRefused):
            provision.check_create_plan(plan, "stack", ARTIFACT)

    def test_bootstrap_approval_binds_exact_plan_and_invalid_approval_precedes_cloud(self):
        with TemporaryDirectory(dir="/tmp") as directory:
            work = Path(directory).resolve()
            plan = work / "bootstrap.tfplan"
            plan.touch(0o600)
            evidence = work / "evidence.json"
            receipt = work / "bootstrap.review.json"
            now = datetime.now(timezone.utc)
            inventory = {
                "phase": "bootstrap", "target_sha256": "a" * 64, "inputs_sha256": None,
                "checked_at": now.isoformat(), "checks": {
                    name: {"result": "clear", "evidence_sha256": "1" * 64}
                    for name in provision.COVERAGE["bootstrap"]
                },
            }
            provision.write_json(evidence, inventory)
            provision.write_json(receipt, {
                "phase": "bootstrap", "target_sha256": "a" * 64, "inventory_sha256": sha256(evidence),
                "inputs_sha256": None, "plan_sha256": sha256(plan), "creates": ["aws_s3_bucket.state"],
            })
            evidence.chmod(0o600)
            receipt.chmod(0o600)
            args = Namespace(operation="bootstrap-apply", inputs=None, inputs_sha256=None,
                             target_sha256="a" * 64, inventory=evidence, inventory_sha256=sha256(evidence),
                             approved_review_sha256="0" * 64)
            with patch.object(provision, "command") as command:
                with self.assertRaisesRegex(ReleaseRefused, "independently reviewed SHA-256"):
                    provision.execute_phase(args, TARGET, work, work, work)
                args.approved_review_sha256 = sha256(receipt)
                plan.write_text("changed saved plan")
                with self.assertRaisesRegex(ReleaseRefused, "exact saved plan"):
                    provision.execute_phase(args, TARGET, work, work, work)
                command.assert_not_called()
            inventory["checks"]["state-bucket-and-history"]["result"] = "ambiguous"
            with self.assertRaises(ReleaseRefused):
                provision.check_inventory(inventory, "bootstrap", "a" * 64, None, now)

    def test_first_bootstrap_uses_saved_plan_after_approval_and_refuses_replay(self):
        with TemporaryDirectory(dir="/tmp") as directory:
            work = Path(directory).resolve()
            archive = BytesIO()
            with tarfile.open(fileobj=archive, mode="w"):
                pass
            evidence = work / "evidence.json"
            provision.write_json(evidence, {
                "phase": "bootstrap", "target_sha256": "a" * 64, "inputs_sha256": None,
                "checked_at": datetime.now(timezone.utc).isoformat(), "checks": {
                    name: {"result": "clear", "evidence_sha256": "1" * 64}
                    for name in provision.COVERAGE["bootstrap"]
                },
            })
            evidence.chmod(0o600)
            args = Namespace(operation="bootstrap-plan", inputs=None, inputs_sha256=None,
                             target_sha256="a" * 64, inventory=evidence, inventory_sha256=sha256(evidence),
                             approved_review_sha256=None)
            calls = []

            def command(*argv, **_kwargs):
                if argv[:2] == ("git", "archive"):
                    return archive.getvalue()
                calls.append(argv[2:])
                if argv[2] == "plan":
                    output = Path(argv[-1].removeprefix("-out="))
                    output.write_bytes(b"synthetic saved plan")
                    output.chmod(0o600)
                if argv[2] == "show":
                    return json.dumps(saved_plan([change("aws_s3_bucket.state", {})])).encode()
                return b""

            scratch = work / "scratch"
            scratch.mkdir()
            following = work / "following"
            following.mkdir()
            with (patch.object(provision, "command", side_effect=command),
                  patch.object(provision, "aws_environment", return_value={}),
                  patch.object(provision, "verify_identity"),
                   patch.object(provision, "owned_bucket_absent"),
                   patch.object(provision, "verify_source"),
                   patch.object(provision, "verify_writer_freeze") as freeze,
                   patch.object(provision, "verify_fresh_backend") as fresh):
                provision.execute_phase(args, TARGET, work, scratch, work)
                self.assertEqual([call[0] for call in calls], ["init", "plan", "show"])
                args.operation = "bootstrap-apply"
                args.approved_review_sha256 = sha256(work / "bootstrap.review.json")
                (work / "bootstrap.review.json").chmod(0o600)
                freeze.side_effect = [None, None, provision.ReleaseRefused("freeze drift")]
                with self.assertRaisesRegex(ReleaseRefused, "freeze drift"):
                    provision.execute_phase(args, TARGET, work, following, work)
                self.assertEqual([call[0] for call in calls], ["init", "plan", "show", "init", "show"])
                self.assertFalse((work / "bootstrap.apply-attempted").exists())
                calls[:] = calls[:3]
                freeze.side_effect = None
                following = work / "retry-before-apply"
                following.mkdir()
                provision.execute_phase(args, TARGET, work, following, work)
                self.assertEqual([call[0] for call in calls], ["init", "plan", "show", "init", "show", "apply"])
                self.assertEqual(calls[-1][-1], str(work / "bootstrap.tfplan"))
                fresh.assert_called_once()
                with self.assertRaisesRegex(ReleaseRefused, "previous apply attempt"):
                    provision.execute_phase(args, TARGET, work, following, work)


if __name__ == "__main__":
    unittest.main()
