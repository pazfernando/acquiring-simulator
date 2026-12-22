"""Run the checked-in Bash writer with a synthetic target, never a cloud backend."""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
import unittest

import yaml

from test_terraform_root import materialize
from terraform_test_plan import valid_state_key


# Use the real private directory, checkpoints, diagnostics and cleanup. StackDispatch
# independently exercises the actual run/approval, custody and recovery policies.
GUARD = r'''
import os, sys, shutil
from pathlib import Path
sys.path.insert(0, os.environ["FIXTURE_SCRIPTS"])
import provision_test as guard

def materialize(work):
    root = work / "envs/stack"
    root.mkdir(parents=True)
    shutil.copy("source", root / "example.tf")
    (work / "backend.tfbackend").touch()
    (work / "inputs.tfvars.json").write_text("{}")
    return root

guard.materialize = materialize
assert sys.argv[1:] == ["guard"]
with guard.private_root(os.environ, {}) as (work, root):
    sources = guard.diagnostic_sources(root)
    guard.checkpoint(work.name)
    applying = os.environ["OPERATION"] == "APPLY"
    phases = ["init", "validate"] + ["plan", "show"] + (["apply", "output"] if applying else [])
    for phase in phases:
        if phase == "apply" and Path("refuse").exists():
            sys.exit(1)
        try:
            status = guard.native_phase(work, phase, sources)
        except guard.ReleaseRefused:
            sys.exit(1)
        if phase == "apply" and (root / "errored.tfstate").exists():
            sys.exit(1)
guard.checkpoint("complete")
'''


TOOL = r'''#!/usr/bin/env python3
import os, signal, sys, time
from pathlib import Path
base = Path(__file__).parent
phase = sys.argv[1]
assert os.getpid() == os.getpgrp() == os.getsid(0)
assert Path.cwd() == Path.home() / "envs/stack"
assert not (set(os.environ) & {"GH_TOKEN", "GITHUB_OUTPUT", "ACTIONS_ID_TOKEN_REQUEST_TOKEN",
                               "AWS_PROFILE", "TF_CLI_ARGS", "AWS_ENDPOINT_URL"})
assert os.environ["AWS_SESSION_TOKEN"] == "temporary"
assert "-json" in sys.argv
with (base / "calls").open("a") as log:
    print(phase, file=log)
if not (base / "use-stderr").exists():
    print("::error::PRIVATE", file=sys.stderr)
if phase in ("plan", "apply"):
    assert {"-input=false", "-lock=true", "-lock-timeout=60s"} <= set(sys.argv)
    plan = Path.home() / "review.tfplan"
    if phase == "plan":
        assert "-detailed-exitcode" in sys.argv and sys.argv[-1] == "-out=" + str(plan)
        plan.write_bytes(b"exact")
    else:
        assert sys.argv[-1] == str(plan) and plan.read_bytes() == b"exact"
        assert not any(a.startswith(("-var", "-auto-approve")) for a in sys.argv)
        if (base / "emergency").exists():
            Path("errored.tfstate").write_text("PRIVATE")
failure, status = (base / "status").read_text().split()
if phase == failure:
    if status == "descendant":
        reader, writer = os.pipe()
        if os.fork() == 0:
            signal.signal(signal.SIGINT, signal.SIG_IGN)
            os.write(writer, b"1")
            time.sleep(1)
            (base / "escaped").touch()
            os._exit(0)
        os.close(writer)
        assert os.read(reader, 1) == b"1"
        (base / "started").touch()
        sys.exit(1)
    if status == "wait":
        def stop(*args):
            assert Path.cwd().is_dir()
            if phase == "apply":
                Path("errored.tfstate").write_text("PRIVATE")
            (base / "interrupted").touch()
            sys.exit(1)
        signal.signal(signal.SIGINT, stop)
        (base / "waiting").touch()
        time.sleep(10)
    stream = sys.stderr if (base / "use-stderr").exists() else sys.stdout
    stream.buffer.write((base / "diagnostic").read_bytes())
    sys.exit(int(status))
print("{}")
'''


class NativeWriter(unittest.TestCase):
    def setUp(self):
        doc = yaml.safe_load((Path(__file__).resolve().parents[1] / ".github/workflows/terraform.yml").read_text())
        self.script = next(s["run"] for s in doc["jobs"]["writer"]["steps"] if s.get("id") == "stack")
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.base / "scripts").mkdir()
        (self.base / "scripts/provision_test.py").write_text(GUARD)
        self.tool = self.base / "terraform"
        self.tool.write_text(TOOL)
        self.tool.chmod(0o700)
        (self.base / "source").write_text('output "example" { value = "PRIVATE" }\n')
        (self.base / "diagnostic").write_bytes(b"PRIVATE")
        self.env = dict(PATH=f"{self.base}:{os.environ['PATH']}", RUNNER_TEMP=str(self.base),
                        FIXTURE_SCRIPTS=str(Path(__file__).resolve().parent), AWS_ACCESS_KEY_ID="temporary",
                        AWS_SECRET_ACCESS_KEY="temporary", AWS_SESSION_TOKEN="temporary", GH_TOKEN="PRIVATE",
                        ACTIONS_ID_TOKEN_REQUEST_TOKEN="PRIVATE", GITHUB_OUTPUT="PRIVATE", AWS_PROFILE="PRIVATE",
                        AWS_ENDPOINT_URL="PRIVATE", TF_CLI_ARGS="PRIVATE")

    def writer(self, operation="PLAN", code="none 0", ok=True, script=None):
        (self.base / "status").write_text(code)
        calls = self.base / "calls"
        calls.write_text("")
        result = subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", script or self.script],
                                env=dict(self.env, GITHUB_JOB="writer", OPERATION=operation),
                                cwd=self.base, capture_output=True, timeout=20, text=True)
        self.logs = result.stdout + result.stderr
        self.writer_status = result.returncode
        self.assertNotIn("PRIVATE", self.logs)
        self.assertEqual(result.returncode == 0, ok, self.logs)
        self.assertFalse(list(self.base.glob("test-stack-*")), self.logs)
        return calls.read_text().splitlines()

    def test_native_sequences_and_failures(self):
        for operation in ("PLAN", "APPLY"):
            for exit_code in (0, 2):
                self.assertEqual(self.writer(operation=operation, code=f"plan {exit_code}"),
                                 ["init", "validate", "plan", "show"] + (["apply", "output"] if operation == "APPLY" else []))
                self.assertIn(f"Terraform plan: exit {exit_code}", self.logs)
            for phase in ("init", "validate", "plan", "show"):
                self.assertEqual(self.writer(operation=operation, code=f"{phase} 1", ok=False)[-1], phase)
                self.assertIn(f"Terraform {phase}: exit 1", self.logs)
        self.assertEqual(self.writer(code="show 0", ok=False)[-1], "show")  # malformed private document
        for phase in ("apply", "output"):
            self.assertEqual(self.writer("APPLY", f"{phase} 2", False)[-1], phase)
        self.assertEqual(self.writer("APPLY", ),
                         ["init", "validate", "plan", "show", "apply", "output"])
        (self.base / "emergency").touch()
        self.assertEqual(self.writer("APPLY", ok=False)[-1], "apply")
        self.assertEqual(len(list(self.base.glob("test-recovery-*/errored.tfstate"))), 1)
        (self.base / "refuse").touch()
        self.assertEqual(self.writer("APPLY", ok=False)[-1], "show")

    def test_diagnostics_ignore_untrusted_text_and_locations(self):
        def event(filename, line=1, column=2, severity="error"):
            return json.dumps(dict(type="diagnostic", diagnostic=dict(severity=severity,
                summary="::error::PRIVATE", detail="PRIVATE", address="PRIVATE",
                range=dict(filename=filename, start=dict(line=line, column=column))))).encode()
        path = self.base / "diagnostic"
        path.write_bytes(b"\n".join([event("example.tf", severity="warning"), b"PRIVATE",
                                     event("../PRIVATE"), event("example.tf")]))
        self.writer(code="plan 1", ok=False)
        self.assertIn("scratch envs/stack/example.tf:1:2; unknown error", self.logs)
        path.write_bytes(b"PRIVATE\n"*600000 + event("example.tf"))
        self.writer(operation="APPLY", code="plan 1", ok=False)
        self.assertIn("scratch envs/stack/example.tf:1:2", self.logs)
        self.assertIn("additional records omitted", self.logs)
        for data in (event("example.tf", True), event("example.tf", 2), event("example.tf", 1, 1000),
                     event("PRIVATE"), b"PRIVATE"*700000, b"", b"\xff"):
            path.write_bytes(data)
            self.writer(code="plan 1", ok=False)
            self.assertIn("source unavailable", self.logs)
            self.assertNotIn("example.tf", self.logs)

    def test_unclassified_apply_keeps_provider_reason_without_identifiers(self):
        error = dict(severity="error", summary="creating IAM Role (PRIVATE)",
                     detail="operation error IAM: CreateRole, https response error StatusCode: 400, "
                            "RequestID: PRIVATE, api error LimitExceeded: Cannot exceed quota for Roles",
                     snippet={"code": "PRIVATE"}, address="PRIVATE")
        event = json.dumps(dict(type="diagnostic", diagnostic=error, **{"@message": "PRIVATE"}))
        (self.base / "diagnostic").write_text(event + "\n" + event)
        self.writer("APPLY", "apply 1", False)
        self.assertEqual(self.writer_status, 1)
        self.assertEqual(self.logs.count("::error::Terraform apply:"), 1)
        self.assertIn("Terraform apply: source unavailable; creating IAM Role [redacted]; "
                      "operation error IAM: CreateRole, https response error StatusCode: 400, "
                      "api error LimitExceeded: Cannot exceed quota for Roles", self.logs)
        error["summary"] = ("putting IAM Role Policy (PRIVATE): operation error IAM: PutRolePolicy, "
                            "https response error StatusCode: 403, RequestID: hidden-id, "
                            "api error AccessDenied: User: arn:aws:sts::123456789012:assumed-role/hidden "
                            "is not authorized to perform: iam:PutRolePolicy on resource: "
                            "arn:aws:iam::123456789012:role/hidden because of an explicit deny")
        error["detail"] = ""
        (self.base / "diagnostic").write_text(json.dumps(dict(type="diagnostic", diagnostic=error)))
        self.writer("APPLY", "apply 1", False)
        self.assertIn("operation error IAM: PutRolePolicy", self.logs)
        self.assertIn("AccessDenied: User: [redacted] is not authorized to perform: iam:PutRolePolicy", self.logs)
        self.assertIn("because of an explicit deny", self.logs)
        self.assertNotRegex(self.logs, "hidden|123456789012|provider-reported")

    def test_unclassified_reasons_in_summary_and_detail(self):
        quota = "api error LimitExceeded: Cannot exceed quota for RolesPerAccount: 1000"
        role = ("api error InvalidParameterValueException: The role defined for the function "
                "cannot be assumed by Lambda.")
        install = "Failed to install provider: no space left on device"
        unpack = "Failed to unpack provider: no space left on device"
        required = "A number is required."
        cases = [
            ("creating IAM Role (demo)", "operation error IAM: CreateRole, RequestID: sample, " + quota, quota),
            ("creating Lambda Function (demo)", "operation error Lambda: CreateFunction, https response "
             "error StatusCode: 400, RequestID: sample, " + role, role),
            ("Installation failed", install, install),
            ("Failed to install provider", unpack, unpack),
            ("Invalid value for input variable", required, required),
        ]
        for stream in ("out", "err"):
            if stream == "err":
                (self.base / "use-stderr").touch()
            for phase in ("apply", "validate"):
                for label, text, expected in cases:
                    for summary, detail in ((text, ""), (label, text)):
                        with self.subTest(phase=phase, stream=stream, summary=summary, detail=detail):
                            error = dict(severity="error", summary=summary, detail=detail)
                            record = (dict(diagnostics=[error]) if phase == "validate" else
                                      dict(type="diagnostic", diagnostic=error))
                            (self.base / "diagnostic").write_text(json.dumps(record))
                            self.writer("APPLY", phase + " 1", False)
                            self.assertEqual(self.writer_status, 1)
                            self.assertIn(expected, self.logs)
                            if detail:
                                self.assertIn(label.partition(" (")[0], self.logs)
                            self.assertNotRegex(self.logs, "RequestID|sample|demo")

    def test_unclassified_sensitive_context_and_unquoted_values(self):
        cases = [
            ("Invalid value for input variable", "A number is required. Got mint-canary-demo"),
            ("Failed to unpack provider: mint canary demo", ""),
            ("operation error IAM: CreateRole, api error LimitExceeded: "
             "Cannot exceed quota for RolesPerAccount: mint-canary-demo", ""),
            ("operation error Lambda: CreateFunction, api error InvalidParameterValueException: "
             "The role cannot be assumed by mint.", ""),
            ("Invalid client secret", "Expected a valid string, got CanaryMint7"),
            ("Invalid credentials", "Basic c3ludGhldGlj"),
            ("Invalid credentials", "CanaryMint7"),
            ("Invalid client secret", "mint"),
            ("Error writing state: CanaryMint7", "CanaryMint7"),
            ("Authorization : Basic c3ludGhldGlj", ""),
            ("Error configuring provider", "Basic c3ludGhldGlj"),
            ("Invalid passphrase: synthetic-canary", ""),
            ("Invalid MFA passcode", "mint-canary"),
            ("Invalid pre-shared key", "mint-canary-demo"),
            ("Invalid encryption key", "mint-canary-demo"),
            ("Error configuring provider", "Invalid passcode: mint-canary-demo"),
            ("Error configuring provider", "Error writing state: mint canary demo"),
            ("Invalid value for input variable", "Expected a valid identifier, but was mint-canary-demo"),
            ("Invalid value for input variable", "The supplied value mint-canary-demo is not valid."),
            ("reading S3 Bucket mint-canary-demo", "operation error S3: GetBucketPolicy"),
            ("creating IAM Role mint canary demo", "operation error IAM: CreateRole"),
            ("Error configuring provider", "mint-canary-demo"),
            ("Error configuring provider", "Invalid PEM passphrase provided: qa-fake-canary"),
            ("Expected a valid identifier, got mint-canary-demo", ""),
            ("reading Route 53 Hosted Zone Z123FAKECANARY: operation error Route53: GetHostedZone", ""),
        ]
        for stream in ("out", "err"):
            if stream == "err":
                (self.base / "use-stderr").touch()
            for phase in ("apply", "validate"):
                for summary, detail in cases:
                    with self.subTest(phase=phase, stream=stream, summary=summary, detail=detail):
                        error = dict(severity="error", summary=summary, detail=detail)
                        record = (dict(diagnostics=[error]) if phase == "validate" else
                                  dict(type="diagnostic", diagnostic=error))
                        (self.base / "diagnostic").write_text(json.dumps(record))
                        self.writer("APPLY", phase + " 1", False)
                        self.assertEqual(self.writer_status, 1)
                        self.assertIn(f"::error::Terraform {phase}: source unavailable;", self.logs)
                        self.assertNotRegex(self.logs, "(?i)canary|mint|c3ludGhldGlj|Z123FAKE")
                        if "Route 53" in summary:
                            self.assertIn("operation error Route53: GetHostedZone", self.logs)
                        if detail.startswith("operation error "):
                            self.assertIn(detail, self.logs)

    def test_unclassified_iam_policy_reason_in_summary_or_detail(self):
        for action, resource in (("ListRoles", "*"), ("CreateRole", "role hidden")):
            denial = (f"operation error IAM: {action}, https response error StatusCode: 403, "
                      "RequestID: sample, api error AccessDenied: User: "
                      "arn:aws:sts::111122223333:assumed-role/demo/fixture is not authorized to perform: "
                      f"iam:{action} on resource: {resource} because no identity-based policy allows "
                      f"the iam:{action} action")
            summary, detail = (("listing IAM Roles: " + denial, "") if resource == "*" else
                               ("creating IAM Role (demo)", denial))
            error = dict(severity="error", summary=summary, detail=detail)
            (self.base / "diagnostic").write_text(json.dumps(dict(type="diagnostic", diagnostic=error)))
            self.writer("APPLY", "apply 1", False)
            self.assertIn(f"operation error IAM: {action}", self.logs)
            self.assertIn("AccessDenied: User: [redacted] is not authorized", self.logs)
            self.assertIn(f"because no identity-based policy allows the iam:{action} action", self.logs)
            self.assertNotRegex(self.logs, "sample|hidden|111122223333|demo|fixture")

    def test_unclassified_explicit_deny_and_state_errors(self):
        reason = "with an explicit deny in a service control policy"
        denial = ("operation error IAM: CreateRole, https response error StatusCode: 403, "
                  "RequestID: sample, api error AccessDenied: User: "
                  "arn:aws:sts::111122223333:assumed-role/demo/fixture is not authorized to perform: "
                  "iam:CreateRole on resource: role demo " + reason)
        for stream in ("out", "err"):
            if stream == "err":
                (self.base / "use-stderr").touch()
            for phase in ("apply", "validate"):
                for summary, detail in (("creating IAM Role (demo)", denial), (denial, "")):
                    errors = [dict(severity="error", summary=summary, detail=detail),
                              dict(severity="error", summary="Error writing state: read-only file system"),
                              dict(severity="error", summary="Failed to persist state",
                                   detail="Error writing state: input/output error")]
                    data = (json.dumps(dict(diagnostics=errors)) if phase == "validate" else
                            "\n".join(json.dumps(dict(type="diagnostic", diagnostic=e)) for e in errors))
                    (self.base / "diagnostic").write_text(data)
                    self.writer("APPLY", phase + " 1", False)
                    self.assertEqual(self.writer_status, 1)
                    self.assertIn("operation error IAM: CreateRole", self.logs)
                    self.assertIn("AccessDenied: User: [redacted]", self.logs)
                    self.assertIn("on resource: [redacted] " + reason, self.logs)
                    self.assertNotRegex(self.logs, "sample|111122223333|demo|fixture")
                    self.assertIn("Error writing state: read-only file system", self.logs)
                    self.assertIn("Failed to persist state; Error writing state: input/output error", self.logs)

    def test_unclassified_safe_contractions_and_filesystem_reason(self):
        errors = [dict(severity="error", summary=summary, detail=detail) for summary, detail in (
            ("Role can't be assumed by Lambda.", ""),
            ("Invalid policy document", "The policy can't include a principal."),
            ("Persistence failed", "Error writing state: no space left on device"))]
        (self.base / "diagnostic").write_text(json.dumps(dict(diagnostics=errors)))
        self.writer(code="validate 1", ok=False)
        for error in errors:
            self.assertIn(error["summary"], self.logs)
            self.assertIn(error["detail"], self.logs)

    def test_unclassified_validate_bounds_original_prose_and_ignores_values(self):
        summary = "Module output changed unexpectedly"
        error = dict(severity="error", summary=summary, detail=summary,
                     range=dict(filename="example.tf", start=dict(line=1, column=3)))
        path = self.base / "diagnostic"
        path.write_text(json.dumps(dict(diagnostics=[
            error, dict(error, summary="Another unexpected constraint", detail="retry later " * 100),
            dict(error, summary="Graph failed\r\n::warning::injected", detail="password: hidden")
        ])))
        self.writer(code="validate 1", ok=False)
        self.assertIn("scratch envs/stack/example.tf:1:3; " + summary, self.logs)
        self.assertEqual(self.logs.count(summary), 1)
        self.assertIn("Another unexpected constraint; retry later", self.logs)
        self.assertLess(self.logs.count("retry later"), 31)
        self.assertIn("Graph failed", self.logs)
        self.assertNotRegex(self.logs, "injected|hidden")

    def test_unsafe_or_invalid_diagnostics_fall_back(self):
        for summary, detail in (
                ("::warning::hidden", "##[error]hidden"),
                ("bad%0Ahidden", "\x1b[31mhidden"),
                ("token hidden", "input = hidden"),
                ("Bearer hidden", '{"state":"hidden"}'),
                ("arn:aws:iam::123456789012:role/hidden", "https://hidden"),
                (None, "hidden"), ("hidden", {})):
            with self.subTest(summary=summary):
                error = dict(severity="error", summary=summary, detail=detail)
                (self.base / "diagnostic").write_text(json.dumps(dict(type="diagnostic", diagnostic=error)))
                self.writer(code="plan 1", ok=False)
                self.assertIn("no raw diagnostic retained", self.logs)
                self.assertNotIn("hidden", self.logs)

    def test_recognized_cause_precedes_located_unknowns_before_cap(self):
        def event(summary, **extra):
            return json.dumps(dict(type="diagnostic", diagnostic=dict(
                severity="error", summary=summary, detail="", **extra)))

        unknowns = [event("Unexpected graph cycle\n::error::injected", range=dict(
            filename="example.tf", start=dict(line=1, column=column))) for column in (1, 5, 9)]
        denial = ("operation error S3: HeadBucket, https response error StatusCode: 403, "
                  "RequestID: PRIVATE, HostID: PRIVATE, api error AccessDenied: Access Denied")
        for cause, label in ((denial, "provider-reported S3 HeadBucket 403 AccessDenied"),
                             ("No value for required variable", "missing required input")):
            for records in ([event(cause), *unknowns], [*unknowns, event(cause)]):
                (self.base / "diagnostic").write_text("\n".join(records))
                self.writer(code="plan 1", ok=False)
                errors = [line for line in self.logs.splitlines() if line.startswith("::error::Terraform plan:")]
                self.assertEqual(len(errors), 3)
                self.assertIn(label, errors[0])
                self.assertIn("example.tf:1:1; Unexpected graph cycle", errors[1])
                self.assertIn("example.tf:1:5; Unexpected graph cycle", errors[2])
                self.assertNotIn("::error::injected", self.logs)
                self.assertIn("additional records omitted", self.logs)

    def test_provider_context_requires_one_consistent_error_record(self):
        path = self.base / "diagnostic"
        denial = ("operation error S3: HeadBucket, https response error StatusCode: 403, "
                  "RequestID: PRIVATE, HostID: PRIVATE, api error AccessDenied: Access Denied")
        summary = "reading S3 Bucket (PRIVATE): " + denial

        def event(text, detail="", **extra):
            diagnostic = dict(severity="error", summary=text, detail=detail, **extra)
            return json.dumps(dict(type="diagnostic", diagnostic=diagnostic, **{"@message": "PRIVATE"}))

        for record in (event(summary), event("reading S3 Bucket (PRIVATE)", denial),
                       event(summary, range=dict(filename="example.tf", start=dict(line=1, column=1)))):
            path.write_text(record)
            self.writer(operation="APPLY", code="plan 1", ok=False)
            self.assertIn("provider-reported S3 HeadBucket 403 AccessDenied", self.logs)
            self.assertNotIn("unknown error", self.logs)
        self.assertIn("scratch envs/stack/example.tf:1:1", self.logs)
        other = denial.replace("HeadBucket", "ListObjectsV2")
        forbidden = denial.replace("AccessDenied: Access Denied", "Forbidden: Forbidden")
        for record in (event(other), event(forbidden)):
            path.write_text(record)
            self.writer(code="plan 1", ok=False)
            self.assertIn("provider-reported 403 authorization failure", self.logs)
            self.assertNotRegex(self.logs, "S3|HeadBucket|ListObjectsV2|AccessDenied|Forbidden|records omitted")
        for record in (event(summary.replace("403", "404")), event(summary, "StatusCode: 500"),
                       event("reading S3 Bucket (PRIVATE)", other), event(other, forbidden),
                       event(other.replace("403", "500")), event(forbidden.replace(": Forbidden", ": NotFound")),
                       event(other + "\n::error::PRIVATE"),
                       event(summary.replace("HeadBucket", "HeadObject")), event(summary.split(", api")[0]),
                       event("AccessDenied", denial), event(denial + "\n::error::PRIVATE"),
                       event("unknown", snippet=denial)):
            path.write_text(record)
            self.writer(code="plan 1", ok=False)
            self.assertNotRegex(self.logs, "provider-reported|RequestID|HostID|verify target|verify bucket")
        for record in (event(denial, {"PRIVATE": "value"}),
                       event(denial).replace('"diagnostic",', '"progress",'),
                       event(denial).replace('"severity":', '"severity":"warning","severity":'),
                       event(denial)[:-1] + ', "@level":"warn"}'):
            path.write_text(record)
            self.writer(code="plan 1", ok=False)
            self.assertIn("no raw diagnostic retained", self.logs)
            self.assertNotRegex(self.logs, "HeadBucket|403|AccessDenied")

    def test_direct_commands_and_unclassified_failures(self):
        self.assertNotRegex(self.script, r"\b(?:gnu)?timeout\b(?![=])")
        for status in (124, 137):
            self.assertEqual(self.writer(code=f"plan {status}", ok=False), ["init", "validate", "plan"])
            self.assertEqual(self.writer_status, status)
            self.assertIn(f"Terraform plan: exit {status}", self.logs)
            self.assertNotIn("timeout", self.logs)

    def test_cleanup_stops_remaining_descendants(self):
        self.writer(code="plan descendant", ok=False)
        self.assertTrue((self.base / "started").exists())
        time.sleep(1.1)  # Give an escaped descendant time to write its marker.
        self.assertFalse((self.base / "escaped").exists())

    def test_cancellation_interrupts_before_cleanup(self):
        (self.base / "saved").write_bytes(b"exact")
        waiting, interrupted = self.base / "waiting", self.base / "interrupted"
        for mode, expected in (("TERM", 143), ("INT", 130)):
            script = f"""(
  while [[ ! -e waiting ]]; do
    (( SECONDS < 8 )) && kill -0 $$ || exit 1
    sleep .02
  done
  kill -{mode} $$
) &
""" + self.script
            for phase in ("plan", "show", "apply"):
                with self.subTest(mode=mode, phase=phase):
                    waiting.unlink(missing_ok=True)
                    interrupted.unlink(missing_ok=True)
                    calls = self.writer("APPLY", f"{phase} wait", False, script)
                    self.assertTrue(waiting.exists(), "handler never ready: " + self.logs)
                    self.assertTrue(interrupted.exists(), "interrupt not handled: " + self.logs)
                    self.assertEqual(self.writer_status, expected, self.logs)
                    self.assertEqual(calls, ["init", "validate"] + ["plan", "show", "apply"][:["plan", "show", "apply"].index(phase)+1])
                    if phase == "apply":
                        state, = self.base.glob("test-recovery-*/errored.tfstate")
                        self.assertEqual(state.read_text(), "PRIVATE")
                        state.unlink()

    @unittest.skipUnless(shutil.which("terraform"), "offline Terraform unavailable")
    def test_generated_identity_lock_key_boundaries(self):
        self.tool.unlink()
        materialize(self.base)
        variables = (self.base / "modules/identity/variables.tf").read_text()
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

    @unittest.skipUnless(shutil.which("terraform"), "offline Terraform unavailable")
    def test_real_missing_module_and_required_input(self):
        self.tool.unlink()
        source = self.base / "source"
        source.write_text('module "PRIVATE" { source = "./PRIVATE" }\n')
        self.writer(ok=False)
        self.assertIn("Terraform init: exit 1", self.logs)
        self.assertIn("source unavailable; module directory unreadable", self.logs)
        self.assertEqual(self.logs.count("module directory unreadable"), 1)
        source.write_text('variable "PRIVATE" {}\n')
        self.writer(ok=False)
        self.assertIn("Terraform plan: exit 1", self.logs)
        self.assertIn("scratch envs/stack/example.tf:1:1; missing required input", self.logs)

    @unittest.skipUnless(shutil.which("terraform"), "offline Terraform unavailable")
    def test_real_offline_json_and_saved_bytes(self):
        self.tool.unlink()
        source = self.base / "source"
        source.write_text('output "example" {\n  value = "PRIVATE"\n  precondition {\n'
                          '    condition = terraform.workspace != "default"\n'
                          '    error_message = "::error::PRIVATE"\n  }\n}\n')
        self.writer(ok=False)
        self.assertIn("Terraform validate: exit 1", self.logs)
        self.assertIn("scratch envs/stack/example.tf:4:", self.logs)
        source.write_text('variable "enabled" { default = false }\noutput "example" {\n'
                          '  value = "PRIVATE"\n  precondition {\n    condition = var.enabled\n'
                          '    error_message = "::error::PRIVATE"\n  }\n}\n')
        self.writer(ok=False)
        self.assertIn("Terraform plan: exit 1", self.logs)
        self.assertIn("Terraform plan: scratch envs/stack/example.tf:5:17; Module output value "
                      "precondition failed", self.logs)
        source.write_text('output "example" { value = "PRIVATE" }\n')
        self.writer(operation="APPLY")
        self.assertIn("Terraform plan: exit 2", self.logs)
        self.assertIn("Terraform apply: exit 0", self.logs)
        source.write_text("")
        self.writer(operation="APPLY")
        self.assertIn("Terraform apply: exit 0", self.logs)
        self.assertIn("Terraform plan: exit 0", self.logs)
