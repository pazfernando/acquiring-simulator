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
from zipfile import ZipFile, ZipInfo

import yaml

from terraform_test_plan import valid_state_key


ROOT = Path(__file__).resolve().parents[1]
STACK = Path("infra/terraform-stack/envs/stack")
WORKFLOW = yaml.safe_load((ROOT / ".github/workflows/terraform.yml").read_text())
STEPS = {s["name"]: s for s in WORKFLOW["jobs"]["plan"]["steps"] if "name" in s}
INIT = STEPS["Initialize locked Application backend"]
VALIDATE = STEPS["Validate initialized Application configuration"]
REPORT = STEPS["Classify initialization failure without displaying private logs"]
WRITER = STEPS["Inspect existing TEST stack and seal one locked plan"]
# The harness exercises the success path in order; the failure-only reporter
# has its own workflow assertions and provider-free Terraform fixtures.
PLAN = "\n".join(step["run"] for step in (INIT, VALIDATE, WRITER))
APPLY = STEPS["Apply exact saved bytes once and verify TEST"]["run"]
CLEAN = STEPS["Remove private bundle, backend metadata and logs"]


def event(summary, detail="PRIVATE", severity="error", filename="../../PRIVATE.tf", line=1):
    return json.dumps(dict(type="diagnostic", diagnostic=dict(
        severity=severity, summary=summary, detail=detail,
        range=dict(filename=filename, start=dict(line=line, column=1))))) + "\n"


# Only local fixtures. Keep the actual plan, ownership, seal, continuity, apply,
# diagnostic and cleanup implementations. Remote admission and readiness have
# their own service doubles in test-delivery-authority and test-foundation-readiness.
DOUBLES = r'''
aws() { exit 90; }
gh() { exit 91; }
foundation_ready() { echo ready >> "$TRACE"; [[ $FAULT != readiness ]]; }
capture() { echo capture >> "$TRACE"; [[ $FAULT != capture ]]; }
clean_start() { [[ $FAULT != existing ]]; }
console_empty() { [[ $FAULT != collision ]]; }
generation() { echo generation >> "$TRACE"; }
verify_install() { echo verify >> "$TRACE"; [[ $FAULT != smoke ]]; }
inputs() { cat "$work/live-inputs"; }
snapshot() {
  cp "$work/$1.state" "$work/$1.raw"
  cp "$work/live-meta" "$work/$1.meta"
  echo '[]' > "$work/$1.objects"
}
terraform() {
  echo "$1" >> "$TRACE"
  case "$1" in
    init|validate)
      if [[ $1 == init ]]; then
        [[ "$*" == *"-backend-config=bucket=$TF_STATE_BUCKET -backend-config=key=$TF_STATE_KEY "* &&
           "$*" == *"-backend-config=region=$TF_STATE_REGION -backend-config=use_lockfile=true -backend-config=encrypt=true "* &&
           "$*" == *"-backend-config=allowed_account_ids=[\"$AWS_ACCOUNT_ID\"]" ]] || return 84
      fi
      if [[ $FAULT == "$1" ]]; then echo 'PRIVATE AccessDenied'; return 1; fi ;;
    plan)
      [[ " $* " == *" -lock=true -lock-timeout=60s -detailed-exitcode "* ]] || return 89
      cp "$work/proposed" "$work/review.tfplan"
      cat "$work/plan.fixture"
      return "$PLAN_RC" ;;
    show)
      [[ $2 == -json && $3 == "$work/review.tfplan" ]] || return 88
      cat "$3" ;;
    apply)
      [[ "$*" == "apply -json -input=false -lock=true -lock-timeout=60s $work/review.tfplan" ]] || return 87
      [[ -z ${GH_TOKEN+x} ]] || return 86
      cat "$work/apply.fixture"
      if [[ $FAULT == interrupt ]]; then kill -TERM "$BASHPID"; fi
      return "$APPLY_RC" ;;
    *) return 85 ;;
  esac
}
'''


class ApplicationJob(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.work = self.base / "direct-bundle"
        (self.work / "bundle").mkdir(parents=True)
        (self.base / "scripts").mkdir()
        (self.base / STACK).mkdir(parents=True)
        shutil.copy(ROOT / STACK / "ownership.json", self.base / STACK)
        checks = (ROOT / "scripts/stack-checks.sh").read_text()
        (self.base / "scripts/stack-checks.sh").write_text(checks + "\n" + DOUBLES)
        (self.base / "scripts/stack-authority.sh").write_text(
            'echo authority >> "$TRACE"; [[ $FAULT != denied ]]\n')
        self.trace = self.base / "trace"
        self.summary = self.base / "summary"
        self.trace.touch()
        self.summary.touch()
        identity = self.work.stat()
        self.env = dict(PATH=os.defpath, HOME=str(self.base), GITHUB_WORKSPACE=str(self.base),
                        TARGET="test", OPERATION="INSTALL", DELIVERY_GROUP="application",
                        AWS_ACCOUNT_ID="650251690024", AWS_REGION="us-east-2", TF_STATE_REGION="us-east-1",
                        TF_STATE_BUCKET="fixture", TF_STATE_KEY="env/test/application/terraform.tfstate",
                        RUNNER_TEMP=str(self.base), WORKSPACE_ID=f"{identity.st_dev}:{identity.st_ino}",
                        GITHUB_STEP_SUMMARY=str(self.summary), TRACE=str(self.trace), GH_TOKEN="PRIVATE",
                        GITHUB_REPOSITORY="example/fixture", CI_RUN_ID="1", CANDIDATE_SHA="a"*40,
                        ARTIFACT_ID="2", PRODUCER_ATTEMPT="1", FAULT="", PLAN_RC="2", APPLY_RC="0")
        for path, name in (("bundle/release-manifest.json", "MANIFEST_SHA256"), ("release.zip", "ARCHIVE_SHA256")):
            (self.work / path).write_text("PRIVATE" + path)
            self.env[name] = sha256((self.work / path).read_bytes()).hexdigest()
        for name in ("inputs", "live-inputs", "live-meta", "before.meta"):
            (self.work / name).write_text("PRIVATE")
        self.state = dict(lineage="first", serial=3)
        for path in ("before.raw", "current.state", "after.state"):
            self.write(path, self.state | {"serial": 4 if path == "after.state" else 3})
        (self.work / "before.mode").write_text("Unversioned")
        (self.work / "apply.fixture").touch()
        self.resource = dict(mode="managed", address='aws_s3_object.console_asset["index.html"]',
                             change=dict(actions=["update"]))
        self.write("proposed", dict(resource_changes=[self.resource]))
        self.counts()

    def test_private_console(self):
        self.check_console()

    def test_console_changes_rejected(self):
        self.check_console("changed")

    def test_extra_console_entry_rejected(self):
        self.check_console("extra")

    def test_missing_console_entry_rejected(self):
        self.check_console("missing")

    def check_console(self, fault=None):
        source = self.base / "console-ui"
        shutil.copytree(ROOT / "console-ui", source)
        files = {str(p.relative_to(source)): p.read_bytes() for p in sorted(source.rglob("*")) if p.is_file()}
        folder = self.work / "bundle/console"
        folder.mkdir()
        self.write("bundle/console/artifact-manifest.json", {"static_files": sorted(files)})
        if fault == "changed":
            files["index.html"] += b"PRIVATE"
        elif fault == "extra":
            files["extra"] = b"PRIVATE"
        elif fault == "missing":
            del files["index.html"]
        with ZipFile(folder / "console.zip", "w") as archive:
            for key in sorted(files):
                entry = ZipInfo(key)
                entry.external_attr = 0o100644 << 16
                archive.writestr(entry, files[key])
        self.step(STEPS["Materialize the verified console in the private workspace"]["run"], fault is None)
        assets = self.work / "assets"
        if assets.exists():
            self.addCleanup(assets.chmod, 0o700)
            for directory in (p for p in assets.rglob("*") if p.is_dir()):
                self.addCleanup(directory.chmod, 0o700)
        if fault is None:
            for key, body in files.items():
                path = assets / key
                self.assertFalse(path.is_symlink())
                self.assertEqual(path.read_bytes(), body)
                self.assertEqual(path.stat().st_mode & 0o222, 0)

    def counts(self, **changes):
        data = dict(operation="plan", add=0, change=1, remove=0) | changes
        self.write("plan.fixture", dict(type="change_summary", changes=data))

    def write(self, path, value):
        (self.work / path).write_text(json.dumps(value) + "\n")

    def step(self, script, success=True, **env):
        self.trace.write_text("")
        self.summary.write_text("")
        proc = subprocess.run(["bash", "--noprofile", "--norc", "-euo", "pipefail", "-c", DOUBLES + "\n" + script],
                              env=self.env | env, cwd=self.base if script == CLEAN["run"] else self.base / STACK,
                              capture_output=True, timeout=10, text=True)
        self.calls = self.trace.read_text().splitlines()
        self.logs = proc.stdout + proc.stderr + self.summary.read_text()
        self.assertNotIn("PRIVATE", self.logs)
        self.assertEqual(proc.returncode == 0, success, (self.calls, self.logs))
        return proc.returncode

    def test_plan_and_single_apply(self):
        self.step(PLAN)
        self.assertEqual(self.calls, ["init", "validate", "ready", "capture", "plan", "show"])
        seal = sha256((self.work / "review.tfplan").read_bytes()).hexdigest()
        self.assertIn(seal, self.logs)
        self.step(APPLY, FAULT="existing")
        self.assertEqual(self.calls, ["ready", "generation", "authority", "apply", "verify"])
        self.assertIn(seal, self.logs)
        self.step(APPLY, False)
        self.assertNotIn("apply", self.calls)

    def test_noop_and_output_only(self):
        self.write("proposed", dict(resource_changes=[]))
        self.counts(change=0)
        for rc in ("0", "2"):
            self.step(PLAN, PLAN_RC=rc)
            self.assertIn("add 0, change 0, remove 0", self.logs)
        self.write("after.state", self.state)
        self.step(APPLY)
        self.assertIn("verify", self.calls)

    def test_backend_steps_require_success_and_private_diagnostics(self):
        steps = WORKFLOW["jobs"]["plan"]["steps"]
        index = steps.index(INIT)
        self.assertEqual(steps[index:index+4], [INIT, VALIDATE, REPORT, WRITER])
        self.assertEqual([INIT["id"], VALIDATE["id"]], ["backend_init", "backend_validate"])
        for step in (INIT, VALIDATE, WRITER):
            self.assertNotIn("if", step)
            self.assertNotIn("continue-on-error", step)
            self.assertEqual(step["working-directory"], str(STACK))
            self.assertEqual(step["env"]["TF_DATA_DIR"], "${{ runner.temp }}/direct-bundle/stack-data")
        for step in (INIT, VALIDATE, REPORT):
            self.assertNotIn("GH_TOKEN", step["env"])
        self.assertIn("-lockfile=readonly", INIT["run"])
        self.assertEqual(REPORT["if"], "failure() && (steps.backend_init.outcome == 'failure' || steps.backend_validate.outcome == 'failure')")
        self.assertEqual(REPORT["working-directory"], "infra/terraform-stack/modules/target")
        self.assertEqual(REPORT["run"], "terraform plan -input=false -no-color")
        self.assertEqual(REPORT["env"]["TF_VAR_initialization_log"],
                         "${{ runner.temp }}/direct-bundle/${{ steps.backend_init.outcome == 'failure' && 'init' || 'validate' }}.log")

    def test_plan_phase_failures(self):
        for phase in ("init", "validate", "readiness", "capture"):
            with self.subTest(phase=phase):
                self.step(PLAN, False, FAULT=phase)
                self.assertNotIn("plan", self.calls)
                if phase in ("init", "validate"):
                    self.assertEqual(self.calls, ["init"] if phase == "init" else ["init", "validate"])
                    self.assertEqual((self.work / f"{phase}.log").read_text().strip(), "PRIVATE AccessDenied")
                    self.assertNotIn("AccessDenied", self.logs)
        for code in ("3", "124", "130", "137", "143"):
            self.assertEqual(self.step(PLAN, False, PLAN_RC=code), int(code))
            self.assertNotIn("show", self.calls)

    def test_plan_diagnostics(self):
        path = self.work / "plan.fixture"
        path.write_text(event("PRIVATE", severity="warning") + event("Unsupported argument") * 6)
        self.step(PLAN, False, PLAN_RC="1")
        self.assertIn("error count: 6", self.logs)
        self.assertEqual(self.logs.count("Unsupported argument"), 3)
        path.write_text("PRIVATE malformed\n")
        self.step(PLAN, False, PLAN_RC="1")
        self.assertIn("cause undetermined", self.logs)

    def test_diagnostics_hide_values_but_identify_gateway_failure(self):
        message = ("operation error ApiGatewayV2: CreateStage, https response error StatusCode: 400, "
                   "RequestID: PRIVATE, api error BadRequestException: CloudWatch Logs role ARN must "
                   "be set in account settings to enable logging")
        self.step(PLAN)
        (self.work / "apply.fixture").write_text(
            event("PRIVATE", message) + event("PRIVATE", severity="warning") + "PRIVATE\n" +
            event("PRIVATE", filename="::error::PRIVATE.tf") * 34)
        self.step(APPLY, False, APPLY_RC="1")
        self.assertIn("CloudWatch Logs role ARN must be set", self.logs)
        self.assertIn("35 error diagnostics", self.logs)
        self.assertIn("3 additional errors omitted", self.logs)
        self.assertIn("stream incomplete", self.logs)
        self.assertNotIn("verify", self.calls)

    def test_diagnostics_never_echo_untrusted_provider_or_location(self):
        for filename, line in (("/PRIVATE.tf", 1), ("../../PRIVATE.tf", 2), ("example.tf", True),
                               ("PRIVATE.tf", -1), ("PRIVATE.tf", 1000000000), ("../../modules/PRIVATE/a.tf", 1)):
            with self.subTest(filename=filename, line=line):
                event_text = event("PRIVATE", "operation error PRIVATE, https response error StatusCode: 403, "
                                   "RequestID: PRIVATE, api error AccessDenied: PRIVATE", filename=filename, line=line)
                (self.work / "plan.fixture").write_text(event_text)
                self.step(PLAN, False, PLAN_RC="1")
                self.assertIn("error count: 1", self.logs)

    def test_interruption_after_start_never_retries(self):
        self.step(PLAN)
        self.step(APPLY, False, FAULT="interrupt")
        self.assertEqual(self.calls.count("apply"), 1)
        self.assertNotIn("verify", self.calls)
        self.step(APPLY, False)
        self.assertNotIn("apply", self.calls)

    def test_sensitive_cleanup_and_recovery(self):
        self.assertIn("always()", CLEAN["if"])
        self.step(CLEAN["run"], False, WORKSPACE_ID="wrong")
        self.assertTrue(self.work.exists())
        emergency = self.base / STACK / "errored.tfstate"
        emergency.write_text("PRIVATE")
        self.step(CLEAN["run"], False)
        self.assertFalse(self.work.exists())
        self.assertFalse(emergency.exists())
        self.assertEqual([p.read_text() for p in self.base.glob("recovery.*/errored.tfstate")], ["PRIVATE"])

    def test_provider_context_is_allowlisted_not_echoed(self):
        stream = []
        for operation, code in (("IAM: CreateRole", "AccessDenied"), ("IAM: PutRolePolicy", "MalformedPolicyDocument"),
                                ("Lambda: CreateFunction", "LimitExceededException"),
                                ("ApiGatewayV2: CreateAuthorizer", "BadRequestException"),
                                ("API Gateway: UpdateStage", "BadRequestException")):
            message = (f"operation error {operation}, https response error StatusCode: 403, "
                       f"RequestID: PRIVATE, api error {code}: PRIVATE")
            stream.extend([event(message), event("PRIVATE", message)])
        for text in ("PRIVATE access denied", "PRIVATE='value'", "PRIVATE: /home/PRIVATE/secret",
                     "operation error IAM: CreateRole, context deadline exceeded PRIVATE",
                     "failed to read state: PRIVATE", "password=PRIVATE\n::error::PRIVATE",
                     "PRIVATE" * 10000, "operation error S3: PRIVATE, https response error StatusCode: 403"):
            stream.append(event(text, text))
        (self.work / "apply.ui").write_text("".join(stream))
        self.step('exec 3>&2; work="$RUNNER_TEMP/direct-bundle"; '
                  'source "$GITHUB_WORKSPACE/scripts/stack-checks.sh"; terraform_diagnostics')
        for label in ("IAM: CreateRole", "IAM: PutRolePolicy", "Lambda: CreateFunction",
                      "ApiGatewayV2: CreateAuthorizer", "API Gateway: UpdateStage",
                      "Unrecognized diagnostic; text withheld"):
            self.assertIn(label, self.logs)
        self.assertIn("18 error diagnostics", self.logs)
        self.assertEqual(self.logs.count("::error::"), 1)

    def test_cleanup_on_runner_cancellation_and_secret_clear(self):
        clear = STEPS["Clear session"]
        self.assertEqual(clear["if"], "always()")
        env_file = self.base / "env"
        self.step(clear["run"], GITHUB_ENV=str(env_file))
        self.assertEqual(env_file.read_text().splitlines(),
                         ["AWS_ACCESS_KEY_ID=", "AWS_SECRET_ACCESS_KEY=", "AWS_SESSION_TOKEN="])
        self.step(PLAN)
        self.step(APPLY, False, FAULT="interrupt")
        self.step(CLEAN["run"])
        self.assertFalse(self.work.exists())

    def test_preapply_changes_refuse_before_any_write(self):
        self.step(PLAN)
        for name in ("current.state", "live-meta", "live-inputs", "review.tfplan", "seal",
                     "release.zip", "bundle/release-manifest.json"):
            with self.subTest(name=name):
                path = self.work / name
                original = path.read_bytes()
                path.chmod(0o600)
                path.write_bytes(original + b"PRIVATE")
                self.step(APPLY, False)
                self.assertNotIn("apply", self.calls)
                self.assertFalse((self.work / "apply-started").exists())
                path.write_bytes(original)
        for fault in ("denied", "collision", "readiness"):
            with self.subTest(fault=fault):
                self.step(APPLY, False, FAULT=fault)
                self.assertNotIn("apply", self.calls)
        self.step(APPLY)
        self.assertIn("verify", self.calls)

    def test_postapply_lineage_change_stops_success(self):
        self.step(PLAN)
        self.write("after.state", {"lineage": "foreign", "serial": 4})
        self.step(APPLY, False)
        self.assertIn("apply", self.calls)
        self.assertNotIn("verify", self.calls)

    def test_postapply_write_requires_serial_advance(self):
        self.step(PLAN)
        self.write("after.state", self.state)
        self.step(APPLY, False)
        self.assertIn("apply", self.calls)
        self.assertNotIn("verify", self.calls)

    def test_smoke_failure_is_not_success(self):
        self.step(PLAN)
        self.step(APPLY, False, FAULT="smoke")
        self.assertEqual(self.calls[-2:], ["apply", "verify"])
        self.assertIn("Post-apply verification failed", self.logs)

    def test_summary_must_be_unique_coherent_and_non_destructive(self):
        for change in (dict(remove=1), dict(add=-1), dict(change=1.5), dict(operation="destroy"),
                       dict(change="0"), dict(change=True)):
            with self.subTest(change=change):
                self.counts(**change)
                self.step(PLAN, False)
                self.assertNotIn("show", self.calls)
        self.counts()
        self.step(PLAN, False, PLAN_RC="0")
        path = self.work / "plan.fixture"
        path.write_text(path.read_text() * 2)
        self.step(PLAN, False)
        self.assertNotIn("show", self.calls)

    def test_both_roots_reject_every_foreign_declaration(self):
        registry = {}
        for name, root in (("application", "stack"), ("foundation", "foundation")):
            file = Path("infra/terraform-stack/envs") / root / "ownership.json"
            if name == "foundation":
                (self.base / file).parent.mkdir(parents=True)
                shutil.copy(ROOT / file, self.base / file)
            addresses = json.loads((ROOT / file).read_text())[name]
            self.assertTrue(addresses)
            registry[name] = [self.resource | {"address": address} for address in addresses]
        for group, other in (("application", "foundation"), ("foundation", "application")):
            env = dict(DELIVERY_GROUP=group, OPERATION="INSTALL" if group == "application" else "FOUNDATION")
            script = 'work="$RUNNER_TEMP/direct-bundle"; source "$GITHUB_WORKSPACE/scripts/stack-checks.sh"; owned_plan'
            self.write("review.tfplan", dict(resource_changes=registry[group]))
            self.step(script, **env)
            for resource in registry[other]:
                with self.subTest(group=group, address=resource["address"]):
                    self.write("review.tfplan", dict(resource_changes=[resource]))
                    self.step(script, False, **env)

    def test_incomplete_unsafe_and_foreign_plans(self):
        for changes in ({"errored": True}, {"complete": False}, {"deferred_changes": [{}]},
                        {"resource_changes": None}):
            self.write("proposed", dict(resource_changes=[self.resource]) | changes)
            self.step(PLAN, False)
            self.assertIn("show", self.calls)
        for delta in (dict(address="module.console.aws_s3_bucket.console"),
                      dict(address="aws_s3_bucket.unknown"), dict(previous_address="other"),
                      dict(change=dict(actions=["create"], importing={"id": "PRIVATE"})),
                      dict(change=dict(actions=["delete"])), dict(change=dict(actions=["delete", "create"])),
                      dict(change=dict(actions=["create", "delete"])), dict(change=dict(actions=["forget"])),
                      dict(mode="data", change=dict(actions=["update"]))):
            with self.subTest(delta=delta):
                self.write("proposed", dict(resource_changes=[self.resource, self.resource | delta]))
                self.step(PLAN, False)
                self.assertIn("show", self.calls)
                self.assertNotIn("apply", self.calls)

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
        (self.work / "plan.fixture").write_text(result.stdout)
        self.step(PLAN, False, PLAN_RC="1")
        self.assertIn("error count: 1", self.logs)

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
        (self.work / "plan.fixture").write_text(result.stdout)
        self.step(PLAN, False, PLAN_RC="1")
        self.assertIn("error count: 1", self.logs)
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
            workflow = ROOT / ".github/workflows" / (path + ".yml")
            self.jobs[job] = yaml.safe_load(workflow.read_text())["jobs"][job]["steps"]

    def test_mandatory_receipts_in_each_job(self):
        for job, steps in self.jobs.items():
            names = [s.get("name", "") for s in steps]
            assume = next(i for i, s in enumerate(steps) if "aws-actions/configure-aws-credentials@" in s.get("uses", ""))
            for kind, inputs in {"review": ["reviews", "policy"], "release": ["artifact", "ci", "main"],
                                 "oidc": ["discovery", "jwks"]}.items():
                gates = [i for i, name in enumerate(names) if name == f"Require verified TEST {kind} evidence"]
                expected = {"review": 2, "release": 2, "oidc": 3} if job == "plan" else {
                    "review": 1, "release": 0, "oidc": int(job == "foundation")}
                self.assertEqual(len(gates), expected[kind])
                for i in gates:
                    self.assertEqual(names[i-len(inputs):i], [f"Read TEST {key} for {kind}" for key in inputs])
                    self.assertEqual(steps[i]["working-directory"], "infra/terraform-stack/modules/target")
                    self.assertIn(f'-var="{kind}_dir=$RUNNER_TEMP/direct-bundle"', steps[i]["run"])
                    for step in steps[i-len(inputs):i+1]:
                        self.assertNotIn("if", step)
                        self.assertNotIn("continue-on-error", step)
                        self.assertNotIn("\n", step["run"])
                if not gates:
                    continue
                if job == "foundation" and kind == "oidc":
                    self.assertLess(names.index("Locked Foundation plan and single reviewed apply"), gates[0])
                    self.assertLess(gates[0], names.index("Clear credentials and remove private files"))
                else:
                    self.assertLess(gates[0], assume)
                if job == "plan":
                    apply = names.index("Apply exact saved bytes once and verify TEST")
                    self.assertLess(names.index("Inspect existing TEST stack and seal one locked plan"), gates[1])
                    self.assertLess(gates[1], apply)
                    if kind == "oidc":
                        self.assertLess(apply, gates[2])
                        self.assertLess(gates[2], names.index("Clear session"))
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
                if not step.get("name", "").startswith("Read TEST "):
                    continue
                args = shlex.split(cmd)
                key = step["name"].split()[2]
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
                        "artifact": "actions/artifacts/$ARTIFACT_ID", "main": "branches/main",
                        "ci": "actions/workflows/ci.yml/runs?branch=main&event=push&head_sha=$GITHUB_SHA"}[key])
                    self.assertEqual(args[5:], [">", "$RUNNER_TEMP/direct-bundle/live-" + key + ".json", "2>/dev/null"])

    def test_each_failed_read_or_gate_blocks_next_boundary(self):
        # Execute the actual commands, not a reimplementation of HCL.
        for job, steps in self.jobs.items():
            for kind in ("release", "review", "oidc"):
                selected = [s["run"] for s in steps if s.get("name", "").endswith(" for " + kind)
                            or s.get("name") == f"Require verified TEST {kind} evidence"]
                if not selected:
                    continue
                env = dict(PATH=os.defpath, RUNNER_TEMP=str(self.base), GITHUB_SHA=self.sha,
                           ARTIFACT_ID="42", GITHUB_EVENT_PATH="fixture", GITHUB_RUN_ID="17",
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
                   TF_VAR_aws_role_arn="arn:aws:iam::650251690024:role/github-oidc-application",
                   TF_VAR_state_bucket_arn="arn:aws:s3:::acq-sim-tfstate-650251690024-us-east-1-an",
                   TF_VAR_delivery_group="application", TF_VAR_state_region="us-east-1",
                   TF_VAR_state_key="env/test/application/terraform.tfstate", TF_VAR_aws_region="us-east-2",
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
