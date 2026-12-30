"""Exercise native writer steps using private receipts, never a product backend."""
import hashlib
import json
import os
import re
from pathlib import Path
import subprocess
import tempfile

import yaml

ROOT = Path(__file__).resolve().parents[1]


def steps_for(file, job):
    steps = yaml.safe_load((ROOT / f".github/workflows/{file}.yml").read_text())["jobs"][job]["steps"]
    return writer_steps(steps)


def composite(name):
    return yaml.safe_load((ROOT / f".github/actions/{name}/action.yml").read_text())["runs"]["steps"]


def writer_steps(steps):
    """Expand the shared install on its selected path, preserving the actual bindings."""
    result = []
    for step in steps:
        if step.get("uses") != "./.github/actions/foundation-install":
            result.append(step)
            continue
        for part in composite("foundation-install"):
            for section in ("env", "with"):
                for key, value in part.get(section, {}).items():
                    for name, binding in step["with"].items():
                        if value == "${{ inputs." + name + " }}":
                            part[section][key] = binding
            result.append(part)
    return result


class WriterFixture:
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.work = self.base / "direct-bundle"
        self.work.mkdir()
        self.foundation = self.group == "foundation"
        self.root = "foundation" if self.foundation else "stack"
        self.steps = steps_for("deploy-foundation", "foundation") if self.foundation else steps_for("terraform", "plan")
        self.key = f"env/test/terraform.tfstate-{self.group}"
        self.env = dict(PATH=os.environ["PATH"], HOME=str(self.base), CHECKPOINT_DISABLE="1",
                        TF_VAR_delivery_group=self.group, TF_VAR_operation="foundation" if self.foundation else "install",
                        TF_VAR_receipts=str(self.work), TF_VAR_revision="a"*40, TF_VAR_state_key=self.key,
                        TF_VAR_aws_account_id="650251690024", TF_VAR_aws_region="us-east-2",
                        TF_VAR_state_bucket_arn="arn:aws:s3:::acq-sim-tfstate-650251690024-us-east-1-an",
                        RUNNER_TEMP=str(self.base), ROOT_NAME=self.root, GITHUB_OUTPUT=str(self.base / "outputs"),
                        GITHUB_ENV=str(self.base / "env"), GITHUB_STEP_SUMMARY=str(self.base / "summary"))
        self.address = "random_password.origin_verify" if self.foundation else "aws_kms_key.issuer"
        kind, name = self.address.split(".")
        self.resource = dict(mode="managed", type=kind, name=name, instances=[dict(attributes=dict(result="PRIVATE"))])
        self.change = dict(mode="managed", address=self.address, change=dict(actions=["create"]))
        self.plan = dict(complete=True, errored=False, resource_changes=[self.change])
        self.state = dict(version=4, lineage="12345678-abcd-1234-abcd-000000000001", serial=1, resources=[])
        self.write("versioning.json", dict(Status="Enabled"))
        self.write("foundation.tree", "protected")
        self.write("review.tfplan", "saved")
        self.write("plan.size", 7)
        self.write("plan.json", self.plan)
        self.snapshot("before")

    def write(self, name, data):
        (self.work / name).write_text(json.dumps(data))

    def snapshot(self, phase, **changes):
        path = phase + ".raw"
        self.write(path, self.state | changes)
        size = (self.work / path).stat().st_size
        self.write(path+".size", size)
        rows = []
        if phase == "after":
            rows = [self.before | dict(IsLatest=False)]
        version = "v2" if rows else "v1"
        meta = dict(VersionId=version, ETag='"abc"', ContentLength=size, ServerSideEncryption="AES256")
        row = dict(Key=self.key, VersionId=version, ETag=meta["ETag"], Size=size, IsLatest=True)
        if phase == "before":
            self.before = row
        self.write(path+".history", dict(Versions=[row]+rows))
        self.write(path+".meta", meta)
        self.write("head.json", meta)

    def command(self, name, index=0):
        return [s["run"] for s in self.steps if s.get("name") == name][index]

    def run_local(self, script, success=True, **env):
        result = subprocess.run(["bash", "-euo", "pipefail", "-c", script], cwd=self.base,
                                env=self.env | env, capture_output=True, text=True, timeout=25)
        self.assertNotIn("PRIVATE", result.stdout + result.stderr)
        self.assertEqual(result.returncode == 0, success, (script, result.stderr))

    def gate(self, phase, reason=None):
        result = subprocess.run(["terraform", "plan", "-input=false", "-no-color"],
                                cwd=ROOT/"infra/terraform-stack/modules/transition", capture_output=True,
                                env=self.env | dict(TF_VAR_phase=phase), text=True, timeout=25)
        self.assertEqual(result.returncode, int(reason is not None), result.stderr)
        if reason:
            self.assertIn(reason, result.stderr)
        self.assertNotIn("PRIVATE", result.stdout + result.stderr)

    def policy_step(self, name, phase, index=0, reason=None):
        steps = [i for i,s in enumerate(self.steps) if s.get("name") == name]
        step, output = self.steps[steps[index]:steps[index]+2]
        self.assertEqual(step["env"]["TF_VAR_phase"], phase)
        module = "seal" if "seal" in name else "transition"
        for s in (step, output):
            self.assertTrue(s["run"].startswith(f"terraform -chdir=infra/terraform-stack/modules/{module} "))
            result = subprocess.run(["bash","-euo","pipefail","-c",s["run"]],cwd=ROOT,
                                    env=self.env | dict(TF_VAR_phase=phase), capture_output=True, text=True, timeout=25)
            logs = (self.work / (module+".log")).read_text()
            self.assertEqual(result.returncode, int(reason is not None), logs)
            if reason:
                self.assertIn(reason, logs)
                return

    def test_new_existing_and_unchanged(self):
        for action in ["create", "update", "no-op"]:
            with self.subTest(action=action):
                self.snapshot("before", resources=[] if action == "create" else [self.resource])
                self.gate("before")
                self.write("plan.json", self.plan | dict(resource_changes=[self.change | dict(change=dict(actions=[action]))]))
                self.policy_step("Verify transition plan", "plan")
                self.snapshot("current", resources=[] if action == "create" else [self.resource])
                self.gate("current")
                self.snapshot("after", serial=1 if action == "no-op" else 2, resources=[self.resource])
                self.gate("after")

    def test_foreign_and_unsafe_plans(self):
        denied = "Incomplete"
        other = "stack" if self.foundation else "foundation"
        for root in [self.root, other]:
            registry = json.loads((ROOT/f"infra/terraform-stack/envs/{root}/ownership.json").read_text())
            group = "application" if root == "stack" else "foundation"
            changes = [self.change | dict(address=a) for a in registry[group]]
            self.assertTrue(changes)
            if root == self.root:
                self.write("plan.json", self.plan | dict(resource_changes=changes))
                self.gate("plan")
            else:
                for c in changes:
                    with self.subTest(foreign=c["address"]):
                        self.write("plan.json", self.plan | dict(resource_changes=[c]))
                        self.gate("plan", denied)
        for patch in [dict(complete=False), dict(errored=True), dict(resource_changes=None),
                      dict(deferred_changes=[{}]), dict(resource_drift=[self.change]),
                      dict(resource_changes=[self.change]*2)]:
            self.write("plan.json", self.plan | patch)
            self.gate("plan", denied)
        for delta in [dict(previous_address="other"), dict(address="aws_s3_bucket.unknown"),
                      dict(change=dict(actions=["create"], importing=dict(id="PRIVATE"))),
                      dict(mode="data", change=dict(actions=["update"])),
                      *[dict(change=dict(actions=a)) for a in [["delete"],["create","delete"],["delete","create"],["forget"]]]]:
            self.write("plan.json", self.plan | dict(resource_changes=[self.change | delta]))
            self.gate("plan", denied)

    def test_state_drift_lineage_serial_inventory_and_origin(self):
        self.snapshot("current", serial=2)
        self.gate("current", "State or version changed")
        self.snapshot("current")
        self.write("head.json", {})
        self.gate("current", "version history")
        self.snapshot("before", resources=[self.resource])
        for changes in [dict(serial=1), dict(lineage="a"+self.state["lineage"][1:]), dict(resources=[])]:
            self.snapshot("after", **(dict(resources=[self.resource], serial=2) | changes))
            self.gate("after", "Post-apply")
        self.snapshot("after", resources=[self.resource | dict(name="foreign")], serial=2)
        self.gate("after", "foreign managed")
        if self.foundation:
            self.snapshot("after", resources=[self.resource | dict(instances=[dict(attributes=dict(result="CHANGED"))])], serial=2)
            self.gate("after", "Post-apply")

    def test_summary_unique_coherent_and_private(self):
        counts = dict(operation="plan", add=1, change=0, remove=0)
        def line(**kwargs):
            return json.dumps(dict(type="change_summary", changes=counts | kwargs)) + "\n"
        path = self.work/"plan.ui"
        for body in ["", line()*2, line(add=2), line(add="1"), line(add=-1), line(add=1.5),
                     line(operation="apply"), line(remove=1), line(change=1), line()+"invalid"]:
            path.write_text(body)
            self.policy_step("Verify seal summary", "summary", reason="Invalid plan summary")
        path.write_text(json.dumps(dict(type="diagnostic", message="PRIVATE"))+"\n"+line())
        self.policy_step("Verify seal summary", "summary")
        summary = (self.base/"summary").read_text()
        self.assertIn(hashlib.sha256((self.work/"review.tfplan").read_bytes()).hexdigest(), summary)
        self.assertNotIn("PRIVATE", summary)

    def test_seal_detects_changed_inputs_and_plan(self):
        self.policy_step("Verify seal inputs", "inputs")
        (self.work/"bundle").mkdir()
        self.write("bundle/file", "changed")
        self.policy_step("Verify seal inputs", "inputs", 1)
        a,b = (self.base/"outputs").read_text().splitlines()
        self.run_local(self.command("Require identical source, backend, modules and release"), False, EXPECTED=a, ACTUAL=b)
        for name in ("Make plan read only","Seal approved plan","Measure plan","Verify exact plan seal"):
            self.run_local(self.command(name))
        plan = self.work/"review.tfplan"
        self.assertEqual(plan.stat().st_mode & 0o777, 0o400)
        plan.chmod(0o600)
        self.write("review.tfplan","altered")
        self.run_local(self.command("Verify exact plan seal"), False)

    def test_single_apply_including_interruption(self):
        command = self.command("Apply exact saved bytes once and verify TEST")
        self.assertEqual(sum(s.get("run","").startswith("terraform apply ") for s in self.steps), 1)
        self.assertIn("-lock=true", command)
        for rc in [0, 1, 130]:
            self.run_local(self.command("Reserve single apply"))
            self.run_local('terraform() { echo "$*" >> trace; echo PRIVATE; echo PRIVATE >&2; return "$RC"; }\n'
                           + command, rc == 0, RC=str(rc))
            self.run_local(self.command("Reserve single apply"), False)
            trace = (self.base/"trace").read_text().splitlines()
            self.assertEqual(len(trace), 1)
            self.assertTrue(trace[0].endswith(" "+str(self.work/"review.tfplan")))
            (self.work/"apply-started").rmdir()
            (self.base/"trace").unlink()

    def test_cancellation_and_emergency_state(self):
        emergency = self.base/"infra/terraform-stack/envs"/self.root/"errored.tfstate"
        emergency.parent.mkdir(parents=True)
        emergency.write_text("PRIVATE")
        for name in ["Clear session","Require reconciliation for emergency state","Unlock private files",
                     "Remove private bundle, backend metadata and logs","Verify cleanup"]:
            step = next(s for s in self.steps if s.get("name") == name)
            self.assertTrue(step["if"].startswith("always()"))
            if name.startswith("Remove"):
                self.assertIn("steps.checkdir.outputs.identity == steps.directory.outputs.identity",step["if"])
                self.assertEqual(step["run"], 'rm -r -- "$RUNNER_TEMP/direct-bundle"')
            self.run_local(step["run"], not name.startswith("Require"))
        self.assertTrue(emergency.is_file())
        self.assertFalse(self.work.exists())
        self.assertEqual((self.base/"env").read_text().splitlines(),
                         ["AWS_ACCESS_KEY_ID=","AWS_SECRET_ACCESS_KEY=","AWS_SESSION_TOKEN="])

    def test_failure_at_each_external_boundary(self):
        # Only use synthetic CLI functions. Never invoke terraform against a product root.
        commands = []
        for step in self.steps:
            action = step.get("uses","")
            parts = composite(action.split("/")[-1]) if action.startswith("./.github/actions/") else [step]
            for part in parts:
                cmd = part.get("run","")
                if not cmd.startswith(("terraform init ","terraform validate ","terraform plan -refresh",
                                       "terraform show ","terraform apply ","aws ","curl ","gh api ")):
                    continue
                if "continue-on-error" in part:
                    self.assertEqual(action,"./.github/actions/serving")
                    self.assertTrue(cmd.startswith("aws lambda get-policy "))
                    self.assertIn(".err",cmd)
                    rules = (ROOT/"infra/terraform-stack/modules/serving/main.tf").read_text()
                    self.assertIn("local.policies[k] == null && startswith",rules)
                    self.assertIn("(ResourceNotFoundException) when calling the GetPolicy operation:",rules)
                if "if" in part:
                    self.assertNotIn("always()",part["if"])
                # Test shell status and log isolation with literal expansion placeholders.
                commands.append(cmd)
        self.assertGreater(len(commands), 15)
        for cmd in sorted(set(commands)):
            with self.subTest(command=cmd):
                probe = 'probe() { echo PRIVATE; return 19; }; gh() { probe; }; aws() { probe; }; terraform() { probe; }; curl() { probe; }\n'
                variables = {key:"mock" for key in re.findall(r"\$[{]?([A-Z_]+)",cmd) if key not in self.env}
                result = subprocess.run(["bash","-euo","pipefail","-c",probe+cmd+"\ntouch reached"], cwd=self.base,
                                        env=self.env | variables,text=True,capture_output=True)
                self.assertEqual(result.returncode,19,result.stderr)
                self.assertNotIn("PRIVATE",result.stdout+result.stderr)
                self.assertFalse((self.base/"reached").exists())
