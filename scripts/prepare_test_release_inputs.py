#!/usr/bin/env python3
"""Prepare candidate test release inputs locally from custodian files."""
import argparse
import json
from hashlib import sha256
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory

from deploy_test_release import APPROVAL_VARIABLES, TEST_OIDC_SUBJECT
from stage_test_release import read_stage_policy
from terraform_test_plan import strict_json, valid_bucket_separation
from verify_test_release import RELEASE_FUNCTIONS, ReleaseRefused, require, verify_target

INVENTORY = "test-release-inventory.json"
POLICY = "test-stage-policy.json"


def has_placeholder(value):
    if isinstance(value, str):
        return re.search(r"<[^<>]+>", value) is not None
    if isinstance(value, dict):
        return any(has_placeholder(item) for pair in value.items() for item in pair)
    if isinstance(value, list):
        return any(map(has_placeholder, value))
    return False


def read_input(path, label):
    try:
        raw = path.read_bytes()
        value = strict_json(raw.decode("utf-8"))
    except (OSError, ValueError, RecursionError):
        raise ReleaseRefused(f"Unreadable or invalid {label} JSON") from None
    require(isinstance(value, dict), f"{label} must be a JSON object")
    require(not has_placeholder(value), f"Replace all placeholders in {label}")
    return raw, value


def check_stack(inputs, inventory, policy):
    # Offline checks from deploy_test_release.load_request. That entry point also
    # checks the live run and protected main, so it is exercised only in tests here.
    account = inventory["account_id"]
    backend = inventory["backend"]
    require(all(inputs.get(key) == value for key, value in {
        "environment": inventory["environment"],
        "aws_account_id": account,
        "aws_region": inventory["region"],
        "github_oidc_subject": TEST_OIDC_SUBJECT,
        "console_bucket_name": policy["console_bucket"],
        "release_artifact_bucket_name": policy["artifact_bucket"],
        "state_bucket_arn": "arn:aws:s3:::" + backend["bucket"],
        "state_key": backend["key"],
        "existing_oidc_provider_arn": f"arn:aws:iam::{account}:oidc-provider/token.actions.githubusercontent.com",
    }.items()), "TEST_STACK_INPUTS differs from the test identity, backend or publication policy")
    require(inputs.get("create_oidc_provider") is False, "Reuse the existing test OIDC provider")
    require("state_kms_key_arn" not in inputs, "Remove obsolete test state CMK input")
    require(valid_bucket_separation(inputs, backend["bucket"]),
            "Fresh state, historical state and application bucket bindings must be separate")
    require(not inputs.keys() & (set(RELEASE_FUNCTIONS.values()) | {"test_console_release_sha256"}),
            "Omit release coordinates supplied by the producer")
    require(inputs.get("enable_test_live_trace") is True
            and all(isinstance(inputs.get(key), dict) and inputs[key] for key in (
                "test_live_demo_context", "test_service_subjects", "test_acl_identity")),
            "Live trace, synthetic service subjects and ACL identity are required")
    acl = inputs["test_acl_identity"]
    require(acl.keys() == {"parameter_name", "parameter_version", "kms_key_arn", "extension_arn",
                           "assertion_key_id"}
            and re.fullmatch(r"/test(?:/[A-Za-z0-9_.-]+)+", acl["parameter_name"])
            and type(acl["parameter_version"]) is int and acl["parameter_version"] >= 1
            and re.fullmatch(rf"arn:aws:kms:us-east-2:{account}:key/[a-f0-9-]{{36}}", acl["kms_key_arn"])
            and re.fullmatch(r"arn:aws:lambda:us-east-2:590474943231:layer:"
                             r"AWS-Parameters-and-Secrets-Lambda-Extension-Arm64:[1-9][0-9]*",
                             acl["extension_arn"])
            and re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", acl["assertion_key_id"]),
            "Invalid test ACL identity reference")
    for name, dependency in inventory["dependencies"].items():
        arn = dependency["function_arn"]
        require(inputs.get(f"{name}_backend_lambda_name") == arn.split(":")[-2]
                and inputs.get(f"{name}_backend_lambda_invoke_arn") ==
                "arn:aws:apigateway:us-east-2:lambda:path/2015-03-31/functions/" + arn + "/invocations",
                "TEST_STACK_INPUTS points to a different synthetic dependency")


def prepare(args):
    _, inventory = read_input(args.inventory, "inventory")
    _, policy = read_input(args.stage_policy, "stage policy")
    raw, inputs = read_input(args.stack_inputs, "TEST_STACK_INPUTS")
    require("stack_inputs_sha256" not in inventory, "Omit stack_inputs_sha256; it is computed")
    inventory["stack_inputs_sha256"] = sha256(raw).hexdigest()
    payloads = {name: (json.dumps(value, sort_keys=True, indent=2, allow_nan=False) + "\n").encode("utf-8")
                for name, value in ((INVENTORY, inventory), (POLICY, policy))}
    digests = {name: sha256(raw).hexdigest() for name, raw in payloads.items()}
    with TemporaryDirectory(prefix="test-release-inputs-") as directory:
        for name, payload in payloads.items():
            (Path(directory) / name).write_bytes(payload)
        inventory = verify_target(Path(directory) / INVENTORY, digests[INVENTORY], args.test_account)
        policy = read_stage_policy(Path(directory) / POLICY, digests[POLICY])
        require(inventory["backend"]["bucket"] not in (policy["artifact_bucket"], policy["console_bucket"]),
                "Test state and publication buckets overlap")
        check_stack(inputs, inventory, policy)

    # Reserve a new directory so an existing input or prior candidate cannot be overwritten.
    args.output_dir.mkdir(mode=0o700)
    created = []
    try:
        for name, payload in payloads.items():
            path = args.output_dir / name
            with path.open("xb") as stream:
                created.append(path)
                stream.write(payload)
    except OSError:
        for path in created:
            path.unlink()
        args.output_dir.rmdir()
        raise
    return digests


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inventory", type=Path, required=True)
    parser.add_argument("--stage-policy", type=Path, required=True)
    parser.add_argument("--stack-inputs", type=Path, required=True, help="Private exact TEST_STACK_INPUTS JSON file")
    parser.add_argument("--test-account", required=True, help="Independently verified test account ID")
    parser.add_argument("--output-dir", type=Path, required=True, help="New directory for the two candidates")
    try:
        digests = prepare(parser.parse_args())
    except ReleaseRefused as error:
        sys.exit(f"Preparation refused: {error}")
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        sys.exit("Preparation failed: invalid input fields or unavailable output directory")
    print("Candidate SHA-256 values for review (not approvals):")
    for variable, name in zip(APPROVAL_VARIABLES, (INVENTORY, POLICY), strict=True):
        print(f"{variable}={digests[name]}")


if __name__ == "__main__":
    main()
