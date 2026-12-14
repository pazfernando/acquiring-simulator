"""Owner-dispatched single-object staging. No Terraform, state writes or console publication."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from zipfile import BadZipFile

from provision_test import (
    BUCKET, HASH, REGION, SESSION, PlanError, ReleaseRefused, aws_json, backend_binding, candidate_zip,
    check_scope, custody_bucket, history, put_once, require, require_current_main, stack_inputs,
    strict_json, verify_artifact, verify_private_bucket, verify_source,
)


def authorize(env):
    sender = strict_json(Path(env["GITHUB_EVENT_PATH"]).read_bytes())["sender"]
    match = re.fullmatch(
        rf"STAGE:test:({BUCKET}):([1-9][0-9]{{0,19}}):([1-9][0-9]{{0,19}}):({HASH})",
        env.get("AUTHORIZATION", ""))
    require(match and env.get("GITHUB_ACTOR") == "pazfernando" and env.get("GITHUB_ACTOR_ID") == "819418"
            and sender["id"] == 819418 and sender["type"] == "User"
            and match[2] != env["GITHUB_RUN_ID"], "owner STAGE authorization required for this test ZIP")
    binding = backend_binding(env)
    check_scope(env, staging=True)
    inputs = stack_inputs(env, binding, stage_bucket=match[1])
    custody_bucket(env, binding, inputs)
    verify_source(env)
    return binding, match.groups()


def stage(read, work, account, commit, coordinates):
    bucket, run, artifact_id, manifest = coordinates
    args = ("--bucket", bucket, "--expected-bucket-owner", account)
    key = f"releases/test/{manifest}/lambda.zip"
    path, _, _ = candidate_zip(work, commit, run, artifact_id, manifest)
    verify_private_bucket(read, args)
    require(history(read, args, key) == ([], []), "ZIP history exists; reconcile the exact version before reuse")
    require_current_main()
    result = put_once(read, args, key, path)
    package = verify_artifact(read, path, {"bucket": bucket, "key": key, "version": result["VersionId"]}, account)
    return package | {"run": run, "artifact_id": artifact_id}


def main(env, mode):
    os.umask(0o077)
    binding, coordinates = authorize(env)
    if mode == "bind":
        with open(env["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            for name in ("role", "account", "region"):
                print(f"{name}={binding[name]}", file=output)
        return
    require(mode == "stage", "unexpected staging mode")
    with TemporaryDirectory(dir=env["RUNNER_TEMP"]) as temp:
        session = {key: env[key] for key in ("PATH", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN")}
        session.update(HOME=temp, AWS_REGION=REGION, AWS_PAGER="", AWS_EC2_METADATA_DISABLED="true",
                       AWS_IGNORE_CONFIGURED_ENDPOINT_URLS="true")

        def read(*args):
            return aws_json(session, "Initial ZIP staging", *args)

        caller = read("sts", "get-caller-identity")
        account = binding["account"]
        role = binding["role"].rsplit("/", 1)[-1]
        require(caller["Account"] == account and caller["Arn"] ==
                f"arn:aws:sts::{account}:assumed-role/{role}/{SESSION}", "unexpected staging session")
        receipt = stage(read, Path(temp), account, env["GITHUB_SHA"], coordinates)
        print("LAMBDA_PACKAGE=" + json.dumps(receipt, sort_keys=True))


if __name__ == "__main__":
    try:
        main(os.environ, sys.argv[1])
    except (PlanError, ReleaseRefused) as exc:
        sys.exit(f"::error::{exc}")
    except (OSError, KeyError, TypeError, ValueError, AttributeError, BadZipFile, subprocess.SubprocessError):
        sys.exit("::error::Cannot verify staging inputs or readback; reconcile ZIP history before retry")
