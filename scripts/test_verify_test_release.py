"""Offline negative tests for the test release boundary."""
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import unittest

from verify_test_release import check_saved_plan, parse, sha256, verify_target


class TestReleasePreflight(unittest.TestCase):
    def test_duplicate_json_field_is_refused(self):
        with self.assertRaisesRegex(ValueError, "duplicate"):
            parse('{"environment":"test","environment":"production"}')

    def test_inventory_is_bound_to_distinct_published_versions_and_digest(self):
        account = "123456789012"
        inventory = {
            "schema_version": 1,
            "environment": "test",
            "region": "us-east-2",
            "account_id": account,
            "apply_role_arn": f"arn:aws:iam::{account}:role/synthetic-test-fixture",
            "backend": {"bucket": "synthetic-fixture", "key": "test/stack.tfstate",
                        "kms_key_arn": f"arn:aws:kms:us-east-2:{account}:key/" + "a" * 36,
                        "lineage": "b" * 36},
            "stack_inputs_sha256": "c" * 64,
            "dependencies": {},
        }
        for name, scope in [("acl", "console.dispatch"), ("processor", "sim.iso87a.authorize")]:
            inventory["dependencies"][name] = {
                "function_arn": f"arn:aws:lambda:us-east-2:{account}:function:{name}-fixture:2",
                "code_sha256": "d" * 64,
                "scope": scope,
                "owner_ref": "synthetic test input",
            }
        with TemporaryDirectory() as directory:
            path = Path(directory) / "input.json"
            path.write_text(json.dumps(inventory))
            digest = sha256(path)
            verify_target(path, digest, account)
            with self.assertRaisesRegex(ValueError, "unknown test account"):
                verify_target(path, digest, "111111111111")
            inventory["dependencies"]["acl"]["function_arn"] = (
                f"arn:aws:lambda:us-east-2:{account}:function:acl-fixture:live")
            path.write_text(json.dumps(inventory))
            with self.assertRaisesRegex(ValueError, "unapproved test inventory"):
                verify_target(path, digest, account)
            with self.assertRaisesRegex(ValueError, "numeric version"):
                verify_target(path, sha256(path), account)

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


if __name__ == "__main__":
    unittest.main()
