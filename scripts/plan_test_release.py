#!/usr/bin/env python3
"""Plan an exact protected-main test artifact release; keep the plan and state private."""
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from stage_test_release import aws, read_stage_policy
from verify_test_release import check_lambda_release_plan, parse, require, verify_target
from hashlib import sha256


def plan_release(inventory_path, policy_path, receipt_path):
    account = os.environ["TEST_AWS_ACCOUNT_ID"]
    verify_target(inventory_path, os.environ["APPROVED_TEST_INVENTORY_SHA256"], account)
    inventory = parse(inventory_path.read_bytes())
    policy = read_stage_policy(policy_path, os.environ["APPROVED_TEST_STAGE_SHA256"], account)
    identity = parse(aws("sts", "get-caller-identity"))
    role = policy["planner_arn"].rsplit("/", 1)[1]
    require(identity["Account"] == account
            and identity["Arn"] == f"arn:aws:sts::{account}:assumed-role/{role}/test-plan",
            "unexpected AWS planner session")
    raw = os.environ["TEST_STACK_INPUTS"].encode()
    require(sha256(raw).hexdigest() == inventory["stack_inputs_sha256"],
            "stack inputs differ from the reviewed inventory")
    inputs = parse(raw)
    require(all(inputs.get(key) == value for key, value in {
        "environment": "test", "aws_account_id": account, "aws_region": "us-east-2",
        "console_bucket_name": policy["console_bucket"],
        "state_bucket_arn": "arn:aws:s3:::" + inventory["backend"]["bucket"],
        "state_kms_key_arn": inventory["backend"]["kms_key_arn"],
    }.items()), "stack target differs from the reviewed test target")
    for name, dependency in inventory["dependencies"].items():
        arn = dependency["function_arn"]
        require(inputs.get(f"{name}_backend_lambda_name") == arn.split(":")[-2]
                and inputs.get(f"{name}_backend_lambda_invoke_arn") ==
                "arn:aws:apigateway:us-east-2:lambda:path/2015-03-31/functions/" + arn + "/invocations",
                "stack inputs point to a different synthetic dependency")
    receipt = parse(receipt_path.read_bytes())
    digest = receipt["release_sha256"]
    require(digest == os.environ["EXPECTED_MANIFEST_SHA256"]
            and "test_console_release_sha256" not in inputs
            and not (inputs.keys() & receipt["lambda_inputs"].keys()), "staging receipt mismatch")
    inputs.update(receipt["lambda_inputs"])
    inputs["test_console_release_sha256"] = digest

    backend = inventory["backend"]
    aws("s3api", "head-bucket", "--bucket", backend["bucket"], "--expected-bucket-owner", account)
    with TemporaryDirectory(prefix="test-plan-") as private:
        work = Path(private)
        (work / "test.tfvars.json").write_text(json.dumps(inputs))
        env = {key: value for key, value in os.environ.items()
               if not key.startswith(("TF_", "TEST_STACK_INPUTS", "AWS_ENDPOINT_URL"))}
        env.update(TF_DATA_DIR=str(work / "terraform"), TF_IN_AUTOMATION="true",
                   TF_INPUT="false", TF_WORKSPACE="default", AWS_IGNORE_CONFIGURED_ENDPOINT_URLS="true")

        def tf(*args):
            return subprocess.run(["terraform", "-chdir=infra/terraform/envs/stack", *args],
                                  check=True, capture_output=True, env=env, timeout=300).stdout

        tf("init", "-input=false", "-lockfile=readonly", f"-backend-config=bucket={backend['bucket']}",
           f"-backend-config=key={backend['key']}", "-backend-config=region=us-east-2",
           f"-backend-config=kms_key_id={backend['kms_key_arn']}",
           "-backend-config=encrypt=true", "-backend-config=use_lockfile=true")
        state = parse(tf("state", "pull"))
        require(state["lineage"] == backend["lineage"] and type(state["serial"]) is int,
                "unexpected lineage or unprovisioned test target")
        saved = work / "test.plan"
        tf("plan", "-no-color", "-input=false", "-lock-timeout=1m",
           f"-var-file={work / 'test.tfvars.json'}", f"-out={saved}")
        check_lambda_release_plan(parse(tf("show", "-json", str(saved))), receipt["lambda_inputs"], digest)
        print("Verified private test plan; Terraform apply and activation are not enabled.")


if __name__ == "__main__":
    try:
        require(len(sys.argv) == 4 and os.environ.get("GITHUB_EVENT_NAME") == "push"
                and os.environ.get("GITHUB_REF") == "refs/heads/main"
                and os.environ.get("GITHUB_REF_PROTECTED") == "true"
                and os.environ.get("GITHUB_RUN_ATTEMPT") == "1", "untrusted test plan invocation")
        plan_release(*(Path(arg) for arg in sys.argv[1:]))
    except (OSError, KeyError, ValueError, TypeError, AttributeError, subprocess.SubprocessError):
        sys.exit("Test Terraform plan failed closed; private inputs and plans are not published.")
