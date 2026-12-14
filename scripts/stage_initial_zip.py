"""Stage only successful protected-main CI bytes, independently of Terraform."""
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from zipfile import BadZipFile

from provision_test import (
    BUCKET, REGION, SESSION, PlanError, ReleaseRefused, aws_json, backend_binding, candidate_run, candidate_zip,
    check_scope, history, put_once, require, require_current_main, review_baseline,
    strict_json, verify_artifact, verify_private_bucket, verify_source,
)
from terraform_test_plan import console_bucket, matches, release_bucket
from test_lifecycle import PENDING, read_mode


def authorize(env):
    require(read_mode() == PENDING, "initial staging is unavailable after provisioning")
    source = strict_json(Path(env["GITHUB_EVENT_PATH"]).read_bytes())["workflow_run"]
    run = str(source["id"])
    require(re.fullmatch("[1-9][0-9]*", run) and run != env["GITHUB_RUN_ID"]
            and source["event"] == "push" and source["conclusion"] == "success"
            and source["head_sha"] == env["GITHUB_SHA"] and source["head_branch"] == "main"
            and source["head_repository"]["id"] == 1464183820 and source["run_attempt"] == 1
            and env["GITHUB_ACTOR_ID"] != "819418", "independent successful main CI required")
    binding = backend_binding(env)
    check_scope(env, staging=True)
    bucket = release_bucket(binding)
    legacy = strict_json(env.get("LEGACY_STATE_BUCKET_NAMES") or "null")
    require(isinstance(legacy, list) and all(matches(BUCKET, name) for name in legacy),
            "verified historical exclusions required")
    names = [bucket, binding["state_bucket"], console_bucket(binding), *legacy]
    if env.get("PRIVATE_BUCKET"):
        names.append(env["PRIVATE_BUCKET"])
    require(len(set(names)) == len(names) and all(matches(BUCKET, name) for name in names)
            and not any(env.get(k) for k in ("CONSOLE_BUCKET_NAME", "ACL_TRUSTSTORE_URI", "PROCESSOR_TRUSTSTORE_URI")),
            "conflicting staging bindings")
    verify_source(env, "workflow_run")
    review_baseline(env["GITHUB_RUN_ID"])
    require(candidate_run(env["GITHUB_SHA"]) == run, "staging trigger differs from verified CI run")
    return binding, (bucket, run)


def stage(read, work, account, commit, coordinates):
    bucket, run = coordinates
    path, artifact_id, manifest = candidate_zip(work, commit, run, None, None)
    args = ("--bucket", bucket, "--expected-bucket-owner", account)
    key = f"releases/test/{manifest}/lambda.zip"
    verify_private_bucket(read, args)
    versions, deletes = history(read, args, key)
    require(not deletes and len(versions) <= 1, "ambiguous ZIP history; reconcile before retry")
    require_current_main()
    if versions:
        result, = versions
    else:
        result = put_once(read, args, key, path)
        versions, deletes = history(read, args, key)
    require(not deletes and len(versions) == 1 and versions[0]["Key"] == key and versions[0]["IsLatest"]
            and versions[0]["VersionId"] == result["VersionId"], "unconfirmed ZIP publication; reconcile")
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
        stage(read, Path(temp), account, env["GITHUB_SHA"], coordinates)
        print("Verified immutable test ZIP.")


if __name__ == "__main__":
    try:
        main(os.environ, sys.argv[1])
    except (PlanError, ReleaseRefused) as exc:
        sys.exit(f"::error::{exc}")
    except (OSError, KeyError, TypeError, ValueError, AttributeError, BadZipFile, subprocess.SubprocessError):
        sys.exit("::error::Cannot verify staging inputs or readback; reconcile ZIP history before retry")
