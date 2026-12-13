"""Local checks on the authored state policy, using synthetic ARNs only."""
from copy import deepcopy
from fnmatch import fnmatchcase
import unittest
from unittest.mock import patch

import hcl2

import policy_checks as checks


def load(relative):
    with (checks.ROOT / relative).open() as source:
        return hcl2.load(source)


class BucketPolicyTests(unittest.TestCase):
    def test_exact_policy_and_protective_denials(self):
        path = checks.ROOT / "bootstrap-sse-s3/main.tf"
        original = load("bootstrap-sse-s3/main.tf")
        with patch.object(checks, "FAILURES", []), patch.object(checks, "CHECKS", []):
            checks.check_state_bootstrap({path: original})
            self.assertEqual(checks.FAILURES, [])
            for field, value in (("bucket", "${aws_s3_bucket.access_logs[0].id}"),
                                 ("policy", "${data.aws_iam_policy_document.access_logs[0].json}"),
                                 ("remove", None)):
                with self.subTest(attachment=field):
                    mutated = deepcopy(original)
                    attached = next(block for block in mutated["resource"]
                                    if "state" in block.get("aws_s3_bucket_policy", {}))
                    if field == "remove":
                        mutated["resource"].remove(attached)
                    else:
                        attached["aws_s3_bucket_policy"]["state"][field] = value
                    checks.FAILURES.clear()
                    checks.check_state_bootstrap({path: mutated})
                    self.assertTrue(any("state-policy-attachment" in failure for failure in checks.FAILURES))
            for sid in ("DenyInsecureTransport", "DenyPrincipalsOutsideTheApprovedSet",
                        "RequireExplicitSSES3", "DenySSEC"):
                for field, value in (
                    ("effect", "Allow"), ("actions", ["s3:DeleteBucket"]), ("resources", ["*"]),
                    ("principals", [{"type": "AWS", "identifiers": ["arn:aws:iam::123456789012:root"]}]),
                    ("condition", []), ("remove", None),
                ):
                    with self.subTest(sid=sid, mutation=field):
                        mutated = deepcopy(original)
                        statements = next(body["statement"] for kind, name, body in checks.datas(mutated)
                                          if kind == "aws_iam_policy_document" and name == "state_bucket")
                        denial = next(statement for statement in statements if statement["sid"] == sid)
                        if field == "remove":
                            statements.remove(denial)
                        else:
                            denial[field] = value
                        checks.FAILURES.clear()
                        checks.check_state_bootstrap({path: mutated})
                        self.assertTrue(any(sid in failure for failure in checks.FAILURES))
            mutated = deepcopy(original)
            required = next(statement for _, name, body in checks.datas(mutated) if name == "state_bucket"
                            for statement in body["statement"] if statement["sid"] == "RequireExplicitSSES3")
            required["condition"][0]["values"] = ["aws:kms"]
            checks.FAILURES.clear()
            checks.check_state_bootstrap({path: mutated})
            self.assertTrue(any("RequireExplicitSSES3" in failure for failure in checks.FAILURES))


class RolePolicyTests(unittest.TestCase):
    def test_fresh_identity_attachments_and_legacy_replacement_guards(self):
        identity = load("modules/identity/main.tf")
        root = load("envs/stack/main.tf")
        wiring = next(block["identity"] for block in root["module"] if "identity" in block)
        for variable in ("state_key", "state_bucket_arn", "legacy_state_bucket_names",
                         "console_bucket_name", "release_artifact_bucket_name"):
            self.assertEqual(wiring[variable], "${var." + variable + "}")
        resources = {(kind, name): body for kind, name, body in checks.resources(identity)}
        self.assertEqual(identity["locals"][0]["deploy_role_name"], "${var.name_prefix}-github-deploy-sse-s3")
        self.assertEqual(resources["aws_iam_role", "deploy"]["name"], "${local.deploy_role_name}")
        self.assertEqual(resources["aws_iam_policy", "deploy"]["name"], "${local.deploy_role_name}")
        for kind in ("aws_iam_role", "aws_iam_policy", "aws_iam_role_policy_attachment"):
            self.assertIs(resources[kind, "deploy"]["lifecycle"][0]["prevent_destroy"], True)
        for name in ("deploy", "state"):
            self.assertEqual(resources["aws_iam_policy", name]["policy"],
                             "${data.aws_iam_policy_document." + name + ".json}")
            attachment = resources["aws_iam_role_policy_attachment", name]
            self.assertEqual(attachment["role"], "${aws_iam_role.deploy.name}")
            self.assertEqual(attachment["policy_arn"], "${aws_iam_policy." + name + ".arn}")

    def test_policy_scope_against_coexisting_state_and_application_resources(self):
        identity = load("modules/identity/main.tf")
        docs = {name: body for kind, name, body in checks.datas(identity) if kind == "aws_iam_policy_document"}
        bucket = "arn:aws:s3:::fresh-test-state"
        state = bucket + "/test/stack.tfstate"
        legacy = "arn:aws:s3:::historical-state"
        console = "arn:aws:s3:::fixture-console"
        artifacts = "arn:aws:s3:::fixture-artifacts"
        truststore = "arn:aws:s3:::fixture-truststores/acl.pem"
        iam = "arn:aws:iam::123456789012:"
        role = iam + "role/acq-sim-test-github-deploy-sse-s3"
        rendered = {
            "${var.state_bucket_arn}": bucket, "${local.state_object_arn}": state,
            "${local.console_arn}": console, "${local.artifact_arn}": artifacts, "${var.environment}": "test",
            "${var.aws_account_id}": "123456789012", "${var.name_prefix}": "acq-sim-test",
            "${local.deploy_role_arn}": role, "${local.deploy_role_name}": role.split("/")[-1],
        }
        statements = deepcopy(docs["state"]["statement"] + docs["deploy"]["statement"])
        legacy_deny = next(block["statement"]["content"][0] for block in docs["deploy"]["dynamic"]
                           if block["statement"]["content"][0].get("sid") == "DenyHistoricalStateAccess")
        self.assertEqual((legacy_deny["effect"], legacy_deny["actions"]), ("Deny", ["s3:*"]))
        self.assertEqual(legacy_deny["resources"],
                         "${flatten([for bucket in statement.value : [arn:aws:s3:::${bucket}, arn:aws:s3:::${bucket}/*]])}")
        self.assertIn({"sid": "DenyDirectKmsAccess", "effect": "Deny", "actions": ["kms:*"], "resources": ["*"]},
                      statements)
        statements.append(legacy_deny | {"resources": [legacy, legacy + "/*"]})
        for statement in statements:
            if statement["sid"] == "ReadPinnedTruststores":
                self.assertEqual(statement["resources"],
                                 '${[for uri in var.truststore_uris : replace(uri, "s3://", "arn:aws:s3:::")]}')
                statement["resources"] = [truststore]
            for expression, value in rendered.items():
                statement["resources"] = [resource.replace(expression, value)
                                          for resource in statement["resources"]]
            self.assertNotIn("not_resources", statement)

        # Only the authored static statement shapes, not a general IAM simulator.
        def permits(action, arn, prefix=None):
            effects = set()
            for statement in statements:
                if not any(fnmatchcase(arn, pattern) for pattern in statement["resources"]):
                    continue
                if "not_actions" in statement:
                    matches_action = not any(fnmatchcase(action, pattern) for pattern in statement["not_actions"])
                else:
                    matches_action = any(fnmatchcase(action, pattern) for pattern in statement["actions"])
                if matches_action and statement.get("condition"):
                    self.assertEqual(statement["condition"], [
                        {"test": "StringEquals", "variable": "s3:prefix", "values": ["env:/"]},
                    ])
                    matches_action = matches_action and prefix == "env:/"
                if matches_action:
                    effects.add(statement["effect"])
            return effects == {"Allow"}

        for action, arn, prefix in (
            ("s3:ListBucket", bucket, "env:/"), ("s3:GetEncryptionConfiguration", bucket, None),
            ("s3:GetBucketVersioning", bucket, None), ("s3:GetBucketLocation", bucket, None),
            ("s3:GetObjectVersion", state, None), ("s3:PutObject", state, None), ("s3:GetObject", state, None),
            *((action, state + suffix, None) for suffix in (".tflock", ".test-release")
              for action in ("s3:GetObject", "s3:PutObject", "s3:DeleteObject")),
            ("s3:PutObject", artifacts + "/releases/test/example/lambda.zip", None),
            ("s3:PutObject", console + "/releases/test/example/index.html", None),
            ("s3:GetObjectVersion", truststore, None),
        ):
            with self.subTest(action=action, resource=arn):
                self.assertTrue(permits(action, arn, prefix))
        for action, arn in (
            ("s3:ListBucket", bucket), ("s3:PutBucketPolicy", bucket), ("s3:DeleteObject", state),
            ("s3:DeleteObjectVersion", state), ("s3:DeleteObjectVersion", state + ".tflock"),
            ("s3:GetObjectVersion", state + ".test-release"),
            ("s3:DeleteObject", bucket + "/other.tflock"), ("s3:GetObject", bucket + "/other.tfstate"),
            ("s3:PutObject", bucket + "/other.tfstate"), ("s3:GetObjectVersion", legacy + "/old.tfstate"),
            ("s3:PutObject", legacy + "/old.tfstate"), ("s3:DeleteObjectVersion", legacy + "/old.tfstate"),
            ("s3:PutBucketPolicy", legacy), ("s3:DeleteBucketPolicy", legacy),
            ("s3:PutObject", artifacts + "/releases/prod/lambda.zip"), ("s3:PutObject", truststore),
            ("kms:PutKeyPolicy", "arn:aws:kms:us-east-2:123456789012:key/fixture"),
            ("kms:ScheduleKeyDeletion", "arn:aws:kms:us-east-2:123456789012:key/fixture"),
            ("iam:UpdateAssumeRolePolicy", iam + "role/acq-sim-test-github-deploy"),
            ("iam:DeletePolicyVersion", iam + "policy/acq-sim-test-github-deploy"),
            ("iam:PutRolePolicy", role),
        ):
            with self.subTest(action=action, resource=arn):
                self.assertFalse(permits(action, arn))
