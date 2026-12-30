"""Synthetic read-only evidence for native TEST actions."""
import datetime as dt
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
import yaml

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
        for filename,job in [("deploy-foundation","foundation"),("terraform","plan"),("teardown","remove")]:
            workflow=yaml.safe_load((ROOT/".github/workflows"/(filename+".yml")).read_text())
            writer=workflow["jobs"][job]
            self.assertEqual(writer["environment"],"test")
            steps=writer["steps"]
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
