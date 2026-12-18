"""Offline negative tests for the test release boundary."""
from pathlib import Path
from tempfile import TemporaryDirectory
import hashlib
import json
import unittest
from unittest.mock import patch

from stage_test_release import put, read_stage_policy
from verify_test_release import (
    RUNTIME_CREATES, check_lambda_release_plan, check_saved_plan, parse, sha256, verify_target,
)


class TestReleasePreflight(unittest.TestCase):
    def test_duplicate_json_field_is_refused(self):
        with self.assertRaisesRegex(ValueError, "duplicate"):
            parse('{"environment":"test","environment":"production"}')

    def test_inventory_is_bound_to_distinct_published_versions_and_digest(self):
        account = "123456789012"
        approved_role = f"arn:aws:iam::{account}:role/ci/FixtureWriter"
        inventory = {
            "schema_version": 1,
            "environment": "test",
            "region": "us-east-2",
            "account_id": account,
            "apply_role_arn": approved_role,
            "backend": {"bucket": "synthetic-fixture", "key": "test/stack.tfstate",
                        "lineage": "b" * 36},
            "stack_inputs_sha256": "c" * 64,
            "dependencies": {},
        }
        for name, scope in [("acl", "console.dispatch"), ("processor", "sim.iso87a.authorize")]:
            inventory["dependencies"][name] = {
                "function_arn": f"arn:aws:lambda:us-east-2:{account}:function:{name}-fixture:2",
                "code_sha256": "d" * 64,
                "scope": scope,
                "owner_ref": "synthetic-test-input",
            }
        with TemporaryDirectory() as directory:
            path = Path(directory) / "input.json"
            path.write_text(json.dumps(inventory))
            digest = sha256(path)
            verify_target(path, digest, account, approved_role)
            for size, character, allowed in ((1011, "a", True), (1012, "a", False), (510, "é", False)):
                with self.subTest(size=size, character=character):
                    inventory["backend"]["key"] = "test/" + character * (size - 13) + ".tfstate"
                    path.write_text(json.dumps(inventory))
                    if allowed:
                        verify_target(path, sha256(path), account, approved_role)
                    else:
                        with self.assertRaisesRegex(ValueError, "invalid test backend binding"):
                            verify_target(path, sha256(path), account, approved_role)
            inventory["backend"]["key"] = "test/stack.tfstate"
            for role in (
                approved_role + "-other", approved_role.replace("/ci/", "/other/"),
                approved_role.replace(account, "999999999999"),
            ):
                with self.subTest(role=role):
                    inventory["apply_role_arn"] = role
                    path.write_text(json.dumps(inventory))
                    with self.assertRaisesRegex(ValueError, "test role"):
                        verify_target(path, sha256(path), account, approved_role)
            inventory["apply_role_arn"] = approved_role
            path.write_text(json.dumps(inventory))
            digest = sha256(path)
            with self.assertRaisesRegex(ValueError, "unknown test account"):
                verify_target(path, digest, "111111111111", approved_role)
            inventory["backend"]["kms_key_arn"] = "obsolete"
            path.write_text(json.dumps(inventory))
            with self.assertRaisesRegex(ValueError, "invalid test backend binding"):
                verify_target(path, sha256(path), account, approved_role)
            del inventory["backend"]["kms_key_arn"]
            inventory["dependencies"]["acl"]["function_arn"] = (
                f"arn:aws:lambda:us-east-2:{account}:function:acl-fixture:live")
            path.write_text(json.dumps(inventory))
            with self.assertRaisesRegex(ValueError, "unapproved test inventory"):
                verify_target(path, digest, account, approved_role)
            with self.assertRaisesRegex(ValueError, "numeric version"):
                verify_target(path, sha256(path), account, approved_role)

    def test_saved_plan_only_allows_exact_reviewed_update(self):
        address = "module.api.aws_lambda_function.console"
        change = {"address": address, "mode": "managed", "change": {"actions": ["update"]}}
        plan = {"format_version": "1.2", "errored": False, "complete": True,
                "resource_changes": [change]}
        check_saved_plan(plan, {address})
        with self.assertRaisesRegex(ValueError, "unapproved resource"):
            check_saved_plan(plan, set())
        for actions in (["create"], ["delete"], ["create", "delete"], ["forget"]):
            with self.subTest(actions=actions):
                change["change"]["actions"] = actions
                with self.assertRaisesRegex(ValueError, "unapproved resource"):
                    check_saved_plan(plan, {address})
        with self.assertRaisesRegex(ValueError, "detected drift"):
            check_saved_plan({**plan, "resource_drift": [change]}, {address})

    def test_actual_plan_binds_static_switch_and_refuses_lambda_configuration_change(self):
        deploy = {"bucket": "fixture-artifacts", "key": "releases/test/example/lambda.zip",
                  "version": "version-1", "sha256_b64": "fixture-checksum"}
        addresses = {
            "api.aws_lambda_function.console": "console_api_artifact",
            "ws.aws_lambda_function.authorizer": "ws_authorizer_artifact",
            "ws.aws_lambda_function.notifier": "ws_notifier_artifact",
        }
        after = {"s3_bucket": deploy["bucket"], "s3_key": deploy["key"],
                 "s3_object_version": deploy["version"], "source_code_hash": deploy["sha256_b64"],
                 "handler": "VerifiedHandler::handleRequest"}
        changes = [
            {"address": "module." + address, "mode": "managed", "type": "aws_lambda_function",
             "change": {"actions": ["update"], "before": {**after, "s3_key": "old"},
                        "after": after.copy(), "after_unknown": {}}}
            for address in addresses
        ]
        digest = "a" * 64
        old_js = "request.uri = '/auth/callback.html';\nreturn request;"
        prefix = f"/releases/test/{digest}"
        new_js = (f"request.uri = '{prefix}/auth/callback.html';\n"
                  "if (request.uri !== '/config.json') {\n"
                  f"  request.uri = '{prefix}' + request.uri;\n"
                  "}\nreturn request;")
        console = {"address": "module.console.aws_cloudfront_function.spa_fallback",
                   "mode": "managed", "type": "aws_cloudfront_function",
                   "change": {"actions": ["update"], "before": {"code": old_js, "publish": True},
                              "after": {"code": new_js, "publish": True}, "after_unknown": {}}}
        plan = {"format_version": "1.2", "errored": False, "complete": True,
                "resource_changes": [*changes, console]}
        inputs = dict.fromkeys(addresses.values(), deploy)
        check_lambda_release_plan(plan, inputs, digest)
        for address, actions in (
            ("aws_iam_role.deploy", ["delete", "create"]),
            ("aws_iam_policy.deploy", ["update"]),
            ("aws_iam_role_policy_attachment.deploy", ["delete", "create"]),
            ("aws_iam_policy.state", ["create"]),
        ):
            with self.subTest(address=address, actions=actions):
                iam_change = {"address": "module.identity." + address, "mode": "managed",
                              "change": {"actions": actions}}
                with self.assertRaisesRegex(ValueError, "unapproved resource"):
                    check_lambda_release_plan({**plan, "resource_changes": [*changes, console, iam_change]},
                                              inputs, digest)
        addition = {"address": sorted(RUNTIME_CREATES)[0], "mode": "managed",
                    "change": {"actions": ["create"], "before": None, "after": {"fixture": True}}}
        environment = [{"variables": {"TEST_ACL_FQDN": "acl.test.invalid"}}]
        changes[0]["change"]["after"]["environment"] = environment
        runtime = {"creates": [addition], "console_api": {"environment": [None, environment]}}
        runtime_sha = hashlib.sha256(json.dumps(runtime, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        code_phase = {**plan, "resource_changes": [*changes, addition]}
        check_lambda_release_plan(code_phase, inputs, runtime_plan_sha256=runtime_sha)
        with self.assertRaisesRegex(ValueError, "approved plan changes"):
            check_lambda_release_plan(code_phase, inputs, runtime_plan_sha256="0" * 64)
        with self.assertRaisesRegex(ValueError, "unapproved resource"):
            check_lambda_release_plan(code_phase, inputs)
        changes[0]["change"]["after"]["layers"] = ["retired-layer"]
        with self.assertRaisesRegex(ValueError, "restricted"):
            check_lambda_release_plan(code_phase, inputs, runtime_plan_sha256=runtime_sha)
        del changes[0]["change"]["after"]["layers"]
        del changes[0]["change"]["after"]["environment"]
        changes[0]["change"]["after"]["handler"] = "DifferentHandler::handleRequest"
        with self.assertRaisesRegex(ValueError, "restricted"):
            check_lambda_release_plan(plan, inputs, digest)
        changes[0]["change"]["after"]["handler"] = after["handler"]
        console["change"]["after"]["code"] += "\nrequest.uri = '/other';"
        with self.assertRaisesRegex(ValueError, "more than the verified prefix"):
            check_lambda_release_plan(plan, inputs, digest)

    def test_stage_policy_and_object_readback_fail_closed(self):
        account = "123456789012"
        policy = {
            "artifact_bucket": "fixture-artifacts", "console_bucket": "fixture-console",
        }
        with TemporaryDirectory() as directory:
            file = Path(directory) / "asset"
            file.write_text(json.dumps(policy))
            self.assertEqual(read_stage_policy(file, sha256(file)), policy)
            with self.assertRaisesRegex(ValueError, "unapproved"):
                read_stage_policy(file, "0" * 64)
            receipt = {"VersionId": "version-1", "ServerSideEncryption": "AES256"}
            conflict = json.dumps(receipt | {"SSEKMSEncryptionContext": "synthetic"})
            for phase, replies in (("upload", [conflict]), ("readback", [json.dumps(receipt), conflict])):
                with (self.subTest(phase=phase), patch("stage_test_release.aws", side_effect=replies),
                      self.assertRaisesRegex(ValueError, phase + " did not confirm SSE-S3")):
                    put(file, policy["console_bucket"], "releases/test/example/app.js",
                        account, "application/javascript")
            with patch("stage_test_release.aws", side_effect=[
                json.dumps(receipt),
                json.dumps(receipt | {"ChecksumSHA256": "wrong", "ContentLength": 5}),
            ]) as aws:
                with self.assertRaisesRegex(ValueError, "did not match"):
                    put(file, policy["console_bucket"], "releases/test/example/app.js",
                        account, "application/javascript")
                self.assertIn("--if-none-match", aws.call_args_list[0].args)
                self.assertIn("--version-id", aws.call_args_list[1].args)


if __name__ == "__main__":
    unittest.main()
