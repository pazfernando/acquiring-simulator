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
  * deploy-product calls local Terraform before consuming a protected-main build;
  * the only environment names in any workflow are `test` and `production`;
    the removed per-action names must never reappear;
  * promotion deploys the tested artifact to `test` first, verifies it there,
    and only then promotes the same artifact to `production`;
  * only guarded test writers may mutate outside production;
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

import ast
import hashlib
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
BUILD_PATTERN = r"\b(mvn|mvnw|maven_transfer\.py|gradle|gradlew|npm\s+run\s+build|docker\s+build|javac)\b"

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


PACKAGE_COMMAND = "python3 -B scripts/maven_transfer.py package"


def manual_codeql(job: dict) -> bool:
    """Only the traced, disposable compilation may package outside the release job."""
    revision = "${{ needs.candidate.outputs.sha }}"
    pin = "d2aacf54c2fbc910db8d7ec338fdb54ea48c692d"
    return job == {
        "name": "SAST (CodeQL)", "needs": "candidate", "runs-on": "ubuntu-latest", "timeout-minutes": 30,
        "permissions": {"contents": "read", "security-events": "write"},
        "steps": [
            {"name": "Checkout", "uses": "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1",
             "with": {"ref": revision, "persist-credentials": False}},
            {"name": "Verify tested revision is the candidate", "env": {"EXPECTED_SHA": revision},
             "run": '''set -euo pipefail
if [ "$(git rev-parse HEAD)" != "${EXPECTED_SHA}" ]; then
  echo "::error::Checked-out revision is not the candidate ${EXPECTED_SHA}"
  exit 1
fi
'''},
            {"name": "Set up JDK 25", "uses": "actions/setup-java@d1374f8ac74474200d16ef8ecee22c7ae7a51880",
             "with": {"distribution": "temurin", "java-version": "25", "cache": "maven"}},
            {"name": "Initialize CodeQL", "uses": f"github/codeql-action/init@{pin}",
             "with": {"languages": "java-kotlin", "build-mode": "manual"}},
            {"name": "Compile for CodeQL", "run": PACKAGE_COMMAND},
            {"name": "Analyze", "uses": f"github/codeql-action/analyze@{pin}"},
        ],
    }


def check_ci(doc: dict, text: str, report: Report) -> None:
    report.check("main CI is serialized and only superseded PRs are cancelled",
                 doc.get("concurrency") == {
                     "group": "ci-${{ github.workflow }}-${{ github.event.pull_request.number || github.ref }}",
                     "cancel-in-progress": "${{ github.event_name == 'pull_request' }}",
                 })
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
    wrapper = ast.parse((REPO_ROOT / "scripts/maven_transfer.py").read_text())
    goals = [ast.literal_eval(node.value) for node in wrapper.body if isinstance(node, ast.Assign)
             and any(isinstance(target, ast.Name) and target.id == "GOALS" for target in node.targets)]
    report.check(
        "general and isolated Maven suites and browser JS contracts are required",
        test_commands.count("python3 -B scripts/maven_transfer.py verify") == 1
        and goals == [{
            "verify": ["-Dtest=!ConsoleHistoryRouteDynamoIntegrationTest,!ConsolePurchaseBrowserIT,!WsNotifierHandlerIT",
                       "verify"],
            "package": ["-DskipTests", "clean", "package"],
        }]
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
        "release artifact job is eligible on every protected main push attempt",
        release_if == ("github.event_name == 'push' && github.ref == 'refs/heads/main'"
                       " && github.ref_protected"),
        f"if: {release_if or 'MISSING'}",
    )

    release_needs = set(needs_of(release)) if isinstance(release, dict) else set()
    report.check(
        "release artifact is built only after every gate passed",
        (set(GATE_JOBS) | {"candidate", TERRAFORM_GATE}) == release_needs,
        f"needs={sorted(release_needs)}",
    )

    scan_ok = manual_codeql(job_map.get("codeql", {})) and "env" not in doc and "defaults" not in doc
    report.check("CodeQL requires candidate-bound Java/Kotlin compilation and analysis", scan_ok)
    package_steps = [
        (name, index)
        for name, job in job_map.items() if isinstance(job, dict)
        for index, step in enumerate(steps_of(job))
        if re.search(r"(?:\bmvnw?\b|maven_transfer\.py)[^\n]*\bpackage\b", step.get("run", ""))
        and not (scan_ok and name == "codeql" and index == 4)
    ]
    report.check(
        "only the release job packages a deployable artifact",
        package_steps == [(RELEASE_JOB, 4)],
        f"release packaging steps={package_steps}",
    )

    uploads = steps_using(release, "actions/upload-artifact") if isinstance(release, dict) else []
    absent = "steps.lookup.outputs.existing == 'absent'"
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
            and name_expr == "bundle-${{ needs.candidate.outputs.sha }}-${{ github.run_id }}"
            and retention == 90
            and str(with_block.get("if-no-files-found", "")) == "error"
            and step.get("if") == absent and step.get("id") == "store"
            and step.get("name") == "Store complete release bundle"
            and "overwrite" not in with_block
        )
    report.check(
        "the deployable artifact is stored with a retention policy",
        artifact_ok,
        f"retention-days={retention}",
    )

    release_steps = steps_of(release or {})
    lookup_env = {"GH_TOKEN": "${{ github.token }}", "GATES": "${{ toJSON(needs) }}"}
    resolver = "python3 -B scripts/release_candidate.py "
    evidence = steps_using(job_map.get("build-test", {}), "actions/upload-artifact")
    report.check(
        "only confirmed absence permits production; both routes return verified evidence",
        len(release_steps) == 9 and len(evidence) == 1
        and evidence[0].get("with", {}).get("name") ==
            "test-evidence-${{ needs.candidate.outputs.sha }}-${{ github.run_attempt }}"
        and evidence[0].get("if") == "always()" and evidence[0]["with"].get("if-no-files-found") == "warn"
        and release.get("name") == "Build release artifact (main only)"
        and release.get("permissions") == {"contents": "read", "actions": "read"}
        and not release.get("continue-on-error") and not release.get("env")
        and all(not s.get("continue-on-error") and s.get("if") == (absent if 3 <= n <= 7 else None)
                for n, s in enumerate(release_steps))
        and release_steps[0].get("with") == {"ref": "${{ needs.candidate.outputs.sha }}", "persist-credentials": False}
        and "git rev-parse HEAD" in release_steps[1].get("run", "")
        and release_steps[2].get("id") == "lookup" and release_steps[2].get("run") == resolver + "inspect"
        and release_steps[2].get("env") == release_steps[6].get("env") == lookup_env
        and release_steps[3].get("uses", "").startswith("actions/setup-java@")
        and release_steps[3].get("with", {}).get("java-version") == "25"
        and not release_steps[4].get("env")
        and release_steps[4].get("run") == PACKAGE_COMMAND
        and release_steps[5].get("id") == "bundle"
        and release_steps[6].get("run") == resolver + "before-upload"
        and uploads == [release_steps[7]]
        and release_steps[8].get("name") == "Verify stored release bundle"
        and release_steps[8].get("id") == "verified" and release_steps[8].get("run") == resolver + "verify"
        and release_steps[8].get("env") == lookup_env | {
            "EXISTING": "${{ steps.lookup.outputs.existing }}", "UPLOADED_ID": "${{ steps.store.outputs.artifact-id }}",
            "UPLOADED_DIGEST": "${{ steps.store.outputs.artifact-digest }}",
            "MANIFEST": "${{ steps.bundle.outputs.manifest_sha256 }}"}
        and release.get("outputs") == {k: "${{ steps.verified.outputs." + k + " }}"
                                       for k in ("artifact_id", "manifest_sha256")},
    )
    producers = [step for step in release_steps
                 if "python3 scripts/package_candidate.py candidate-output" in
                 [line.strip() for line in step.get("run", "").splitlines()]]
    provenance_ok = (len(release_steps) == 9 and len(producers) == len(uploads) == 1
                     and release_steps.index(producers[0]) < release_steps.index(uploads[0])
                     and producers == [release_steps[5]]
                     and producers[0]["run"].splitlines() == [
                         "set -euo pipefail", "python3 scripts/package_candidate.py candidate-output",
                         'digest="$(sha256sum candidate-output/release-manifest.json)"',
                         'echo "manifest_sha256=${digest%% *}" >> "$GITHUB_OUTPUT"',
                     ]
                     and producers[0].get("env") == {
                         "SOURCE_COMMIT": "${{ needs.candidate.outputs.sha }}", "SOURCE_REF": "${{ github.ref }}",
                         "WORKFLOW_RUN_ID": "${{ github.run_id }}", "WORKFLOW_RUN_ATTEMPT": "${{ github.run_attempt }}",
                         "WORKFLOW_REF": "${{ github.workflow_ref }}", "REPOSITORY": "${{ github.repository }}",
                     })
    report.check(
        "an immutable digest and provenance are recorded for the artifact",
        provenance_ok,
        "complete bundle producer precedes the only upload",
    )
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
    report.check(
        "a required-check summary fails the workflow when any gate did not succeed",
        (set(GATE_JOBS) | {"candidate", RELEASE_JOB, TERRAFORM_GATE}) == summary_needs
        and summary.get("if") == "always()" and "if needs.keys() != expected:" in summary_run
        and not summary.get("continue-on-error") and len(steps_of(summary)) == 2
        and steps_of(summary)[0].get("env") == {"NEEDS": "${{ toJSON(needs) }}"}
        and not ({"if", "continue-on-error"} & steps_of(summary)[0].keys())
        and 'if result != "success":' in summary_run
        and 'os.environ["GITHUB_EVENT_NAME"] == "pull_request"' in summary_run
        and "::error::" in summary_run
        and "success" in summary_run,
        f"needs={sorted(summary_needs)}",
    )

    report.check("Terraform checks are unconditional within CI",
                 job_map.get(TERRAFORM_GATE) == {"uses": TERRAFORM_CHECKS})
    report.check("CI only verifies and publishes",
                 not environment_names(doc) and all("id-token" not in (job.get("permissions") or {})
                         and "secrets" not in job for job in job_map.values())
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
        "unconfigured promotion handoffs still fail closed",
        all(run_text(job_map.get(name, {})).rstrip().endswith("exit 1")
            for name in ("test-deploy", "test-verify", "production-deploy")),
    )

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


# Pin the entire ordered shell, including redirects, traps and guard checkpoints.
# Matching individual commands would also accept comments or unreachable branches.
NATIVE_WRITER = "fb68dd5b97f6887ceb819dd51ab406431388edf2b6bd0cf360d2053e106ef09d"


def native_writer(step):
    if not isinstance(step, dict):
        return False
    script = step.get("run")
    return (step.get("id") == "stack" and step.get("shell") == "bash" and isinstance(script, str)
            and hashlib.sha256(script.encode()).hexdigest() == NATIVE_WRITER)


def check_terraform(doc: dict, report: Report) -> None:
    from terraform_test_plan import JOB_MINUTES, SESSION_SECONDS, TEST_VARIABLES

    job_map = jobs(doc)
    dispatch = on_block(doc)
    report.check(
        "Terraform is reusable only, with no forwarded secrets",
        dispatch == {"workflow_call": {
            "inputs": {k: {"type": "string", "required": True} for k in ("target", "operation", "candidate")},
        }},
    )

    route = job_map.get("route") or {}
    route_steps = steps_of(route)
    scope_env = {name: "${{ vars." + name + " }}" for name in TEST_VARIABLES}
    operation_guard = '( "$OPERATION" != PLAN && "$OPERATION" != APPLY )'
    report.check(
        "the unbound resolver rejects dispatch outside canonical protected main test",
        set(route) == {"name", "runs-on", "timeout-minutes", "permissions", "steps", "outputs"}
        and route.get("runs-on") == "ubuntu-latest"
        and len(route_steps) == 4
        and all(
            set(step) == {"shell", "env", "run"}
            and step["shell"] == "bash"
            and step["env"] == {
                "TARGET": "${{ inputs.target }}",
                "OPERATION": "${{ inputs.operation }}",
                "CANDIDATE": "${{ inputs.candidate }}",
                "REPOSITORY_OWNER_ID": "${{ github.repository_owner_id }}",
                "REF_PROTECTED": "${{ github.ref_protected }}",
            }
            for step in route_steps[:1]
        )
        and " ".join(route_steps[0]["run"].split()) == (
            f'if [[ "$GITHUB_EVENT_NAME" != workflow_dispatch || '
            '"$GITHUB_REPOSITORY" != pazfernando/acquiring-simulator || '
            '"$GITHUB_REPOSITORY_ID" != 1464183820 || "$REPOSITORY_OWNER_ID" != 819418 || '
            '"$GITHUB_REF" != refs/heads/main || "$REF_PROTECTED" != true || '
            f'"$TARGET" != test || {operation_guard} || "$GITHUB_RUN_ATTEMPT" != 1 ]]; then '
            f'echo "::error::Terraform requires manual test dispatch on protected main in the canonical repository." '
            'exit 1 fi '
            'if [[ ! "$CANDIDATE" =~ ^[1-9][0-9]*:[1-9][0-9]*:[a-f0-9]{64}$ ]]; then '
            'echo "::error::Expected a verified CI candidate for the full Test plan." exit 1 fi'
        ),
    )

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
                "id": "scope", "env": scope_env, "run": "python3 -B scripts/terraform_test_plan.py scope",
            },
        ] and route.get("outputs") == {
            field: "${{ steps.scope.outputs." + field + " }}" for field in (
                "outside_account_id", "outside_role_arn", "outside_scope")
        },
    )
    enrolled = scope_env | {
        "CANDIDATE": "${{ inputs.candidate }}",
        "OUTSIDE_SCOPE": "${{ needs.route.outputs.outside_scope }}",
        "OPERATION": "${{ inputs.operation }}", "GH_TOKEN": "${{ github.token }}",
        "GITHUB_REF_PROTECTED": "${{ github.ref_protected }}",
        "OUTSIDE_AWS_ACCOUNT_ID": "${{ needs.route.outputs.outside_account_id }}",
        "OUTSIDE_AWS_ROLE_ARN": "${{ needs.route.outputs.outside_role_arn }}",
    }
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

    report.check(
        "plan requires route and static checks before entering the selected environment",
        set(plan) == common_keys | {"permissions", "concurrency", "outputs"}
        and sorted(needs_of(plan)) == ["route", "static"]
        and plan.get("environment") == "${{ inputs.target }}"
        and plan.get("runs-on") == "ubuntu-latest"
        and plan.get("timeout-minutes") == JOB_MINUTES,
    )
    product_env = enrolled.copy()
    product_env["STACK"] = "${{ steps.stack.outcome }}"
    product_env.update({key: "${{ steps.stack.outputs." + value + " }}" for key, value in {
        "OUTCOME": "outcome", "RELEASE": "release", "READY": "apply_ready", "REVIEW": "review_digest"}.items()})
    terminal = "steps.terminal.outputs.role != ''"
    session = assume("terminal")
    session["with"]["role-session-name"] = "test-release"
    report.check(
        "both operations bind before OIDC and use only the exact guarded native Terraform writer",
        len(steps_of(plan)) > 6 and native_writer(steps_of(plan)[6]) and list(map(action, steps_of(plan))) == [
            {"run": 'echo "TEST_BUDGET_START=$(cut -d. -f1 /proc/uptime)" >> "$GITHUB_ENV"'},
            checkout,
            verify,
            {"run": helper + "bind", "env": enrolled, "id": "binding"},
            {
                "uses": "hashicorp/setup-terraform@dfe3c3f87815947d99a8997f908cb6525fc44e9e",
                "with": {"terraform_version": "1.17.2", "terraform_wrapper": False},
            },
            assume("binding"),
            {"run": steps_of(plan)[6]["run"], "shell": "bash", "env": enrolled, "id": "stack"},
            {"if": "always()", "run": "printf '%s\\n' AWS_ACCESS_KEY_ID= AWS_SECRET_ACCESS_KEY= AWS_SESSION_TOKEN= "
                                      '>> "$GITHUB_ENV"'},
            {"if": "github.job == 'apply' && steps.stack.outputs.propagation == 'true'", "run": "sleep 905"},
            {"id": "terminal", "if": "inputs.operation == 'APPLY' && github.job == 'apply'", "env": product_env,
             "run": "python3 -B scripts/deploy_product.py bind"},
            session | {"if": terminal},
            {"id": "product", "if": terminal, "env": product_env, "run": "python3 -B scripts/deploy_product.py deploy"},
        ],
    )
    report.check(
        "only protected TEST writers grant OIDC; no alternate workflow-level configuration",
        set(job_map) == {"static", "route", "plan", "apply", "result"}
        and set(doc) in ({"name", "on", "permissions", "jobs"}, {"name", True, "permissions", "jobs"})
        and doc.get("permissions") == {"contents": "read"}
        and route.get("permissions") == {"contents": "read"}
        and plan.get("permissions") == {"contents": "read", "actions": "read", "id-token": "write"},
    )
    ready = ("inputs.operation == 'APPLY' && github.run_attempt == '1' && needs.plan.result == 'success' "
             "&& needs.plan.outputs.outcome == 'review' && needs.plan.outputs.product == 'skipped' "
             "&& needs.plan.outputs.apply_ready == 'true' && needs.plan.outputs.review_digest != ''")
    report.check("only successful saved full plan with a plan digest reach APPLY",
                 plan.get("outputs") == {key: "${{ steps.stack.outputs." + key + " }}"
                                         for key in ("apply_ready", "review_digest", "outcome")}
                 | {"product": "${{ steps.product.outcome }}"})
    writer = {key: value for key, value in plan.items() if key not in ("name", "outputs")}
    report.check("same-run APPLY requires saved full plan and reuses the exact test writer",
                 job_map.get("apply") == writer | {
                     "name": "Apply the reviewed test stack", "needs": ["route", "plan"],
                     "if": ready, "timeout-minutes": 58, "outputs": {"product": "${{ steps.product.outcome }}"},
                     "env": {"REVIEW_DIGEST": "${{ needs.plan.outputs.review_digest }}"},
                 })

    report.check("manual Terraform uses the same static checks",
                 job_map.get("static") == {"uses": TERRAFORM_CHECKS})
    report.check(
        "Terraform plan shares the existing test writer concurrency group",
        plan.get("concurrency") == {"group": "acquiring-simulator-test-writer", "cancel-in-progress": False},
    )


def check_product(doc, terraform, report):
    flow = jobs(doc)
    candidate = flow.get("candidate", {})
    writer = jobs(terraform)["plan"]
    gate = jobs(terraform).get("result", {})
    report.check("one serialized manual TEST entry; no cloud identity in candidate",
                 on_block(doc) == {"workflow_dispatch": {"inputs": {
                     "target": {"type": "environment", "required": True, "default": "test"},
                     "operation": {"type": "choice", "required": True, "default": "PLAN", "options": ["PLAN", "APPLY"]},
                 }}}
                 and set(doc) in ({"name", "on", "permissions", "jobs", "concurrency"},
                                  {"name", True, "permissions", "jobs", "concurrency"})
                 and set(flow) == {"candidate", "infrastructure"}
                 and doc.get("permissions") == {"contents": "read"}
                 and doc.get("concurrency") == {"group": "acquiring-simulator-test-product",
                                                "cancel-in-progress": False}
                 and candidate == {
                     "runs-on": "ubuntu-latest", "timeout-minutes": 10,
                     "permissions": {"contents": "read", "actions": "read"},
                     "outputs": {"candidate": "${{ steps.ci.outputs.candidate }}"},
                     "steps": [
                         {"name": "Validate TEST dispatch",
                          "env": {"TARGET": "${{ inputs.target }}", "OPERATION": "${{ inputs.operation }}",
                                  "TRUSTED": "${{ github.repository_id == '1464183820' && github.repository_owner_id == '819418' && "
                                             "github.ref == 'refs/heads/main' && github.ref_protected && github.run_attempt == '1' }}"},
                          "run": 'if [[ "$TRUSTED" != true || "$TARGET" != test || ( "$OPERATION" != PLAN && "$OPERATION" != APPLY ) ]]; then\n'
                                 '  echo "::error::Expected target test and operation PLAN or APPLY."\n  exit 1\nfi\n'},
                         writer["steps"][1],
                         {"id": "ci", "env": {"GH_TOKEN": "${{ github.token }}"},
                          "run": "python3 -B scripts/deploy_product.py candidate"},
                     ],
                 })
    report.check("both operations require the verified CI bundle",
                 flow.get("infrastructure") == {
                     "uses": "./.github/workflows/terraform.yml", "needs": "candidate",
                     "permissions": writer["permissions"],
                     "with": {"target": "${{ inputs.target }}", "operation": "${{ inputs.operation }}",
                              "candidate": "${{ needs.candidate.outputs.candidate }}"},
                 })
    report.check("status only: require product success on exactly the terminal branch",
                 gate == {"needs": ["plan", "apply"], "permissions": {}, "runs-on": "ubuntu-latest",
                          "timeout-minutes": 5, "if": "${{ !cancelled() }}",
                          "steps": [{"name": "Require full inspection or successful product completion",
                                     "env": {"OPERATION": "${{ inputs.operation }}",
                                             "PLAN": "${{ needs.plan.result }}", "APPLY": "${{ needs.apply.result }}",
                                             "OUTCOME": "${{ needs.plan.outputs.outcome }}",
                                             "PLAN_PRODUCT": "${{ needs.plan.outputs.product }}",
                                             "APPLY_PRODUCT": "${{ needs.apply.outputs.product }}"},
                                     "run": 'case "$OPERATION:$PLAN:$OUTCOME:$PLAN_PRODUCT:$APPLY:$APPLY_PRODUCT" in\n'
                                            '  PLAN:success:inspected:skipped:skipped:) echo "INSPECTED; no deployment" ;;\n'
                                            '  APPLY:success:review:skipped:success:success) echo "DEPLOYED; acceptance NOT_RUN" ;;\n'
                                            '  PLAN:*) echo "::error::TEST inspection failed or incomplete"; exit 1 ;;\n'
                                            '  *) echo "::error::DEPLOYMENT_FAILED; check plan, approval, apply and terminal product results"; exit 1 ;;\nesac\n'}]})
    report.check("no error suppression in release graph",
                 all("continue-on-error" not in node for job in [*flow.values(), gate]
                     for node in [job, *steps_of(job)]))


def check_environments(files: dict, report: Report) -> None:
    found = {label: sorted(set(environment_names(doc))) for label, (doc, _) in files.items()}
    unapproved = [
        (label, name, job_environment(job))
        for label, (doc, _) in files.items() for name, job in jobs(doc).items()
        if job_environment(job) is not None and str(job_environment(job)) not in ALLOWED_ENVIRONMENTS
        and not (label == "terraform.yml" and name in ("plan", "apply")
                 and job_environment(job) == "${{ inputs.target }}")
    ]
    report.check(
        "only routed Terraform jobs may use the selected environment",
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
            provisioning = "provision_test" in text
            helper = provisioning or "deploy_test_release.py" in text or "stage_initial_zip" in text or "deploy_product.py deploy" in text
            direct = any(re.search(pattern, text) for pattern in MUTATION_PATTERNS)
            if not helper and not direct:
                continue
            environment = job_environment(job)
            expected = "${{ inputs.target }}" if label == "terraform.yml" else "test"
            guarded = (label, name) in {
                ("terraform.yml", "plan"), ("terraform.yml", "apply"),
            }
            if guarded and sum(native_writer(step) for step in steps_of(job)) == 1:
                remaining = run_text({"steps": [s for s in steps_of(job) if not native_writer(s)]})
                direct = any(re.search(pattern, remaining) for pattern in MUTATION_PATTERNS)
            if environment is None:
                ungated.append(f"{label}:{name}")
            elif (helper and (direct or not guarded or environment != expected)) or (
                    not helper and environment != REVIEWER_ENVIRONMENT):
                misdirected.append(f"{label}:{name}->{environment}")
    report.check(
        "every mutation-capable job declares an environment",
        not ungated,
        f"without environment={ungated}" if ungated else "all mutating jobs are gated",
    )
    report.check(
        "only the pinned native writer may mix TEST helpers and direct Terraform",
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
    product_doc, product_text = load(terraform_path.with_name("deploy-product.yml"))
    helpers = ("installation", "provision_test", "deploy_product", "terraform_test_plan",
               "verify_test_release", "test_bootstrap_operator", "private_test_install",
               "stage_test_release", "deploy_test_release")
    sources = [release_text, terraform_text, product_text]
    sources.extend((REPO_ROOT / "scripts" / f"{name}.py").read_text() for name in helpers)
    terraform_report.check(
        "TEST and production delivery have no custody parameter or retired review consumer",
        not any(re.search(r"""(?i)/custody\b|['"]custody['"]\s*[,)]|backend_review|reviewed_bindings""",
                          text) for text in sources),
    )
    check_product(product_doc, terraform_doc, terraform_report)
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
        and "--diagnostic" not in static_run and "--omit-recovery-input" not in static_run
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
            "deploy-product.yml": (product_doc, product_text),
        },
        environment_report,
    )
    ok = environment_report.emit() and ok

    print("\nRESULT:", "all delivery workflow properties hold" if ok else "property violations found")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
