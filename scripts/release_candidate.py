"""Read-only CI candidate resolution shared by publication and TEST."""
from datetime import datetime, timezone
import hashlib
from io import BytesIO
import os
from pathlib import Path
import re
import stat
import sys
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from terraform_test_plan import strict_json
from verify_test_release import require, verify_bundle


REPO = "pazfernando/acquiring-simulator"
REPO_ID = 1464183820
WORKFLOW = ".github/workflows/ci.yml"
REF = "refs/heads/main"
RELEASE = "Build release artifact (main only)"
STORE = "Store complete release bundle"
VERIFY = "Verify stored release bundle"
GATE_NAMES = {"Resolve candidate revision", "Delivery workflow property checks", "Build and unit/integration tests",
              "Secret scan", "IaC and dependency scan", "SAST (CodeQL)",
              "terraform-static / Format, validate, lint, policy"}
GATES = {"candidate", "workflow-policy", "build-test", "secret-scan",
         "iac-and-dependency-scan", "codeql", "terraform-static"}
MEMBERS = {"release-manifest.json", "lambda/lambda.zip", "console/console.zip",
           "lambda/artifact-manifest.json", "console/artifact-manifest.json"}
MAX_BYTES = 512 * 1024 * 1024


def positive(value):
    return type(value) is int and value > 0


def trusted_repo(value):
    return positive(value) and value == REPO_ID


def timestamp(value):
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    require(dt.tzinfo == timezone.utc, "invalid publication timestamp")
    return dt


def unpack(raw, directory):
    with ZipFile(BytesIO(raw)) as archive:
        entries = archive.infolist()
        require(len(entries) == len(MEMBERS) and set(archive.namelist()) == MEMBERS
                and sum(entry.file_size for entry in entries) <= MAX_BYTES, "unexpected bundle archive")
        directory.mkdir()
        for entry in entries:
            require(entry.orig_filename == entry.filename and entry.file_size > 0
                    and stat.S_IFMT(entry.external_attr >> 16) in (0, stat.S_IFREG)
                    and not entry.flag_bits & 1, "invalid bundle entry")
            path = directory / entry.filename
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(archive.read(entry))


class Candidate:
    def __init__(self, command, commit, run, publishing=None):
        require(re.fullmatch("[a-f0-9]{40}", commit) and re.fullmatch("[1-9][0-9]*", run),
                "invalid CI coordinates")
        self.command, self.commit, self.run = command, commit, run
        self.prefix = "actions/runs/" + run
        self.name = f"bundle-{commit}-{run}"
        self.publishing = publishing

    def api(self, path):
        return strict_json(self.command("gh", "api", f"repos/{REPO}/{path}"))

    def pages(self, suffix, key):
        items = []
        total = None
        page = 1
        while True:
            sep = "&" if "?" in suffix else "?"
            result = self.api(f"{self.prefix}/{suffix}{sep}per_page=100&page={page}")
            count, rows = result["total_count"], result[key]
            require(type(count) is int and count >= 0 and total in (None, count)
                    and type(rows) is list and len(rows) == min(100, count - len(items)),
                    "incomplete CI inventory")
            total = count
            items.extend(rows)
            if len(items) == total:
                require(all(positive(i["id"]) for i in items) and len({i["id"] for i in items}) == total,
                        "ambiguous CI inventory")
                return items
            page += 1

    def identity(self):
        branch = self.api("branches/main")
        require(branch["protected"] is True and branch["commit"]["sha"] == self.commit,
                "CI revision is not current protected main")
        runs = self.api(f"actions/workflows/ci.yml/runs?branch=main&event=push&head_sha={self.commit}")
        require(type(runs["total_count"]) is int and runs["total_count"] == 1
                and len(runs["workflow_runs"]) == 1
                and positive(runs["workflow_runs"][0]["id"])
                and str(runs["workflow_runs"][0]["id"]) == self.run, "ambiguous CI run")
        record = self.api(self.prefix)
        attempt = record["run_attempt"]
        expected = ("in_progress", None) if self.publishing else ("completed", "success")
        require(positive(attempt) and (not self.publishing or str(attempt) == self.publishing)
                and positive(record["id"]) and str(record["id"]) == self.run
                and record["event"] == "push" and record["head_branch"] == "main"
                and record["head_sha"] == self.commit and record["path"] == WORKFLOW
                and all(trusted_repo(record[key]["id"]) for key in ("repository", "head_repository"))
                and (record["status"], record["conclusion"]) == expected, "invalid CI execution")
        return attempt

    def inventory(self):
        artifacts = self.pages("artifacts", "artifacts")
        diagnostic = f"test-evidence-{self.commit}(?:-[1-9][0-9]*)?"
        matches = [a for a in artifacts if not re.fullmatch(diagnostic, a["name"])]
        if not matches:
            return None
        require(len(matches) == 1 and matches[0]["name"] == self.name, "ambiguous release artifacts")
        item = matches[0]
        origin = item["workflow_run"]
        require(item["expired"] is False and timestamp(item["expires_at"]) > datetime.now(timezone.utc)
                and positive(item["size_in_bytes"]) and item["size_in_bytes"] <= MAX_BYTES
                and re.fullmatch("sha256:[a-f0-9]{64}", item["digest"])
                and positive(origin["id"]) and str(origin["id"]) == self.run and origin["head_sha"] == self.commit
                and origin["head_branch"] == "main"
                and all(trusted_repo(origin[key]) for key in ("repository_id", "head_repository_id")),
                "invalid release artifact identity")
        return item

    def release_history(self, attempt):
        # Partial reruns inherit jobs. Check the most recent result for each
        # prerequisite, not an older green or only jobs scheduled this time.
        history, gates, attempts = {}, {}, set()
        for job in self.pages("jobs?filter=all", "jobs"):
            name, number = job["name"], job["run_attempt"]
            require(positive(number) and number <= attempt
                    and positive(job["run_id"]) and str(job["run_id"]) == self.run and job["head_sha"] == self.commit,
                    "invalid CI job identity")
            if number < attempt:
                attempts.add(number)
            if name in GATE_NAMES:
                results = gates.setdefault(name, {})
                require(number not in results, "ambiguous CI gate")
                results[number] = job["status"] == "completed" and job["conclusion"] == "success"
            elif name == RELEASE and not (self.publishing and number == attempt):
                require(number not in history and job["status"] == "completed", "ambiguous release job")
                history[number] = job
        require(len(attempts) == attempt - 1, "missing prior release history")
        require(gates.keys() == GATE_NAMES and all(results[max(results)] for results in gates.values()),
                "incomplete or failed effective CI gates")
        if not self.publishing:
            require(history and history[max(history)]["conclusion"] == "success", "latest release job did not succeed")
        return history

    def producer(self, attempt, item):
        uploads = []
        history = self.release_history(attempt)
        for number, job in history.items():
            steps = [s for s in job["steps"] if s["name"] == STORE]
            if not steps:
                require(job["conclusion"] == "skipped", "missing upload evidence")
                continue
            require(len(steps) == 1 and steps[0]["status"] == "completed", "ambiguous upload step")
            step = steps[0]
            # A successful upload alone does not prove the action receipts
            # matched the provider archive and the locally packaged manifest.
            if step["conclusion"] != "skipped" or job["conclusion"] == "success":
                checks = [s for s in job["steps"] if s["name"] == VERIFY]
                require(len(checks) == 1 and checks[0]["status"] == "completed"
                        and checks[0]["conclusion"] == "success"
                        and job["steps"].index(step) < job["steps"].index(checks[0]),
                        "missing or failed release integrity verification")
            if step["conclusion"] == "skipped":
                require(item is not None or job["conclusion"] != "success", "missing reused publication")
                continue
            require(step["conclusion"] == "success" and item is not None
                    and timestamp(step["started_at"]) <= timestamp(item["created_at"]) <= timestamp(step["completed_at"]),
                    "uncertain previous upload")
            uploads.append(number)
        require(len(uploads) == int(item is not None), "missing or conflicting producer evidence")
        if item is None and attempt > 1:
            require(1 in history, "missing prior release history")
        return uploads[0] if uploads else None

    def inspect(self):
        attempt = self.identity()
        item = self.inventory()
        producer = self.producer(attempt, item)
        require(item is not None or self.publishing, "missing CI artifact")
        return item, producer

    def download(self, work, artifact_id=None, manifest=None, uploaded_digest=None, verifier=verify_bundle):
        attempt = self.identity()
        item = self.inventory()
        require(item is not None and (artifact_id is None or str(item["id"]) == artifact_id),
                "missing or replaced CI artifact")
        if uploaded_digest is not None:
            require(self.publishing and artifact_id and manifest and item["digest"] == "sha256:" + uploaded_digest,
                    "upload receipt mismatch")
            producer = attempt
        else:
            producer = self.producer(attempt, item)
        raw = self.command("gh", "api", f"repos/{REPO}/actions/artifacts/{item['id']}/zip")
        require(len(raw) == item["size_in_bytes"] and "sha256:" + hashlib.sha256(raw).hexdigest() == item["digest"],
                "CI archive digest mismatch")
        bundle = work / "bundle"
        unpack(raw, bundle)
        digest = verifier(bundle, dict(source_commit=self.commit, source_ref=REF, repository=REPO,
                          workflow_ref=f"{REPO}/{WORKFLOW}@{REF}", workflow_run_id=self.run,
                          workflow_run_attempt=str(producer)))
        require(re.fullmatch("[a-f0-9]{64}", digest) and (manifest is None or digest == manifest),
                "CI bundle differs from the dispatch manifest")
        require(self.inventory() == item and self.identity() == attempt, "CI candidate changed during verification")
        return str(item["id"]), digest, producer


def publish(mode, env, command):
    require(env["GITHUB_REPOSITORY"] == REPO and env["GITHUB_REPOSITORY_ID"] == str(REPO_ID)
            and env["GITHUB_REPOSITORY_OWNER_ID"] == "819418" and env["GITHUB_REF_PROTECTED"] == "true"
            and env["GITHUB_EVENT_NAME"] == "push" and env["GITHUB_REF"] == REF
            and env["GITHUB_WORKFLOW_REF"] == f"{REPO}/{WORKFLOW}@{REF}"
            and re.fullmatch("[1-9][0-9]*", env["GITHUB_RUN_ATTEMPT"]), "invalid release context")
    needs = strict_json(env["GATES"])
    require(needs.keys() == GATES and all(g["result"] == "success" for g in needs.values())
            and needs["candidate"]["outputs"]["sha"] == env["GITHUB_SHA"], "incomplete release gates")
    ci = Candidate(command, env["GITHUB_SHA"], env["GITHUB_RUN_ID"], env["GITHUB_RUN_ATTEMPT"])
    if mode in ("inspect", "before-upload"):
        item, _ = ci.inspect()
        if mode == "before-upload":
            require(item is None, "publication raced with another upload")
            return
        output = "existing=" + (str(item["id"]) if item else "absent")
    else:
        require(mode == "verify", "invalid release phase")
        existing = env["EXISTING"]
        with TemporaryDirectory() as tmp:
            if existing == "absent":
                result = ci.download(Path(tmp), env["UPLOADED_ID"], env["MANIFEST"], env["UPLOADED_DIGEST"])
            else:
                require(not any(env.get(k) for k in ("UPLOADED_ID", "UPLOADED_DIGEST", "MANIFEST")),
                        "unexpected second upload")
                result = ci.download(Path(tmp), existing)
        artifact, digest, producer = result
        output = f"artifact_id={artifact}\nmanifest_sha256={digest}"
        print(f"Verified CI producer {producer}; validating attempt {ci.publishing}")
    with open(env["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
        print(output, file=out)


if __name__ == "__main__":
    from provision_test import command
    try:
        publish(sys.argv[1], os.environ, command)
    except Exception:
        sys.exit("::error::Unable to prove CI publication identity or integrity; reconcile privately")
