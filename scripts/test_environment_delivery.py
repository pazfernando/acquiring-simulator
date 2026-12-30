"""Offline delivery-routing tests; no actual GitHub, AWS or provider calls."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from zipfile import ZipFile

import yaml

ROOT = Path(__file__).resolve().parents[1]
WF = ROOT / ".github/workflows"


def workflow(name):
    return yaml.safe_load((WF / (name + ".yml")).read_text())


class EnvironmentDelivery(unittest.TestCase):
    def test_release_archive_readback(self):
        steps = workflow("ci")["jobs"]["release-artifact"]["steps"]
        archive = next(s["run"] for s in steps if s.get("id") == "archive")
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        bundle = root / "candidate-output"
        manifest = "release-manifest.json"
        with ZipFile(root / "bundle.zip", "w") as z:
            for name in [manifest, "console/console.zip", "console/artifact-manifest.json",
                         "lambda/lambda.zip", "lambda/artifact-manifest.json"]:
                path = bundle / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(name)
                z.write(path, name)
        digest = hashlib.sha256((root / "bundle.zip").read_bytes()).hexdigest()
        mock = r"""
sleep() { echo "$1" >> delays; }
gh() {
  echo "$*" >> requests
  if (( failures > 0 )); then
    failures=$((failures - 1))
    echo 'partial response'
    echo "gh: Request failed (HTTP $status)" >&2
    return 1
  fi
  cat "$GITHUB_WORKSPACE/bundle.zip"
}
"""
        def check(failures, delays, success, status=404, reuse=False, corrupt=False):
            tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
            output = tmp / "output"
            (tmp / "delays").touch()
            env = dict(PATH=os.environ["PATH"], RUNNER_TEMP=str(tmp), GITHUB_WORKSPACE=str(root),
                       GITHUB_OUTPUT=str(output), GITHUB_REPOSITORY="fixture/repo",
                       failures=str(failures), status=str(status), EXISTING="105" if reuse else "absent",
                       DIGEST="sha256:" + digest if reuse else "", UPLOADED_ID="" if reuse else "105",
                       UPLOADED_DIGEST="" if reuse else ("0"*64 if corrupt else digest),
                       MANIFEST="" if reuse else hashlib.sha256((bundle / manifest).read_bytes()).hexdigest())
            result = subprocess.run(["bash", "-c", mock + archive], env=env, cwd=tmp,
                                    capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode == 0, success, result.stderr)
            self.assertEqual((tmp / "delays").read_text().split(), delays.split())
            self.assertEqual((tmp / "requests").read_text().splitlines(),
                             ["api repos/fixture/repo/actions/artifacts/105/zip"] * (1 + len(delays.split())))
            if success:
                self.assertIn("digest=sha256:" + digest, output.read_text())
            else:
                self.assertFalse(output.exists())
        check(0, "", True)
        check(3, "5 10 15", True)
        check(4, "5 10 15", False)
        check(1, "", False, status=403)
        check(1, "", False, reuse=True)
        check(1, "5", False, corrupt=True)

    def test_shared_graph_and_disabled_prod(self):
        graph = workflow("deploy-environment")
        self.assertEqual(set(graph[True]), {"workflow_call"})
        self.assertNotIn("concurrency", graph)
        jobs = graph["jobs"]
        for entry, target in [("release-promotion", "prod"), ("deploy-product", "test")]:
            source = workflow(entry)
            self.assertEqual(source["concurrency"]["group"], f"acquiring-simulator-{target}-delivery")
            call = source["jobs"]["infrastructure"]
            self.assertEqual(call["uses"], "./.github/workflows/deploy-environment.yml")
            self.assertEqual(call["with"]["target"], target)
            self.assertEqual(call["with"]["sha"], "${{ needs.candidate.outputs.sha }}")
            self.assertEqual(call["with"]["candidate"], "${{ needs.candidate.outputs.candidate }}")
        prod = workflow("release-promotion")["jobs"]["candidate"]["steps"]
        self.assertIn("exit 1", prod[-1]["run"])
        self.assertNotIn("if", prod[-1])
        self.assertEqual(jobs["reject"]["permissions"], {})
        self.assertIn("!(inputs.target == 'test' && inputs.tag == '' && inputs.tag_object == ''", jobs["reject"]["if"])
        self.assertEqual(jobs["reject"]["steps"][0]["run"], "exit 1")
        foundation = jobs["foundation"]
        self.assertEqual(foundation["needs"], "reject")
        self.assertEqual(foundation["if"], "${{ !cancelled() && needs.reject.result == 'skipped' && inputs.foundation }}")
        app = jobs["application"]
        self.assertEqual(app["needs"], ["reject", "foundation"])
        self.assertEqual(" ".join(app["if"].split()),
                         "${{ !cancelled() && needs.reject.result == 'skipped' && inputs.application && "
                         "((inputs.foundation && needs.foundation.result == 'success' && needs.foundation.outputs.ready == inputs.sha) || "
                         "(!inputs.foundation && needs.foundation.result == 'skipped')) }}")
        self.assertEqual(app["with"]["foundation_first"], "${{ inputs.foundation }}")
        for name in ("deploy-foundation", "terraform"):
            self.assertNotIn("concurrency", workflow(name))
            self.assertEqual(set(workflow(name)[True]), {"workflow_call"})
        self.assertNotIn("static", workflow("terraform")["jobs"])
        self.assertIn("terraform-static", workflow("ci")["jobs"]["release-artifact"]["needs"])

    def test_cumulative_scope(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        env = dict(PATH=str(tmp)+":"+os.environ["PATH"], HOME=str(tmp), GIT_CONFIG_NOSYSTEM="1")
        def git(*args):
            return subprocess.check_output(["git", *args], cwd=tmp, text=True, env=env).strip()
        git("init", "-q")
        def commit(path):
            file = tmp/path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(path)
            git("add", path)
            git("-c","user.name=fixture","-c","user.email=t@example.invalid","commit","-qm","fixture")
            return git("rev-parse","HEAD")
        original = commit("README.md")
        infra = commit("infra/terraform-stack/envs/foundation/demo.tf")
        app = commit("console-ui/component.js")
        gh = tmp/"gh"
        gh.write_text(r"""#!/bin/bash
set -eu
[[ $1 == api && $2 == --method && $3 == GET ]]
case "$4" in
  */deploy-product.yml/runs\?*) cat runs.json ;;
  */teardown.yml/runs\?*) cat teardown.json ;;
  */runs/7/jobs\?*) cat jobs.json ;;
  *) exit 20 ;;
esac
""")
        gh.chmod(0o700)
        def check(last, expected, before=infra, after=app, teardown=False, held=False, error=False):
            def write(name, data):
                (tmp/name).write_text(json.dumps(data))
            repo = dict(id=1464183820)
            run = dict(id=7,head_sha=last,head_branch="main",event="workflow_run",repository=repo,head_repository=repo,
                       path=".github/workflows/deploy-product.yml",status="completed",conclusion="success",
                       run_attempt=1,created_at="2026-12-01T10:00:00Z")
            write("runs.json",dict(total_count=int(bool(last)),workflow_runs=[run] if last else []))
            write("teardown.json",dict(total_count=int(teardown), workflow_runs=[dict(created_at="2026-12-01T11:00:00Z")] if teardown else []))
            job = dict(run_id=7,head_sha=last,run_attempt=1,conclusion="success",
                       name="candidate" if held else "infrastructure / application / TEST INSTALL (PLAN + APPLY, temporary .tflock)",
                       steps=[dict(name="Report verified result",conclusion="success")])
            write("jobs.json",dict(total_count=2 if error else 1,jobs=[job]))
            result = subprocess.run(["bash",str(ROOT/"scripts/delivery-scope.sh"),"delivery",before,after],
                                    cwd=tmp, env=env, capture_output=True, text=True)
            if error:
                self.assertNotEqual(result.returncode,0)
                self.assertEqual(result.stdout,"")
            else:
                self.assertEqual(result.returncode,0,result.stderr)
                self.assertEqual(result.stdout, "foundation=%s\napplication=%s\n" % expected)
        both = ("true","true")
        check(None,both)
        check(original,both)
        check(infra,("false","true"))
        check(infra,both,teardown=True)
        check(infra,both,held=True)
        check(infra,None,error=True)
        docs=commit("docs/info.md")
        check(None,("false","false"),app,docs)
        updated=commit("infra/terraform-stack/modules/network/vpc.tf")
        check(app,("true","false"),docs,updated)
        contract=commit("infra/terraform-stack/envs/foundation/contract.tf")
        check(updated,both,updated,contract)
