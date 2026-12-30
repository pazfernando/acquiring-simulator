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
from native_workflow_fixture import steps_for


ROOT = Path(__file__).resolve().parents[1]
MODULE = "infra/terraform-stack/modules/admission"
JOBS = yaml.safe_load((ROOT / ".github/workflows/terraform.yml").read_text())["jobs"]
GATE = "Verify live target controls and protected refs"
READS = ["run", "workflow", "environment", "collaborators", "policies", "rules", "main"]


class AdmissionPolicy(unittest.TestCase):
    def test_authority_uses_workflow_variable_context(self):
        # The runner rejects vars in composite metadata before any step runs.
        for path in (ROOT / ".github/actions").glob("*/action.yml"):
            self.assertNotRegex(path.read_text(), r"(?is)\$\{\{(?:(?!\}\}).)*?\bvars\b", str(path))

        action = yaml.safe_load((ROOT / ".github/actions/authority/action.yml").read_text())
        self.assertTrue(action["inputs"]["flat_keys"]["required"])
        self.assertNotIn("default", action["inputs"]["flat_keys"])
        gate, = [s for s in action["runs"]["steps"] if s.get("name") == "Verify admission"]
        self.assertEqual(gate["env"]["TF_VAR_flat_keys"], "${{ inputs.flat_keys }}")

        keys = ("AWS_ACCOUNT_ID", "AWS_REGION", "AWS_ROLE_ARN", "TF_STATE_BUCKET",
                "TF_STATE_KEY", "TF_STATE_REGION", "BASE_DOMAIN", "DNS_ZONE_ID")
        expected = "${{ " + " || ".join(f"""contains(toJSON(vars), '"{key}":')""" for key in keys) + " }}"
        for workflow, job in (("deploy-foundation", "foundation"), ("deploy-foundation", "setup"),
                              ("terraform", "plan"), ("teardown", "remove")):
            with self.subTest(workflow=workflow):
                calls = [s["with"] for s in steps_for(workflow, job)
                         if s.get("uses") == "./.github/actions/authority"]
                self.assertEqual([c["initial"] for c in calls], ["yes", "no"])
                for call in calls:
                    self.assertEqual(" ".join(call["flat_keys"].split()), expected)

    def test_direct_reads_and_order(self):
        for job in ("admission","plan"):
            steps = JOBS[job]["steps"]
            checkout, = [s for s in steps if s.get("id")=="policy_source"]
            self.assertEqual(checkout["with"]["ref"], "${{ github.sha }}")
            self.assertNotIn("sparse-checkout",checkout["with"])
            self.assertFalse(checkout["with"]["persist-credentials"])
            self.assertEqual(sum(s.get("uses","").startswith("actions/checkout@") for s in steps),1)
            if job=="plan":
                gates = [i for i,s in enumerate(steps) if s.get("uses")=="./.github/actions/authority"]
                first,last=gates
                self.assertEqual([steps[i]["with"]["initial"] for i in gates],["yes","no"])
                for i in gates:
                    self.assertNotIn("if",steps[i])
                    self.assertNotIn("continue-on-error",steps[i])
                names=[s.get("name") for s in steps]
                self.assertLess(first,names.index("Assume only the approved TEST role"))
                self.assertLess(names.index("Seal approved plan"),last)
                self.assertLess(last,names.index("Apply exact saved bytes once and verify TEST"))
                sequence=yaml.safe_load((ROOT/".github/actions/authority/action.yml").read_text())["runs"]["steps"]
                gate=next(s for s in sequence if s["name"]=="Verify admission")
                self.assertTrue(gate["run"].startswith("terraform -chdir="+MODULE+" plan -input=false "))
            else:
                sequence=steps
                gate=next(s for s in steps if s.get("name")==GATE)
                first=steps.index(gate)
                self.assertEqual(gate["working-directory"],MODULE)
                self.assertTrue(gate["run"].startswith("terraform plan -input=false "))
            self.assertLess(steps.index(checkout),first)
            self.assertNotIn("GH_TOKEN",gate["env"])
            for k in ("if","continue-on-error"):
                self.assertNotIn(k,gate)
            for key in READS:
                step, = [s for s in sequence[:sequence.index(gate)] if
                         s.get("run","").endswith(f'> "$RUNNER_TEMP/admission-{key}.json" 2>/dev/null')]
                self.assertTrue(step["run"].startswith('gh api --method GET "repos/$GITHUB_REPOSITORY/'))
                self.assertNotIn("if",step)
                self.assertNotIn("continue-on-error",step)
                if key=="collaborators":
                    self.assertIn("--paginate --slurp",step["run"])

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

        release, = [s for s in JOBS["plan"]["steps"] if s.get("uses")=="./.github/actions/release"]
        self.assertNotIn("if",release)
        steps = yaml.safe_load((ROOT/".github/actions/release/action.yml").read_text())["runs"]["steps"]
        gate = next(i for i,s in enumerate(steps) if s["name"]=="Verify producer")
        self.assertIn("-chdir=infra/terraform-stack/modules/producer apply",steps[gate]["run"])
        for filename in ("ci-workflow","ci-run","artifacts","ci-jobs","../admission-main"):
            step, = [s for s in steps[:gate] if "/"+filename.split("/")[-1]+".json" in s["run"]]
            self.assertTrue(step["run"].startswith("gh api --method GET "))
            self.assertNotIn("continue-on-error",step)
            self.assertIn(step.get("if"),(None, "steps.scope.outputs.selected == 'true'"))
        download=next(i for i,s in enumerate(steps) if "/zip" in s["run"])
        self.assertLess(gate,download)
        self.assertIn("prlimit --fsize=536870912",steps[download]["run"])
        self.assertIn("gh api --method GET",steps[download]["run"])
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
                r = subprocess.run(["bash", "-euc", steps[gate]["run"]], cwd=ROOT, capture_output=True,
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

            # Full download, ZIP tampering and producer/manifest mismatches
            # run with real archive tools in test_native_delivery.NativeDelivery.
            out = subprocess.run(["bash","-ec",steps[gate+1]["run"]],cwd=ROOT,
                                 env=dict(env,GITHUB_OUTPUT=str(root/"fields")),check=True)
            self.assertEqual((root/"fields").read_text().splitlines(),["artifact=73","producer=2"])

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
                path = ".github/workflows/" + ("deploy-product.yml" if op == "foundation" else "teardown.yml")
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
                              delivery_group=group, operation=op, trigger_run="42", trigger_attempt="2",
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
            check(True, event="workflow_run", change=lambda d: d["run"].update(event="workflow_run"))
            check(False, trigger_run="43")
            check(False, trigger_attempt="1")
            check(False, "teardown", event="workflow_run", change=lambda d: d["run"].update(event="workflow_run"))
            check(False, workflow_ref="pazfernando/acquiring-simulator/.github/workflows/deploy-foundation.yml@refs/heads/main")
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
