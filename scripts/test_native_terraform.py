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

import yaml

from terraform_test_plan import valid_state_key


ROOT = Path(__file__).resolve().parents[1]
STACK = Path("infra/terraform-stack/envs/stack")
WORKFLOW = yaml.safe_load((ROOT / ".github/workflows/terraform.yml").read_text())
STEPS = {s["name"]: s for s in WORKFLOW["jobs"]["plan"]["steps"] if "name" in s}
PLAN = STEPS["Inspect existing TEST stack and seal one locked plan"]["run"]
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

    def test_plan_phase_failures(self):
        for phase in ("init", "validate", "readiness", "capture"):
            with self.subTest(phase=phase):
                self.step(PLAN, False, FAULT=phase)
                self.assertNotIn("plan", self.calls)
                if phase in ("init", "validate"):
                    self.assertIn("access denied", self.logs)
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
