"""Offline provider, immutable archive and workflow mutation tests."""
import hashlib
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile, ZipInfo

import check_delivery_workflows as policy
import release_candidate as ci
import provision_test
from verify_test_release import ReleaseRefused


class Provider:
    def __init__(self, sha, bundle=None):
        self.sha = sha
        stream = io.BytesIO()
        with ZipFile(stream, "w") as archive:
            for name in sorted(ci.MEMBERS):
                archive.writestr(ZipInfo(name), (bundle / name).read_bytes() if bundle else b"fixture")
        self.raw = stream.getvalue()
        repo = {"id": ci.REPO_ID}
        self.record = dict(id=101, event="push", path=ci.WORKFLOW, head_branch="main", head_sha=sha,
                           repository=repo, head_repository=repo, status="completed", conclusion="success", run_attempt=4)
        self.branch = {"protected": True, "commit": {"sha": sha}}
        self.runs = {"total_count": 1, "workflow_runs": [{"id": 101}]}
        self.item = dict(id=105, name=f"bundle-{sha}-101", expired=False, expires_at="2099-01-01T00:00:00Z",
                         created_at="2026-01-01T00:00:01Z", digest="sha256:" + hashlib.sha256(self.raw).hexdigest(),
                         size_in_bytes=len(self.raw), workflow_run=dict(id=101, head_sha=sha, head_branch="main",
                         repository_id=ci.REPO_ID, head_repository_id=ci.REPO_ID))
        self.artifacts = [self.item]
        job = dict(name=ci.RELEASE, run_id=101, head_sha=sha, status="completed")
        step = dict(name=ci.STORE, status="completed", conclusion="success", started_at="2026-01-01T00:00:00Z",
                    completed_at="2026-01-01T00:00:02Z")
        check = dict(name=ci.VERIFY, status="completed", conclusion="success")
        self.jobs = [dict(job, name=name, id=i, run_attempt=1, conclusion="success")
                     for i, name in enumerate(sorted(ci.GATE_NAMES), 10)]
        self.jobs += [dict(job, id=1, run_attempt=1, conclusion="skipped", steps=[]),
                      dict(job, id=3, run_attempt=3, name="Required checks summary", conclusion="failure"),
                      dict(job, id=2, run_attempt=2, conclusion="success", steps=[step, check])]
        self.after = lambda: None

    def __call__(self, tool, action, path):
        assert (tool, action) == ("gh", "api")
        prefix = f"repos/{ci.REPO}/"
        assert path.startswith(prefix)
        path = path[len(prefix):]
        if path == "actions/artifacts/105/zip":
            self.after()
            return self.raw
        if path == "branches/main":
            data = self.branch
        elif path == "actions/runs/101":
            data = self.record
        elif path.startswith("actions/workflows/ci.yml/runs?"):
            data = self.runs
        else:
            key = "artifacts" if "/artifacts?" in path else "jobs"
            rows = getattr(self, key)
            start = (int(path.split("&page=")[1]) - 1) * 100
            data = {"total_count": len(rows), key: rows[start:start+100]}
        return json.dumps(data).encode()


class Resolution(unittest.TestCase):
    def setUp(self):
        from test_provision_test import StackDispatch
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.sha = "a"*40
        self.env = {"GITHUB_SHA": self.sha}
        self.version = "v1"
        StackDispatch.candidate_fixture(self)
        self.provider = Provider(self.sha, self.bundle)
        self.digest = self.env["CANDIDATE"].split(":")[2]
        self.candidate = ci.Candidate(self.provider, self.sha, "101")

    def publishing(self, attempt):
        self.provider.record.update(status="in_progress", conclusion=None, run_attempt=attempt)
        gates = {k: {"result": "success"} for k in ci.GATES}
        gates["candidate"]["outputs"] = {"sha": self.sha}
        return dict(GITHUB_REPOSITORY=ci.REPO, GITHUB_REPOSITORY_ID=str(ci.REPO_ID), GITHUB_REPOSITORY_OWNER_ID="819418",
                    GITHUB_REF_PROTECTED="true", GITHUB_EVENT_NAME="push", GITHUB_REF=ci.REF, GITHUB_SHA=self.sha,
                    GITHUB_WORKFLOW_REF=f"{ci.REPO}/{ci.WORKFLOW}@{ci.REF}", GITHUB_RUN_ATTEMPT=str(attempt),
                    GITHUB_RUN_ID="101", GATES=json.dumps(gates), GITHUB_OUTPUT=str(self.work / "output"))

    def test_later_publication_then_reuse_and_summary_only_success(self):
        p = self.provider
        env = self.publishing(2)
        job = p.jobs.pop()
        summary = p.jobs.pop()
        p.artifacts.clear()
        ci.publish("inspect", env, p)
        ci.publish("before-upload", env, p)
        p.artifacts.append(p.item)
        with self.assertRaises(ReleaseRefused):
            ci.publish("before-upload", env, p)
        ci.publish("verify", env | dict(EXISTING="absent", UPLOADED_ID="105",
                   MANIFEST=self.digest, UPLOADED_DIGEST=p.item["digest"][7:]), p)
        p.jobs.append(job)
        p.jobs.append(summary | dict(run_attempt=2))
        env = self.publishing(3)
        ci.publish("inspect", env, p)
        ci.publish("verify", env | dict(EXISTING="105"), p)
        p.jobs.append(self.reuse(job))
        receipt = f"artifact_id=105\nmanifest_sha256={self.digest}\n"
        self.assertEqual((self.work / "output").read_text(), "existing=absent\n"+receipt+"existing=105\n"+receipt)
        p.record.update(status="completed", conclusion="success", run_attempt=4)
        self.assertEqual(self.candidate.download(self.work, "105", self.digest), ("105", self.digest, 2))

    def test_gate_or_prior_publication_uncertainty_is_not_absence(self):
        p = self.provider
        env = self.publishing(4)
        p.artifacts.clear()
        with self.assertRaises(ReleaseRefused):
            ci.publish("inspect", env, p)
        p.jobs[-1]["steps"][0]["conclusion"] = "failure"
        with self.assertRaises(ReleaseRefused):
            ci.publish("inspect", env, p)
        p.jobs.pop()
        gates = json.loads(env["GATES"])
        for result in ("cancelled", "skipped", "failure", None):
            gates["codeql"]["result"] = result
            with self.assertRaises(ReleaseRefused):
                ci.publish("inspect", env | dict(GATES=json.dumps(gates)), p)
        del gates["codeql"]
        with self.assertRaises(ReleaseRefused):
            ci.publish("inspect", env | dict(GATES=json.dumps(gates)), p)
        self.assertFalse((self.work / "output").exists())

    def test_first_attempt_and_incomplete_history(self):
        p = self.provider
        p.jobs = [j for j in p.jobs if j["run_attempt"] == 1 and j["name"] != ci.RELEASE]
        p.artifacts.clear()
        ci.publish("inspect", self.publishing(1), p)
        self.assertEqual((self.work / "output").read_text(), "existing=absent\n")
        with self.assertRaisesRegex(ReleaseRefused, "history"):
            ci.publish("inspect", self.publishing(5), p)
        p.jobs.append(dict(p.jobs[0], id=1, name=ci.RELEASE, conclusion="skipped", steps=[]))
        with self.assertRaisesRegex(ReleaseRefused, "history"):
            ci.publish("inspect", self.publishing(4), p)

    def reuse(self, job):
        return dict(job, id=4, run_attempt=3, conclusion="success",
                    steps=[dict(name=ci.STORE, status="completed", conclusion="skipped"),
                           dict(name=ci.VERIFY, status="completed", conclusion="success")])

    def test_rejected_upload_cannot_be_rehabilitated_by_green_reuse(self):
        for delta in (dict(UPLOADED_ID="106"), dict(UPLOADED_DIGEST="a"*64), dict(MANIFEST="b"*64)):
            with self.subTest(delta=delta):
                p = self.provider = Provider(self.sha, self.bundle)
                job = p.jobs.pop()
                p.jobs.pop()  # No later summary yet.
                env = self.publishing(2)
                with self.assertRaises(ReleaseRefused):
                    ci.publish("verify", env | dict(EXISTING="absent", UPLOADED_ID="105",
                               UPLOADED_DIGEST=p.item["digest"][7:], MANIFEST=self.digest) | delta, p)
                job["steps"][1]["conclusion"] = job["conclusion"] = "failure"
                p.jobs.append(job)
                env = self.publishing(3)
                for phase in ("inspect", "verify"):
                    with self.assertRaisesRegex(ReleaseRefused, "integrity"):
                        ci.publish(phase, env | dict(EXISTING="105"), p)
                self.assertFalse((self.work / "output").exists())
                p.jobs.append(self.reuse(job))
                p.record.update(run_attempt=4, status="completed", conclusion="success")
                with patch.object(provision_test, "command", p), self.assertRaisesRegex(ReleaseRefused, "integrity"):
                    provision_test.candidate_zip(self.work, self.sha, "101", None, None)

    def test_original_completed_verification_and_effective_gate_history(self):
        p = self.provider
        producer = p.jobs[-1]
        store, check = producer["steps"]
        for steps in ([store], [check, store], [store, check, check], [store, check | dict(status="in_progress")],
                      [store | dict(status="in_progress"), check], [store, check | dict(conclusion="skipped")]):
            producer["steps"] = steps
            with self.assertRaises(ReleaseRefused):
                self.candidate.inspect()
        producer["steps"] = [store, check]
        scan = next(j for j in p.jobs if j["name"] == "Secret scan")
        scan["conclusion"] = "failure"
        with self.assertRaisesRegex(ReleaseRefused, "gates"):
            self.candidate.inspect()
        p.jobs.append(dict(scan, id=40, run_attempt=2, conclusion="success"))
        self.assertEqual(self.candidate.inspect(), (p.item, 2))
        p.jobs.append(dict(scan, id=41, run_attempt=4, conclusion="cancelled"))
        with self.assertRaisesRegex(ReleaseRefused, "gates"):
            self.candidate.inspect()

    def test_only_exact_diagnostic_names_are_ignored(self):
        p = self.provider
        legacy = f"test-evidence-{self.sha}"
        p.artifacts.append(dict(id=106, name=legacy))
        self.assertEqual(self.candidate.inspect(), (p.item, 2))
        p.jobs[-1]["steps"].pop()
        with self.assertRaisesRegex(ReleaseRefused, "integrity"):
            self.candidate.inspect()
        for invalid in (legacy+"-0", legacy+"-01", legacy+"-suffix", legacy[:-1]+"b"):
            p.artifacts[-1]["name"] = invalid
            with self.assertRaisesRegex(ReleaseRefused, "ambiguous"):
                self.candidate.inventory()

    def test_bad_identity_or_bytes(self):
        p = self.provider
        for obj, changes in (
            (p.record, [dict(run_attempt=x) for x in (True, "2", 0, -1, 1)] +
             [dict(status="in_progress"), dict(conclusion="failure"), dict(event="pull_request"), dict(path="other")]),
            (p.runs, [dict(total_count=2)]), (p.branch, [dict(protected=False), dict(commit={"sha": "f"*40})]),
            (p.record, [{key: {"id": float(ci.REPO_ID)}} for key in ("repository", "head_repository")]),
            (p.item["workflow_run"], [{key: float(ci.REPO_ID)} for key in ("repository_id", "head_repository_id")]),
            (p.jobs[-1], [dict(run_attempt=3), dict(run_attempt=5), dict(steps=[]), dict(conclusion="failure")]),
            (p.item, [dict(expired=True), dict(id=123), dict(name="wrong"), dict(digest="sha256:"+"a"*64),
                      dict(created_at="2026-01-02T00:00:00Z")])):
            for delta in changes:
                with self.subTest(delta=delta), TemporaryDirectory() as tmp, self.assertRaises(ReleaseRefused):
                    original = obj.copy()
                    obj.update(delta)
                    try:
                        self.candidate.download(Path(tmp), "105", self.digest)
                    finally:
                        obj.update(original)
        (self.bundle / "lambda/lambda.zip").write_bytes(b"altered")
        with self.assertRaisesRegex(ReleaseRefused, "digest or size"):
            ci.Candidate(Provider(self.sha, self.bundle), self.sha, "101").download(self.work)

    def test_inventory_and_execution_drift(self):
        p = self.provider
        p.artifacts.extend(dict(id=200+i, name=f"test-evidence-{self.sha}-{i+1}") for i in range(100))
        self.assertEqual(self.candidate.inventory(), p.item)
        p.artifacts.append(p.item | dict(id=500, expired=True))
        with self.assertRaises(ReleaseRefused):
            self.candidate.inventory()
        p.artifacts.pop()
        for action in (lambda: p.record.update(run_attempt=5), lambda: p.item.update(id=106)):
            p.record["run_attempt"] = 4
            p.after = action
            with TemporaryDirectory() as tmp, self.assertRaisesRegex(ReleaseRefused, "changed"):
                self.candidate.download(Path(tmp))

    def test_summary_accepts_only_pr_skip_and_complete_gate_success(self):
        doc, text = policy.load(policy.DEFAULT_CI)
        summary = doc["jobs"]["gate-summary"]
        step = summary["steps"][0]
        check = "a required-check summary fails the workflow when any gate did not succeed"

        def failures():
            report = policy.Report("summary")
            policy.check_ci(doc, text, report)
            return [name for name, ok, _ in report.rows if not ok]

        self.assertEqual(failures(), [])
        gates = ci.GATES | {"release-artifact"}
        for gate in gates:
            with self.subTest(missing=gate), patch.dict(summary, needs=sorted(gates - {gate})):
                self.assertIn(check, failures())
        condition = step["if"]
        for old, new in (
            *((f"needs.{gate}.result != 'success'", f"needs.{gate}.result == 'failure'") for gate in gates),
            ("always()", "success()"),
            ("'pull_request'", "'push'"),
            ("== 'skipped'", "!= 'success'"),
            ("||", "&&"),
        ):
            with self.subTest(old=old):
                changed = condition.replace(old, new, 1)
                self.assertNotEqual(changed, condition)
                with patch.dict(step, {"if": changed}):
                    self.assertIn(check, failures())
        with patch.dict(step, run="exit 0"):
            self.assertIn(check, failures())

    def test_untrusted_archive_and_receipt_refused(self):
        p = self.provider
        stream = io.BytesIO()
        with ZipFile(stream, "w") as archive:
            for name in ci.MEMBERS - {"release-manifest.json"}:
                archive.writestr(name, b"fixture")
            archive.writestr("../escape", b"fixture")
        with self.assertRaises(ReleaseRefused):
            ci.unpack(stream.getvalue(), self.work / "unsafe")
        self.assertFalse((self.work / "escape").exists())
        env = self.publishing(2)
        for delta in (dict(UPLOADED_ID="106"), dict(UPLOADED_DIGEST="a"*64), dict(MANIFEST="b"*64)):
            with self.assertRaises(ReleaseRefused):
                ci.publish("verify", env | dict(EXISTING="absent", UPLOADED_ID="105",
                           MANIFEST=self.digest, UPLOADED_DIGEST=p.item["digest"][7:]) | delta, p)
        self.assertFalse((self.work / "output").exists())

    def test_policy_mutations(self):
        doc, text = policy.load(policy.DEFAULT_CI)
        baseline = policy.Report("baseline")
        policy.check_ci(doc, text, baseline)
        self.assertEqual([name for name, ok, _ in baseline.rows if not ok], [])
        for old, new in (("github.ref_protected", "github.run_attempt == '1'"), ("actions: read", "actions: write"),
                         ("codeql, terraform-static", "codeql"), ("== 'absent'", "!= 'absent'"),
                         ("retention-days: 90", "retention-days: 90\n          overwrite: true"),
                         ("steps.verified.outputs.artifact_id", "steps.store.outputs.artifact-id"),
                         ("verify > /dev/null", "package > /dev/null"),
                         ("!ConsolePurchaseBrowserIT", "!OtherTest"),
                         ("-DskipTests clean package", "-DskipTests clean validate"),
                         ("concurrency:", "missing-concurrency:"), ("if-no-files-found: warn", "if-no-files-found: ignore"),
                         ('digest="$(sha256sum candidate-output/release-manifest.json)"', 'digest=""'),
                         ("Verify stored release bundle", "Different integrity step"),
                         ("release_candidate.py verify", "true"), ("github.run_id }}\n          path: candidate-output/",
                          "github.run_attempt }}\n          path: candidate-output/")):
            with self.subTest(old=old):
                mutated = text.replace(old, new, 1)
                self.assertNotEqual(mutated, text)
                report = policy.Report("mutation")
                policy.check_ci(policy.yaml.safe_load(mutated), mutated, report)
                self.assertTrue(any(not ok for _, ok, _ in report.rows))

    def test_codeql_build_is_mandatory_and_isolated(self):
        doc, text = policy.load(policy.DEFAULT_CI)

        def failures():
            report = policy.Report("scan")
            policy.check_ci(doc, text, report)
            return [name for name, ok, _ in report.rows if not ok]

        self.assertEqual(failures(), [])
        for label, change in (
            ("missing build", lambda s: s.pop(4)),
            ("wrong order", lambda s: s.insert(3, s.pop(4))),
            ("skip", lambda s: s[4].update({"if": "false"})),
            ("soft failure", lambda s: s[5].update({"continue-on-error": True})),
            ("wrong language", lambda s: s[3]["with"].update(languages="python")),
            ("autobuild", lambda s: s[3]["with"].update({"build-mode": "autobuild"})),
            ("JDK", lambda s: s[2]["with"].update({"java-version": "21"})),
            ("unpinned", lambda s: s[5].update(uses="github/codeql-action/analyze@main")),
            ("duplicate", lambda s: s.append(s[4])),
            ("raw Maven", lambda s: s[4].update(run="mvn clean package")),
            ("upload", lambda s: s.append({"uses": "actions/upload-artifact@v4"})),
        ):
            with self.subTest(label=label):
                doc = policy.yaml.safe_load(text)
                change(doc["jobs"]["codeql"]["steps"])
                self.assertIn("CodeQL requires candidate-bound Java/Kotlin compilation and analysis", failures())
        doc = policy.yaml.safe_load(text)
        doc["jobs"]["codeql"]["permissions"]["contents"] = "write"
        self.assertIn("CodeQL requires candidate-bound Java/Kotlin compilation and analysis", failures())
        for job in ("secret-scan", "release-artifact"):
            with self.subTest(job=job):
                doc = policy.yaml.safe_load(text)
                doc["jobs"][job]["steps"].append({"run": "python3 -B scripts/maven_transfer.py package"})
                self.assertIn("only the release job packages a deployable artifact", failures())

    def test_promotion_rejects_wrapped_build(self):
        doc, _ = policy.load(policy.DEFAULT_RELEASE)
        job = next(j for j in policy.jobs(doc).values() if "gh run download" in policy.run_text(j)
                   and j.get("environment"))
        job["steps"].append({"run": "python3 -B scripts/maven_transfer.py package"})
        report = policy.Report("promotion")
        policy.check_release(doc, report)
        failures = {name for name, ok, _ in report.rows if not ok}
        self.assertIn("promotion never rebuilds the artifact in any job", failures)
        self.assertIn("every deployment stage re-verifies the stored digest and rebuilds nothing", failures)
