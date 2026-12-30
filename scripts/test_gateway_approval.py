"""Offline execution of the regional decision and its approval boundary."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]
ACCOUNT = "650251690024"
CALLER = dict(Account=ACCOUNT, Arn=f"arn:aws:sts::{ACCOUNT}:assumed-role/github-oidc/terraform-test-plan")
REGIONAL = dict(throttleSettings=dict(rateLimit=1200, burstLimit=600))


class GatewayApproval(unittest.TestCase):
    def test_probe_is_read_only_and_exports_only_validated_status(self):
        action = yaml.safe_load((ROOT / ".github/actions/gateway-probe/action.yml").read_text())
        sts, gateway, classify, expose = action["runs"]["steps"]
        self.assertTrue(sts["run"].startswith("aws sts get-caller-identity "))
        self.assertTrue(gateway["run"].startswith("aws apigateway get-account --region us-east-2 "))
        self.assertEqual(classify["env"]["TF_VAR_phase"], "detect")
        self.assertEqual(action["outputs"]["status"]["value"], "${{ steps.decision.outputs.status }}")
        self.assertEqual(expose["id"], "decision")

        def check(receipt, expected=None, caller=CALLER, **override):
            with tempfile.TemporaryDirectory() as tmp:
                d = Path(tmp) / "direct-bundle"
                d.mkdir()
                (d / "logging-caller.json").write_text(json.dumps(caller))
                (d / "logging-gateway.json").write_text(json.dumps(receipt))
                out = d / "outputs"
                env = dict(PATH=os.environ["PATH"], CHECKPOINT_DISABLE="1", RUNNER_TEMP=tmp, HOME=tmp,
                           GITHUB_OUTPUT=str(out), TF_VAR_receipts=str(d), TF_VAR_aws_account_id=ACCOUNT,
                           TF_VAR_aws_region="us-east-2", TF_VAR_environment="test", TF_VAR_phase="detect",
                           TF_VAR_delivery_group="foundation", TF_VAR_operation="foundation") | override
                for step in (classify, expose):
                    result = subprocess.run(["bash", "-eu", "-c", step["run"]], cwd=ROOT, env=env,
                                            capture_output=True, timeout=15)
                    self.assertEqual(result.stdout + result.stderr, b"")
                    if expected is None:
                        self.assertNotEqual(result.returncode, 0)
                        self.assertFalse(out.exists())
                        return
                    self.assertEqual(result.returncode, 0)
                self.assertEqual(out.read_text(), f"status={expected}\n")

        check(REGIONAL, "missing")
        for role in ("", None):
            check(REGIONAL | dict(cloudwatchRoleArn=role), "missing")
        check(REGIONAL | dict(cloudwatchRoleArn=f"arn:aws:iam::{ACCOUNT}:role/path/logs"), "configured")
        for invalid in ({}, None, REGIONAL | dict(Error="denied"), REGIONAL | dict(cloudWatchRoleArn="other"),
                        dict(throttleSettings=dict(rateLimit="10", burstLimit=0)),
                        REGIONAL | dict(cloudwatchRoleArn="arn:aws:iam::123456789012:role/logs"),
                        REGIONAL | dict(cloudwatchRoleArn=" "), REGIONAL | dict(cloudwatchRoleArn={})):
            check(invalid)
        check(REGIONAL, caller=CALLER | dict(Arn="other"))
        check(REGIONAL, TF_VAR_operation="teardown")
        check(REGIONAL, TF_VAR_delivery_group="application")
        check(REGIONAL, TF_VAR_environment="prod")
        check(REGIONAL, TF_VAR_aws_region="us-east-1")
