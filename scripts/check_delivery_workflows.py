#!/usr/bin/env python3
"""Static property checks for the delivery workflows.

Asserts the controls required by the approved trunk-based delivery model
(shared PROJECT_EXECUTION.md, "Repository and delivery strategy") and by the
owner-confirmed two-environment deployment model:

  * ci.yml runs on pull requests to main and on pushes to main;
  * pre-merge gates exist and are bound to one explicit candidate revision;
  * the secret scan runs the open-source gitleaks CLI at a pinned,
    checksum-verified version (no licence-gated action, no licence secret);
  * the secret scan is scoped to the files the change under review touches,
    derived from the event-payload commit SHAs (`git diff --name-only
    --diff-filter=ACMR`) and scanned with `gitleaks dir` over a staging mirror
    of exactly those paths, rather than a whole-commit range or the full
    repository history: a long-lived branch would otherwise re-report every
    finding the history already contains;
  * an empty changed-file list succeeds with an explicit message and a
    changed-file diff that cannot be computed fails closed;
  * the pre-existing findings the scan no longer re-reports are recorded as
    debt in `docs/ai-sdlc/SECRET-SCAN-DEBT.md` with no allowlist entry added;
  * after merge, one build produces a stored artifact with an immutable
    SHA-256 digest and provenance, and is not rebuilt later;
  * the automatic test writer runs only from the protected-main build;
  * the only environment names in any workflow are `test` and `production`;
    the removed per-action names must never reappear;
  * promotion deploys the tested artifact to `test` first, verifies it there,
    and only then promotes the same artifact to `production`;
  * only the two guarded test writers may mutate outside production;
  * no gate can be silently skipped.

These are static assertions over the YAML, not a substitute for a real
pipeline run, provider-side branch/environment protection, QA or Security
review.

Usage:
    python3 scripts/check_delivery_workflows.py \\
        [ci.yml] [release-promotion.yml] [terraform.yml]

Exit codes: 0 all properties hold, 1 a property failed, 2 the checker could
not run (missing file, unparsable YAML, missing PyYAML).
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

try:
    import yaml
except ModuleNotFoundError:  # pragma: no cover - environment guard
    print("::error::PyYAML is required to check the workflow properties")
    sys.exit(2)

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CI = REPO_ROOT / ".github" / "workflows" / "ci.yml"
DEFAULT_RELEASE = REPO_ROOT / ".github" / "workflows" / "release-promotion.yml"
DEFAULT_TERRAFORM = REPO_ROOT / ".github" / "workflows" / "terraform.yml"

# The owner-confirmed deployment model is exactly two environments.
ALLOWED_ENVIRONMENTS = {"test", "production"}
# Environment names that belonged to a superseded model and must never return.
REMOVED_ENVIRONMENTS = ("terraform-plan", "terraform-apply")
# Outside the guarded test helpers, mutations require the reviewer-bearing environment.
REVIEWER_ENVIRONMENT = "production"

# Commands that mutate infrastructure or a runtime target.
MUTATION_PATTERNS = [
    r"""\bterraform\s+(?:-chdir=(?:"[^"]+"|'[^']+'|\S+)\s+)?(plan|apply|destroy|import)\b""",
    r"\baws\s+deploy\b",
    r"\baws\s+cloudformation\s+(deploy|create-stack|update-stack)\b",
    r"\baws\s+lambda\s+update-function-code\b",
    r"\bkubectl\s+(apply|delete|rollout)\b",
    r"\bhelm\s+(install|upgrade)\b",
    r"\bserverless\s+deploy\b",
    r"\bcdk\s+deploy\b",
]

# Commands that would rebuild the reviewed artifact instead of consuming it.
BUILD_PATTERN = r"\b(mvn|mvnw|gradle|gradlew|npm\s+run\s+build|docker\s+build|javac)\b"

# Commands that would deploy, release or mutate infrastructure. None may appear
# in a delivery workflow of this repository.
FORBIDDEN_COMMANDS = [
    r"\bterraform\s+apply\b",
    r"\bterraform\s+destroy\b",
    r"\bterraform\s+import\b",
    r"\baws\s+deploy\b",
    r"\baws\s+cloudformation\s+(deploy|create-stack|update-stack)\b",
    r"\baws\s+lambda\s+update-function-code\b",
    r"\baws\s+s3\s+(cp|sync)\b",
    r"\bkubectl\s+apply\b",
    r"\bhelm\s+(install|upgrade)\b",
    r"\bdocker\s+push\b",
    r"\bgh\s+release\s+(create|upload)\b",
    r"\bserverless\s+deploy\b",
    r"\bcdk\s+deploy\b",
    r"\bgh\s+pr\s+merge\b",
]

GATE_JOBS = ("build-test", "secret-scan", "iac-and-dependency-scan", "codeql", "workflow-policy")
RELEASE_JOB = "release-artifact"
SUMMARY_JOB = "gate-summary"
TERRAFORM_GATE = "terraform-static"
TERRAFORM_CHECKS = "./.github/workflows/terraform-checks.yml"

SHA40 = re.compile(r"^[a-f0-9]{40}$")


class Report:
    def __init__(self, title: str) -> None:
        self.title = title
        self.rows: list[tuple[str, bool, str]] = []

    def check(self, name: str, ok: bool, detail: str = "") -> None:
        self.rows.append((name, bool(ok), detail))

    def emit(self) -> bool:
        print(f"\n== {self.title} ==")
        for name, ok, detail in self.rows:
            status = "PASS" if ok else "FAIL"
            line = f"  [{status}] {name}"
            if detail:
                line += f" — {detail}"
            print(line)
        failed = [name for name, ok, _ in self.rows if not ok]
        print(f"  {len(self.rows) - len(failed)}/{len(self.rows)} properties hold")
        return not failed


def load(path: Path):
    if not path.is_file():
        print(f"::error::Workflow file not found: {path}")
        sys.exit(2)
    text = path.read_text(encoding="utf-8")
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        print(f"::error::YAML does not parse in {path}: {exc}")
        sys.exit(2)
    if not isinstance(doc, dict):
        print(f"::error::Workflow root is not a mapping in {path}")
        sys.exit(2)
    return doc, text


def on_block(doc: dict):
    # YAML 1.1 parses the bare key `on` as boolean True.
    for key in ("on", True):
        if key in doc:
            return doc[key]
    return None


def jobs(doc: dict) -> dict:
    value = doc.get("jobs")
    return value if isinstance(value, dict) else {}


def steps_of(job: dict) -> list:
    value = job.get("steps")
    return value if isinstance(value, list) else []


def run_text(job: dict) -> str:
    return "\n".join(str(step.get("run", "")) for step in steps_of(job) if isinstance(step, dict))


def job_env_text(job: dict) -> str:
    """Every env key/value declared on the job or on its steps."""
    chunks = []
    job_env = job.get("env") if isinstance(job, dict) else None
    if isinstance(job_env, dict):
        chunks.extend(f"{key}={value}" for key, value in job_env.items())
    for step in steps_of(job):
        if isinstance(step, dict) and isinstance(step.get("env"), dict):
            chunks.extend(f"{key}={value}" for key, value in step["env"].items())
    return "\n".join(chunks)


def all_run_text(doc: dict) -> str:
    return "\n".join(run_text(job) for job in jobs(doc).values() if isinstance(job, dict))


def all_uses(doc: dict) -> list:
    return [
        str(step.get("uses", ""))
        for job in jobs(doc).values()
        if isinstance(job, dict)
        for step in steps_of(job)
        if isinstance(step, dict) and step.get("uses")
    ]


def steps_using(job: dict, prefix: str) -> list:
    return [
        step
        for step in steps_of(job)
        if isinstance(step, dict) and str(step.get("uses", "")).startswith(prefix)
    ]


def needs_of(job: dict) -> list:
    value = job.get("needs")
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    return list(value)


def job_environment(job: dict):
    """Return the job's environment name (string or {name: ...} form)."""
    environment = job.get("environment") if isinstance(job, dict) else None
    if isinstance(environment, dict):
        return environment.get("name")
    return environment


def environment_names(doc: dict) -> list:
    return [
        str(job_environment(job))
        for job in jobs(doc).values()
        if isinstance(job, dict) and job_environment(job) is not None
    ]


def reachable(start: str, job_map: dict, seen: set | None = None) -> set:
    """Every job transitively required by `start` (excluding `start`)."""
    seen = set() if seen is None else seen
    job = job_map.get(start)
    if not isinstance(job, dict):
        return seen
    for dependency in needs_of(job):
        if dependency in seen:
            continue
        seen.add(dependency)
        reachable(dependency, job_map, seen)
    return seen


def secret_scan_pin(job: dict) -> tuple[str | None, str | None]:
    """Return (GITLEAKS_VERSION, GITLEAKS_SHA256) declared on the job's steps."""
    version = None
    digest = None
    for step in steps_of(job):
        if not isinstance(step, dict) or not isinstance(step.get("env"), dict):
            continue
        for key, value in step["env"].items():
            if key == "GITLEAKS_VERSION":
                version = str(value)
            elif key == "GITLEAKS_SHA256":
                digest = str(value)
    return version, digest


def dispatch_inputs(doc: dict) -> dict:
    block = on_block(doc)
    if not isinstance(block, dict):
        return {}
    dispatch = block.get("workflow_dispatch")
    if not isinstance(dispatch, dict):
        return {}
    inputs = dispatch.get("inputs")
    return inputs if isinstance(inputs, dict) else {}


def check_ci(doc: dict, text: str, report: Report) -> None:
    trigger = on_block(doc)
    trigger = trigger if isinstance(trigger, dict) else {}
    pull_request = trigger.get("pull_request")
    push = trigger.get("push")

    pr_branches = pull_request.get("branches") if isinstance(pull_request, dict) else None
    report.check(
        "triggers on pull requests targeting main",
        isinstance(pr_branches, list) and "main" in pr_branches,
        f"pull_request.branches={pr_branches}",
    )

    push_branches = push.get("branches") if isinstance(push, dict) else None
    report.check(
        "triggers on pushes to main",
        isinstance(push_branches, list) and "main" in push_branches,
        f"push.branches={push_branches}",
    )

    ignored = push.get("branches-ignore") if isinstance(push, dict) else None
    report.check(
        "main is not excluded from push triggers",
        not ignored,
        f"push.branches-ignore={ignored}",
    )

    job_map = jobs(doc)

    candidate = job_map.get("candidate")
    report.check(
        "a single candidate revision is resolved for the run",
        isinstance(candidate, dict)
        and isinstance(candidate.get("outputs"), dict)
        and "sha" in (candidate.get("outputs") or {}),
        "jobs.candidate.outputs.sha",
    )

    missing_gates = [name for name in GATE_JOBS if name not in job_map]
    report.check(
        "required gates exist (tests, secret scan, IaC/dependency scan, SAST, workflow policy)",
        not missing_gates,
        f"missing={missing_gates}" if missing_gates else "all present",
    )

    unbound = []
    for name in GATE_JOBS:
        job = job_map.get(name)
        if not isinstance(job, dict):
            unbound.append(name)
            continue
        checkouts = steps_using(job, "actions/checkout")
        ref_ok = any(
            str((step.get("with") or {}).get("ref", "")).find("needs.candidate.outputs.sha") >= 0
            for step in checkouts
        )
        verify_ok = "rev-parse HEAD" in run_text(job) and "::error::" in run_text(job)
        if not (ref_ok and verify_ok and "candidate" in needs_of(job)):
            unbound.append(name)
    report.check(
        "every gate job checks out and re-verifies the candidate revision",
        not unbound,
        f"unbound={unbound}" if unbound else "all gates bound to needs.candidate.outputs.sha",
    )

    test_steps = steps_of(job_map.get("build-test", {}))
    test_commands = [step.get("run", "") for step in test_steps
                     if "if" not in step and not step.get("continue-on-error")]
    report.check(
        "general and isolated Maven suites and browser JS contracts are required",
        "mvn -B -ntp '-Dtest=!ConsoleHistoryRouteDynamoIntegrationTest,!ConsolePurchaseBrowserIT,!WsNotifierHandlerIT' verify" in test_commands
        and any("bash src/test/h1/run-loopback.sh |" in command
                and "bash src/test/h1/run-loopback.sh --purchase |" in command
                and "bash src/test/h1/run-loopback.sh --notifier |" in command for command in test_commands)
        and "node --test src/test/js/*.test.mjs" in test_commands,
        "H1 is excluded from the general invocation and required through the isolated harness",
    )

    skipped = []
    if any(job.get("if") in (False, "false", "${{ false }}") for job in job_map.values()):
        skipped.append("if:false job")
    for job_name, job in job_map.items():
        if not isinstance(job, dict):
            continue
        if job.get("continue-on-error"):
            skipped.append(f"{job_name}: job continue-on-error")
        for index, step in enumerate(steps_of(job)):
            if isinstance(step, dict) and step.get("continue-on-error"):
                skipped.append(f"{job_name} step {index}: continue-on-error")
    report.check(
        "gates cannot be silently skipped or made non-blocking",
        not skipped,
        f"offenders={skipped}" if skipped else "no if:false and no continue-on-error",
    )

    gate_ifs = [
        f"{name}: {job.get('if')}"
        for name, job in job_map.items()
        if name in GATE_JOBS and job.get("if")
    ]
    report.check(
        "gate jobs are not restricted to only one event",
        not gate_ifs,
        f"conditional gates={gate_ifs}" if gate_ifs else "gates run on every trigger",
    )

    secret_job = job_map.get("secret-scan")
    secret_job = secret_job if isinstance(secret_job, dict) else {}
    secret_run = run_text(secret_job)
    secret_version, secret_digest = secret_scan_pin(secret_job)

    report.check(
        "the secret scan runs the open-source gitleaks CLI instead of the licence-gated action",
        "secret-scan" in job_map
        and not any(use.startswith("gitleaks/gitleaks-action") for use in all_uses(doc))
        and re.search(r"\bgitleaks\s+dir\b", secret_run) is not None,
        "no gitleaks/gitleaks-action step; `gitleaks dir` CLI invocation",
    )

    report.check(
        "no workflow references the gitleaks licence credential",
        "GITLEAKS_LICENSE" not in text,
        "GITLEAKS_LICENSE absent from ci.yml",
    )

    report.check(
        "the secret scan fails the build when findings exist",
        "--exit-code 1" in secret_run
        and "set -euo pipefail" in secret_run
        and "::error::" in secret_run
        and re.search(r"exit\s+1", secret_run) is not None,
        "gitleaks --exit-code 1 plus an explicit ::error:: failure",
    )

    report.check(
        "the gitleaks binary version is pinned",
        secret_version is not None
        and re.match(r"^\d+\.\d+\.\d+$", secret_version) is not None,
        f"GITLEAKS_VERSION={secret_version}",
    )

    report.check(
        "the gitleaks download is checksum-verified before execution",
        secret_digest is not None
        and re.match(r"^[a-f0-9]{64}$", secret_digest) is not None
        and re.search(r"sha256sum\s+--strict\s+-c", secret_run) is not None,
        f"GITLEAKS_SHA256={secret_digest}",
    )

    report.check(
        "no workflow pipes a downloaded installer into a shell",
        re.search(r"(curl|wget)[^\n|]*\|\s*(sudo\s+)?(ba|z)?sh\b", text) is None,
        "no unverified installer pipeline",
    )

    report.check(
        "the secret scan fails closed when the scanner cannot be installed or run",
        secret_run.count("::error::") >= 5
        and secret_run.count("fails closed") >= 5
        and "command -v gitleaks" in secret_run
        and re.search(r"exit\s+1", secret_run) is not None,
        f"explicit fail-closed messages: {secret_run.count('fails closed')}",
    )

    git_invocations = re.findall(r"gitleaks\s+git\b[^\n]*", secret_run)
    report.check(
        "the secret scan derives a changed-file list from the event payload SHAs",
        "git diff --name-only" in secret_run
        and "--diff-filter=ACMR" in secret_run
        and re.search(r'git\s+diff\s+--name-only[^\n]*"\$\{diff_args\[@\]\}"', secret_run)
        is not None
        and 'diff_args=("${base}...${head}")' in secret_run
        and 'diff_args=("${before}..${after}")' in secret_run
        and not git_invocations,
        "git diff --name-only --diff-filter=ACMR over payload-derived diff_args; no commit-range scan",
    )

    report.check(
        "the scan runs over only the changed paths, mirrored into a staging tree",
        'stage="${RUNNER_TEMP}/changed-tree"' in secret_run
        and re.search(r'done\s*<\s*"\$\{changed\}"', secret_run) is not None
        and "cp -p --" in secret_run
        and re.search(
            r'cd\s+"\$\{stage\}"\s*&&\s*gitleaks\s+dir\s+\.', secret_run
        )
        is not None
        and "--log-opts" not in secret_run,
        "gitleaks dir . runs from ${stage}, populated only from ${changed}",
    )

    report.check(
        "an empty changed-file list succeeds with an explicit message instead of failing or scanning everything",
        re.search(r'if\s+\[\s*"\$\{count\}"\s+-eq\s+0\s*\]', secret_run) is not None
        and "nothing to scan" in secret_run,
        "count==0 prints an explicit message and the job does not fail",
    )

    secret_env = job_env_text(secret_job)
    payload_tokens = (
        "github.event.pull_request.base.sha",
        "github.event.pull_request.head.sha",
        "github.event.before",
        "github.event.after",
    )
    missing_payload = [token for token in payload_tokens if token not in secret_env]
    report.check(
        "the scan range is derived from the event payload commit SHAs",
        not missing_payload,
        f"missing={missing_payload}" if missing_payload else "base/head and before/after from the event",
    )

    report.check(
        "an all-zero push base falls back to the pushed head commit and its parent, as commented",
        "^0+$" in secret_run
        and 'diff_args=("${after}^" "${after}")' in secret_run
        and "git hash-object -t tree /dev/null" in secret_run
        and "root commit" in secret_run
        and "all zeros" in text,
        "zero before -> diff of the pushed head commit against its parent, "
        "empty tree for a root commit",
    )

    debt_doc = REPO_ROOT / "docs" / "ai-sdlc" / "SECRET-SCAN-DEBT.md"
    debt_text = debt_doc.read_text(encoding="utf-8") if debt_doc.is_file() else ""
    report.check(
        "the pre-existing secret findings are recorded as debt and referenced by the gate",
        debt_doc.is_file()
        and "docs/ai-sdlc/SECRET-SCAN-DEBT.md" in text
        and "pre-existing" in debt_text
        and "published history" in debt_text
        and "allowlist" in debt_text,
        f"debt document={'present' if debt_doc.is_file() else 'MISSING'}",
    )

    release = job_map.get(RELEASE_JOB)
    release_if = str(release.get("if", "")) if isinstance(release, dict) else ""
    report.check(
        "release artifact job only runs for the initial push attempt on main",
        release_if == ("github.event_name == 'push' && github.ref == 'refs/heads/main'"
                       " && github.run_attempt == '1'"),
        f"if: {release_if or 'MISSING'}",
    )

    release_needs = set(needs_of(release)) if isinstance(release, dict) else set()
    report.check(
        "release artifact is built only after every gate passed",
        (set(GATE_JOBS) | {"candidate", TERRAFORM_GATE}).issubset(release_needs),
        f"needs={sorted(release_needs)}",
    )

    package_steps = [
        name
        for name, job in job_map.items()
        if isinstance(job, dict)
        and re.search(r"\bmvn\b[^\n]*\bpackage\b", run_text(job))
    ]
    report.check(
        "the application artifact is packaged exactly once",
        package_steps == [RELEASE_JOB],
        f"packaging jobs={package_steps}",
    )

    uploads = steps_using(release, "actions/upload-artifact") if isinstance(release, dict) else []
    artifact_ok = False
    retention = None
    if len(uploads) == 1:
        step = uploads[0]
        with_block = step.get("with") or {}
        paths = str(with_block.get("path", ""))
        name_expr = str(with_block.get("name", ""))
        try:
            retention = int(with_block.get("retention-days"))
        except (TypeError, ValueError):
            retention = None
        artifact_ok = (
            paths == "candidate-output/"
            and "needs.candidate.outputs.sha" in name_expr
            and retention is not None
            and retention >= 30
            and str(with_block.get("if-no-files-found", "")) == "error"
            and step.get("if") is None
            and not with_block.get("overwrite", False)
        )
    report.check(
        "the deployable artifact is stored with a retention policy",
        artifact_ok,
        f"retention-days={retention}",
    )

    release_steps = steps_of(release or {})
    producers = [step for step in release_steps
                 if "python3 scripts/package_candidate.py candidate-output" in
                 [line.strip() for line in step.get("run", "").splitlines()]]
    provenance_ok = (len(producers) == len(uploads) == 1
                     and release_steps.index(producers[0]) < release_steps.index(uploads[0])
                     and set(producers[0].get("env", {})) == {
                         "SOURCE_COMMIT", "SOURCE_REF", "WORKFLOW_RUN_ID",
                         "WORKFLOW_RUN_ATTEMPT", "WORKFLOW_REF", "REPOSITORY",
                     })
    report.check(
        "an immutable digest and provenance are recorded for the artifact",
        provenance_ok,
        "complete bundle producer precedes the only upload",
    )
    test_preflight = job_map.get("test-release-preflight") or {}
    ready_if = release_if + " && needs.workflow-policy.outputs.test_lifecycle == 'ready'"
    workflow_policy = job_map.get("workflow-policy") or {}
    lifecycle_steps = [step for step in steps_of(workflow_policy)
                       if step.get("id") == "lifecycle"]
    report.check(
        "a mandatory unprivileged gate resolves the explicit checked-in lifecycle",
        len(lifecycle_steps) == 1
        and lifecycle_steps[0].get("if") is None
        and lifecycle_steps[0].get("continue-on-error") is None
        and workflow_policy.get("continue-on-error") is None
        and workflow_policy.get("outputs") == {
            "test_lifecycle": "${{ steps.lifecycle.outputs.mode }}",
        }
        and lifecycle_steps[0].get("run", "").splitlines() == [
            "set -euo pipefail", 'mode="$(python3 scripts/test_lifecycle.py)"',
            """printf 'mode=%s\\n' "$mode" >> "$GITHUB_OUTPUT" """.strip(),
        ],
    )
    input_paths = ["infra/terraform/test-release-inventory.json", "infra/terraform/test-stage-policy.json"]
    public_vars = {"APPROVED_TEST_INVENTORY_SHA256", "APPROVED_TEST_STAGE_SHA256"}
    variable_inputs = {name: "${{ vars." + name + " }}" for name in
                       public_vars | {"AWS_ACCOUNT_ID", "AWS_ROLE_ARN"}}
    run_inputs = {
        "GH_TOKEN": "${{ github.token }}",
        "GITHUB_REF_PROTECTED": "${{ github.ref_protected }}",
        "SOURCE_COMMIT": "${{ needs.candidate.outputs.sha }}",
        "SOURCE_REF": "${{ github.ref }}",
        "WORKFLOW_RUN_ID": "${{ github.run_id }}",
        "WORKFLOW_RUN_ATTEMPT": "${{ github.run_attempt }}",
        "WORKFLOW_REF": "${{ github.workflow_ref }}",
        "REPOSITORY": "${{ github.repository }}",
        "EXPECTED_ARTIFACT_ID": "${{ needs.release-artifact.outputs.artifact_id }}",
        "EXPECTED_MANIFEST_SHA256": "${{ needs.release-artifact.outputs.manifest_sha256 }}",
        "OUTSIDE_TEST_NAMES": "${{ needs.gate-summary.outputs.outside_test_names }}",
        "OUTSIDE_AWS_ACCOUNT_ID": "${{ needs.gate-summary.outputs.outside_account_id }}",
        "OUTSIDE_AWS_ROLE_ARN": "${{ needs.gate-summary.outputs.outside_role_arn }}",
    }
    release_command = ["python3", "scripts/deploy_test_release.py", '"$RUNNER_TEMP/test-release"', *input_paths]
    release_checkout = {"ref": "${{ needs.candidate.outputs.sha }}", "persist-credentials": False}
    public_steps = steps_of(test_preflight)
    public_env = public_steps[-1].get("env", {}) if public_steps else {}
    report.check(
        "test preflight runs only after initial main producer and ties download to its output",
        test_preflight.get("if") == ready_if
        and set(needs_of(test_preflight)) == {"candidate", RELEASE_JOB, "gate-summary", "workflow-policy"}
        and test_preflight.get("permissions") == {"contents": "read", "actions": "read"}
        and test_preflight.get("environment") == "test"
        and len(public_steps) == 2
        and public_steps[0].get("uses", "").startswith("actions/checkout@")
        and public_steps[0].get("with") == release_checkout
        and "env" not in test_preflight
        and not any(step.get("if") or step.get("continue-on-error") is not None for step in public_steps)
        and test_preflight.get("continue-on-error") is None
        and "secrets." not in str(test_preflight)
        and not steps_using(test_preflight, "aws-actions/configure-aws-credentials@")
        and public_env == run_inputs | variable_inputs
        and public_steps[-1].get("run", "").replace("\\\n", "").split() == [
            "set", "-euo", "pipefail", *release_command, "--public-preflight",
        ],
        "main-only, no OIDC or secrets, exact producer artifact and both independent approvals",
    )

    offenders = []
    haystack = all_run_text(doc)
    for pattern in FORBIDDEN_COMMANDS:
        match = re.search(pattern, haystack)
        if match:
            offenders.append(match.group(0))
    report.check(
        "CI has no direct mutation commands outside the guarded release entry point",
        not offenders,
        f"offenders={offenders}" if offenders else "no deploy/release commands",
    )

    stage = job_map.get("test-stage") or {}
    stage_run = run_text(stage)
    assumptions = steps_using(stage, "aws-actions/configure-aws-credentials@")
    steps = steps_of(stage)
    preflights = [step for step in steps if "--preflight" in step.get("run", "")]
    consumers = [step for step in steps if "scripts/deploy_test_release.py" in step.get("run", "")
                 and "--preflight" not in step["run"]]
    report.check(
        "only the serialized initial main release job writes to test using the declared role",
        stage.get("environment") == "test" and stage.get("if") == ready_if
        and set(needs_of(stage)) == {
            "candidate", RELEASE_JOB, "gate-summary", "workflow-policy", "test-release-preflight",
        }
        and {name: job.get("environment") for name, job in job_map.items() if job.get("environment")}
        == {"test-release-preflight": "test", "test-stage": "test"}
        and stage.get("concurrency") == {"group": "acquiring-simulator-test-writer",
                                         "cancel-in-progress": False}
        and doc.get("concurrency", {}).get("cancel-in-progress") == "${{ github.event_name == 'pull_request' }}"
        and len(preflights) == len(assumptions) == len(consumers) == 1
        and steps[0].get("uses", "").startswith("actions/checkout@")
        and steps[0].get("with") == release_checkout
        and preflights[0]["run"].replace("\\\n", "").split() == [
            "set", "-euo", "pipefail", *release_command, "--preflight",
        ]
        and preflights[0].get("id") == "verified-target"
        and preflights[0].get("env") == consumers[0].get("env") == {
            **variable_inputs,
            "TEST_STACK_INPUTS": "${{ secrets.TEST_STACK_INPUTS }}",
        }
        and stage.get("env") == run_inputs
        and steps.index(preflights[0]) < steps.index(assumptions[0]) < steps.index(consumers[0])
        and consumers[0]["run"].replace("\\\n", "").split() == [
            "set", "-euo", "pipefail", "umask", "077", *release_command,
        ]
        and assumptions[0]["with"]["role-to-assume"] == "${{ steps.verified-target.outputs.role_arn }}"
        and assumptions[0]["with"]["allowed-account-ids"] == "${{ steps.verified-target.outputs.account_id }}"
        and assumptions[0]["with"]["aws-region"] == "${{ steps.verified-target.outputs.region }}"
        and not any(step.get("if") or step.get("continue-on-error") is not None for step in steps)
        and stage.get("continue-on-error") is None
        and "TEST_AWS_ACCOUNT_ID" not in text
        and not steps_using(stage, "actions/upload-artifact")
        and re.search(BUILD_PATTERN, stage_run) is None,
        "exact bundle and protected test inputs validated before identity; no build or plan upload",
    )

    summary = job_map.get(SUMMARY_JOB)
    summary_needs = set(needs_of(summary)) if isinstance(summary, dict) else set()
    summary_run = run_text(summary) if isinstance(summary, dict) else ""
    status_steps = [step for step in steps_of(summary or {})
                    if step.get("name") == "Record the immutable candidate and pending test status"]
    report.check(
        "pending first provisioning reports test not deployed and points to the manual path",
        len(status_steps) == 1 and status_steps[0].get("if") == release_if
        and status_steps[0].get("continue-on-error") is None
        and status_steps[0].get("env") == {
            "MODE": "${{ needs.workflow-policy.outputs.test_lifecycle }}",
            "ARTIFACT_ID": "${{ needs.release-artifact.outputs.artifact_id }}",
            "MANIFEST_SHA256": "${{ needs.release-artifact.outputs.manifest_sha256 }}",
        }
        and "pending-first-provisioning)" in summary_run and "Test not deployed by CI" in summary_run
        and "docs/aws-operation-a.md#first-test-provisioning" in summary_run
        and "Missing or invalid test lifecycle output" in summary_run
        and not any("provision_test.py" in run_text(job) for job in job_map.values()),
    )
    scope_steps = [step for step in steps_of(summary or {}) if step.get("id") == "release-variable-scope"]
    scope_expr = scope_steps[0].get("env", {}).get("OUTSIDE_TEST_NAMES", "") if scope_steps else ""
    scope_parts = re.findall(r"\$\{\{[^}]+\}\}", scope_expr)
    identity_steps = [step for step in steps_of(summary or {}) if step.get("id") == "identity-scope"]
    report.check(
        "the environment-free summary checks every critical release variable for broader scope",
        len(scope_steps) == 1 and scope_steps[0].get("if") == release_if
        and scope_steps[0].get("continue-on-error") is None
        and summary.get("outputs", {}).get("outside_test_names") == "${{ steps.release-variable-scope.outputs.names }}"
        and sorted(scope_parts) == sorted(
            f"${{{{ vars.{name} != '' && '{name}' || '' }}}}" for name in sorted(public_vars)
        )
        and " ".join(scope_parts) == scope_expr
        and 'printf \'names=%s\\n\' "${names[*]:-none}" >> "$GITHUB_OUTPUT"' in scope_steps[0].get("run", "")
        and not summary.get("environment")
        and len(identity_steps) == 1 and identity_steps[0].get("if") == release_if
        and identity_steps[0].get("continue-on-error") is None
        and identity_steps[0].get("run") == "python3 -B scripts/test_aws_binding.py"
        and identity_steps[0].get("env") == {
            key: variable_inputs[key] for key in ("AWS_ACCOUNT_ID", "AWS_ROLE_ARN")
        }
        and all(summary.get("outputs", {}).get("outside_" + field) ==
                "${{ steps.identity-scope.outputs.outside_" + field + " }}"
                for field in ("account_id", "role_arn")),
        "only names and scope digests flow to preflight and writer; absent scope evidence blocks release",
    )
    report.check(
        "a required-check summary fails the workflow when any gate did not succeed",
        (set(GATE_JOBS) | {RELEASE_JOB, TERRAFORM_GATE}).issubset(summary_needs)
        and str(summary.get("if", "")).startswith("always()")
        and "::error::" in summary_run
        and "success" in summary_run,
        f"needs={sorted(summary_needs)}",
    )

    report.check("Terraform checks are unconditional within CI",
                 job_map.get(TERRAFORM_GATE) == {"uses": TERRAFORM_CHECKS})
    report.check("CI grants cloud identity only to the guarded test release job",
                 stage.get("permissions") == {"contents": "read", "actions": "read", "id-token": "write"}
                 and all("id-token" not in (job.get("permissions") or {})
                         and "secrets" not in job for name, job in job_map.items() if name != "test-stage")
                 and doc.get("permissions") == {"contents": "read"})
    unpinned = [use for use in all_uses(doc)
                if use != TERRAFORM_CHECKS and not SHA40.match(use.split("@", 1)[-1])]
    report.check(
        "every third-party action is pinned to a reviewed commit SHA",
        not unpinned,
        f"unpinned={unpinned}" if unpinned else "all pinned",
    )


def check_release(doc: dict, report: Report) -> None:
    trigger = on_block(doc)
    trigger = trigger if isinstance(trigger, dict) else {}
    report.check(
        "promotion is manual only (no push or pull_request trigger)",
        set(trigger) == {"workflow_dispatch"},
        f"triggers={sorted(map(str, trigger))}",
    )

    inputs = dispatch_inputs(doc)
    required = {
        "source_commit",
        "artifact_digest",
        "ci_run_id",
        "qa_report_path",
        "approval_reference",
    }
    optional = [name for name, spec in inputs.items() if not (spec or {}).get("required")]
    report.check(
        "every promotion input is declared and required",
        required.issubset(inputs) and not optional,
        f"missing={sorted(required - set(inputs))} optional={optional}",
    )

    job_map = jobs(doc)
    envs = {
        name: job_environment(job)
        for name, job in job_map.items()
        if isinstance(job, dict) and job_environment(job) is not None
    }
    test_jobs = sorted(name for name, env in envs.items() if env == "test")
    production_jobs = sorted(name for name, env in envs.items() if env == "production")

    report.check(
        "the promotion has exactly one production stage",
        len(production_jobs) == 1,
        f"production jobs={production_jobs}",
    )
    report.check(
        "a test stage exists before production",
        bool(test_jobs),
        f"test jobs={test_jobs}",
    )

    candidate = job_map.get("candidate")
    report.check(
        "the shared verification job mutates nothing and enters no environment",
        isinstance(candidate, dict) and job_environment(candidate) is None,
        f"environment={job_environment(candidate) if isinstance(candidate, dict) else 'MISSING'}",
    )

    candidate_run = run_text(candidate) if isinstance(candidate, dict) else ""
    report.check(
        "candidate verification checks out and proves the requested revision",
        "rev-parse HEAD" in candidate_run
        and "EXPECTED_SHA" in candidate_run
        and "[ ! -f " in candidate_run,
        "revision and QA evidence bound to inputs.source_commit",
    )
    report.check(
        "candidate verification downloads the stored artifact and verifies digest and provenance",
        "gh run download" in candidate_run
        and "sha256sum" in candidate_run
        and "Digest mismatch" in candidate_run
        and "artifact-manifest.json" in candidate_run
        and "Provenance does not match" in candidate_run,
        "stored artifact, sha256 and manifest bound to the requested candidate",
    )
    report.check(
        "missing promotion input fails closed with an explicit message",
        "Missing required promotion input" in candidate_run and "exit 1" in candidate_run,
        "empty input aborts before any provider action",
    )

    # Every job that can reach a deployment target must consume the stored
    # artifact by digest; nothing may be rebuilt or re-uploaded.
    deploy_jobs = [name for name in envs if "gh run download" in run_text(job_map[name])]
    digest_offenders = []
    for name in deploy_jobs:
        run = run_text(job_map[name])
        if not (
            "sha256sum" in run
            and "EXPECTED_DIGEST" in run
            and "Digest mismatch" in run
            and re.search(BUILD_PATTERN, run) is None
        ):
            digest_offenders.append(name)
    report.check(
        "every deployment stage re-verifies the stored digest and rebuilds nothing",
        bool(deploy_jobs) and not digest_offenders,
        f"stages={sorted(deploy_jobs)} offenders={digest_offenders}",
    )
    report.check(
        "the same artifact is consumed in both the test and the production stage",
        {envs.get(name) for name in deploy_jobs} == ALLOWED_ENVIRONMENTS,
        "deploy environments=" + str(sorted(str(envs.get(name)) for name in deploy_jobs)),
    )

    build_commands = sorted(set(re.findall(BUILD_PATTERN, all_run_text(doc))))
    report.check(
        "promotion never rebuilds the artifact in any job",
        not build_commands,
        f"build commands={build_commands}" if build_commands else "no build step anywhere",
    )
    report.check(
        "promotion never creates a new artifact",
        not any(use.startswith("actions/upload-artifact") for use in all_uses(doc)),
        "no actions/upload-artifact step",
    )

    # Approved sequence: production may only start after the test deployment and
    # the verification in test both succeeded.
    sequence_ok = False
    detail = "no production job"
    if production_jobs:
        production = production_jobs[0]
        upstream = reachable(production, job_map)
        test_upstream = sorted(name for name in upstream if envs.get(name) == "test")
        verify_after_deploy = any(
            any(envs.get(dep) == "test" for dep in needs_of(job_map.get(name, {})))
            for name in test_upstream
        )
        sequence_ok = len(test_upstream) >= 2 and verify_after_deploy
        detail = f"upstream test jobs={test_upstream}"
    report.check(
        "production is reachable only after a test deployment and a test verification",
        sequence_ok,
        detail,
    )

    production_run = run_text(job_map.get(production_jobs[0], {})) if production_jobs else ""
    report.check(
        "the production stage requires the recorded human approval reference",
        "APPROVAL_REFERENCE" in production_run
        and "::error::" in production_run
        and "exit 1" in production_run,
        "approval_reference validated inside the production stage",
    )

    fail_closed_steps = [
        str(step.get("name", ""))
        for name in envs
        for step in steps_of(job_map.get(name, {}))
        if isinstance(step, dict) and "fails closed until configured" in str(step.get("name", ""))
    ]
    report.check(
        "both stages keep failing closed while deployment inputs are absent",
        len(fail_closed_steps) >= 2
        and all("not configured" in run_text(job_map[name]) for name in envs),
        f"fail-closed steps={len(fail_closed_steps)}",
    )

    offenders = []
    for name in job_map:
        for pattern in FORBIDDEN_COMMANDS:
            match = re.search(pattern, run_text(job_map[name]))
            if match:
                offenders.append(f"{name}: {match.group(0)}")
    report.check(
        "promotion runs no infrastructure or release mutation command",
        not offenders,
        f"offenders={offenders}" if offenders else "no deploy/release commands",
    )

    concurrency = doc.get("concurrency")
    group = str((concurrency or {}).get("group", "")) if isinstance(concurrency, dict) else ""
    cancel = (concurrency or {}).get("cancel-in-progress") if isinstance(concurrency, dict) else None
    report.check(
        "promotions of the same candidate are serialized",
        "source_commit" in group and cancel is False,
        f"group={group} cancel-in-progress={cancel}",
    )


def check_terraform(doc: dict, report: Report, *, staging=False) -> None:
    from terraform_test_plan import (
        BACKEND_VARIABLES, JOB_MINUTES, OPTIONAL, SENSITIVE_INPUTS, SESSION_SECONDS, SUPPLIED, input_name, scoped_names,
    )

    job_map = jobs(doc)
    dispatch = on_block(doc)
    inputs = ((dispatch or {}).get("workflow_dispatch") or {}).get("inputs") or {}
    expected = {"authorization": {"type": "string", "required": True}} if staging else {
        "target": {"type": "choice", "required": True, "options": ["test"], "default": "test"},
        "operation": {"type": "choice", "required": True, "options": ["PLAN", "APPLY"], "default": "PLAN"},
    }
    report.check(
        "Only explicitly authorized manual dispatch inputs",
        set(dispatch or {}) == {"workflow_dispatch"}
        and {name: {k: v for k, v in spec.items() if k != "description"}
             for name, spec in inputs.items()} == expected,
    )

    route = job_map.get("route") or {}
    route_steps = steps_of(route)
    scope_env = {name: "${{ vars." + name + " }}" for name in (
        "AWS_ACCOUNT_ID", "AWS_ROLE_ARN", *scoped_names(staging))}
    if not staging:
        scope_env["CURSOR_OUTSIDE"] = "${{ secrets.HISTORY_CURSOR != '' }}"
    operation_guard = '"$OPERATION" != STAGE' if staging else '( "$OPERATION" != PLAN && "$OPERATION" != APPLY )'
    report.check(
        "the unbound resolver rejects dispatch outside canonical protected main test",
        set(route) == {"name", "runs-on", "timeout-minutes", "permissions", "steps", "outputs"}
        and route.get("runs-on") == "ubuntu-latest"
        and len(route_steps) == 4
        and all(
            set(step) == {"shell", "env", "run"}
            and step["shell"] == "bash"
            and step["env"] == {
                "TARGET": "test" if staging else "${{ inputs.target }}",
                "OPERATION": "STAGE" if staging else "${{ inputs.operation }}",
                "REPOSITORY_OWNER_ID": "${{ github.repository_owner_id }}",
                "REF_PROTECTED": "${{ github.ref_protected }}",
            }
            for step in route_steps[:1]
        )
        and " ".join(route_steps[0]["run"].split()) == (
            'if [[ "$GITHUB_EVENT_NAME" != workflow_dispatch || '
            '"$GITHUB_REPOSITORY" != pazfernando/acquiring-simulator || '
            '"$GITHUB_REPOSITORY_ID" != 1464183820 || "$REPOSITORY_OWNER_ID" != 819418 || '
            '"$GITHUB_REF" != refs/heads/main || "$REF_PROTECTED" != true || '
            f'"$TARGET" != test || {operation_guard} || "$GITHUB_RUN_ATTEMPT" != 1 ]]; then '
            f'echo "::error::{"Staging" if staging else "Terraform"} requires manual test dispatch on protected main in the canonical repository." '
            'exit 1 fi'
        ),
    )

    readiness = job_map.get("readiness") or {}
    plan = job_map.get("plan") or {}
    common_keys = {"name", "needs", "environment", "runs-on", "timeout-minutes", "steps"}

    def action(step):
        return {key: value for key, value in step.items() if key != "name"}

    checkout = {
        "uses": "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1",
        "with": {"ref": "${{ github.sha }}", "persist-credentials": False},
    }
    verify = {"run": 'test "$(git rev-parse HEAD)" = "$GITHUB_SHA"'}
    report.check(
        "manual operations verify revision and outside scope without a lifecycle gate",
        list(map(action, route_steps[1:])) == [
            checkout, verify, {
                "id": "scope", "env": scope_env, "run": "python3 -B scripts/terraform_test_plan.py "
                + ("stage-scope" if staging else "scope"),
            },
        ] and route.get("outputs") == {
            field: "${{ steps.scope.outputs." + field + " }}" for field in (
                "outside_account_id", "outside_role_arn", "outside_scope")
        },
    )
    enrolled = {name: "${{ vars." + name + " }}" for name in BACKEND_VARIABLES}
    enrolled.update({
        "PRIVATE_BUCKET": "${{ vars.PRIVATE_BUCKET }}",
        "OUTSIDE_SCOPE": "${{ needs.route.outputs.outside_scope }}",
        "OPERATION": "${{ inputs.operation }}", "GH_TOKEN": "${{ github.token }}",
        "GITHUB_REF_PROTECTED": "${{ github.ref_protected }}",
        "OUTSIDE_AWS_ACCOUNT_ID": "${{ needs.route.outputs.outside_account_id }}",
        "OUTSIDE_AWS_ROLE_ARN": "${{ needs.route.outputs.outside_role_arn }}",
    })
    for field in SUPPLIED | OPTIONAL:
        name = input_name(field)
        context = "secrets" if field in SENSITIVE_INPUTS else "vars"
        enrolled[name] = "${{ " + context + "." + name + " }}"
    helper = "python3 -B scripts/provision_test.py "

    def assume(binding):
        return {
            "uses": "aws-actions/configure-aws-credentials@e1253824e5c10ff9df46874f81ed3ec929e19cfd",
            "with": {
                "role-to-assume": "${{ steps." + binding + ".outputs.role }}",
                "allowed-account-ids": "${{ steps." + binding + ".outputs.account }}",
                "aws-region": "${{ steps." + binding + ".outputs.region }}",
                "audience": "sts.amazonaws.com",
                "role-session-name": "terraform-test-plan",
                "role-duration-seconds": SESSION_SECONDS,
                "mask-aws-account-id": True,
                "unset-current-credentials": True,
                "translate-env-variables": False,
                "action-timeout-s": 60,
            },
        }

    if staging:
        stage = job_map.get("stage", {})
        allowed = scoped_names(True) | set(BACKEND_VARIABLES) | {
            "GH_TOKEN", "GITHUB_REF_PROTECTED", "OUTSIDE_SCOPE", "OUTSIDE_AWS_ACCOUNT_ID", "OUTSIDE_AWS_ROLE_ARN"}
        env = {k: enrolled[k] for k in allowed} | {"AUTHORIZATION": "${{ inputs.authorization }}"}
        script = "python3 -B scripts/stage_initial_zip.py "
        report.check("isolated owner staging with the same test role and writer lock",
                     set(doc) in ({"name", "on", "permissions", "jobs"}, {"name", True, "permissions", "jobs"})
                     and set(job_map) == {"route", "stage"}
                     and doc.get("permissions") == route.get("permissions") == {"contents": "read"}
                     and set(stage) == common_keys | {"permissions", "concurrency"}
                     and stage["permissions"] == {"contents": "read", "actions": "read", "id-token": "write"}
                     and stage["needs"] == ["route"] and stage["environment"] == "test"
                     and stage["runs-on"] == "ubuntu-latest" and stage["timeout-minutes"] == JOB_MINUTES
                     and stage["concurrency"] == {"group": "acquiring-simulator-test-writer", "cancel-in-progress": False}
                     and list(map(action, steps_of(stage))) == [
                         checkout, verify, {"id": "binding", "env": env, "run": script + "bind"},
                         assume("binding"), {"env": env, "run": script + "stage"}])
        return
    report.check(
        "readiness and plan require successful dependencies and the literal test environment",
        set(readiness) == common_keys and set(plan) == common_keys | {"permissions", "concurrency", "outputs"}
        and sorted(needs_of(readiness)) == ["route", "static"]
        and sorted(needs_of(plan)) == ["readiness", "route", "static"]
        and readiness.get("environment") == plan.get("environment") == "test"
        and readiness.get("runs-on") == plan.get("runs-on") == "ubuntu-latest"
        and plan.get("timeout-minutes") == JOB_MINUTES,
    )
    report.check(
        "readiness checks direct test variables and workload inputs for both operations",
        list(map(action, steps_of(readiness))) == [
            checkout, verify, {"run": helper + "check", "env": enrolled},
        ],
    )
    report.check(
        "both operations bind the same Environment role before OIDC and use only the guarded helper",
        list(map(action, steps_of(plan))) == [
            {"run": 'echo "TEST_BUDGET_START=$(cut -d. -f1 /proc/uptime)" >> "$GITHUB_ENV"'},
            checkout,
            verify,
            {"run": helper + "bind", "env": enrolled, "id": "binding"},
            {
                "uses": "hashicorp/setup-terraform@dfe3c3f87815947d99a8997f908cb6525fc44e9e",
                "with": {"terraform_version": "1.17.2", "terraform_wrapper": False},
            },
            assume("binding"),
            {"run": helper + "execute", "env": enrolled, "id": "stack"},
        ],
    )
    report.check(
        "only the two test writers grant OIDC; no alternate workflow-level configuration",
        set(job_map) == {"static", "route", "readiness", "plan", "approval", "apply"}
        and set(doc) in ({"name", "on", "permissions", "jobs"}, {"name", True, "permissions", "jobs"})
        and doc.get("permissions") == {"contents": "read"}
        and route.get("permissions") == {"contents": "read"}
        and plan.get("permissions") == {"contents": "read", "actions": "read", "id-token": "write"},
    )
    ready = ("inputs.operation == 'APPLY' && github.run_attempt == '1' && needs.plan.result == 'success' "
             "&& needs.plan.outputs.apply_ready == 'true' && needs.plan.outputs.review_digest != '' "
             "&& needs.plan.outputs.gate_digest != ''")
    report.check("only saved changes reach the unprivileged native gate",
                 plan.get("outputs") == {key: "${{ steps.stack.outputs." + key + " }}"
                                         for key in ("apply_ready", "review_digest", "gate_digest")}
                 and job_map.get("approval") == {
                     "needs": ["plan"], "if": ready, "environment": "test-apply-approval",
                     "runs-on": "ubuntu-latest", "timeout-minutes": 5, "permissions": {},
                     "steps": [{"run": 'echo "Environment gate completed; APPLY independently verifies review history."'}],
                 })
    writer = {key: value for key, value in plan.items() if key not in ("name", "outputs")}
    report.check("same-run APPLY requires gate success and reuses the exact test writer",
                 job_map.get("apply") == writer | {
                     "name": "Apply the reviewed test stack", "needs": ["route", "plan", "approval"],
                     "if": ready + " && needs.approval.result == 'success'",
                     "env": {"REVIEW_DIGEST": "${{ needs.plan.outputs.review_digest }}",
                             "GATE_DIGEST": "${{ needs.plan.outputs.gate_digest }}"},
                 })

    report.check("manual Terraform uses the same static checks",
                 job_map.get("static") == {"uses": TERRAFORM_CHECKS})
    report.check(
        "Terraform plan shares the existing test writer concurrency group",
        plan.get("concurrency") == {"group": "acquiring-simulator-test-writer", "cancel-in-progress": False},
    )


def check_environments(files: dict, report: Report) -> None:
    found = {label: sorted(set(environment_names(doc))) for label, (doc, _) in files.items()}
    unapproved = [
        (label, name, job_environment(job))
        for label, (doc, _) in files.items() for name, job in jobs(doc).items()
        if job_environment(job) is not None and str(job_environment(job)) not in ALLOWED_ENVIRONMENTS
        and (label, name, job_environment(job)) != ("terraform.yml", "approval", "test-apply-approval")
    ]
    report.check(
        "only the isolated Terraform review gate may use a non-deployment environment",
        not unapproved,
        f"found={found}"
        if not unapproved
        else f"unapproved={unapproved} allowed={sorted(ALLOWED_ENVIRONMENTS)}",
    )

    residues = {
        label: [name for name in REMOVED_ENVIRONMENTS if name in text]
        for label, (_, text) in files.items()
    }
    residues = {label: names for label, names in residues.items() if names}
    report.check(
        "the removed per-action environment names have not reappeared",
        not residues,
        f"reappeared={residues}"
        if residues
        else f"absent: {', '.join(REMOVED_ENVIRONMENTS)}",
    )

    ungated, misdirected = [], []
    for label, (doc, _) in files.items():
        for name, job in jobs(doc).items():
            if not isinstance(job, dict):
                continue
            text = run_text(job)
            provisioning = "provision_test" in text.replace("python3 -B scripts/provision_test.py check", "")
            helper = provisioning or "deploy_test_release.py" in text or "stage_initial_zip" in text
            direct = any(re.search(pattern, text) for pattern in MUTATION_PATTERNS)
            if not helper and not direct:
                continue
            environment = job_environment(job)
            guarded = (label, name) in {
                ("terraform.yml", "plan"), ("terraform.yml", "apply"),
                ("ci.yml", "test-stage"), ("ci.yml", "test-release-preflight"),
                ("stage-initial-zip.yml", "stage"),
            }
            if environment is None:
                ungated.append(f"{label}:{name}")
            elif (helper and (direct or not guarded or environment != "test")) or (
                    not helper and environment != REVIEWER_ENVIRONMENT):
                misdirected.append(f"{label}:{name}->{environment}")
    report.check(
        "every mutation-capable job declares an environment",
        not ungated,
        f"without environment={ungated}" if ungated else "all mutating jobs are gated",
    )
    report.check(
        "test helpers are restricted to the guarded test jobs; direct mutations require production",
        not misdirected,
        f"wrong environment={misdirected}"
        if misdirected
        else "test and production targets are separated",
    )


def main(argv: list[str]) -> int:
    ci_path = Path(argv[1]) if len(argv) > 1 else DEFAULT_CI
    release_path = Path(argv[2]) if len(argv) > 2 else DEFAULT_RELEASE
    terraform_path = Path(argv[3]) if len(argv) > 3 else DEFAULT_TERRAFORM

    ci_doc, ci_text = load(ci_path)
    release_doc, release_text = load(release_path)
    terraform_doc, terraform_text = load(terraform_path)

    ok = True
    ci_report = Report(f"ci.yml — {ci_path}")
    check_ci(ci_doc, ci_text, ci_report)
    ok = ci_report.emit() and ok

    release_report = Report(f"release-promotion.yml — {release_path}")
    check_release(release_doc, release_report)
    ok = release_report.emit() and ok

    terraform_report = Report(f"terraform.yml — {terraform_path}")
    check_terraform(terraform_doc, terraform_report)
    stage_doc, stage_text = load(terraform_path.with_name("stage-initial-zip.yml"))
    check_terraform(stage_doc, terraform_report, staging=True)
    static_doc, _ = load(ci_path.with_name("terraform-checks.yml"))
    static_jobs = jobs(static_doc)
    static = static_jobs.get("static", {})
    static_run = run_text(static)
    terraform_report.check(
        "reusable Terraform job is static, exact-revision and isolates historical validation from the test stack",
        on_block(static_doc) == {"workflow_call": None}
        and static_doc.get("permissions") == {"contents": "read"}
        and set(static_jobs) == {"static"}
        and not ({"environment", "if", "secrets", "permissions"} & static.keys())
        and 'test "$(git rev-parse HEAD)" = "$GITHUB_SHA"' in static_run
        and static_run.count("terraform init -backend=false") == 2
        and 'python3 -B scripts/test_terraform_root.py "$work"' in static_run
        and 'terraform -chdir="$work/envs/stack" init -backend=false -lockfile=readonly' in static_run
        and 'terraform -chdir="$work/envs/stack" validate -no-color' in static_run
        and "$work/bootstrap" not in static_run
        and {step.get("working-directory") for step in steps_of(static)
             if "terraform validate" in step.get("run", "")}
        == {"infra/terraform/bootstrap-sse-s3", "infra/terraform/envs/stack"}
        and not any(re.search(pattern, static_run) for pattern in MUTATION_PATTERNS)
        and all(use.startswith(("actions/", "hashicorp/setup-terraform@",
                                "terraform-linters/setup-tflint@"))
                and SHA40.match(use.split("@", 1)[-1]) for use in all_uses(static_doc)),
    )
    ok = terraform_report.emit() and ok

    environment_report = Report("deployment environment model")
    check_environments(
        {
            "ci.yml": (ci_doc, ci_text),
            "release-promotion.yml": (release_doc, release_text),
            "terraform.yml": (terraform_doc, terraform_text),
            "stage-initial-zip.yml": (stage_doc, stage_text),
        },
        environment_report,
    )
    ok = environment_report.emit() and ok

    print("\nRESULT:", "all delivery workflow properties hold" if ok else "property violations found")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
