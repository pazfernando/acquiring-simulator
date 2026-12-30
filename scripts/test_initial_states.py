"""First approved TEST install: real local Terraform, synthetic S3 only."""
import json
import os
from pathlib import Path
import shlex
import subprocess
import tempfile
import unittest

import yaml
from native_workflow_fixture import writer_steps

ROOT = Path(__file__).resolve().parents[1]
ACTIONS = ROOT / ".github/actions"
BASE = "env/test/terraform.tfstate"
ACCOUNT = "650251690024"
BUCKET = f"acq-sim-tfstate-{ACCOUNT}-us-east-1-an"
GROUPS = ("foundation", "application")


def action(name):
    return yaml.safe_load((ACTIONS/name/"action.yml").read_text())


class InitialStates(unittest.TestCase):
    def test_entry(self):
        backend = action("backend")
        self.assertEqual(backend["inputs"]["initial_foundation"]["default"], "no")
        steps = backend["runs"]["steps"]
        init, = [s for s in steps if s.get("uses") == "./.github/actions/initial-states"]
        self.assertEqual(init["if"], "inputs.initial_foundation == 'yes' && env.OPERATION == 'foundation' && env.DELIVERY_GROUP == 'foundation'")
        self.assertIn("head-object", steps[steps.index(init)+1]["run"])
        self.assertIn("backend_receipts=", steps[-1]["run"])
        self.assertNotIn("initial_storage_check", steps[-1]["run"])
        writers = []
        for file in (ROOT/".github/workflows").glob("*.yml"):
            for name, job in yaml.safe_load(file.read_text())["jobs"].items():
                entries = [s for s in writer_steps(job.get("steps", [])) if s.get("uses") == "./.github/actions/backend"]
                if not entries:
                    continue
                flags = [s.get("with", {}).get("initial_foundation", "no") for s in entries]
                if file.stem == "deploy-foundation":
                    self.assertEqual(flags, ["yes","no","no"])
                    self.assertEqual(job["environment"], "test")
                    writers.append(name)
                    self.assertEqual(job["needs"], "admission" if name == "foundation" else ["admission", "foundation"])
                else:
                    self.assertEqual(flags, ["no"]*len(entries))
        self.assertCountEqual(writers, ["foundation", "setup"])

    def fixture(self, fault):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.work = self.base/"direct-bundle"
        self.work.mkdir()
        self.put = {}
        self.fault = fault
        self.env = dict(PATH=os.environ["PATH"], HOME=str(self.base), CHECKPOINT_DISABLE="1",
                        RUNNER_TEMP=str(self.base), GITHUB_OUTPUT=str(self.base/"out"),
                        GITHUB_STEP_SUMMARY=str(self.base/"summary"), AWS_ACCOUNT_ID=ACCOUNT,
                        TF_STATE_BUCKET=BUCKET, TF_STATE_REGION="us-east-1", TF_WORKSPACE="default",
                        TF_VAR_environment="test", TF_VAR_aws_account_id=ACCOUNT, TF_VAR_aws_region="us-east-2",
                        TF_VAR_aws_role_arn=f"arn:aws:iam::{ACCOUNT}:role/github-oidc",
                        TF_VAR_state_bucket_arn="arn:aws:s3:::"+BUCKET, TF_VAR_state_region="us-east-1",
                        TF_VAR_base_domain="test.acq-sim.cloudio.click", TF_VAR_dns_zone_id="Z04859459S1V8RXNLR90",
                        TF_VAR_state_key=BASE+"-foundation", TF_VAR_delivery_group="foundation",
                        TF_VAR_operation="teardown" if fault=="destroy" else "foundation")
        self.write("caller.json", dict(Account=ACCOUNT, Arn=f"arn:aws:sts::{ACCOUNT}:assumed-role/github-oidc/terraform-test-plan"))
        self.write("gateway.json", dict(cloudwatchRoleArn=f"arn:aws:iam::{ACCOUNT}:role/acq-sim-test-apigateway-logs"))
        self.write("zone.json", dict(id="/hostedzone/"+self.env["TF_VAR_dns_zone_id"],private=False,name=self.env["TF_VAR_base_domain"]))
        self.write("location.json",dict(LocationConstraint=None))
        self.write("versioning.json",dict(Status="Suspended" if fault=="versioning" else "Enabled"))
        self.write("enc.json",dict(ServerSideEncryptionConfiguration=dict(Rules=[
            dict(ApplyServerSideEncryptionByDefault=dict(SSEAlgorithm="aws:kms" if fault=="kms" else "AES256"))])))
        self.write("own.json",dict(OwnershipControls=dict(Rules=[dict(ObjectOwnership="BucketOwnerEnforced")])))
        self.write("pab.json",dict(PublicAccessBlockConfiguration=dict(
            BlockPublicAcls=True,IgnorePublicAcls=True,BlockPublicPolicy=True,RestrictPublicBuckets=True)))

    def write(self, name, value):
        (self.work/name).write_text(json.dumps(value))

    def s3(self, cmd):
        # Never invoke an AWS client. Consume the actual command arguments.
        args = shlex.split(cmd.replace("$RUNNER_TEMP",str(self.base)))
        self.assertEqual(args[:2],["aws","s3api"])
        opt = lambda key: args[args.index(key)+1]
        for key,value in [("--bucket","$TF_STATE_BUCKET"),("--expected-bucket-owner","$AWS_ACCOUNT_ID"),("--region","$TF_STATE_REGION")]:
            self.assertEqual(opt(key),value)
        dest = Path(opt(">"))
        self.assertEqual(dest.parent,self.work)
        fault = self.fault
        if args[2]=="list-object-versions":
            self.assertIn("--no-paginate",args)
            k = opt("--prefix")
            probe = k!=BASE
            result = dict(Name=BUCKET,Prefix=k,IsTruncated=False,MaxKeys=int(opt("--max-keys")) if probe else 1000)
            row = dict(Key=k,VersionId="v1" if probe else "null",ETag='"old"',IsLatest=True,Size=60)
            if probe:
                self.assertIn(k,[BASE+"-"+g for g in GROUPS])
                if fault=="existing" or (fault=="partial" and k.endswith("-application")):
                    result.update(Versions=[row],IsTruncated=True,NextKeyMarker=k)
                if fault=="marker":
                    result["DeleteMarkers"]=[row]
                if fault=="truncated":
                    result["IsTruncated"]=True
                if fault=="foreign":
                    result["Name"]="other"
            elif fault!="clean":
                result["Versions"]=[row]
                if fault=="lock":
                    result["Versions"].append(dict(row,Key=BASE+".tflock"))
                if fault=="deleted":
                    result["DeleteMarkers"]=[dict(row,Key=BASE+"-application")]
                if fault=="history":
                    result["IsTruncated"]=True
            self.write(dest.name,result)
            return True
        k = opt("--key")
        if k==BASE:
            self.assertEqual(args[2],"get-object")
            self.write(Path(args[args.index(">")-1]).name,dict(version=4,lineage="legacy",resources=[
                dict(mode="managed",instances=[{}])] if fault=="managed" else []))
            self.write(dest.name,dict(ETag='"old"',ContentLength=60,ServerSideEncryption="AES256"))
            return True
        self.assertIn(k,[BASE+"-"+g for g in GROUPS])
        meta=dict(VersionId="v2",ETag='"new"',ServerSideEncryption="AES256")
        if args[2]=="put-object":
            self.assertEqual(opt("--if-none-match"),"*")
            self.assertEqual(opt("--server-side-encryption"),"AES256")
            self.assertNotIn(k,self.put)
            if fault=="race":
                return False
            self.put[k]=Path(opt("--body")).read_bytes()
        else:
            self.assertEqual(args[2],"get-object")
            Path(args[args.index(">")-1]).write_bytes(self.put[k]+(b"!" if fault=="corrupt" else b""))
            if fault=="changed":
                meta["VersionId"]="other"
        self.write(dest.name,meta)
        return True

    def execute(self, fault):
        self.fixture(fault)
        outputs={}
        for step in action("initial-states")["runs"]["steps"]:
            self.assertNotIn("continue-on-error",step)
            if "if" in step:
                tests=step["if"].split(" && ")
                self.assertEqual(tests[0],"steps.probe.outputs.fresh == 'true'")
                if outputs["probe.fresh"]!="true":
                    continue
                if len(tests)>1:
                    self.assertEqual(tests[1:],["steps.history.outputs.legacy == 'true'"])
                    if outputs["history.legacy"]!="true":
                        continue
            cmd=step["run"]
            if cmd.startswith("aws "):
                if not self.s3(cmd):
                    return False
                continue
            self.assertTrue(cmd.startswith(("terraform -chdir=infra/terraform-stack/modules/", "echo ")))
            env={k:v.replace("${{ runner.temp }}",str(self.base)) for k,v in step.get("env",{}).items()}
            out=Path(self.env["GITHUB_OUTPUT"])
            out.write_text("")
            result=subprocess.run(["bash","-eo","pipefail","-c",cmd],env=self.env|env,cwd=ROOT,capture_output=True,timeout=25)
            if result.returncode:
                return False
            for line in out.read_text().splitlines():
                key,value=line.split("=",1)
                outputs[step["id"]+"."+key]=value
        return True

    def test_creation_and_update(self):
        for case in ("clean","legacy","existing"):
            with self.subTest(case=case):
                self.assertTrue(self.execute(case))
                if case=="existing":
                    self.assertEqual(self.put,{})
                else:
                    states=[json.loads(self.put[BASE+"-"+g]) for g in GROUPS]
                    self.assertEqual(len({s["lineage"] for s in states}),2)
                    self.assertTrue(all(s["resources"]==[] for s in states))

    def test_no_creation_on_unsafe_evidence(self):
        for case in ("versioning","kms","destroy","partial","marker","truncated","foreign","lock","deleted","history","managed","race"):
            with self.subTest(case=case):
                self.assertFalse(self.execute(case))
                self.assertEqual(self.put,{})

    def test_readback_is_mandatory(self):
        for case in ("corrupt","changed"):
            with self.subTest(case=case):
                self.assertFalse(self.execute(case))
                self.assertGreater(len(self.put),0)
