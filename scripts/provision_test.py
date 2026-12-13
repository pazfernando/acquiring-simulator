#!/usr/bin/env python3
"""Plan the two first-provisioning phases on protected main, in GitHub Actions."""
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from zipfile import BadZipFile

from deploy_test_release import TEST_REPOSITORY, require_current_main
from terraform_test_plan import (
    BUCKET, DOMAINS, PlanError, REGION, SESSION, aws_json, backend_binding, is_sse_s3, matches, object_version,
    stack_inputs, strict_json, valid_bucket_separation, verify_bucket,
)
from test_aws_binding import scope_digest
from test_lifecycle import PENDING, read_mode
from test_terraform_root import guard_plan, materialize
from verify_test_release import CONSOLE_SWITCH, RELEASE_FUNCTIONS, ReleaseRefused, require, sha256, verify_bundle

HASH = r"[a-f0-9]{64}"
PHASES = {"BOOTSTRAP_PLAN": "bootstrap", "FIRST_PLAN": "stack"}
BOOTSTRAP_CREATES = {f"aws_s3_bucket{suffix}.state" for suffix in (
    "", "_versioning", "_server_side_encryption_configuration", "_public_access_block",
    "_ownership_controls", "_lifecycle_configuration", "_policy",
)}


def command(*args, env=None, timeout=90):
    if env is None:
        env = {"PATH": os.environ["PATH"], "HOME": os.environ["HOME"]}
        if args[0] == "gh":
            env["GH_TOKEN"] = os.environ["GH_TOKEN"]
    result = subprocess.run(args, env=env, timeout=timeout, check=False, stdin=subprocess.DEVNULL,
                            capture_output=True)
    require(result.returncode == 0, f"{args[0]} did not complete successfully")
    return result.stdout


def verify_source(environ):
    require(environ.get("GITHUB_ACTIONS") == "true" and environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
            and environ.get("GITHUB_REPOSITORY") == TEST_REPOSITORY
            and environ.get("GITHUB_REF") == "refs/heads/main"
            and environ.get("GITHUB_REF_PROTECTED") == "true"
            and environ.get("GITHUB_RUN_ATTEMPT") == "1" and read_mode() == PENDING,
            "first provisioning requires the first attempt of a pending test dispatch on protected main")
    require(command("git", "rev-parse", "HEAD").decode().strip() == environ["GITHUB_SHA"],
            "checked-out source differs from the dispatch")
    require_current_main()


def candidate_inputs(environ, binding):
    commit = environ["GITHUB_SHA"]
    run = environ.get("CANDIDATE_RUN", "")
    artifact_id = environ.get("CANDIDATE_ARTIFACT", "")
    manifest = environ.get("CANDIDATE_MANIFEST", "")
    version = environ.get("LAMBDA_OBJECT_VERSION", "")
    pins = {name: environ.get(f"{name.upper()}_CODE_SHA256", "") for name in ("acl", "processor")}
    require(all(matches(r"[1-9][0-9]*", value) for value in (run, artifact_id))
            and matches(HASH, manifest) and object_version(version)
            and all(matches(HASH, pin) for pin in pins.values()), "missing immutable candidate or dependency pins")
    artifact = {"bucket": environ.get("TF_TEST_RELEASE_ARTIFACT_BUCKET_NAME", ""),
                "key": f"releases/test/{manifest}/lambda.zip", "version": version}
    inputs = stack_inputs(environ, binding, first_artifact=artifact)
    return commit, run, artifact_id, manifest, artifact, pins, inputs


def candidate_zip(work, commit, run, artifact_id, manifest):
    prefix = f"repos/{TEST_REPOSITORY}/actions/runs/{run}"
    record = strict_json(command("gh", "api", prefix))
    require(all(record.get(key) == value for key, value in {
        "id": int(run), "event": "push", "head_branch": "main", "head_sha": commit, "run_attempt": 1,
        "status": "completed", "conclusion": "success", "path": ".github/workflows/ci.yml",
    }.items()) and record["repository"]["id"] == record["head_repository"]["id"] == 1464183820,
        "candidate must come from successful initial CI on this main revision")
    name = f"bundle-{commit}-{run}"
    found = command("gh", "api", prefix + "/artifacts", "--paginate", "--jq",
                    f'.artifacts[] | select(.name == "{name}" and .expired == false) | .id')
    require(found.splitlines() == [artifact_id.encode()], "wrong or expired initial CI artifact")
    bundle = work / "bundle"
    command("gh", "run", "download", run, "--repo", TEST_REPOSITORY, "--name", name, "--dir", str(bundle))
    require(verify_bundle(bundle, {
        "source_commit": commit, "source_ref": "refs/heads/main", "repository": TEST_REPOSITORY,
        "workflow_ref": f"{TEST_REPOSITORY}/.github/workflows/ci.yml@refs/heads/main",
        "workflow_run_id": run, "workflow_run_attempt": "1",
    }) == manifest, "initial bundle differs from the dispatch manifest")
    return bundle / "lambda/lambda.zip"


def verify_absent_bucket(env, bucket_args):
    result = subprocess.run(["aws", "--region", REGION, "--output", "json", "s3api",
                             "get-bucket-location", *bucket_args], env=env, capture_output=True,
                            stdin=subprocess.DEVNULL, timeout=30, check=False)
    require(result.returncode == 254 and re.match(
        rb"\s*An error occurred \(NoSuchBucket\) when calling the GetBucketLocation operation:",
        result.stderr), "bootstrap bucket exists or its absence could not be established")


def verify_private_bucket(read, bucket_args):
    verify_bucket(read, bucket_args, REGION, PlanError)
    public = read("s3api", "get-public-access-block", *bucket_args)["PublicAccessBlockConfiguration"]
    require(public == dict.fromkeys(("BlockPublicAcls", "IgnorePublicAcls",
                                    "BlockPublicPolicy", "RestrictPublicBuckets"), True)
            and read("s3api", "get-bucket-policy-status", *bucket_args)["PolicyStatus"]["IsPublic"] is False,
            "state bucket privacy could not be verified")


def verify_fresh_backend(read, bucket_args, key, *, prefix=False):
    verify_private_bucket(read, bucket_args)
    scope = ("--prefix", key) if prefix else ()
    listing = read("s3api", "list-object-versions", *bucket_args, *scope, "--no-paginate")
    require(listing.get("IsTruncated") is False and not any(listing.get(field) for field in (
        "NextToken", "NextKeyMarker", "NextVersionIdMarker", "CommonPrefixes",
    )), "state bucket history could not be enumerated")
    lock = key + ".tflock"
    require(all(entry["Key"] == lock and entry["IsLatest"] is False for entry in listing.get("Versions", []))
            and all(entry["Key"] == lock and type(entry["IsLatest"]) is bool
                    for entry in listing.get("DeleteMarkers", [])),
            "state bucket contains current or historical state, an active lock, or unrelated objects")


def verify_dependencies(read, inputs, pins):
    names = {inputs[f"{domain}_fqdn"].lower() for domain in DOMAINS}
    records = read("route53", "list-resource-record-sets", "--hosted-zone-id", inputs["dns_zone_id"])
    require(not records.get("IsTruncated") and not records.get("NextToken")
            and not names.intersection(record["Name"].lower().rstrip(".") for record in records["ResourceRecordSets"]),
            "test DNS is occupied or could not be checked")
    for name, digest in pins.items():
        invoke = inputs[f"{name}_backend_lambda_invoke_arn"]
        arn = invoke.split("/")[3]
        live = read("lambda", "get-function-configuration", "--function-name", arn)
        code = base64.b64encode(bytes.fromhex(digest)).decode("ascii")
        require(arn.split(":")[-2] == inputs[f"{name}_backend_lambda_name"]
                and live["FunctionArn"] == arn and live.get("State") == "Active" and live["CodeSha256"] == code,
                "pinned synthetic dependency differs from the reviewed Lambda version")


def verify_artifact(read, path, artifact, account):
    args = ("--bucket", artifact["bucket"], "--expected-bucket-owner", account)
    verify_private_bucket(read, args)
    checksum = base64.b64encode(bytes.fromhex(sha256(path))).decode("ascii")
    metadata = read("s3api", "head-object", *args, "--key", artifact["key"], "--checksum-mode", "ENABLED",
                    "--version-id", artifact["version"])
    require(metadata["VersionId"] == artifact["version"] and metadata["ChecksumSHA256"] == checksum
            and metadata["ContentLength"] == path.stat().st_size and not metadata.get("DeleteMarker")
            and is_sse_s3(metadata), "initial S3 ZIP differs from the immutable CI bundle")
    return artifact | {"sha256_b64": checksum}


def data_only(module):
    return (all(resource["mode"] == "data" for resource in module.get("resources", []))
            and all(data_only(child) for child in module.get("child_modules", [])))


def check_create_plan(plan, phase, binding, artifact=None):
    prior = plan.get("prior_state") or {}
    require(matches(r"1\.[0-9]+", plan["format_version"]) and plan["terraform_version"] == "1.17.2"
            and plan.get("applyable") is True and plan.get("complete") is True and plan.get("errored") is False
            and not any(plan.get(key) for key in ("resource_drift", "deferred_changes", "action_invocations"))
            and data_only(prior.get("values", {}).get("root_module", {})),
            "initial plan is incomplete, has drift/actions, or contains prior managed resources")
    guard_plan(plan, binding["role"], PlanError)
    changes = {}
    for item in plan["resource_changes"]:
        change = item["change"]
        require(not item.get("previous_address") and change.get("importing") is None
                and not item.get("deposed") and item["address"] not in changes,
                "initial plan cannot move, import or decommission resources")
        if item["mode"] == "data":
            require(change["actions"] in (["read"], ["no-op"]), "unexpected data action")
            continue
        require(item["mode"] == "managed" and change["actions"] == ["create"] and change["before"] is None,
                "initial plan must contain only managed resource creates")
        if item["type"] == "aws_route53_record":
            require(change["after"].get("allow_overwrite") is not True
                    and not change.get("after_unknown", {}).get("allow_overwrite"),
                    "initial plan cannot overwrite DNS records")
        changes[item["address"]] = change["after"]
    if phase == "bootstrap":
        require(changes.get("aws_s3_bucket.state", {}).get("bucket") == binding["state_bucket"]
                and changes.keys() == BOOTSTRAP_CREATES,
                "bootstrap plan must create only the dedicated state bucket and its settings")
    else:
        for address in RELEASE_FUNCTIONS:
            require(all(changes[address].get(field) == artifact[key] for field, key in {
                "s3_bucket": "bucket", "s3_key": "key", "s3_object_version": "version",
                "source_code_hash": "sha256_b64",
            }.items()), "planned Lambda does not bind the verified ZIP version")
        require("/releases/test/" not in changes[CONSOLE_SWITCH]["code"],
                "initial provisioning cannot activate a console release")
    return sorted(changes)


def operation(environ):
    action = environ["OPERATION"]
    approval = environ.get("APPROVAL", "")
    if action in PHASES:
        require(not approval, "approval must follow a successful plan")
        return PHASES[action], environ["GITHUB_RUN_ID"], None
    match = re.fullmatch(rf"APPROVE:test:(bootstrap|stack):([1-9][0-9]*):({HASH})", approval)
    require(action == "APPLY" and match and environ.get("GITHUB_ACTOR_ID") == "819418"
            and environ.get("GITHUB_ACTOR") == "pazfernando"
            and environ.get("TF_TEST_PRIVATE_BUCKET"), "missing owner approval or private plan custody")
    phase, run, digest = match.groups()
    sender = strict_json(Path(environ["GITHUB_EVENT_PATH"]).read_bytes())["sender"]
    require(sender["id"] == 819418 and sender["type"] == "User"
            and run != environ["GITHUB_RUN_ID"], "invalid approval sender or run")
    record = strict_json(command("gh", "api", f"repos/{TEST_REPOSITORY}/actions/runs/{run}"))
    require(all(record.get(k) == v for k, v in {
        "id": int(run), "event": "workflow_dispatch", "head_branch": "main",
        "head_sha": environ["GITHUB_SHA"], "path": ".github/workflows/terraform.yml",
        "run_attempt": 1, "status": "completed", "conclusion": "success",
    }.items()) and record["repository"]["id"] == record["head_repository"]["id"] == 1464183820
            and type(record["actor"]["id"]) is int and record["actor"]["id"] > 0
            and record["actor"]["id"] != sender["id"], "plan must be successful and independently approved")
    return phase, run, digest


def review_digest(phase, run, commit, binding, candidate, plan):
    payload = ["test", phase, run, commit, binding, candidate, sha256(plan)]
    return hashlib.sha256(json.dumps(payload, sort_keys=True, allow_nan=False).encode()).hexdigest()


def put_once(read, bucket, key, path):
    checksum = base64.b64encode(bytes.fromhex(sha256(path))).decode()
    result = read("s3api", "put-object", *bucket, "--key", key, "--body", str(path),
                  "--if-none-match", "*", "--server-side-encryption", "AES256", "--checksum-sha256", checksum)
    require(is_sse_s3(result) and object_version(result["VersionId"]) and result["ChecksumSHA256"] == checksum,
            "private conditional write could not be verified")


def run_phase(environ, binding, phase, candidate, run, approval):
    keys = ("PATH", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN")
    require(all(environ.get(key) for key in keys), "missing temporary GitHub OIDC session")
    account, role = binding["account"], binding["role"]
    with TemporaryDirectory(prefix="first-provisioning-", dir=environ["RUNNER_TEMP"]) as directory:
        work = Path(directory)
        custody = binding["custody"]
        root = materialize(work, phase, remote_bootstrap=bool(custody))
        env = {key: environ[key] for key in keys}
        env.update(HOME=directory, AWS_REGION=REGION, AWS_PAGER="", AWS_EC2_METADATA_DISABLED="true",
                   AWS_IGNORE_CONFIGURED_ENDPOINT_URLS="true", TF_IN_AUTOMATION="true",
                   TF_WORKSPACE="default", CHECKPOINT_DISABLE="1")

        def read(*args):
            return aws_json(env, "Test provisioning readback", *args)

        def tf(*args):
            return command("terraform", f"-chdir={root}", *args, env=env, timeout=600)

        identity = read("sts", "get-caller-identity")
        require(identity["Account"] == account and identity["Arn"] ==
                f"arn:aws:sts::{account}:assumed-role/{role.rsplit('/', 1)[-1]}/{SESSION}",
                "unexpected test OIDC session")
        bucket, key = binding["state_bucket"], binding["state_key"]
        bucket_args = ("--bucket", bucket, "--expected-bucket-owner", account)
        private = ("--bucket", custody, "--expected-bucket-owner", account)
        prefix = f"first-test/{bucket}/{phase}"
        saved_key = f"{prefix}/plans/{run}.tfplan"
        if custody:
            verify_private_bucket(read, private)
            history = read("s3api", "list-object-versions", *private, "--prefix", f"{prefix}/attempt",
                           "--no-paginate")
            require(history.get("IsTruncated") is False and not any(history.get(field) for field in (
                "Versions", "DeleteMarkers", "NextToken", "NextKeyMarker", "NextVersionIdMarker", "CommonPrefixes",
            )), "previous apply attempt or incomplete history; reconcile before continuing")
        state_bucket, state_key = bucket, key
        artifact = None
        if phase == "stack":
            commit, run, artifact_id, manifest, coordinates, pins, inputs = candidate
            verify_fresh_backend(read, bucket_args, key)
            verify_dependencies(read, inputs, pins)
            artifact = verify_artifact(read, candidate_zip(work, commit, run, artifact_id, manifest),
                                       coordinates, account)
            inputs.update(dict.fromkeys(RELEASE_FUNCTIONS.values(), artifact))
            verify_absent_bucket(env, ("--bucket", inputs["console_bucket_name"], "--expected-bucket-owner", account))
        else:
            verify_absent_bucket(env, bucket_args)
            inputs = {"aws_account_id": account, "state_bucket_name": bucket, "trusted_principal_arns": [role]}
            state_bucket, state_key = custody, f"{prefix}/bootstrap.tfstate"
            if custody:
                verify_fresh_backend(read, private, state_key, prefix=True)
        backend = (f"-backend-config=bucket={state_bucket}", f"-backend-config=key={state_key}",
                   f"-backend-config=region={REGION}", f'-backend-config=allowed_account_ids=["{account}"]',
                   "-backend-config=encrypt=true", "-backend-config=use_lockfile=true") if state_bucket else ()
        tf("init", "-input=false", "-lockfile=readonly", *backend)
        path, plan = work / "inputs.tfvars.json", work / "review.tfplan"
        if approval:
            receipt = read("s3api", "get-object", *private, "--key", saved_key, str(plan))
            require(is_sse_s3(receipt) and object_version(receipt["VersionId"]), "invalid private plan storage")
        else:
            path.write_text(json.dumps(inputs, allow_nan=False))
            tf("plan", "-input=false", "-lock=true", "-lock-timeout=60s", f"-var-file={path}", f"-out={plan}")
        digest = review_digest(phase, run, environ["GITHUB_SHA"], binding, candidate, plan)
        require(not approval or digest == approval, "saved plan or reviewed inputs changed")
        changes = check_create_plan(strict_json(tf("show", "-json", str(plan))), phase, binding, artifact)
        if phase == "stack":
            verify_fresh_backend(read, bucket_args, key)
        else:
            verify_absent_bucket(env, bucket_args)
            if custody:
                verify_fresh_backend(read, private, state_key, prefix=True)
        require_current_main()
        if not approval:
            print(f"Checked {phase} create-only plan ({len(changes)} resources); SHA-256: {sha256(plan)}")
            if custody:
                put_once(read, private, saved_key, plan)
                print(f"Private review reference: test:{phase}:{run}:{digest}")
            else:
                print("Diagnostic only: no private custody; plan discarded, APPLY unavailable.")
            return
        require(operation(environ) == (phase, run, digest), "approval changed")
        # Reserve the entire phase, not just this plan. Even a failed or
        # interrupted apply must be reconciled before any subsequent attempt.
        marker = work / "attempt"
        marker.write_text(f"{environ['GITHUB_RUN_ID']}:{digest}")
        put_once(read, private, f"{prefix}/attempt", marker)
        require(review_digest(phase, run, environ["GITHUB_SHA"], binding, candidate, plan) == approval,
                "approved bytes changed")
        tf("apply", "-input=false", "-lock=true", "-lock-timeout=60s", str(plan))


def main():
    try:
        (mode,) = sys.argv[1:]
        require(mode in {"bind", "execute"}, "unknown provisioning step")
        os.umask(0o077)
        verify_source(os.environ)
        binding = backend_binding(os.environ)
        phase, run, approval = operation(os.environ)
        custody = os.environ.get("TF_TEST_PRIVATE_BUCKET", "")
        require(not custody or (os.environ.get("OUTSIDE_PRIVATE") == scope_digest("")
                and matches(BUCKET, custody) and custody not in {
            binding["state_bucket"], os.environ.get("TF_TEST_RELEASE_ARTIFACT_BUCKET_NAME"),
            os.environ.get("TF_TEST_CONSOLE_BUCKET_NAME")}), "invalid private test custody bucket")
        binding["custody"] = custody
        candidate = candidate_inputs(os.environ, binding) if phase == "stack" else None
        if candidate and custody:
            require(valid_bucket_separation(candidate[-1], custody), "private custody overlaps another bucket")
        if mode == "bind":
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
                for name in ("role", "account", "region"):
                    print(f"{name}={binding[name]}", file=output)
        else:
            run_phase(os.environ, binding, phase, candidate, run, approval)
    except (PlanError, ReleaseRefused) as exc:
        print(f"::error::{exc}", file=sys.stderr)
        return 1
    except (OSError, KeyError, TypeError, ValueError, AttributeError, BadZipFile, subprocess.SubprocessError):
        print("::error::First test provisioning could not verify inputs, tools or readback.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
