"""Synthetic read-only evidence for native TEST actions."""
import datetime as dt
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
import yaml
from native_workflow_fixture import writer_steps

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / "infra/terraform-stack/modules"
ACCOUNT = "650251690024"
REGION = "us-east-2"
DOMAIN = "test.acq-sim.cloudio.click"
SHA = "a" * 40


class Receipts(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.d = root / "direct-bundle"
        self.d.mkdir()
        self.env = dict(os.environ, CHECKPOINT_DISABLE="1", TF_WORKSPACE="default",
                        TF_VAR_receipts=str(self.d), TF_VAR_aws_account_id=ACCOUNT,
                        TF_VAR_aws_region=REGION, TF_VAR_revision=SHA, TF_VAR_base_domain=DOMAIN,
                        TF_VAR_dns_zone_id="ZTEST", TF_VAR_foundation_sha256="a"*64,
                        TF_VAR_operation="install", TF_VAR_run_id="77",
                        TF_VAR_event_path=str(self.d/"event"), TF_VAR_candidate="23:90:"+"b"*64)

    def write(self, path, data):
        (self.d/path).write_text(json.dumps(data))

    def verify(self, module, phase, rejection=None):
        result = subprocess.run(["terraform","plan","-input=false","-no-color"],cwd=BASE/module,
                                env=dict(self.env,TF_VAR_phase=phase),text=True,capture_output=True)
        if rejection:
            self.assertNotEqual(result.returncode,0)
            self.assertIn(rejection,result.stderr)
        else:
            self.assertEqual(result.returncode,0,result.stderr)

    def test_event_path_comes_from_runner_at_execution(self):
        # Job-level github.event_path was empty on the hosted runner. Exercise
        # the actual commands, not a successful TF_VAR_event_path fixture.
        workflow = dict(id=6, path=".github/workflows/ci.yml", state="active")
        repo = dict(id=1464183820)
        ci = dict(id=23, run_attempt=2, workflow_id=6, path=workflow["path"],
                  head_sha=SHA, head_branch="main", event="push", status="completed",
                  conclusion="success", repository=repo, head_repository=repo)
        self.write("../admission-main.json", dict(protected=True, commit=dict(sha=SHA)))
        self.write("ci-workflow.json", workflow)
        self.write("live-ci.json", dict(total_count=1, workflow_runs=[ci]))
        flags = [dict(name=g+" changed", conclusion="success") for g in ("Foundation","Application")]
        self.write("scope.json", dict(total_count=1, jobs=[dict(name="Delivery scope",
                   run_id=23, head_sha=SHA, conclusion="success", steps=flags)]))
        self.write("writers.json", dict(total_count=1, workflow_runs=[dict(id=77)]))
        self.write("../admission-environment.json", dict(id=8))
        self.write("environment", dict(id=8))
        env = dict(self.env, RUNNER_TEMP=str(self.d.parent), TF_VAR_event_path="",
                   GITHUB_EVENT_PATH=str(self.d/"runner event.json"), TF_VAR_trusted="true",
                   TF_VAR_workflow_ref="pazfernando/acquiring-simulator/.github/workflows/deploy-product.yml@refs/heads/main")
        for event, payload, selected in [
            ("workflow_run", dict(workflow_run=ci), "true"),
            ("workflow_dispatch", dict(inputs=dict(ci_run="23", ci_attempt="2")), "true"),
        ]:
            env["TF_VAR_event"] = event
            self.write("runner event.json", payload)
            self.write("../admission-run.json", dict(event=event, head_sha=SHA,
                       created_at=dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")))
            for action, module in [("release","selection"), ("authority","continuity")]:
                doc = yaml.safe_load((ROOT/".github/actions"/action/"action.yml").read_text())
                steps = [s for s in doc["runs"]["steps"] if any(
                    f"/modules/{module} {cmd} " in s.get("run","") for cmd in ("apply","plan"))]
                self.assertEqual(len(steps), 2)
                for step in steps:
                    with self.subTest(event=event, step=step["name"]):
                        cmd = ["bash","-euo","pipefail","-c",step["run"]]
                        current = dict(env, TF_VAR_phase=step["env"].get("TF_VAR_phase",""))
                        self.assertEqual(subprocess.run(cmd, cwd=ROOT, env=current).returncode, 0)
                        missing = dict(current, GITHUB_EVENT_PATH=str(self.d/"missing"))
                        self.assertNotEqual(subprocess.run(cmd, cwd=ROOT, env=missing).returncode, 0)
            state = json.loads((self.d/"selection-scope.local").read_text())
            self.assertIn("selected="+selected, state["outputs"]["fields"]["value"].splitlines())

    def test_writer_replay(self):
        now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.write("../admission-run.json", dict(created_at=now, head_sha=SHA, event="workflow_run"))
        self.write("event",dict(workflow_run=dict(head_sha=SHA,id=23,run_attempt=2)))
        self.write("environment",dict(id=8))
        self.write("../admission-environment.json",dict(id=8))
        self.write("writers.json",dict(total_count=1,workflow_runs=[dict(id=77)]))
        self.verify("continuity","check")
        prior = dict(id=22,run_attempt=1,status="completed",conclusion="success")
        self.write("writers.json",dict(total_count=2,workflow_runs=[dict(id=77),prior]))
        self.write("jobs-0",dict(total_count=1,jobs=[dict(name="candidate",conclusion="success")]))
        self.write("approvals-0",[])
        self.verify("continuity","check")
        self.write("approvals-0",[dict(state="approved")])
        self.verify("continuity","check","Earlier writer")
        self.write("approvals-0",[])
        self.write("../admission-environment.json",dict(id=9))
        self.verify("continuity","check","approved Environment")
        self.env["TF_VAR_run_id"]="88"
        self.verify("continuity","list","Concurrent")

    def test_manual_history_before_approval_and_in_writer(self):
        def load(path):
            return yaml.safe_load((ROOT/".github"/path).read_text())

        action = "./.github/actions/prior-writers"
        steps = load("workflows/deploy-product.yml")["jobs"]["candidate"]["steps"]
        call, = [s for s in steps if s.get("uses") == action]
        self.assertNotIn("continue-on-error", call)
        self.assertNotIn("if", call)
        self.assertEqual(call["with"]["candidate"], "${{ steps.ci.outputs.candidate }}")
        self.assertEqual(call["with"]["phase"], "${{ github.event_name == 'workflow_dispatch' && "
                         "steps.ci.outputs.application == 'true' && 'preflight' || 'skip' }}")
        self.assertLess(next(i for i,s in enumerate(steps) if s.get("id") == "ci"), steps.index(call))
        authority = load("actions/authority/action.yml")["runs"]["steps"]
        writer, = [s for s in authority if s.get("uses") == action]
        self.assertEqual(writer["with"]["phase"], "writer")
        self.assertEqual(writer["if"], "env.OPERATION == 'install'")
        self.assertEqual(authority[authority.index(writer)-1]["env"]["TF_VAR_phase"], "list")
        self.assertEqual(authority[authority.index(writer)+1]["env"]["TF_VAR_phase"], "check")
        shared = load("actions/prior-writers/action.yml")["runs"]["steps"]
        self.assertEqual(shared[-1]["env"]["TF_VAR_phase"], "preflight")
        for i in range(4):
            pair = [s for s in shared if s.get("env",{}).get("PREVIOUS") ==
                    "${{ steps.history.outputs.other"+str(i)+" }}"]
            self.assertEqual(len(pair), 2)
            for step, endpoint in zip(pair, ["approvals", "jobs?filter=all&per_page=100"]):
                self.assertIn("/$PREVIOUS/"+endpoint+'"', step["run"])
                self.assertEqual(step["if"], f"env.OPERATION == 'install' && steps.history.outputs.other{i} != ''")
                self.assertNotIn("continue-on-error", step)

    def test_unstarted_manual_resume(self):
        now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        run = dict(created_at=now, head_sha=SHA, event="workflow_dispatch", workflow_id=6)
        self.write("../admission-run.json", run)
        self.write("event", dict(inputs=dict(ci_run="23", ci_attempt="1")))
        repo = dict(id=1464183820)
        prior = dict(id=22, run_attempt=1, status="completed", conclusion="cancelled",
                     head_sha=SHA, head_branch="main", path=".github/workflows/deploy-product.yml",
                     workflow_id=6, event="workflow_run", repository=repo, head_repository=repo)
        writers = dict(total_count=2, workflow_runs=[dict(id=77), prior])
        self.write("writers.json", writers)
        self.write("approvals-0", [])
        def job(i, name, result, runner=None):
            return dict(id=i, run_id=22, run_attempt=1, status="completed", head_sha=SHA,
                        name=name, conclusion=result, runner_id=runner,
                        runner_name=None if runner is None else ("host" if runner else ""),
                        steps=[dict(name="Read")] if runner else [])

        # Github may return an unexpanded name for a downstream job.
        foundation = "infrastructure / foundation / TEST Foundation / "
        jobs = [
            job(1, "candidate", "success", 7),
            job(2, "infrastructure / foundation / admission / check", "success", 8),
            job(3, "infrastructure / reject", "skipped"),
            job(4, foundation+"CHECK LOGGING + DEPLOY IF CONFIGURED / "+SHA, "cancelled", 0),
            job(5, foundation+"CREATE SHARED API GATEWAY LOG ROLE IN us-east-2 + DEPLOY / ${{ github.sha }}", "cancelled"),
            job(6, "infrastructure / application", "skipped"),
        ]
        def history(rows, count=None):
            self.write("jobs-0", dict(total_count=len(rows) if count is None else count, jobs=rows))

        history(jobs)
        self.verify("continuity", "list")
        self.verify("continuity", "preflight")
        self.verify("continuity", "check", "approved Environment")
        self.write("environment", dict(id=8))
        self.write("../admission-environment.json", dict(id=8))
        self.verify("continuity", "check")
        deny = "Earlier writer"
        for reviews in ([dict(state="approved")], [dict(state="rejected")], {}, None):
            self.write("approvals-0", reviews)
            self.verify("continuity", "preflight", deny)
            self.verify("continuity", "check", deny)
        (self.d/"approvals-0").unlink()
        self.verify("continuity", "check", deny)
        self.write("approvals-0", [])
        history(jobs, 7)
        self.verify("continuity", "check", deny)
        for change in [dict(runner_id=17), dict(runner_name="host"), dict(steps=[dict(name="Apply")]),
                       dict(steps=None), dict(steps={}), dict(run_id=88), dict(run_attempt=2),
                       dict(status="queued"), dict(head_sha="f"*40), dict(id=1), dict(name="unknown"),
                       dict(conclusion="failure"), dict(conclusion="success")]:
            with self.subTest(change=change):
                history(jobs[:3]+[dict(jobs[3], **change)]+jobs[4:])
                self.verify("continuity", "check", deny)
        for missing in ("runner_name", "runner_id", "steps"):
            history(jobs[:3]+[{k:v for k,v in jobs[3].items() if k != missing}]+jobs[4:])
            self.verify("continuity", "check", deny)

        # Application-only cancellation: bind the writer to the exact candidate.
        name = ("infrastructure / application / TEST INSTALL (PLAN + APPLY, temporary .tflock) / "
                + SHA + " / CI attempt 1 / " + self.env["TF_VAR_candidate"])
        app = job(9, name, "cancelled", 0)
        before = [jobs[0], jobs[2], job(7, "infrastructure / foundation", "skipped"),
                  job(8, "infrastructure / application / admission", "success", 9)]
        history(before+[app])
        self.verify("continuity", "preflight")
        history(before+[dict(app, name=name+"0")])
        self.verify("continuity", "check", deny)
        history(before+[dict(app, runner_id=2, runner_name="host")])
        self.verify("continuity", "check", deny)
        history(jobs)
        for change in [dict(run_attempt=2), dict(head_sha="f"*40), dict(head_branch="other"),
                       dict(workflow_id=7), dict(head_repository=dict(id=1)), dict(status="in_progress")]:
            self.write("writers.json", dict(total_count=2, workflow_runs=[dict(id=77),dict(prior, **change)]))
            self.verify("continuity", "list", "Concurrent")
        self.write("writers.json", writers)
        self.write("../admission-run.json", dict(run, event="workflow_run"))
        self.write("event", dict(workflow_run=dict(head_sha=SHA, id=23, run_attempt=1)))
        self.verify("continuity", "list", "Concurrent")

    def test_realm_task(self):
        kc="acq-sim-test-keycloak"
        ecs=f"arn:aws:ecs:{REGION}:{ACCOUNT}"
        task_id=f"{ecs}:task/{kc}/abc"
        definition=f"{ecs}:task-definition/{kc}:2"
        cluster=f"{ecs}:cluster/{kc}"
        tables={k:"acq-sim-test-"+k.replace("_","-") for k in
                ("journal","events","issuer_truth","registry","connections","assertion_replay")}
        arns={k:f"arn:aws:dynamodb:{REGION}:{ACCOUNT}:table/{v}" for k,v in tables.items()}
        stream=arns["events"]+"/stream/fixture"
        contract=dict(version=1,account=ACCOUNT,region=REGION,digest="a"*64,zone="ZTEST",distribution="ABC",ready="ok",
                      issuer=f"https://auth.{DOMAIN}/realms/acq-test",bucket=f"acq-sim-test-console-{ACCOUNT}-{REGION}",
                      guardrail=f"arn:aws:iam::{ACCOUNT}:policy/acq-sim-test-runtime-guardrail",task=definition,
                      certificate=f"arn:aws:acm:{REGION}:{ACCOUNT}:certificate/abc",
                      viewer=f"arn:aws:acm:us-east-1:{ACCOUNT}:certificate/def",
                      data=dict(table_names=tables,table_arns=arns,event_stream_arn=stream))
        for ext in ["json","baseline"]:
            self.write("contract."+ext,dict(Parameter=dict(Type="String",Value=json.dumps(contract))))
            self.write("origin."+ext,dict(Parameter=dict(Type="SecureString",Value="x"*48)))
        self.write("gateway.json",dict(cloudwatchRoleArn=f"arn:aws:iam::{ACCOUNT}:role/test"))
        self.write("tasks.json",dict(taskArns=[task_id]))
        self.verify("foundation-check","read")
        for k,v in tables.items():
            self.write("table-"+k,dict(Table=dict(TableName=v,TableStatus="ACTIVE",LatestStreamArn=stream,
                                                  StreamSpecification=dict(StreamEnabled=True))))
        for name,key in [("regional","certificate"),("viewer","viewer")]:
            self.write(name+".json",dict(Certificate=dict(Status="ISSUED",CertificateArn=contract[key],
                                                          DomainName="*."+DOMAIN,KeyAlgorithm="RSA_2048")))
        self.write("version.json",dict(Status="Enabled"))
        self.write("blocks.json",dict(PublicAccessBlockConfiguration=dict(BlockPublicAcls=True,IgnorePublicAcls=True,
                                                                          BlockPublicPolicy=True,RestrictPublicBuckets=True)))
        self.write("encryption.json",dict(ServerSideEncryptionConfiguration=dict(
            Rules=[dict(ApplyServerSideEncryptionByDefault=dict(SSEAlgorithm="AES256"))])))
        self.write("cf.json",dict(Distribution=dict(Status="Deployed",DistributionConfig=dict(
            Enabled=True,Aliases=dict(Items=["console."+DOMAIN])))))
        deploy=dict(status="PRIMARY",rolloutState="COMPLETED",taskDefinition=definition,runningCount=1)
        service=dict(clusterArn=cluster,serviceName=kc,status="ACTIVE",runningCount=1,desiredCount=1,pendingCount=0,
                     taskDefinition=definition,deployments=[deploy])
        self.write("service.json",dict(failures=[],services=[service]))
        pin=json.loads((ROOT/"infra/terraform/test-diagnostic/supply.json").read_text())["keycloak"]["linux_amd64"]
        image=dict(imageDigest=pin,image="quay.io/keycloak/keycloak@"+pin)
        server=dict(name="keycloak",lastStatus="RUNNING",**image)
        init=dict(name="realm-import",lastStatus="STOPPED",exitCode=0,**image)
        for containers,reason in [([init,server],None),([server,dict(init,exitCode=1)],"Realm initialization"),
                                  ([server],"Realm initialization"),([dict(server,imageDigest="other"),init],"Realm initialization")]:
            task=dict(taskArn=task_id,clusterArn=cluster,group="service:"+kc,taskDefinitionArn=definition,
                      lastStatus="RUNNING",desiredStatus="RUNNING",containers=containers)
            self.write("task.json",dict(failures=[],tasks=[task]))
            self.verify("foundation-check","verify",reason)

    def test_writer_order(self):
        for filename,job in [("deploy-foundation","foundation"),("deploy-foundation","setup"),
                             ("terraform","plan"),("teardown","remove")]:
            workflow=yaml.safe_load((ROOT/".github/workflows"/(filename+".yml")).read_text())
            writer=workflow["jobs"][job]
            self.assertEqual(writer["environment"],"test")
            steps=writer_steps(writer["steps"])
            def indices(pattern):
                return [i for i,s in enumerate(steps) if pattern in s.get("run",s.get("uses",""))]
            plan,=indices("terraform plan -refresh") or indices("terraform plan -destroy")
            apply,=indices("terraform apply -json")
            seal,=indices("sha256sum --check")
            first,last=indices("actions/authority")
            login,=indices("aws-actions/configure")
            a,b,c=indices("actions/snapshot")
            self.assertTrue(first<login<a<plan<b<last<seal<apply<c)
            self.assertIn('"$RUNNER_TEMP/direct-bundle/review.tfplan"',steps[apply]["run"])
            self.assertNotIn("GH_TOKEN",steps[apply]["env"])
            for i in (first,last,a,b,c,plan,seal,apply):
                self.assertNotIn("continue-on-error",steps[i])
                if i!=apply or job!="remove":
                    self.assertNotIn("if",steps[i])
            if job=="plan":
                self.assertTrue(apply<indices("actions/smoke")[0]<indices("actions/serving")[-1])
            self.assertFalse(indices("scripts/"))

if __name__=="__main__":
    unittest.main()
