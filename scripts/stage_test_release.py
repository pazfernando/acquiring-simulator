#!/usr/bin/env python3
"""Stage exact test artifacts in versioned S3. This does not activate the console."""
import base64
import hashlib
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from package_candidate import CONSOLE_FILES, LAMBDA_INPUTS
from terraform_test_plan import POLICY_STATUS, check_policy_result, is_sse_s3, object_version
from verify_test_release import history, parse, require, sha256

MIME = {".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
        ".js": "text/javascript; charset=utf-8"}


def aws(*args):
    policy = args[:2] == POLICY_STATUS
    result = subprocess.run(
        ["aws", *([] if "--region" in args else ["--region", "us-east-2"]), "--no-cli-pager", "--output", "json", *args],
        check=not policy, capture_output=True, timeout=90,
        env={**os.environ, "AWS_IGNORE_CONFIGURED_ENDPOINT_URLS": "true", "AWS_MAX_ATTEMPTS": "1"},
    )
    if policy:
        check_policy_result(result, "Test release (s3api get-bucket-policy-status)")
    return result.stdout


def read_stage_policy(path, digest):
    require(sha256(path) == digest, "unapproved test stage policy")
    config = parse(path.read_bytes())
    buckets_fields = {"artifact_bucket", "console_bucket"}
    require(buckets_fields <= config.keys() <= buckets_fields | {"runtime_plan_sha256"}
            and ("runtime_plan_sha256" not in config
                 or re.fullmatch(r"[a-f0-9]{64}", config["runtime_plan_sha256"])),
            "invalid test staging policy fields")
    buckets = [config[key] for key in ("artifact_bucket", "console_bucket")]
    require(len(set(buckets)) == 2 and all(
        re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", bucket)
        for bucket in buckets), "invalid or overlapping publication buckets")
    return config


def put(path, bucket, key, account, mime, *, guard=None):
    with path.open("rb") as stream:
        checksum = base64.b64encode(hashlib.file_digest(stream, "sha256").digest()).decode("ascii")
    target = ("--bucket", bucket, "--key", key, "--expected-bucket-owner", account)
    if guard:
        guard()
    receipt = parse(aws("s3api", "put-object", *target, "--body", str(path),
                        "--if-none-match", "*", "--checksum-sha256", checksum,
                        "--content-type", mime))
    version = receipt.get("VersionId")
    require(is_sse_s3(receipt), "test release upload did not confirm SSE-S3")
    require(isinstance(version, str) and version not in ("null", ""),
            "S3 did not return an immutable version")
    stored = parse(aws("s3api", "head-object", *target, "--version-id", version,
                       "--checksum-mode", "ENABLED"))
    require(is_sse_s3(stored), "test release readback did not confirm SSE-S3")
    require(stored["VersionId"] == version and stored["ChecksumSHA256"] == checksum
            and stored["ContentLength"] == path.stat().st_size and stored["ContentType"] == mime,
            "staged object did not match candidate bytes")
    return {"bucket": bucket, "key": key, "version": version, "sha256_b64": checksum}


def verify_dependencies(inventory):
    for dependency in inventory["dependencies"].values():
        arn = dependency["function_arn"]
        actual = parse(aws("lambda", "get-function-configuration", "--function-name", arn))
        checksum = base64.b64encode(bytes.fromhex(dependency["code_sha256"])).decode("ascii")
        require(actual["FunctionArn"] == arn and actual["CodeSha256"] == checksum
                and actual.get("State") == "Active", "synthetic dependency readback differs")


def stage(bundle, inventory, config, digest):
    account = inventory["account_id"]
    for key in ("artifact_bucket", "console_bucket"):
        status = parse(aws("s3api", "get-bucket-versioning", "--bucket", config[key],
                           "--expected-bucket-owner", account))
        require(status.get("Status") == "Enabled", "test stage bucket must be versioned")
    prefix = f"releases/test/{digest}"
    artifact = put(bundle / "lambda/lambda.zip", config["artifact_bucket"],
                   prefix + "/lambda.zip", account, "application/zip")
    return stage_console(bundle, config["console_bucket"], account, digest, artifact)


def inspect_console(bundle, bucket, account, digest):
    """Only an empty prefix or one complete, immutable candidate is reusable."""
    prefix = f"releases/test/{digest}/"
    args = ("--bucket", bucket, "--expected-bucket-owner", account)
    versions, deletes = history(lambda *a: parse(aws(*a)), args, prefix)
    by_key = {item["Key"]: item for item in versions}
    require(not deletes and len(by_key) == len(versions)
            and (not versions or by_key.keys() == {prefix + name for name in CONSOLE_FILES})
            and all(item["IsLatest"] for item in versions), "ambiguous console history")
    assets = {}
    with ZipFile(bundle / "console/console.zip") as archive:
        require(len(archive.namelist()) == len(CONSOLE_FILES)
                and set(archive.namelist()) == CONSOLE_FILES, "invalid console ZIP inventory")
        for name in sorted(CONSOLE_FILES):
            content = archive.read(name)
            if not versions:
                continue
            key = prefix + name
            version = by_key[key]["VersionId"]
            checksum = base64.b64encode(hashlib.sha256(content).digest()).decode("ascii")
            current = parse(aws("s3api", "head-object", *args, "--key", key, "--checksum-mode", "ENABLED"))
            require(object_version(version) and current["VersionId"] == version
                    and current["ChecksumSHA256"] == checksum and is_sse_s3(current)
                    and type(current["ContentLength"]) is int and current["ContentLength"] == len(content)
                    and current["ContentType"] == MIME[Path(name).suffix]
                    and current.get("Metadata", {}) == {} and current.get("DeleteMarker", False) is False
                    and not current.keys() & {"ContentEncoding", "ContentDisposition", "WebsiteRedirectLocation",
                                              "CacheControl", "Expires", "ContentLanguage", "MissingMeta"},
                    "console asset differs from candidate")
            assets[name] = dict(bucket=bucket, key=key, version=version, sha256_b64=checksum)
    return assets


def stage_console(bundle, bucket, account, digest, artifact, *, expected=None, guard=None):
    assets = inspect_console(bundle, bucket, account, digest)
    require(expected is None or expected == assets, "console changed since preflight")
    if not assets:
        assets = publish_console(bundle, bucket, account, digest, guard)
    require(inspect_console(bundle, bucket, account, digest) == assets, "console publication changed")
    return {"release_sha256": digest, "lambda_inputs": dict.fromkeys(LAMBDA_INPUTS, artifact),
            "staged_console": assets}


def publish_console(bundle, bucket, account, digest, guard):
    prefix = f"releases/test/{digest}"
    assets = {}
    with ZipFile(bundle / "console/console.zip") as archive, TemporaryDirectory() as directory:
        require(len(archive.namelist()) == len(CONSOLE_FILES)
                and set(archive.namelist()) == CONSOLE_FILES, "invalid console ZIP inventory")
        scratch = Path(directory) / "asset"
        for name in sorted(CONSOLE_FILES):
            scratch.write_bytes(archive.read(name))
            assets[name] = put(scratch, bucket, f"{prefix}/{name}",
                               account, MIME[Path(name).suffix], guard=guard)
    return assets
