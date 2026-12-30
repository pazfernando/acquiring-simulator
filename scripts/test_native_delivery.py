"""Offline TEST delivery: exercise real CLI steps and HCL, never a cloud backend."""
import base64
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import re
import shutil
import subprocess as sp
import tempfile
import unittest
from zipfile import ZipFile, ZipInfo

import yaml

ROOT = Path(__file__).resolve().parents[1]
ACTIONS = ROOT / ".github/actions"
MODULES = ROOT / "infra/terraform-stack/modules"
SHA = "a" * 40
REPO = "pazfernando/acquiring-simulator"
ACCOUNT = "650251690024"
KEY = "env/test/terraform.tfstate-application"


def archive(files):
    buf = BytesIO()
    with ZipFile(buf, "w") as z:
        for path, content in sorted(files.items()):
            member = ZipInfo(path)
            member.external_attr = 0o100644 << 16
            z.writestr(member, content)
    return buf.getvalue()


def body(value):
    return json.dumps(value).encode()


def digest(b):
    return sha256(b).hexdigest()


class NativeDelivery(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.work = self.tmp / "direct-bundle"
        self.work.mkdir()
        self.addCleanup(self.writable)
        self.env = dict(os.environ, RUNNER_TEMP=str(self.tmp), GITHUB_SHA=SHA,
                        GITHUB_REPOSITORY=REPO, GITHUB_EVENT_PATH=str(self.tmp / "event"),
                        GITHUB_OUTPUT=str(self.tmp / "out"), CHECKPOINT_DISABLE="1", TF_WORKSPACE="default")
        values = dict(receipts=str(self.work), event_path=self.env["GITHUB_EVENT_PATH"], environment="test",
                      revision=SHA, checkout=SHA, operation="install", delivery_group="application",
                      aws_account_id=ACCOUNT, aws_region="us-east-2", base_domain="test.acq-sim.cloudio.click",
                      aws_role_arn=f"arn:aws:iam::{ACCOUNT}:role/github-oidc",
                      dns_zone_id="Z04859459S1V8RXNLR90", state_key=KEY, state_region="us-east-1",
                      state_bucket_arn=f"arn:aws:s3:::acq-sim-tfstate-{ACCOUNT}-us-east-1-an",
                      event="workflow_run", workflow_ref=REPO+"/.github/workflows/deploy-product.yml@refs/heads/main")
        self.env.update({"TF_VAR_"+key: value for key, value in values.items()})

    def writable(self):
        for p in self.work.rglob("*"):
            if p.is_dir():
                p.chmod(0o700)

    def write(self, name, value):
        (self.work / name).write_bytes(body(value) if not isinstance(value, bytes) else value)

    def check(self, module, phase, reason=None, **args):
        env = dict(self.env, TF_VAR_phase=phase)
        env.update({"TF_VAR_"+key: value for key, value in args.items()})
        run = sp.run(["terraform", "plan", "-input=false", "-no-color"], env=env, cwd=MODULES/module,
                     capture_output=True, text=True)
        if reason:
            self.assertNotEqual(run.returncode, 0)
            self.assertIn(reason, run.stderr)
        else:
            self.assertEqual(run.returncode, 0, run.stderr)

    def release(self, attempt="1", damage=False, manual=False, mixed=False, app=True, ci_attempt=2, asset_fault=None, source_change=None):
        package = {}
        files = {}
        ui = {str(p.relative_to(ROOT/"console-ui")): p.read_bytes() for p in (ROOT/"console-ui").rglob("*") if p.is_file()}
        if asset_fault=="changed":
            ui["index.html"]+=b"tampered"
        elif asset_fault=="missing":
            del ui["styles.css"]
        elif asset_fault=="extra":
            ui["unexpected"]=b"x"
        handlers = ["Console", "WsConnectAuthorizer", "WsNotifier", "TestAcl", "TestProcessor", "TestNetwork", "TestIssuer"]
        java = {"com/acquiring/simulator/adapter/aws/"+h+"Handler.class": b"x" for h in handlers}
        for kind, members in [("lambda", java), ("console", ui)]:
            payload = archive(members)
            name = kind+".zip"
            path = kind+"/"+name
            meta = dict(kind=kind, artifact=name, sha256=digest(payload),
                        sha256_b64=base64.b64encode(sha256(payload).digest()).decode())
            if kind == "console":
                meta["static_files"] = sorted(ui)
            mp = kind+"/artifact-manifest.json"
            files[mp] = body(meta)
            files[path] = payload
            package[kind] = dict(path=path, manifest_path=mp, manifest_sha256=digest(files[mp]), sha256=digest(payload))
        manifest = body(dict(source_commit=SHA, source_ref="refs/heads/main", repository=REPO, workflow_run_id="23",
                             workflow_run_attempt=attempt, workflow_ref=REPO+"/.github/workflows/ci.yml@refs/heads/main",
                             packages=package))
        files["release-manifest.json"] = manifest
        upload = archive(files)
        wf = dict(id=6, path=".github/workflows/ci.yml", state="active")
        origin = dict(id=1464183820)
        green = dict(status="completed", conclusion="success")
        ci = dict(id=23, workflow_id=6, path=wf["path"], event="push", head_sha=SHA, head_branch="main",
                  repository=origin, head_repository=origin, run_attempt=2, **green)
        artifact = dict(id=90, name="bundle-"+SHA+"-23", expired=False, expires_at="2099-01-01T00:00:00Z",
                        created_at="2026-01-01T01:00:01Z", digest="sha256:"+digest(upload), size_in_bytes=len(upload),
                        workflow_run=dict(id=23, head_sha=SHA, head_branch="main", repository_id=1464183820,
                                          head_repository_id=1464183820))
        job = dict(id=32, name="Build release artifact (main only)", run_id=23, run_attempt=1, head_sha=SHA, **green,
                   steps=[dict(name="Store complete release bundle", started_at="2026-01-01T01:00:00Z",
                               completed_at="2026-01-01T01:00:02Z", **green), dict(name="Verify stored release bundle", **green)])
        retry = dict(job, id=33, run_attempt=2, steps=[dict(job["steps"][0], conclusion="skipped")])
        flag = dict(name="Delivery scope", head_sha=SHA, run_id=23, **green,
                    steps=[dict(name="Application changed", conclusion="success" if app else "skipped"),
                           dict(name="Foundation changed", conclusion="success" if mixed else "skipped")])
        self.write("../event", dict(inputs=dict(ci_run="23", ci_attempt="2")) if manual else dict(workflow_run=dict(ci,run_attempt=ci_attempt) | (source_change or {})))
        if manual:
            self.env["TF_VAR_event"] = "workflow_dispatch"
        responses = {"branches/main":dict(protected=True,commit=dict(sha=SHA)), "actions/workflows/ci.yml":wf,
                     "actions/workflows/ci.yml/runs?branch=main&event=push&head_sha="+SHA:dict(total_count=1,workflow_runs=[ci]),
                     "actions/runs/23":ci,"actions/runs/23/jobs?filter=latest&per_page=100":dict(total_count=1,jobs=[flag]),
                     "actions/runs/23/jobs?filter=all&per_page=100":[dict(total_count=2,jobs=[job,retry])],
                     "actions/runs/23/artifacts?name="+artifact["name"]:dict(total_count=1,artifacts=[artifact]),
                     "actions/artifacts/90":artifact}
        for url, response in responses.items():
            self.write("../"+digest(url.encode()),response)
        self.write("../zip", upload+b"x" if damage else upload)
        gh = self.tmp/"gh"
        gh.write_text("""#!/usr/bin/python3
import sys,os,pathlib,hashlib
assert sys.argv[1:4]==['api','--method','GET']
url=sys.argv[4].split('/',3)[3]
name='zip' if url=='actions/artifacts/90/zip' else hashlib.sha256(url.encode()).hexdigest()
sys.stdout.buffer.write((pathlib.Path(os.environ['RUNNER_TEMP'])/name).read_bytes())
""")
        gh.chmod(0o700)
        self.env["PATH"] = str(self.tmp)+":"+self.env["PATH"]
        action = yaml.safe_load((ACTIONS/"release/action.yml").read_text())
        outputs = {}
        for s in action["runs"]["steps"]:
            cond = s.get("if","")
            if cond:
                self.assertIn(cond, ["steps.scope.outputs.selected == 'true'", "steps.scope.outputs.selected == 'false'",
                                     "steps.scope.outputs.selected == 'true' && env.OPERATION == 'install'"])
                if outputs["scope.selected"] != cond.split("'")[1]:
                    continue
            env = self.env.copy()
            for k,v in s.get("env",{}).items():
                if "steps." in v:
                    ref = re.search(r"steps\.(\w+)\.outputs\.(\w+)",v)
                    env[k] = outputs[ref[1]+"."+ref[2]]
                elif k=="TF_VAR_receipts":
                    env[k]=str(self.work)
                elif k=="TF_VAR_trusted":
                    env[k]="true"
                elif k!="GH_TOKEN":
                    env[k]=v
            output = Path(env["GITHUB_OUTPUT"])
            output.write_text("")
            result = sp.run(["bash","-euo","pipefail","-c",s["run"]],env=env,cwd=ROOT,capture_output=True)
            if result.returncode:
                log = max(self.work.glob("*.log"),key=lambda p:p.stat().st_mtime_ns)
                return s["name"],log.read_text()[-1400:]
            for line in output.read_text().splitlines():
                key,val=line.split("=",1)
                outputs[s["id"]+"."+key]=val
        self.assertEqual(outputs["scope.foundation"], str(mixed).lower())
        self.assertEqual(outputs["scope.application"], str(app).lower())
        self.assertEqual(outputs.get("release.candidate"), None if not app else "23:90:"+digest(manifest))
        return None

    def test_original_producer(self):
        self.assertIsNone(self.release())

    def test_resume_mixed(self):
        self.assertIsNone(self.release(mixed=True,manual=True))

    def test_mixed_verifies_same_bundle_before_foundation(self):
        self.env["GITHUB_STEP_SUMMARY"]=str(self.tmp/"summary")
        self.assertIsNone(self.release(mixed=True))

    def test_non_application_holds(self):
        self.env["GITHUB_STEP_SUMMARY"]=str(self.tmp/"summary")
        for foundation in (False,True):
            self.assertIsNone(self.release(app=False,mixed=foundation))

    def test_stale_attempt_and_invalid_event(self):
        self.assertEqual(self.release(ci_attempt=3)[0],"Verify selection")
        for mutation in (dict(conclusion="failure"),dict(event="pull_request"),dict(head_repository=dict(id=1)),
                         dict(path=".github/workflows/deploy-foundation.yml"),dict(head_branch="other"),dict(run_attempt=0)):
            with self.subTest(mutation=mutation):
                self.assertEqual(self.release(source_change=mutation)[0],"Verify selection")

    def test_console_bytes_changed(self):
        self.assertEqual(self.release(asset_fault="changed")[0],"Compare all console files")

    def test_console_entry_missing(self):
        self.assertEqual(self.release(asset_fault="missing")[0],"Verify archive bundle")

    def test_console_entry_extra(self):
        self.assertEqual(self.release(asset_fault="extra")[0],"Verify archive bundle")

    def test_retry_did_not_upload(self):
        self.assertEqual(self.release(attempt="2")[0],"Verify archive bundle")

    def test_damage_before_extraction(self):
        self.assertEqual(self.release(damage=True)[0],"Verify archive download")
        self.assertFalse((self.work/"bundle").exists())

    def test_state_and_plan(self):
        state=dict(version=4,lineage="12345678-abcd-1234-abcd-000000000001",serial=1,resources=[])
        meta=dict(ETag='"abc"',VersionId="v1",ContentLength=len(body(state)),ServerSideEncryption="AES256")
        row=dict(Key=KEY,VersionId="v1",ETag='"abc"',IsLatest=True,Size=len(body(state)))
        self.write("versioning.json",dict(Status="Enabled"))
        self.write("head.json",meta)
        for phase in ["before","current","after"]:
            self.write(phase+".raw",state)
            self.write(phase+".raw.size",len(body(state)))
            self.write(phase+".raw.meta",meta)
            self.write(phase+".raw.history",dict(Versions=[row]))
            self.check("transition",phase)
        self.write("before.raw.history",dict(Versions=[row,dict(row,Key=KEY+".tflock")]))
        self.check("transition","before","version history")
        self.write("before.raw.history",dict(Versions=[row]))
        self.write("plan.size",100)
        change=dict(mode="managed",address="aws_kms_key.issuer",change=dict(actions=["create"]))
        plan=dict(complete=True,errored=False,resource_changes=[change])
        self.write("plan.json",plan)
        self.check("transition","plan")
        self.check("transition","after","Post-apply")
        for patch in [dict(change=dict(actions=["delete"])),dict(address="aws_s3_bucket.foreign"),
                      dict(change=dict(actions=["delete","create"])),dict(previous_address="other")]:
            self.write("plan.json",dict(plan,resource_changes=[dict(change,**patch)]))
            self.check("transition","plan","Incomplete")

if __name__ == "__main__":
    unittest.main()
