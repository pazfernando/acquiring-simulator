#!/usr/bin/env python3
"""Shared TEST provenance and payload checks. Legacy CLI is disabled."""
import argparse
import os
from hashlib import sha256 as hash_bytes
from pathlib import Path
import re
import subprocess
from zipfile import BadZipFile

from stage_test_release import aws, MIME, read_stage_policy
from test_aws_binding import BindingError, test_identity
from terraform_test_plan import strict_json, valid_bucket_separation
from verify_test_release import (
    RELEASE_FUNCTIONS, ReleaseRefused, parse, require, require_live_trace_inputs, verify_run_bundle, verify_target,
)

APPROVAL_VARIABLES = ("APPROVED_TEST_INVENTORY_SHA256", "APPROVED_TEST_STAGE_SHA256")
TEST_VARIABLES = APPROVAL_VARIABLES
TEST_REPOSITORY = "pazfernando/acquiring-simulator"


def provenance_env(tool):
    keys = ("PATH", "HOME", "GH_TOKEN") if tool == "gh" else ("PATH", "HOME")
    return {key: os.environ[key] for key in keys}


def command(*args, env=None, timeout=90):
    if env is None or args[0] == "gh":
        env = provenance_env(args[0])
    return subprocess.run(args, check=True, capture_output=True, env=env, timeout=timeout).stdout


def download_run_bundle(bundle):
    repository = os.environ.get("GITHUB_REPOSITORY")
    commit = os.environ.get("GITHUB_SHA", "")
    run = os.environ.get("GITHUB_RUN_ID", "")
    artifact = os.environ.get("EXPECTED_ARTIFACT_ID", "")
    require(repository == TEST_REPOSITORY and re.fullmatch(r"[0-9a-f]{40}", commit)
            and re.fullmatch(r"[1-9][0-9]*", run), "invalid test artifact run identity")
    require(re.fullmatch(r"[1-9][0-9]*", artifact), "missing or invalid producer artifact ID")
    name = f"bundle-{commit}-{run}"
    actual = command("gh", "api", f"repos/{repository}/actions/runs/{run}/artifacts",
                     "--paginate", "--jq", f'.artifacts[] | select(.name == "{name}" and .expired == false) | .id')
    require(actual.splitlines() == [artifact.encode()], "run artifact differs from the trusted producer output")
    require(not bundle.exists() and not bundle.is_symlink(), "test release download directory already exists")
    # The name locates the artifact within this run; verify_run_bundle binds its bytes to the producer.
    command("gh", "run", "download", run, "--repo", repository, "--name", name, "--dir", str(bundle))


def require_current_main():
    branch = parse(command("gh", "api", f"repos/{os.environ['GITHUB_REPOSITORY']}/branches/main"))
    require(branch["protected"] is True and branch["commit"]["sha"] == os.environ["GITHUB_SHA"],
            "test release is no longer current protected main")


def require_release_inputs(inventory_path, policy_path, *, writer):
    try:
        account, role = test_identity(os.environ)
    except BindingError as exc:
        raise ReleaseRefused(str(exc)) from None
    required = TEST_VARIABLES
    if writer:
        required = (*required, "TEST_STACK_INPUTS")
    issues = [f"missing {name} in test" for name in required if not os.environ.get(name, "").strip()]
    if writer and os.environ.get("TF_STATE_KMS_KEY_ARN"):
        issues.append("obsolete test variable: TF_STATE_KMS_KEY_ARN")
    for name in APPROVAL_VARIABLES:
        value = os.environ.get(name, "")
        if value.strip() and not re.fullmatch(r"[0-9a-f]{64}", value):
            issues.append(f"invalid {name}: expected a lowercase SHA-256")
    issues.extend(f"missing reviewed file {path}" for path in (inventory_path, policy_path)
                  if not path.is_file())
    scope = os.environ.get("OUTSIDE_TEST_NAMES", "").split()
    if scope != ["none"]:
        if scope and set(scope) <= set(TEST_VARIABLES):
            issues.append("remove repository/organization variable collisions: " + ", ".join(sorted(set(scope))))
        else:
            issues.append("missing or invalid repository/organization variable scope check")
    require(not issues, "; ".join(issues))
    return account, role


def load_approved_release(bundle, inventory_path, policy_path, *, writer=False):
    require(os.environ.get("GITHUB_REPOSITORY") == TEST_REPOSITORY, "unexpected test release repository")
    digest = verify_run_bundle(bundle)
    require(command("git", "rev-parse", "HEAD").decode().strip() == os.environ["GITHUB_SHA"]
             and not command("git", "status", "--porcelain"), "test checkout differs from the release")
    require_current_main()
    account, role = require_release_inputs(inventory_path, policy_path, writer=writer)
    try:
        inventory = verify_target(inventory_path, os.environ["APPROVED_TEST_INVENTORY_SHA256"],
                                  account, role)
    except ReleaseRefused as exc:
        raise ReleaseRefused(f"{inventory_path}: {exc}") from exc
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise ReleaseRefused(f"invalid or unreadable inventory: {inventory_path}") from exc
    try:
        policy = read_stage_policy(policy_path, os.environ["APPROVED_TEST_STAGE_SHA256"])
    except ReleaseRefused as exc:
        raise ReleaseRefused(f"{policy_path}: {exc}") from exc
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise ReleaseRefused(f"invalid or unreadable stage policy: {policy_path}") from exc
    require(inventory["backend"]["bucket"] not in (policy["artifact_bucket"], policy["console_bucket"]),
            "test state and publication buckets overlap")
    return digest, inventory, policy


def load_request(bundle, inventory_path, policy_path):
    digest, inventory, policy = load_approved_release(bundle, inventory_path, policy_path, writer=True)
    account = inventory["account_id"]
    backend = inventory["backend"]
    raw = os.environ["TEST_STACK_INPUTS"].encode()
    require(hash_bytes(raw).hexdigest() == inventory["stack_inputs_sha256"],
              "TEST_STACK_INPUTS differs from the approved inventory")
    try:
        inputs = strict_json(raw)
    except (ValueError, RecursionError):
        raise ReleaseRefused("invalid TEST_STACK_INPUTS JSON") from None
    require(isinstance(inputs, dict), "TEST_STACK_INPUTS must be a JSON object")
    require("test_history_cursor" not in inputs, "manual cursor material is forbidden")
    require(not inputs.keys() & {"github_oidc_subject", "create_oidc_provider", "existing_oidc_provider_arn"},
            "omit deployment identity inputs from the test stack")
    require(all(inputs.get(key) == value for key, value in {
        "environment": "test", "aws_account_id": account, "aws_region": inventory["region"],
        "console_bucket_name": policy["console_bucket"],
        "release_artifact_bucket_name": policy["artifact_bucket"],
        "state_bucket_arn": "arn:aws:s3:::" + backend["bucket"],
        "state_key": backend["key"],
    }.items()), "stack configuration differs from the approved test target")
    require(valid_bucket_separation(inputs, backend["bucket"]),
            "fresh state, historical state and application bucket bindings must be separate")
    require("state_kms_key_arn" not in inputs, "obsolete test stack state CMK input")
    require(not inputs.keys() & (set(RELEASE_FUNCTIONS.values()) | {"test_console_release_sha256"}),
            "release coordinates must be supplied by the verified producer")
    require_live_trace_inputs(inputs, account)
    for name, dependency in inventory["dependencies"].items():
        arn = dependency["function_arn"]
        require(inputs.get(f"{name}_backend_lambda_name") == arn.split(":")[-2]
                and inputs.get(f"{name}_backend_lambda_invoke_arn") ==
                "arn:aws:apigateway:us-east-2:lambda:path/2015-03-31/functions/" + arn + "/invocations",
                "stack inputs point to a different synthetic dependency")
    require_current_main()
    return digest, inventory, policy, inputs


def check_payloads(receipt, account):
    observed_console = {}
    for name, entry in receipt["staged_console"].items():
        # CloudFront reads the current object, so check it without a version selector.
        obj = parse(aws("s3api", "head-object", "--bucket", entry["bucket"], "--key", entry["key"],
                        "--expected-bucket-owner", account, "--checksum-mode", "ENABLED"))
        require(obj["VersionId"] == entry["version"] and obj["ChecksumSHA256"] == entry["sha256_b64"]
                and obj["ContentType"] == MIME[Path(name).suffix], "current static object differs from staging")
        observed_console[name] = entry | {"version": obj["VersionId"], "sha256_b64": obj["ChecksumSHA256"]}
    entry = receipt["lambda_inputs"]["console_api_artifact"]
    require(all(value == entry for value in receipt["lambda_inputs"].values()),
            "test functions must consume the same staged package")
    obj = parse(aws("s3api", "head-object", "--bucket", entry["bucket"], "--key", entry["key"],
                    "--version-id", entry["version"], "--expected-bucket-owner", account,
                    "--checksum-mode", "ENABLED"))
    require(obj["VersionId"] == entry["version"] and obj["ChecksumSHA256"] == entry["sha256_b64"],
            "staged Lambda version differs from the candidate")
    return {"release_sha256": receipt["release_sha256"], "staged_console": observed_console,
            "lambda_inputs": dict.fromkeys(receipt["lambda_inputs"], entry | {
                "version": obj["VersionId"], "sha256_b64": obj["ChecksumSHA256"]})}


def resolve_smoke_runner(domain=None):
    from technical_smoke import technical_runner
    return technical_runner(domain or os.environ.get("BASE_DOMAIN"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bundle", type=Path)
    parser.add_argument("inventory", type=Path)
    parser.add_argument("policy", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--public-preflight", action="store_true")
    mode.add_argument("--preflight", action="store_true")
    args = parser.parse_args()
    try:
        if args.public_preflight or args.preflight:
            download_run_bundle(args.bundle)
        if args.public_preflight:
            digest, _, _ = load_approved_release(args.bundle, args.inventory, args.policy)
            print(f"Verified local release manifest SHA-256: {digest}; provider readback still required")
            return
        digest, inventory, policy, inputs = load_request(args.bundle, args.inventory, args.policy)
        smoke_runner = resolve_smoke_runner(inputs.get("base_domain"))
        if args.preflight:
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
                account, role = test_identity(os.environ)
                output.write(f"account_id={account}\n")
                output.write(f"role_arn={role}\n")
                output.write(f"region={inventory['region']}\n")
        else:
            raise ReleaseRefused("use the protected deploy-product workflow")
    except ReleaseRefused as exc:
        parser.exit(1, f"Test release refused: {exc}.\n")
    except ValueError:
        parser.exit(1, "Test release refused; check protected inputs.\n")
    except (OSError, KeyError, TypeError, AttributeError, subprocess.SubprocessError, BadZipFile, StopIteration):
        parser.exit(1, "Test release failed; inspect target state before any retry. Private plans are not published.\n")


if __name__ == "__main__":
    raise SystemExit("Retired release entry point. Use the protected deploy-product workflow.")
