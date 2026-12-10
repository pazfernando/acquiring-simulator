#!/usr/bin/env python3
"""Stage exact test artifacts in versioned S3. This does not activate the console."""
import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from package_candidate import CONSOLE_FILES, LAMBDA_INPUTS
from verify_test_release import parse, require, sha256, verify_target

MIME = {".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
        ".js": "text/javascript; charset=utf-8"}


def aws(*args):
    return subprocess.run(
        ["aws", "--region", "us-east-2", "--no-cli-pager", "--output", "json", *args],
        check=True, capture_output=True, timeout=90,
        env={**os.environ, "AWS_IGNORE_CONFIGURED_ENDPOINT_URLS": "true"},
    ).stdout


def read_stage_policy(path, digest, account):
    require(sha256(path) == digest, "unapproved test stage policy")
    config = parse(path.read_bytes())
    roles = ("publisher_arn", "planner_arn")
    require(config.keys() == {*roles, "artifact_bucket", "console_bucket"}
            and all(re.fullmatch(rf"arn:aws:iam::{account}:role/[A-Za-z0-9_+=,.@-]+",
                                 config[key]) for key in roles)
            and len({config[key] for key in roles}) == 2, "invalid test stage roles")
    buckets = [config[key] for key in ("artifact_bucket", "console_bucket")]
    require(len(set(buckets)) == 2 and all(
        re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", bucket)
        for bucket in buckets), "invalid or overlapping publication buckets")
    return config


def put(path, bucket, key, account, mime):
    with path.open("rb") as stream:
        checksum = base64.b64encode(hashlib.file_digest(stream, "sha256").digest()).decode("ascii")
    target = ("--bucket", bucket, "--key", key, "--expected-bucket-owner", account)
    receipt = parse(aws("s3api", "put-object", *target, "--body", str(path),
                        "--if-none-match", "*", "--checksum-sha256", checksum,
                        "--content-type", mime))
    version = receipt.get("VersionId")
    require(isinstance(version, str) and version not in ("null", ""),
            "S3 did not return an immutable version")
    stored = parse(aws("s3api", "head-object", *target, "--version-id", version,
                       "--checksum-mode", "ENABLED"))
    require(stored["VersionId"] == version and stored["ChecksumSHA256"] == checksum
            and stored["ContentLength"] == path.stat().st_size and stored["ContentType"] == mime,
            "staged object did not match candidate bytes")
    return {"bucket": bucket, "key": key, "version": version, "sha256_b64": checksum}


def stage(bundle, inventory, config, digest):
    account = inventory["account_id"]
    role = config["publisher_arn"].rsplit("/", 1)[1]
    identity = parse(aws("sts", "get-caller-identity"))
    require(identity["Account"] == account
            and identity["Arn"] == f"arn:aws:sts::{account}:assumed-role/{role}/test-stage",
            "unexpected AWS publication session")
    require(config["publisher_arn"] != inventory["apply_role_arn"],
            "artifact publication and Terraform must have separate identities")
    for key in ("artifact_bucket", "console_bucket"):
        status = parse(aws("s3api", "get-bucket-versioning", "--bucket", config[key],
                           "--expected-bucket-owner", account))
        require(status.get("Status") == "Enabled", "test stage bucket must be versioned")
    for dependency in inventory["dependencies"].values():
        arn = dependency["function_arn"]
        actual = parse(aws("lambda", "get-function-configuration", "--function-name", arn))
        checksum = base64.b64encode(bytes.fromhex(dependency["code_sha256"])).decode("ascii")
        require(actual["FunctionArn"] == arn and actual["CodeSha256"] == checksum
                and actual.get("State") == "Active", "synthetic dependency readback differs")

    prefix = f"releases/test/{digest}"
    artifact = put(bundle / "lambda/lambda.zip", config["artifact_bucket"],
                   prefix + "/lambda.zip", account, "application/zip")
    assets = {}
    with ZipFile(bundle / "console/console.zip") as archive, TemporaryDirectory() as directory:
        require(len(archive.namelist()) == len(CONSOLE_FILES)
                and set(archive.namelist()) == CONSOLE_FILES, "invalid console ZIP inventory")
        scratch = Path(directory) / "asset"
        for name in sorted(CONSOLE_FILES):
            scratch.write_bytes(archive.read(name))
            assets[name] = put(scratch, config["console_bucket"], f"{prefix}/{name}",
                               account, MIME[Path(name).suffix])
    return {"release_sha256": digest, "lambda_inputs": dict.fromkeys(LAMBDA_INPUTS, artifact),
            "staged_console": assets}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bundle", type=Path)
    parser.add_argument("inventory", type=Path)
    parser.add_argument("policy", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--roles-only", action="store_true")
    args = parser.parse_args()
    try:
        account = os.environ["TEST_AWS_ACCOUNT_ID"]
        verify_target(args.inventory, os.environ["APPROVED_TEST_INVENTORY_SHA256"], account)
        inventory = parse(args.inventory.read_bytes())
        require(hashlib.sha256(os.environ["TEST_STACK_INPUTS"].encode()).hexdigest()
                == inventory["stack_inputs_sha256"], "test configuration has not been verified")
        config = read_stage_policy(args.policy, os.environ["APPROVED_TEST_STAGE_SHA256"], account)
        require(inventory["apply_role_arn"] not in {config["publisher_arn"], config["planner_arn"]},
                "publication, planning and apply must have separate identities")
        if args.roles_only:
            print("publisher=" + config["publisher_arn"])
            print("planner=" + config["planner_arn"])
            return
        # Rerun the immutable bundle and event checks in the credentialed job.
        subprocess.run(["python3", str(Path(__file__).with_name("verify_test_release.py")),
                        str(args.bundle), str(args.inventory)], check=True)
        digest = os.environ["EXPECTED_MANIFEST_SHA256"]
        receipt = stage(args.bundle, inventory, config, digest)
        with args.output.open("x") as output:
            json.dump(receipt, output, sort_keys=True)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        parser.exit(1, "Test staging failed; any uploaded objects remain inactive.\n")


if __name__ == "__main__":
    main()
