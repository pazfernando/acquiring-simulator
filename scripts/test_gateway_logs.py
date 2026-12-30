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
    def test_automatic_probe_and_separate_approval(self):
        workflows = ROOT / ".github/workflows"
        flow = yaml.safe_load((workflows / "deploy-foundation.yml").read_text())
        self.assertNotIn("inputs", flow[True]["workflow_call"])
        for name in ("deploy-product", "deploy-environment", "deploy-foundation"):
            source = (workflows / (name + ".yml")).read_text()
            self.assertNotIn("TEST_HOLD_FOR_GATEWAY_SETUP", source)
            self.assertNotIn("setup_gateway_logs", source)
        first = flow["jobs"]["foundation"]
        self.assertEqual(first["needs"], "admission")
        self.assertEqual(first["if"], (
            "github.repository == 'pazfernando/acquiring-simulator' && github.repository_id == '1464183820' && "
            "github.repository_owner_id == '819418' && github.ref == 'refs/heads/main' && github.ref_protected && "
            "github.run_attempt == 1 && needs.admission.outputs.main == github.sha"))
        self.assertEqual(first["outputs"]["logging"], "${{ steps.probe.outputs.status }}")
        calls = [s.get("uses", "") for s in first["steps"]]
        self.assertNotIn("./.github/actions/gateway-logs", calls)
        probe = calls.index("./.github/actions/gateway-probe")
        self.assertIn("aws-actions/configure-aws-credentials@", calls[probe-1])
        self.assertEqual(first["steps"][probe]["id"], "probe")
        self.assertNotIn("if", first["steps"][probe])
        install = calls.index("./.github/actions/foundation-install")
        self.assertLess(probe, install)
        self.assertEqual(first["steps"][install]["if"], "steps.probe.outputs.status == 'configured'")
        self.assertNotIn("./.github/actions/backend", calls)
        setup = flow["jobs"]["setup"]
        self.assertEqual(setup["needs"], ["admission", "foundation"])
        self.assertEqual(setup["if"], (
            "needs.foundation.result == 'success' && needs.foundation.outputs.logging == 'missing' && "
            "needs.foundation.outputs.ready == '' && needs.admission.outputs.main == github.sha && github.run_attempt == 1"))
        self.assertIn("CREATE SHARED API GATEWAY LOG ROLE IN us-east-2", setup["name"])
        self.assertEqual(setup["env"], first["env"])
        self.assertEqual(setup["permissions"], first["permissions"])
        self.assertEqual(setup["steps"][0]["run"], 'echo "TF_VAR_gateway_setup=true" >> "$GITHUB_ENV"')
        for job in (first, setup):
            self.assertEqual(job["environment"], "test")
            self.assertEqual(job["outputs"]["ready"], "${{ steps.ready.outputs.sha }}")
            steps = job["steps"]
            ready, = [s for s in steps if s.get("id") == "ready"]
            self.assertEqual(ready["if"], "success() && steps.install.outcome == 'success'")
            self.assertLess(next(i for i,s in enumerate(steps) if s.get("name") == "Verify cleanup"),
                            steps.index(ready))
            install, = [s for s in steps if s.get("uses") == "./.github/actions/foundation-install"]
            self.assertEqual(install["id"], "install")
            self.assertEqual(install["with"]["digest"], "${{ steps.source.outputs.digest }}")
            self.assertNotIn("continue-on-error", install)
        outputs = flow[True]["workflow_call"]["outputs"]
        self.assertEqual(outputs["ready"]["value"], "${{ jobs.foundation.outputs.ready || jobs.setup.outputs.ready }}")
        self.assertEqual(outputs["gateway_setup"]["value"], "${{ jobs.setup.outputs.ready != '' }}")
        app = yaml.safe_load((workflows / "deploy-environment.yml").read_text())["jobs"]["application"]
        self.assertEqual(app["with"]["gateway_setup"],
                         "${{ inputs.foundation && needs.foundation.outputs.gateway_setup == 'true' }}")
        product = yaml.safe_load((workflows / "terraform.yml").read_text())["jobs"]["plan"]
        self.assertEqual(product["env"]["TF_VAR_gateway_setup"], "${{ inputs.gateway_setup }}")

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
        job = workflow["jobs"]["setup"]
        self.assertEqual(job["environment"], "test")
        self.assertEqual(job["needs"], ["admission", "foundation"])
        steps = job["steps"]
        actions = [s.get("uses", "") for s in steps]
        action = "./.github/actions/gateway-logs"
        self.assertEqual(actions.count(action), 1)
        i = actions.index(action)
        self.assertNotIn("if", steps[i])
        self.assertNotIn("continue-on-error", steps[i])
        self.assertIn("aws-actions/configure-aws-credentials@", actions[i-1])
        self.assertEqual(actions[i+1], "./.github/actions/foundation-install")
        self.assertNotIn("if", steps[i+1])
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
