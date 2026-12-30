"""Offline validation of the optional, approved Foundation logging setup."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]
MODULE = ROOT / "infra/terraform-stack/modules/gateway-logs"
ACTION = ROOT / ".github/actions/gateway-logs/action.yml"
ACCOUNT = "650251690024"
ROLE = "acq-sim-test-apigateway-logs"
ARN = f"arn:aws:iam::{ACCOUNT}:role/{ROLE}"
POLICY = "arn:aws:iam::aws:policy/service-role/AmazonAPIGatewayPushToCloudWatchLogs"


class GatewayLogs(unittest.TestCase):
    def test_optional_hold_is_before_approval_and_never_enables_setup(self):
        jobs = yaml.safe_load((ROOT / ".github/workflows/deploy-foundation.yml").read_text())["jobs"]
        writer = jobs["foundation"]
        self.assertEqual(writer["if"], (
            "github.repository == 'pazfernando/acquiring-simulator' && github.repository_id == '1464183820' && "
            "github.repository_owner_id == '819418' && github.ref == 'refs/heads/main' && github.ref_protected && "
            "github.run_attempt == 1 && (github.event_name != 'workflow_run' || vars.TEST_HOLD_FOR_GATEWAY_SETUP != 'true')"))
        self.assertIn("HELD FOR MANUAL GATEWAY SETUP", writer["name"])
        self.assertEqual(writer["outputs"]["ready"], "${{ steps.ready.outputs.sha }}")
        self.assertNotIn("TEST_HOLD_FOR_GATEWAY_SETUP", str(writer["steps"]))

    def test_private_backend_preflight(self):
        steps = yaml.safe_load((ROOT / ".github/actions/backend/action.yml").read_text())["runs"]["steps"]
        gate, = [s for s in steps if s.get("id") == "preflight"]
        report = steps[steps.index(gate) + 1]
        self.assertEqual(report["if"], "failure() && steps.preflight.outcome == 'failure'")
        self.assertNotIn("continue-on-error", gate)
        self.assertEqual(report["env"]["TF_VAR_initialization_log"], "${{ runner.temp }}/direct-bundle/target.log")
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        d = tmp / "direct-bundle"
        d.mkdir()
        env = dict(PATH=os.environ["PATH"], CHECKPOINT_DISABLE="1", RUNNER_TEMP=str(tmp),
                   TF_VAR_environment="test", TF_VAR_aws_region="us-east-2", TF_VAR_aws_account_id=ACCOUNT,
                   TF_VAR_aws_role_arn=f"arn:aws:iam::{ACCOUNT}:role/github-oidc",
                   TF_VAR_base_domain="test.acq-sim.cloudio.click", TF_VAR_dns_zone_id="Z04859459S1V8RXNLR90",
                   TF_VAR_state_bucket_arn=f"arn:aws:s3:::acq-sim-tfstate-{ACCOUNT}-us-east-1-an",
                   TF_VAR_state_region="us-east-1", TF_VAR_delivery_group="foundation",
                   TF_VAR_state_key="env/test/terraform.tfstate-foundation")
        settings = dict(throttleSettings=dict(rateLimit=1000, burstLimit=500))
        valid = settings | dict(cloudwatchRoleArn=ARN)
        caller = dict(Account=ACCOUNT, Arn=f"arn:aws:sts::{ACCOUNT}:assumed-role/github-oidc/terraform-test-plan")

        def check(gateway, expected=None, identity=caller):
            (d/"caller.json").write_text(json.dumps(identity))
            (d/"gateway.json").write_text(json.dumps(gateway))
            result = subprocess.run(["bash", "-euc", gate["run"]], env=env, cwd=ROOT, capture_output=True)
            self.assertEqual(result.returncode, int(expected is not None))
            self.assertEqual(result.stdout + result.stderr, b"")
            if expected:
                result = subprocess.run(["bash", "-euc", report["run"]], cwd=ROOT, text=True, capture_output=True,
                                        env=env | dict(TF_VAR_initialization_log=str(d/"target.log")))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(expected, result.stdout)
                for marker in (ACCOUNT, "PRIVATE", "arn:", str(tmp)):
                    self.assertNotIn(marker, result.stdout + result.stderr)

        check(valid)
        for missing in (settings, settings | dict(cloudwatchRoleArn=None), settings | dict(cloudwatchRoleArn="")):
            check(missing, "logging role unset")
        for bad in ({}, settings | dict(cloudwatchRoleArn="arn:aws:iam::000000000000:role/PRIVATE"),
                    settings | dict(Error="PRIVATE"), settings | dict(cloudWatchRoleArn=ARN)):
            check(bad, "role or receipt invalid")
        check(valid, "STS identity rejected", caller | dict(Arn="PRIVATE"))
        check(settings, "cause undetermined", caller | dict(Arn="PRIVATE"))

    def test_only_approved_foundation_can_request_setup(self):
        path = ROOT / ".github/workflows/deploy-foundation.yml"
        workflow = yaml.safe_load(path.read_text())
        option = workflow[True]["workflow_call"]["inputs"]["setup_gateway_logs"]
        entry = yaml.safe_load((path.parent/"deploy-product.yml").read_text())
        manual = entry[True]["workflow_dispatch"]["inputs"]["setup_gateway_logs"]
        self.assertEqual(manual["type"], "boolean")
        self.assertIs(manual["default"], False)
        self.assertEqual(entry["jobs"]["infrastructure"]["with"]["setup_gateway_logs"],
                         "${{ github.event_name == 'workflow_dispatch' && inputs.setup_gateway_logs }}")
        self.assertEqual(option["type"], "boolean")
        self.assertIs(option["default"], False)
        job = workflow["jobs"]["foundation"]
        self.assertEqual(job["environment"], "test")
        self.assertEqual(job["needs"], "admission")
        steps = job["steps"]
        actions = [s.get("uses", "") for s in steps]
        action = "./.github/actions/gateway-logs"
        self.assertEqual(actions.count(action), 1)
        i = actions.index(action)
        self.assertEqual(steps[i]["if"], "inputs.setup_gateway_logs == true")
        self.assertNotIn("continue-on-error", steps[i])
        self.assertIn("aws-actions/configure-aws-credentials@", actions[i-1])
        self.assertEqual(actions[i+1], "./.github/actions/backend")
        self.assertLess(actions.index("./.github/actions/authority"), i)
        for name in ("teardown", "terraform", "deploy-product", "test-admission"):
            self.assertNotIn(action, (path.parent / (name+".yml")).read_text())
        setup = yaml.safe_load(ACTION.read_text())["runs"]["steps"]
        for step in setup:
            self.assertNotIn("continue-on-error", step)
            self.assertNotIn("if", step)
            self.assertNotIn("\n", step["run"])
        commands = [s["run"] for s in setup]
        self.assertEqual([s.split()[2] for s in commands if s.startswith("aws ")], [
            "get-caller-identity", "get-account", "create-role", "wait", "get-role",
            "attach-role-policy", "list-attached-role-policies", "get-role", "get-account",
            "update-account", "get-account"])
        for command in commands:
            if command.startswith("aws iam "):
                self.assertIn("--role-name " + ROLE, command)
            if command.startswith("aws apigateway "):
                self.assertIn("--region us-east-2", command)
        self.assertTrue(any("attach-role-policy" in c and POLICY in c for c in commands))
        self.assertTrue(any("update-account" in c and "value="+ARN in c for c in commands))
        self.assertEqual([s["env"]["TF_VAR_phase"] for s in setup if s["run"].startswith("terraform ")],
                         ["create", "attach", "bind", "verify"])
        for i, op in enumerate(("create-role", "attach-role-policy", "update-account")):
            j = next(k for k,c in enumerate(commands) if " "+op+" " in c)
            self.assertEqual(setup[j-1]["env"]["TF_VAR_phase"], ("create","attach","bind")[i])

    def test_real_policy_with_synthetic_aws_responses(self):
        d = Path(self.enterContext(tempfile.TemporaryDirectory()))
        env = dict(PATH=os.environ["PATH"], HOME=str(d), CHECKPOINT_DISABLE="1",
                   TF_VAR_receipts=str(d), TF_VAR_aws_account_id=ACCOUNT,
                   TF_VAR_aws_region="us-east-2", TF_VAR_delivery_group="foundation",
                   TF_VAR_operation="foundation", TF_VAR_environment="test")
        caller = dict(Account=ACCOUNT, Arn=f"arn:aws:sts::{ACCOUNT}:assumed-role/github-oidc/terraform-test-plan")
        settings = dict(throttleSettings=dict(rateLimit=1000, burstLimit=500))
        trust = dict(Version="2012-10-17", Statement=[dict(
            Effect="Allow", Action="sts:AssumeRole", Principal=dict(Service="apigateway.amazonaws.com"))])
        self.assertEqual(json.loads((MODULE/"trust.json").read_text()), trust)
        role = dict(Arn=ARN, RoleName=ROLE, RoleId="unique-id", AssumeRolePolicyDocument=trust)
        attached = dict(AttachedPolicies=[dict(PolicyArn=POLICY)])
        base = dict(caller=caller, created=dict(Role=role), current=dict(Role=role), attached=attached)

        def check(phase, ok=True, override=None, **fault):
            gateway = settings | (dict(cloudwatchRoleArn=ARN) if phase=="verify" else {})
            for key, value in (base | dict(gateway=gateway) | fault).items():
                (d/("logging-"+key+".json")).write_text(json.dumps(value))
            result = subprocess.run(["terraform","plan","-input=false","-no-color"], cwd=MODULE,
                                    env=env | dict(TF_VAR_phase=phase) | (override or {}),
                                    capture_output=True, text=True, timeout=25)
            self.assertEqual(result.returncode, 0 if ok else 1, result.stderr)
            if not ok:
                self.assertIn("Regional logging", result.stderr)
        for phase in ("create", "attach", "bind", "verify"):
            check(phase)
        for key,value in [("aws_region","us-east-1"),("operation","teardown"),
                          ("delivery_group","application"),("environment","prod")]:
            check("create",False,override={"TF_VAR_"+key:value})
        check("create",False,caller=caller | dict(Arn="other"))
        check("create",False,gateway={})
        for phase in ("create","bind"):
            check(phase,False,gateway=settings | dict(cloudwatchRoleArn=ARN))
            check(phase,False,gateway=settings | dict(cloudWatchRoleArn="foreign"))
        for change in [dict(RoleId="replaced"),dict(Arn="other"),dict(AssumeRolePolicyDocument={})]:
            check("attach",False,current=dict(Role=role | change))
        check("bind",False,attached=dict(AttachedPolicies=[]))
        check("bind",False,attached=dict(AttachedPolicies=attached["AttachedPolicies"]*2))
        check("verify",False,gateway=settings | dict(cloudwatchRoleArn="other"))
