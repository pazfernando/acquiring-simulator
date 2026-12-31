"""Exercise the active TEST jobs with synthetic external boundaries. No AWS or backend."""
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest
from native_workflow_fixture import WriterFixture, composite, steps_for

import yaml

from terraform_test_plan import valid_state_key


ROOT = Path(__file__).resolve().parents[1]
STACK = Path("infra/terraform-stack/envs/stack")
ISSUER_CURVE = "ECC_NIST_EDWARDS25519"


class ApplicationJob(WriterFixture, unittest.TestCase):
    group = "application"

    def test_probe_summary_never_prints_response_data(self):
        source = (ROOT/"infra/terraform-stack/modules/serving/verification.tf").read_text()
        summary = source.split("# Separate from the pass/fail gate.", 1)[1].split('output "verified_serving"', 1)[0]
        (self.base/"summary.tf").write_text('variable "phase" { default = "after" }\n'
            'locals { d = path.root }\n' + summary[summary.index("locals {"):])
        for status, error, expected in [
                ("503","ACL_HTTP_500","503 ACL_HTTP_500"),
                ("503","PROCESSOR_TRANSPORT","503 PROCESSOR_TRANSPORT"),
                ("503","ACL_HTTP_500\\nPRIVATE","503"),
                ("PRIVATE","untrusted","UNKNOWN")]:
            (self.base/"version.status").write_text(status)
            (self.base/"version").write_text(json.dumps(dict(error=error, secret="PRIVATE")))
            result = subprocess.run(["terraform","apply","-auto-approve","-no-color"], cwd=self.base,
                                    env=self.env, capture_output=True, text=True, check=True)
            self.assertNotIn("PRIVATE", result.stdout + result.stderr)
            value = json.loads((self.base/"terraform.tfstate").read_text())["outputs"]["probe_summary"]["value"]
            self.assertEqual("TEST integration: GET /version HTTP " + expected, value.strip())

    def test_serving_issuer_key_and_lambda_version_are_distinct(self):
        # Evaluate the real output expression with synthetic, provider-free inputs.
        source = (ROOT/"infra/terraform-stack/modules/serving/main.tf").read_text()
        backends = re.search(r"(?m)^  backends\s*= (.+)$", source)[1]
        fields = re.search(r'output "fields" \{\s+value\s*= (.+)', source)[1]
        arn = "arn:aws:kms:us-east-2:650251690024:key/11111111-2222-4333-8444-555555555555"
        (self.base/"lookup.tf").write_text(f"""
locals {{
  backends = {backends}
  issuer = {{ arn = "{arn}" }}
  funcs = {{ for n in local.backends : n => {{ version = n == "issuer" ? "17" : "2" }} }}
  methods = {{ acl = "abc", processor = "xyz" }}
}}
""")
        result = subprocess.run(["terraform", "console"], input=f"jsonencode({fields})\n",
                                cwd=self.base, env=self.env, capture_output=True, text=True, check=True)
        lines = json.loads(json.loads(result.stdout)).splitlines()
        outputs = dict(line.split("=", 1) for line in lines)
        self.assertEqual(len(outputs), len(lines), "duplicate GitHub output")
        steps = composite("serving")
        kms = [s for s in steps if s.get("run", "").startswith("aws kms ")]
        versions = [s for s in steps if "issuer-version" in s.get("run", "") and "VERSION" in s.get("env", {})]
        self.assertEqual((len(kms), len(versions)), (4, 2))
        for step, name, expected in [(s, "ISSUER", arn) for s in kms] + [(s, "VERSION", "17") for s in versions]:
            key = re.fullmatch(r"\$\{\{ steps\.ids\.outputs\.(\w+) \}\}", step["env"][name])[1]
            self.assertEqual(outputs[key], expected)
            self.assertIn(f'"${name}"', step["run"])

    def test_partial_issuer_teardown(self):
        # Only an Application destroy may consume this partial first-create state.
        key_id = "11111111-2222-4333-8444-555555555555"
        arn = f"arn:aws:kms:us-east-2:650251690024:key/{key_id}"
        instance = dict(attributes=dict(id=key_id), status="tainted")
        key = dict(self.resource, instances=[instance])
        self.snapshot("before", resources=[key])
        invalid = "Invalid or foreign managed inventory"
        self.gate("before", invalid)
        self.env["TF_VAR_operation"] = "teardown"
        self.gate("before", "confirmed TEST Application")
        self.env["TF_VAR_teardown_confirmation"] = "DELETE test application ALL DATA NO NEW BACKUPS"
        self.gate("before")
        for bad in [dict(deposed="old"), dict(status="unknown"), dict(index_key=0)]:
            self.snapshot("before", resources=[dict(key, instances=[instance | bad])])
            self.gate("before", invalid)
        self.snapshot("before", resources=[key, dict(key, type="aws_lambda_function", name="backend")])
        self.gate("before", invalid)
        self.snapshot("before", resources=[key])
        self.snapshot("current", resources=[key])
        self.gate("current")
        self.gate("plan", "Issuer identity")

        metadata = dict(KeyId=key_id, Arn=arn, KeyManager="CUSTOMER", KeyState="Enabled", MultiRegion=False,
                        Description="TEST Operation A issuer decisions", Origin="AWS_KMS", KeyUsage="SIGN_VERIFY",
                        KeySpec=ISSUER_CURVE)
        permissions = [dict(Effect="Allow", Resource="*", Principal=dict(AWS="arn:aws:iam::650251690024:role/github-oidc"),
                            Action="kms:"+action) for action in ["GetKeyRotationStatus", "ScheduleKeyDeletion"]]
        def receipts(phase, meta=metadata, grants=None, policy=permissions):
            self.write(f"issuer-{phase}.json", dict(KeyMetadata=meta))
            self.write(f"grants-{phase}.json", dict(Grants=[] if grants is None else grants))
            self.write(f"policy-{phase}.json", dict(Policy=json.dumps(dict(Statement=policy))))

        # Exercise the registered shell commands, not a mock of the HCL policy.
        steps = composite("snapshot")
        start = next(i for i,s in enumerate(steps) if s.get("id") == "snapshot")
        checks = steps[start+1:start+6]
        self.assertEqual([s["run"].split()[2] for s in checks[1:4]],
                         ["describe-key", "list-grants", "get-key-policy"])
        for step in checks:
            self.assertEqual(step["if"], "steps.snapshot.outputs.check_issuer == 'true'")
            self.assertNotIn("continue-on-error", step)
        for phase in ("before", "current"):
            receipts(phase)
            for suffix in ("issuer", "grants", "policy"):
                (self.work/f"{suffix}-{phase}.json").rename(self.work/suffix)
            for step in steps[start-1:start+6]:
                mock = """aws() {
                    test "$1" = kms && [[ "$*" == *"--cli-input-json file://$RUNNER_TEMP/direct-bundle/issuer-request.json"* ]] || return 9
                    case "$2" in
                        describe-key) cat "$RUNNER_TEMP/direct-bundle/issuer";;
                        list-grants) cat "$RUNNER_TEMP/direct-bundle/grants";;
                        get-key-policy) cat "$RUNNER_TEMP/direct-bundle/policy";;
                        *) return 9;;
                    esac
                }
                """
                env = self.env | dict(PHASE=phase, TF_VAR_phase=phase,
                                      TF_VAR_verify_issuer=step.get("env", {}).get("TF_VAR_verify_issuer", "false"))
                result = subprocess.run(["bash", "-euo", "pipefail", "-c", mock + step["run"]],
                                        cwd=ROOT, env=env, capture_output=True, text=True, timeout=20)
                self.assertEqual(result.returncode, 0, step["name"])
                self.assertNotIn(key_id, result.stdout + result.stderr)
            self.assertEqual(json.loads((self.work/"issuer-request.json").read_text()), dict(KeyId=arn))
            self.assertIn("check_issuer=true", (self.base/"outputs").read_text())

        change = dict(self.change, change=dict(actions=["delete"], before=dict(id=key_id, arn=arn)))
        self.write("plan.json", dict(self.plan, resource_changes=[change]))
        self.gate("plan")
        for patch in [dict(actions=["no-op"]), dict(actions=["delete","create"]),
                      dict(before=dict(id=key_id, arn="different"))]:
            self.write("plan.json", dict(self.plan, resource_changes=[dict(change, change=change["change"] | patch)]))
            self.gate("plan", "exact refreshed TEST issuer")
        self.env["TF_VAR_verify_issuer"] = "true"
        for bad in [dict(meta=metadata | dict(KeyId="different")), dict(meta=metadata | dict(KeyState="PendingDeletion")),
                    dict(grants=[{}]), dict(grants={}), dict(policy=permissions[:1]), dict(policy=permissions[1:]),
                    dict(policy=[permissions[0], permissions[1] | dict(Principal=dict(AWS="*"))])]:
            receipts("current", **bad)
            self.gate("current", "Issuer identity")

    @unittest.skipUnless(shutil.which("terraform"), "offline Terraform unavailable")
    def test_real_missing_module_and_required_input(self):
        # Only a local scratch root. No downloaded providers, backend or cloud.
        source = self.base / "main.tf"
        source.write_text('module "PRIVATE" { source = "./PRIVATE" }\n')
        result = self.offline("init", "-backend=false", "-input=false", "-no-color")
        self.assertEqual(result.returncode, 1)
        self.assertIn("Unreadable module directory", result.stderr)
        source.write_text('variable "PRIVATE" {}\n')
        result = self.offline("plan", "-input=false", "-json")
        self.assertEqual(result.returncode, 1)
        errors = [json.loads(line) for line in result.stdout.splitlines() if json.loads(line).get("@level") == "error"]
        self.assertEqual(len(errors), 1)
        self.assertIn('> "$RUNNER_TEMP/direct-bundle/plan.ui"', self.command("Create one locked plan"))

    def offline(self, *args):
        return subprocess.run(["terraform", *args], cwd=self.base, capture_output=True, text=True,
                              env=dict(PATH=os.environ["PATH"], HOME=str(self.base), CHECKPOINT_DISABLE="1"),
                              timeout=30)

    @unittest.skipUnless(shutil.which("terraform"), "offline Terraform unavailable")
    def test_real_offline_json_and_saved_bytes(self):
        source = self.base / "main.tf"
        source.write_text('variable "enabled" { default = false }\noutput "example" {\n'
                          '  value = "PRIVATE"\n  precondition {\n    condition = var.enabled\n'
                          '    error_message = "::error::PRIVATE"\n  }\n}\n')
        result = self.offline("plan", "-json", "-input=false")
        self.assertEqual(result.returncode, 1)
        errors = [json.loads(line) for line in result.stdout.splitlines() if json.loads(line).get("@level") == "error"]
        self.assertEqual(len(errors), 1)
        self.assertIn('> "$RUNNER_TEMP/direct-bundle/plan.ui"', self.command("Create one locked plan"))
        source.write_text('output "example" { value = "PRIVATE" }\n')
        for rc in (2, 0):
            result = self.offline("plan", "-json", "-input=false", "-detailed-exitcode", "-out=review.tfplan")
            self.assertEqual(result.returncode, rc, result.stderr)
            path = self.base / "review.tfplan"
            digest = sha256(path.read_bytes()).hexdigest()
            self.assertEqual(self.offline("apply", "-json", "-input=false", "review.tfplan").returncode, 0)
            self.assertEqual(sha256(path.read_bytes()).hexdigest(), digest)

    @unittest.skipUnless(shutil.which("terraform"), "offline Terraform unavailable")
    def test_generated_identity_lock_key_boundaries(self):
        variables = (ROOT / "infra/terraform-stack/modules/identity/variables.tf").read_text()
        block = re.search(r'^variable "state_key" \{.*?^\}', variables, re.M | re.S)[0]
        self.assertNotRegex(block, r"\.test-release|reservation")
        (self.base / "main.tf").write_text(block + '\noutput "size" { value = length(var.state_key) }\n')
        cases = {"test/" + "a" * (n-13) + ".tfstate": n <= 1017 for n in (1011, 1012, 1017, 1018)}
        cases.update({"test/key.test-release": True, "test/key.tflock": False,
                      "test/../key": False, "test/./key": False, "test/*": False})
        for key, valid in cases.items():
            with self.subTest(key=key):
                self.assertEqual(valid_state_key(key), valid)
                result = subprocess.run(["terraform", "plan", "-input=false", "-no-color", "-var", f"state_key={key}"],
                                        cwd=self.base, env={"PATH": os.environ["PATH"], "CHECKPOINT_DISABLE": "1"},
                                        capture_output=True, text=True, timeout=20)
                self.assertEqual(result.returncode, 0 if valid else 1, result.stderr)
                if not valid:
                    self.assertIn("Invalid value for variable", result.stderr)


class DeliveryReceipts(unittest.TestCase):
    """Native TEST gates: step routing with doubles, HCL with offline Terraform."""
    issuer = "https://auth.test.acq-sim.cloudio.click/realms/acq-test"
    sha = "a" * 40

    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.work = self.base / "direct-bundle"
        self.work.mkdir()
        self.jobs = {}
        for path, job in [("deploy-foundation", "foundation"), ("terraform", "plan"), ("teardown", "remove")]:
            self.jobs[job] = []
            for step in steps_for(path, job):
                action = step.get("uses","").split("/")[-1]
                if action == "authority" or (job == "plan" and action == "release"):
                    self.assertNotIn("if",step)
                    self.jobs[job].extend(composite(action))
                else:
                    self.jobs[job].append(step)

    @staticmethod
    def receipt(step):
        cmd = step.get("run","")
        match = re.search(r"/live-(reviews|policy|artifact|ci|main)\.json", cmd)
        if match:
            return match[1]
        match = re.search(r"/(discovery|jwks)\.status", cmd)
        if match:
            return match[1]
        match = re.search(r'-var="(review|release|oidc)_dir=', cmd)
        return match[1] if match else ""

    def test_private_apply_diagnostics(self):
        # Execute the actual workflow command. No provider, credentials or backend.
        for job, steps in self.jobs.items():
            report, = [s for s in steps if s.get("name") == "Report safe Terraform APPLY diagnostics"]
            apply, = [s for s in steps if s.get("id") == "apply_saved"]
            self.assertTrue(apply["run"].startswith("terraform apply -json "))
            self.assertNotIn("continue-on-error", apply)
            self.assertIn("steps.apply_saved.outcome == 'failure'", report["if"])
            self.assertLess(steps.index(apply), steps.index(report))
            self.assertLess(steps.index(report), next(i for i,s in enumerate(steps) if s.get("name") == "Remove private bundle, backend metadata and logs"))
            self.assertEqual(report["env"], dict(AWS_ACCESS_KEY_ID="", AWS_SECRET_ACCESS_KEY="", AWS_SESSION_TOKEN=""))
            group = "foundation" if job == "foundation" else "application"
            address = "random_password.origin_verify" if group == "foundation" else "aws_lambda_function.backend"
            def event(resource, text, severity="error"):
                return json.dumps(dict(type="diagnostic", diagnostic=dict(
                    severity=severity, address=resource, summary=text, detail="PRIVATE\n::error::PRIVATE"))) + "\n"
            denied = event(address+'["PRIVATE"]', "AccessDenied: PRIVATE")
            (self.work / "apply.err").write_text("PRIVATE")
            for body, required in [
                (event("PRIVATE","ConflictException","warning")+denied, [address,"access denied","= false"]),
                (denied+'{"PRIVATE":', [address,"access denied","= true"]),
                (event("PRIVATE","arbitrary PRIVATE"), ["undetermined","withheld"]),
                (event("PRIVATE","AccessDenied and ConflictException"), ["undetermined","withheld"]),
                ("", ["= true", "Possible partial writes"]),
                (denied*10, ["= 10", address]),
            ]:
                with self.subTest(job=job, expected=required):
                    (self.work / "apply.ui").write_text(body)
                    result = subprocess.run(["bash","-euo","pipefail","-c",report["run"]], cwd=ROOT, text=True,
                        capture_output=True, timeout=20, env=dict(PATH=os.environ["PATH"],HOME=str(self.base),
                        RUNNER_TEMP=str(self.base), CHECKPOINT_DISABLE="1",TF_VAR_delivery_group=group))
                    self.assertEqual(result.returncode, 0)
                    self.assertNotIn("PRIVATE", result.stdout + result.stderr)
                    for item in required:
                        self.assertIn(item, result.stdout)
                    self.assertLessEqual(result.stdout.count(address), 8)

    def test_mandatory_receipts_in_each_job(self):
        for job, steps in self.jobs.items():
            names = [s.get("name","") for s in steps]
            assume = next(i for i,s in enumerate(steps) if "aws-actions/configure-aws-credentials@" in s.get("uses",""))
            plan = next(i for i,s in enumerate(steps) if s.get("run","").startswith("terraform plan -") and "-refresh=true" in s["run"])
            apply = next(i for i,s in enumerate(steps) if s.get("run","").startswith("terraform apply "))
            keys = [self.receipt(s) for s in steps]
            for kind,inputs in {"review":["reviews","policy"], "release":["artifact","ci","main"],
                                "oidc":["discovery","jwks"]}.items():
                gates = [i for i,key in enumerate(keys) if key == kind]
                expected = dict(review=2, release=2 if job=="plan" else 0,
                                oidc={"plan":3, "foundation":1, "remove":0}[job])
                self.assertEqual(len(gates), expected[kind], (job,kind))
                for n,i in enumerate(gates):
                    first_release = kind == "release" and n == 0
                    if first_release:
                        self.assertEqual(names[i-1],"Verify selection")
                        self.assertEqual(keys[i-4:i-1],["ci","artifact","main"])
                        self.assertIn('test -n "$BOUND"', steps[names.index("Bind Application release")]["run"])
                    else:
                        self.assertEqual(keys[i-len(inputs):i], inputs)
                    self.assertIn(f'-var="{kind}_dir=$RUNNER_TEMP/direct-bundle"', steps[i]["run"])
                    for step in steps[i-len(inputs)-int(first_release):i+1]:
                        if first_release:
                            condition = "steps.scope.outputs.selected == 'true'"
                            if step == steps[i]:
                                condition += " && env.OPERATION == 'install'"
                            self.assertEqual(step["if"],condition)
                        else:
                            self.assertNotIn("if",step)
                        self.assertNotIn("continue-on-error",step)
                        self.assertNotIn("\n",step["run"])
                    if n == 2 or (job=="foundation" and kind=="oidc"):
                        self.assertTrue(apply < i < names.index("Clear session"))
                    elif n == 0:
                        self.assertLess(i,assume)
                    else:
                        self.assertTrue(plan < i < apply)
        foundation = (ROOT / "infra/terraform-stack/envs/foundation/main.tf").read_text()
        self.assertNotIn('provisioner "local-exec"', foundation)
        app = (ROOT / STACK / "main.tf").read_text()
        self.assertIn('oidc_dir         = var.teardown_confirmation == "" ? var.delivery_dir : null', app)
        self.assertIn("module.target.verified_receipts == true", app)

    def test_only_get_and_pinned_https(self):
        import shlex
        for steps in self.jobs.values():
            for step in steps:
                cmd = step.get("run", "")
                if self.receipt(step) not in ("reviews","policy","artifact","ci","main","discovery","jwks"):
                    continue
                args = shlex.split(cmd)
                key = self.receipt(step)
                if key in ("discovery", "jwks"):
                    self.assertEqual(args[:4], ["curl", "-q", "--silent", "--fail"])
                    self.assertNotIn("GH_TOKEN", step.get("env", {}))
                    self.assertNotIn("--location", args)
                    self.assertNotIn("--insecure", args)
                    self.assertEqual(args[args.index("--proto")+1], "=https")
                    self.assertEqual(args[args.index("--max-redirs")+1], "0")
                    suffix = "/.well-known/openid-configuration" if key == "discovery" else "/protocol/openid-connect/certs"
                    self.assertEqual([a for a in args if "://" in a], [self.issuer + suffix])
                    self.assertEqual(args[args.index("--output")+1], "$RUNNER_TEMP/direct-bundle/" + key + ".json")
                    self.assertEqual(args[args.index("--write-out")+1], "%{response_code}")
                    self.assertEqual(args[-2], "$RUNNER_TEMP/direct-bundle/" + key + ".status")
                else:
                    self.assertEqual(args[:4], ["gh", "api", "--method", "GET"])
                    self.assertEqual(args[4], "repos/$GITHUB_REPOSITORY/" + {
                        "reviews": "actions/runs/$GITHUB_RUN_ID/approvals", "policy": "environments/test",
                        "artifact": "actions/artifacts/$ARTIFACT", "main": "branches/main",
                        "ci": "actions/workflows/ci.yml/runs?branch=main&event=push&head_sha=$GITHUB_SHA"}[key])
                    self.assertEqual(args[5:], [">", "$RUNNER_TEMP/direct-bundle/live-" + key + ".json", "2>/dev/null"])

    def test_each_failed_read_or_gate_blocks_next_boundary(self):
        # Execute the actual commands, not a reimplementation of HCL.
        for job, steps in self.jobs.items():
            for kind in ("release", "review", "oidc"):
                inputs = dict(review=["reviews","policy"], release=["artifact","ci","main"], oidc=["discovery","jwks"])
                selected = [s["run"] for s in steps if self.receipt(s) in inputs[kind]+[kind]]
                if not selected:
                    continue
                env = dict(PATH=os.defpath, RUNNER_TEMP=str(self.base), GITHUB_SHA=self.sha,
                           ARTIFACT="42", GITHUB_EVENT_PATH="fixture", GITHUB_RUN_ID="17",
                           GITHUB_REPOSITORY="example/test", TRACE=str(self.base / "trace"))
                script = r'''
n=0
probe() { n=$((n+1)); echo "$n" >> "$TRACE"; echo PRIVATE; [[ "$n" != "$FAIL" ]]; }
gh() { probe; }
curl() { probe; }
terraform() { probe; }
''' + "\n".join(selected) + '\necho next >> "$TRACE"'
                for fault in range(len(selected)+1):
                    with self.subTest(job=job, kind=kind, fault=fault):
                        trace = self.base / "trace"
                        trace.write_text("")
                        r = subprocess.run(["bash", "-euo", "pipefail", "-c", script], cwd=self.base,
                                           env=env | dict(FAIL=str(fault)), text=True, capture_output=True)
                        self.assertNotIn("PRIVATE", r.stdout + r.stderr)
                        self.assertEqual(r.returncode, int(bool(fault)))
                        self.assertEqual(trace.read_text().splitlines(),
                                         [str(i+1) for i in range(fault or len(selected))] + ([] if fault else ["next"]))

    @unittest.skipUnless(shutil.which("terraform"), "offline Terraform unavailable")
    def test_real_provider_free_evidence(self):
        # Standalone settings root only. No credentials, provider, backend or product plan.
        root = self.base / "target"
        root.mkdir()
        shutil.copy(ROOT / "infra/terraform-stack/modules/target/main.tf", root)
        env = dict(PATH=os.environ["PATH"], HOME=str(self.base), CHECKPOINT_DISABLE="1",
                   TF_VAR_environment="test", TF_VAR_aws_account_id="650251690024",
                   TF_VAR_aws_role_arn="arn:aws:iam::650251690024:role/github-oidc",
                   TF_VAR_state_bucket_arn="arn:aws:s3:::acq-sim-tfstate-650251690024-us-east-1-an",
                   TF_VAR_delivery_group="application", TF_VAR_state_region="us-east-1",
                   TF_VAR_state_key="env/test/terraform.tfstate-application", TF_VAR_aws_region="us-east-2",
                   TF_VAR_base_domain="test.acq-sim.cloudio.click", TF_VAR_dns_zone_id="Z04859459S1V8RXNLR90",
                   TF_VAR_reviewed_event=str(self.work / "event"), TF_VAR_reviewed_sha=self.sha)
        user = dict(type="User", id=7, login="reviewer")
        initiator = dict(type="User", id=8, login="starter")
        rules = dict(type="required_reviewers", prevent_self_review=False, reviewers=[dict(type="User", reviewer=user)])
        policy = dict(id=12, name="test", can_admins_bypass=False, protection_rules=[rules],
                      deployment_branch_policy=dict(custom_branch_policies=True))
        review = dict(state="approved", user=user, environments=[dict(id=12, name="test")])
        key = dict(kid="PRIVATE", use="sig", alg="RS256", kty="RSA", n="a"*342, e="AQAB")
        discovery = dict(issuer=self.issuer, jwks_uri=self.issuer+"/protocol/openid-connect/certs")
        repo = dict(id=1464183820)
        run = dict(id=33, workflow_id=11, run_attempt=2, path=".github/workflows/ci.yml", event="push",
                   repository=repo, head_repository=repo, head_branch="main", head_sha=self.sha,
                   status="completed", conclusion="success")
        artifact = dict(id=42, name=f"bundle-{self.sha}-33", expired=False, expires_at="2099-01-01T00:00:00Z",
                        workflow_run=run, digest="sha256:"+sha256(b"original").hexdigest())
        base = {"discovery.json": discovery, "jwks.json": dict(keys=[key | dict(use="enc"), key]),
                "discovery.status": "200", "jwks.status": "200", "reviews": [review],
                "live-reviews.json": [review], "environment": policy, "live-policy.json": policy,
                "ci-workflow.json": {"id": 11}, "event": dict(sender=initiator, workflow_run=run),
                "live-main.json": dict(protected=True, commit=dict(sha=self.sha)),
                "live-artifact.json": artifact, "item": artifact, "release.zip": "original",
                "live-ci.json": dict(total_count=1, workflow_runs=[run])}

        def check(kind, reason=None, **changes):
            for name, value in (base | changes).items():
                (self.work / name).write_text(value if isinstance(value, str) else json.dumps(value))
            result = subprocess.run(["terraform", "plan", "-input=false", "-no-color",
                                     f"-var={kind}_dir={self.work}"], cwd=root, env=env,
                                    text=True, capture_output=True, timeout=30)
            self.assertNotIn("PRIVATE", result.stdout + result.stderr)
            self.assertEqual(result.returncode, int(reason is not None), result.stderr)
            self.assertIn(reason or "verified_receipts", result.stderr if reason else result.stdout)

        for kind in ("review", "release", "oidc"):
            check(kind)
        check("release", event=dict(inputs=dict(ci_run="33", ci_attempt="2")))
        for reviews in ([], [review, review], [review | dict(state="rejected")],
                        [review | dict(user=initiator)], [review | dict(user=user | dict(id=8))],
                        [review | dict(environments=[dict(id=12, name="prod")])]):
            check("review", "TEST approval", reviews=reviews, **{"live-reviews.json": reviews})
        env["TF_VAR_foundation_first"] = "true"
        paired = [review | dict(comment="Foundation"), review | dict(comment="Application")]
        check("review", reviews=paired, **{"live-reviews.json": paired})
        env["TF_VAR_gateway_setup"] = "true"
        triple = paired + [review | dict(comment="Regional setup")]
        check("review", reviews=triple, **{"live-reviews.json": triple})
        for records in (paired, triple + [review], paired + [review | dict(state="rejected")],
                        paired + [review | dict(environments=[dict(id=13, name="prod")])]):
            check("review", "TEST approval", reviews=records, **{"live-reviews.json": records})
        env.pop("TF_VAR_gateway_setup")
        for records in ([review], paired + [review], [review, review | dict(state="rejected")],
                        [review | dict(user=initiator), review],
                        [review, review | dict(environments=[dict(id=13, name="prod")])]):
            check("review", "TEST approval", reviews=records, **{"live-reviews.json": records})
        env.pop("TF_VAR_foundation_first")
        check("review", "TEST approval", **{"live-policy.json": policy | dict(can_admins_bypass=True)})
        check("review", "TEST approval", **{"live-reviews.json": [review | dict(comment="changed")]})
        for changes in ({"release.zip": "other"}, {"live-main.json": dict(protected=False, commit=dict(sha=self.sha))},
                        {"event": dict(inputs=dict(ci_run="33", ci_attempt="1"))},
                        {"live-ci.json": dict(total_count=2, workflow_runs=[run, run])},
                        {"live-artifact.json": artifact | dict(id=99)},
                        {"item": artifact | dict(expires_at="2020-01-01T00:00:00Z"),
                         "live-artifact.json": artifact | dict(expires_at="2020-01-01T00:00:00Z")}):
            check("release", "TEST protected tip", **changes)
        for bad in (dict(issuer="other"), dict(jwks_uri="https://other.invalid/keys")):
            check("oidc", "TEST Keycloak discovery", **{"discovery.json": discovery | bad})
        check("oidc", "TEST Keycloak discovery", **{"discovery.status": "302"})
        check("oidc", "TEST Keycloak JWKS", **{"jwks.status": "302"})
        for bad in (dict(kid=" "), dict(use="enc"), dict(alg="RS512"), dict(kty="EC"),
                    dict(n="x"*341), dict(n="x"*345), dict(n="/"*342), dict(e="")):
            check("oidc", "TEST Keycloak JWKS", **{"jwks.json": dict(keys=[key | bad])})
