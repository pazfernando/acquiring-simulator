"""Offline, provider-free execution of Application's live GitHub controls."""
from copy import deepcopy
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[1]
MODULE = "infra/terraform-stack/modules/admission"
JOBS = yaml.safe_load((ROOT / ".github/workflows/terraform.yml").read_text())["jobs"]
GATE = "Verify live target controls and protected refs"
READS = ["run", "workflow", "environment", "collaborators", "policies", "rules", "main"]


class AdmissionPolicy(unittest.TestCase):
    def test_direct_reads_and_order(self):
        for job, count in (("admission", 1), ("plan", 2)):
            steps = JOBS[job]["steps"]
            names = [s.get("name") for s in steps]
            gates = [i for i, name in enumerate(names) if name == GATE]
            self.assertEqual(len(gates), count)
            checkout = next(s for s in steps if s.get("id") == "policy_source")
            self.assertEqual(checkout["with"]["ref"], "${{ github.sha }}")
            self.assertNotIn("sparse-checkout", checkout["with"])
            self.assertEqual(sum(s.get("uses", "").startswith("actions/checkout@") for s in steps), 1)
            self.assertIn("github.sha", checkout["with"]["ref"])
            self.assertFalse(checkout["with"]["persist-credentials"])
            self.assertLess(steps.index(checkout), gates[0])
            for i in gates:
                checks = steps[i-len(READS):i]
                self.assertEqual([s["name"] for s in checks], ["Read admission " + k for k in READS])
                for key, step in zip(READS, checks):
                    command = step["run"]
                    self.assertTrue(command.startswith('gh api --method GET "repos/$GITHUB_REPOSITORY/'))
                    self.assertTrue(command.endswith(f'> "$RUNNER_TEMP/admission-{key}.json" 2>/dev/null'))
                    self.assertNotIn("\n", command)
                    self.assertNotIn("if", step)
                    self.assertNotIn("continue-on-error", step)
                self.assertIn("--paginate --slurp", checks[3]["run"])
                self.assertEqual(steps[i]["working-directory"], MODULE)
                self.assertNotIn("GH_TOKEN", steps[i]["env"])
                self.assertNotIn("if", steps[i])
                self.assertTrue(steps[i]["run"].startswith("terraform plan -input=false "))
            if job == "plan":
                self.assertLess(gates[0], names.index("Assume the Application role for TEST"))
                self.assertLess(names.index("Inspect existing TEST stack and seal one locked plan"), gates[1])
                self.assertLess(gates[1], names.index("Apply exact saved bytes once and verify TEST"))

    @unittest.skipUnless(shutil.which("terraform"), "Terraform CLI required")
    def test_real_policy(self):
        sha = "a"*40
        path = ".github/workflows/deploy-product.yml"
        repo = dict(id=1464183820)
        reviewer = dict(id=4, login="first", type="User")
        second = dict(id=8, login="second", type="User")
        rule = dict(type="required_reviewers", prevent_self_review=False,
                    reviewers=[dict(type="User", reviewer=u) for u in (reviewer, second)])
        fixture = dict(
            run=dict(id=123, run_attempt=1, head_sha=sha, status="in_progress", workflow_id=34,
                     path=path, repository=repo, head_repository=repo, event="workflow_run"),
            workflow=dict(id=34, state="active", path=path),
            environment=dict(name="test", id=7, protection_rules=[dict(type="wait_timer"), rule],
                             updated_at="2026-12-01T12:00:00Z", can_admins_bypass=False,
                             deployment_branch_policy=dict(custom_branch_policies=True)),
            collaborators=[[dict(**u, permissions=dict(push=True), role_name="admin")] for u in (reviewer, second)],
            policies=dict(total_count=1, branch_policies=[dict(type="branch", name="main")]),
            rules=[dict(type=name) for name in ("deletion", "pull_request", "non_fast_forward")],
            main=dict(protected=True, commit=dict(sha=sha)))
        with TemporaryDirectory() as temp:
            target = Path(temp)
            shutil.copy(ROOT / MODULE / "main.tf", target)
            env = dict(PATH=os.environ["PATH"], CHECKPOINT_DISABLE="1", RUNNER_TEMP=temp,
                       TF_VAR_receipts=temp, TF_VAR_revision=sha, TF_VAR_policy_commit=sha,
                       TF_VAR_run_id="123", TF_VAR_attempt="1", TF_VAR_event="workflow_run",
                       TF_VAR_target="test", TF_VAR_selected_keys="true", TF_VAR_flat_keys="false")
            command = next(s["run"] for s in JOBS["admission"]["steps"] if s.get("name") == GATE)

            def check(allowed, evidence, **overrides):
                for key, value in evidence.items():
                    (target / f"admission-{key}.json").write_text(json.dumps(value))
                r = subprocess.run(["bash", "-euc", command], cwd=temp, capture_output=True, env=env | overrides)
                log = (target / "admission.log").read_text()
                self.assertEqual(r.stdout + r.stderr, b"")
                self.assertEqual(r.returncode, 0 if allowed else 1, log)
                if not allowed:
                    self.assertIn("Module output value precondition failed", log)

            check(True, fixture)
            check(True, fixture | {"run": dict(fixture["run"], event="workflow_dispatch")},
                  TF_VAR_event="workflow_dispatch")
            for key, value in dict(target="prod", flat_keys="true", selected_keys="false", attempt="2",
                                   policy_commit="b"*40, event="pull_request", run_id="122").items():
                with self.subTest(key=key):
                    check(False, fixture, **{"TF_VAR_"+key: value})
            for key, value in (
                ("run.head_sha", "b"*40), ("run.run_attempt", 2), ("run.status", "completed"),
                ("run.head_repository", dict(id=42)), ("workflow.id", 12), ("workflow.state", "disabled"),
                ("environment.can_admins_bypass", True), ("environment.updated_at", "not-a-date"),
                ("environment.protection_rules.1.prevent_self_review", True),
                ("environment.protection_rules.1.reviewers", []),
                ("environment.protection_rules.1.reviewers.1.reviewer", reviewer),
                ("collaborators.1.0.id", 7), ("collaborators.1.0.login", "other"),
                ("collaborators.1.0.permissions.push", False), ("collaborators.1.0.role_name", "read"),
                ("collaborators.1.0.type", "Bot"), ("collaborators.1", fixture["collaborators"][0]),
                ("policies.total_count", 2), ("policies.branch_policies.0.name", "*"),
                ("policies.branch_policies.0.type", "tag"), ("main.protected", False),
                ("main.commit.sha", "c"*40), ("rules", fixture["rules"][:-1]),
                *((name, None) for name in READS),
            ):
                with self.subTest(field=key):
                    data = deepcopy(fixture)
                    obj = data
                    *parts, field = key.split(".")
                    for part in parts:
                        obj = obj[int(part) if part.isdigit() else part]
                    obj[int(field) if field.isdigit() else field] = value
                    check(False, data)

    @unittest.skipUnless(shutil.which("terraform"), "Terraform CLI required")
    def test_original_producer_and_download(self):
        from hashlib import sha256
        from zipfile import ZipFile

        steps = JOBS["plan"]["steps"]
        gate = next(i for i, s in enumerate(steps) if s.get("name", "").startswith("Verify protected checkout"))
        self.assertEqual([s["name"] for s in steps[gate-5:gate]], [
            "Read producer ci-workflow", "Read producer ci-run", "Read producer artifacts",
            "Read producer ci-jobs", "Read admission main"])
        for step in steps[gate-5:gate]:
            self.assertTrue(step["run"].startswith("gh api --method GET "))
            self.assertNotIn("if", step)
            self.assertNotIn("continue-on-error", step)
        download = steps[gate+1]
        self.assertIn("Download the selected archive", download["name"])
        sha = "a"*40
        repo = "pazfernando/acquiring-simulator"
        workflow = dict(id=18, path=".github/workflows/ci.yml", state="active")
        run = dict(id=41, run_attempt=3, head_sha=sha, head_branch="main", event="push",
                   path=workflow["path"], workflow_id=18, status="completed", conclusion="success",
                   repository=dict(id=1464183820), head_repository=dict(id=1464183820))
        success = dict(status="completed", conclusion="success")
        store = dict(name="Store complete release bundle", started_at="2026-12-21T13:00:00Z",
                     completed_at="2026-12-21T13:01:00Z", **success)
        verify = dict(name="Verify stored release bundle", **success)
        job = dict(id=1, name="Build release artifact (main only)", run_id=41, head_sha=sha,
                   run_attempt=2, steps=[store, verify], **success)
        retry = dict(job, id=2, run_attempt=3, steps=[dict(store, conclusion="skipped"), verify])
        manifest = dict(workflow_run_id="41", workflow_run_attempt="2", source_commit=sha,
                        source_ref="refs/heads/main", repository=repo,
                        workflow_ref=repo+"/.github/workflows/ci.yml@refs/heads/main")
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            bundle = root / "direct-bundle"
            bundle.mkdir()
            shutil.copy(ROOT / steps[gate]["working-directory"] / "main.tf", root)
            (root / "admission-main.json").write_text(json.dumps(dict(protected=True, commit=dict(sha=sha))))
            archive = root / "fixture.zip"
            body = json.dumps(manifest).encode()
            with ZipFile(archive, "w") as out:
                out.writestr("release-manifest.json", body)
            item = dict(id=73, name="bundle-"+sha+"-41", expired=False, expires_at="2099-01-01T00:00:00Z",
                        created_at="2026-12-21T13:00:30Z", size_in_bytes=archive.stat().st_size,
                        digest="sha256:"+sha256(archive.read_bytes()).hexdigest(),
                        workflow_run=dict(id=41, head_sha=sha, head_branch="main",
                                          repository_id=1464183820, head_repository_id=1464183820))
            candidate = "41:73:" + sha256(body).hexdigest()
            env = dict(PATH=os.environ["PATH"], CHECKPOINT_DISABLE="1", RUNNER_TEMP=tmp,
                       TF_VAR_candidate=candidate, TF_VAR_revision=sha, TF_VAR_checkout=sha,
                       TF_VAR_ci_run="41", TF_VAR_ci_attempt="3", TF_VAR_receipts=str(bundle),
                       CANDIDATE=candidate, CANDIDATE_SHA=sha, GITHUB_REPOSITORY=repo,
                       GITHUB_ENV=str(root / "out"), CI_RUN_ID="41")
            pages = [dict(total_count=2, jobs=[retry]), dict(total_count=2, jobs=[job])]

            def check(ok, record=item, history=pages, source=run, **overrides):
                for name, data in {"ci-run": source, "ci-workflow": workflow, "ci-jobs": history,
                                   "artifacts": dict(total_count=1, artifacts=[record])}.items():
                    (bundle / (name+".json")).write_text(json.dumps(data))
                r = subprocess.run(["bash", "-euc", steps[gate]["run"]], cwd=tmp, capture_output=True,
                                   env=env | overrides)
                log = (bundle / "producer.log").read_text()
                self.assertEqual(r.returncode, 0 if ok else 1, log)
                if not ok:
                    self.assertIn("Module output value precondition failed", log)

            for mutation in (dict(id=74), dict(expired=True), dict(expires_at="2000-01-01T00:00:00Z"),
                             dict(created_at="2026-12-21T13:01:01Z"), dict(digest="invalid"),
                             dict(size_in_bytes=536870913), dict(workflow_run=dict(item["workflow_run"], id=42))):
                check(False, record=item | mutation)
            for mutation in (dict(run_attempt=4), dict(head_sha="b"*40), dict(conclusion="failure"),
                             dict(steps=[verify, store]), dict(steps=[store]), dict(steps=[store, dict(verify, conclusion="failure")])):
                check(False, history=[dict(total_count=1, jobs=[job | mutation])])
            check(False, source=dict(run, run_attempt=2))
            check(False, history=pages[:1])
            check(False, history=[dict(total_count=2, jobs=[job, dict(job, id=3)])])
            check(False, history=[dict(total_count=2, jobs=[job, dict(retry, id=1)])])
            check(False, TF_VAR_checkout="c"*40)
            check(False, TF_VAR_candidate="41:74:"+"a"*64)
            check(True)

            # No network: even unexpected GitHub paths must fail.
            (root / "metadata").write_text(json.dumps(item))
            fake = r"""
gh() {
  [[ $1 == api && $2 == --method && $3 == GET ]] || return 91
  case "$4" in
    repos/pazfernando/acquiring-simulator/actions/artifacts/73) cat "$RUNNER_TEMP/metadata" ;;
    repos/pazfernando/acquiring-simulator/actions/artifacts/73/zip) cat "$RUNNER_TEMP/fixture.zip" ;;
    *) return 92 ;;
  esac
}
"""
            def transfer(ok):
                output = root / "out"
                output.write_text("")
                r = subprocess.run(["bash", "-eo", "pipefail", "-c", fake + download["run"]],
                                   cwd=tmp, env=env, capture_output=True)
                self.assertEqual(r.returncode == 0, ok, r.stderr)
                if ok:
                    self.assertIn("PRODUCER_ATTEMPT=2", output.read_text())
                else:
                    self.assertEqual(output.read_text(), "")
            transfer(True)
            (bundle / "ci-jobs.json").write_text(json.dumps([dict(total_count=1, jobs=[dict(job, run_attempt=1)])]))
            transfer(False)
            check(True)
            archive.write_bytes(archive.read_bytes()+b"mutated")
            transfer(False)

    def test_manual_workflow_boundaries(self):
        directory = ROOT / ".github/workflows"
        shared = yaml.safe_load((directory / "test-admission.yml").read_text())
        self.assertEqual(set(shared[True]), {"workflow_call"})
        self.assertEqual(shared["permissions"], {"actions": "read", "contents": "read", "deployments": "read"})
        job = shared["jobs"]["check"]
        self.assertNotIn("environment", job)
        self.assertEqual(job["outputs"]["main"], "${{ steps.source.outputs.commit }}")
        self.assertEqual(job["steps"][0]["with"]["ref"], "refs/heads/main")
        commands = [s["run"] for s in job["steps"] if "run" in s]
        self.assertEqual(sum(c.startswith("terraform plan ") for c in commands), 2)
        self.assertEqual(job["steps"][-1]["working-directory"], MODULE)
        for step in job["steps"]:
            self.assertNotIn("continue-on-error", step)
            if "run" not in step:
                continue
            cmd = step["run"]
            self.assertNotIn("\n", cmd)
            self.assertNotIn("artifact", cmd)
            self.assertTrue(cmd.startswith(("gh api --method GET ", "terraform plan ")))
            self.assertEqual("GH_TOKEN" in step.get("env", {}), cmd.startswith("gh "))
            if "if" in step:
                self.assertIn("for Foundation", step["name"])
                self.assertEqual(step["if"], "inputs.group == 'foundation'")
        for caller, operation, writer in [("deploy-foundation", "foundation", "foundation"),
                                          ("teardown", "teardown", "remove")]:
            jobs = yaml.safe_load((directory / (caller + ".yml")).read_text())["jobs"]
            check = jobs["admission"]
            self.assertEqual(check["uses"], "./.github/workflows/test-admission.yml")
            self.assertEqual(check["with"]["operation"], operation)
            self.assertEqual(jobs[writer]["needs"], "admission")
            self.assertEqual(jobs[writer]["environment"], "test")
            self.assertEqual(jobs[writer]["steps"][0]["with"]["ref"], "${{ needs.admission.outputs.main }}")
            if operation == "teardown":
                for key in ("confirmation", "target", "group"):
                    self.assertEqual(check["with"][key], "${{ inputs." + key + " }}")
            else:
                self.assertEqual(check["with"], dict(operation="foundation", group="foundation", target="test"))

    @unittest.skipUnless(shutil.which("terraform"), "Terraform CLI required")
    def test_manual_admission(self):
        from datetime import datetime, timedelta, timezone
        now = datetime.now(timezone.utc).replace(microsecond=0)
        def at(seconds):
            return (now + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")

        workflow = yaml.safe_load((ROOT / ".github/workflows/test-admission.yml").read_text())
        gate = workflow["jobs"]["check"]["steps"][-1]["run"]
        sha = "3"*40
        repo = dict(id=1464183820)
        user = dict(id=4, login="reviewer", type="User")
        rule = dict(type="required_reviewers", prevent_self_review=False, reviewers=[dict(type="User", reviewer=user)])
        ci = dict(id=22, path=".github/workflows/ci.yml", state="active")
        source = dict(id=42, workflow_id=22, run_attempt=2, path=ci["path"], event="push",
                      status="completed", conclusion="success", repository=repo,
                      head_repository=repo, head_branch="main", head_sha=sha)
        base = dict(environment=dict(name="test", id=7, protection_rules=[rule],
                                     updated_at=at(-300), can_admins_bypass=False,
                                     deployment_branch_policy=dict(custom_branch_policies=True)),
                    collaborators=[[dict(**user, permissions=dict(push=True), role_name="write")]],
                    policies=dict(total_count=1, branch_policies=[dict(type="branch", name="main")]),
                    rules=[dict(type=name) for name in ("deletion", "pull_request", "non_fast_forward")],
                    main=dict(protected=True, commit=dict(sha=sha)))
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copy(ROOT / MODULE / "main.tf", root)

            def check(allowed, op="foundation", group="foundation", *, change=None, **params):
                path = ".github/workflows/" + ("deploy-foundation.yml" if op == "foundation" else "teardown.yml")
                proof = dict(base,
                             run=dict(id=123, run_attempt=1, head_sha=sha, status="in_progress", workflow_id=34,
                                      created_at=at(-20), path=path, repository=repo,
                                      head_repository=repo, event="workflow_dispatch"),
                             workflow=dict(id=34, state="active", path=path))
                if group == "foundation":
                    proof.update(ci=ci, runs=dict(total_count=1, workflow_runs=[source]))
                if change:
                    proof = deepcopy(proof)
                    change(proof)
                for stale in root.glob("admission-*.json"):
                    stale.unlink()
                for name, obj in proof.items():
                    (root / f"admission-{name}.json").write_text(json.dumps(obj))
                inputs = dict(receipts=tmp, revision=sha, policy_commit=sha, run_id="123", attempt="1",
                              event="workflow_dispatch", target="test", selected_keys="true", flat_keys="false",
                              delivery_group=group, operation=op,
                              workflow_ref="pazfernando/acquiring-simulator/"+path+"@refs/heads/main",
                              confirmation="" if op == "foundation" else f"DELETE test {group} ALL DATA NO NEW BACKUPS")
                env = dict(PATH=os.environ["PATH"], RUNNER_TEMP=tmp, CHECKPOINT_DISABLE="1")
                env.update({"TF_VAR_"+k: v for k, v in (inputs | params).items()})
                result = subprocess.run(["bash", "-euc", gate], cwd=tmp, env=env, capture_output=True)
                log = (root / "admission.log").read_text()
                self.assertEqual(result.stdout + result.stderr, b"")
                self.assertNotIn("PRIVATE", log)
                self.assertEqual(result.returncode, 0 if allowed else 1, log)
                if not allowed:
                    self.assertIn("Module output value precondition failed", log)

            check(True)
            check(True, "teardown", "foundation")
            check(True, "teardown", "application")
            for group in ("foundation", "application"):
                other = "foundation" if group == "application" else "application"
                for consent in ("", "PRIVATE", f"DELETE test {other} ALL DATA NO NEW BACKUPS"):
                    check(False, "teardown", group, confirmation=consent)
            check(False, group="application")
            check(False, "teardown", "unknown")
            for key, value in dict(attempt="2", event="workflow_run", target="prod", selected_keys="false",
                                   workflow_ref="other", confirmation="PRIVATE", policy_commit="1"*40).items():
                check(False, **{key: value})
            for shift in (-7201, 300):
                check(False, change=lambda data: data["run"].update(created_at=at(shift)))
            for mutation in (lambda d: d.pop("ci"), lambda d: d["ci"].update(state="disabled"),
                             lambda d: d["runs"].update(total_count=2, workflow_runs=[source, source]),
                             lambda d: d["collaborators"][0][0]["permissions"].update(push=False)):
                check(False, change=mutation)
            for key, value in dict(head_sha="2"*40, event="pull_request", head_branch="other",
                                   conclusion="failure", workflow_id=80, run_attempt=0,
                                   head_repository=dict(id=12)).items():
                check(False, "teardown", change=lambda d: d["runs"]["workflow_runs"][0].update({key:value}))
