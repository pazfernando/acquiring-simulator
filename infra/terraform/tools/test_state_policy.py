"""Local checks on the authored state policy, using synthetic ARNs only."""
from copy import deepcopy
from fnmatch import fnmatchcase
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

import hcl2

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parents[1] / "scripts"))
from test_terraform_root import materialize


def load(relative):
    with (ROOT / relative).open() as source:
        return hcl2.load(source)


def blocks(document, section):
    for block in document.get(section, []):
        for kind, entries in block.items():
            for name, body in entries.items():
                yield kind, name, body


class RolePolicyTests(unittest.TestCase):
    def test_generated_dns_overrides_inventory_and_initial_alarm_counts(self):
        with TemporaryDirectory() as directory:
            work = Path(directory)
            root = materialize(work)
            dns = hcl2.loads((root / "dns.tf").read_text())
            overrides = hcl2.loads((root / "test_override.tf").read_text())
            records = {name for kind, name, _ in blocks(dns, "resource") if kind == "aws_route53_record"}
            self.assertEqual(len(records), 7)
            self.assertEqual({name: body for kind, name, body in blocks(overrides, "resource")
                              if kind == "aws_route53_record"},
                             {name: {"allow_overwrite": False} for name in records})
            for path in (root / "variables.tf", root / "main.tf", work / "modules/identity/variables.tf"):
                hcl2.loads(path.read_text())
                self.assertIn("legacy_state_bucket_names", path.read_text())
            alarms = hcl2.loads((work / "modules/observability/main.tf").read_text())
            self.assertEqual({name: body["count"] for _, name, body in blocks(alarms, "resource")
                              if name.startswith("alb_")}, {"alb_5xx": 1, "alb_unhealthy": 1})

    def test_materialized_test_root_has_runtime_guardrail_only(self):
        with TemporaryDirectory() as directory:
            work = Path(directory)
            materialize(work)
            identity = work / "modules/identity"
            documents = [hcl2.loads(path.read_text()) for path in identity.glob("*.tf")]
            self.assertEqual([(kind, name) for doc in documents for kind, name, _ in blocks(doc, "resource")],
                             [("aws_iam_policy", "runtime_guardrail")])
            self.assertEqual([(kind, name) for doc in documents for kind, name, _ in blocks(doc, "data")],
                             [("aws_iam_policy_document", "runtime_guardrail")])
            for path in work.rglob("*.tf"):
                self.assertNotIn('resource "aws_iam_openid_connect_provider"', path.read_text())
                self.assertNotIn('import {', path.read_text())
            self.assertEqual(set(work.iterdir()), {work / "envs", work / "modules", work / "realm.json"})
            self.assertEqual((work / "realm.json").read_text(), "{}")
            self.assertEqual(list((work / "envs").iterdir()), [work / "envs/stack"])
            self.assertFalse(list(work.rglob("backend_override.tf")))

    def test_existing_identity_attachment_and_replacement_guards(self):
        identity = load("modules/identity/main.tf")
        root = load("envs/stack/main.tf")
        wiring = next(block["identity"] for block in root["module"] if "identity" in block)
        for variable in ("state_key", "state_bucket_arn", "legacy_state_bucket_names",
                         "console_bucket_name", "release_artifact_bucket_name"):
            self.assertEqual(wiring[variable], "${var." + variable + "}")
        resources = {(kind, name): body for kind, name, body in blocks(identity, "resource")}
        for kind in ("aws_iam_role", "aws_iam_policy", "aws_iam_role_policy_attachment"):
            self.assertNotIn((kind, "state"), resources)

    def test_policy_scope_against_coexisting_state_and_application_resources(self):
        identity = load("modules/identity/main.tf")
        docs = {name: body for kind, name, body in blocks(identity, "data") if kind == "aws_iam_policy_document"}
        bucket = "arn:aws:s3:::fresh-test-state"
        state = bucket + "/test/stack.tfstate"
        legacy = "arn:aws:s3:::historical-state"
        console = "arn:aws:s3:::fixture-console"
        artifacts = "arn:aws:s3:::fixture-artifacts"
        truststore = "arn:aws:s3:::fixture-truststores/acl.pem"
        iam = "arn:aws:iam::123456789012:"
        role = iam + "role/acq-sim-test-github-deploy"
        rendered = {
            "${var.state_bucket_arn}": bucket, "${local.state_object_arn}": state,
            "${local.console_arn}": console, "${local.artifact_arn}": artifacts, "${var.environment}": "test",
            "${var.aws_account_id}": "123456789012", "${var.name_prefix}": "acq-sim-test",
            "${local.deploy_role_arn}": role, "${local.deploy_role_name}": role.split("/")[-1],
        }
        statements = deepcopy(docs["deploy"]["statement"])
        key = "arn:aws:kms:us-east-2:123456789012:key/fixture"
        service_management = next(item for item in statements if item["sid"] == "SimulatorServiceManagement")
        self.assertEqual([action for action in service_management["actions"] if action.startswith("kms:")], [
            "kms:Create*", "kms:Describe*", "kms:Enable*", "kms:Get*", "kms:List*", "kms:Put*",
            "kms:TagResource", "kms:UntagResource", "kms:Update*",
        ])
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
            ("kms:DescribeKey", key, None),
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
            ("kms:Decrypt", key), ("kms:GenerateDataKey", key), ("kms:ScheduleKeyDeletion", key),
            ("iam:UpdateAssumeRolePolicy", iam + "role/acq-sim-test-github-deploy"),
            ("iam:DeletePolicyVersion", iam + "policy/acq-sim-test-github-deploy"),
            ("iam:PutRolePolicy", role),
        ):
            with self.subTest(action=action, resource=arn):
                self.assertFalse(permits(action, arn))

        # An independent recovery grant is neither authored nor overridden here.
        statements.extend([
            {"effect": "Allow", "actions": ["s3:GetObjectVersion"], "resources": [legacy + "/old.tfstate"]},
            {"effect": "Allow", "actions": ["kms:Decrypt"], "resources": [key]},
        ])
        self.assertTrue(permits("s3:GetObjectVersion", legacy + "/old.tfstate"))
        self.assertTrue(permits("kms:Decrypt", key))
