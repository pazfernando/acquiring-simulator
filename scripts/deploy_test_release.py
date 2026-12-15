#!/usr/bin/env python3
"""Reconcile the protected-main test release and activate its staged console."""
import argparse
import json
import os
from hashlib import sha256 as hash_bytes
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
from time import time
from zipfile import BadZipFile

from cutover_test_release import RunnerSmokeRequest, check_runner_cutover, check_staged_payloads
from stage_test_release import aws, MIME, read_stage_policy, stage, verify_dependencies
from test_aws_binding import BindingError, test_identity
from test_terraform_root import guard_plan, guard_state, materialize
from test_preview import discover, existing
from terraform_test_plan import (
    MAX_STATE_BYTES, RELEASE_MARKER_SUFFIX, is_sse_s3, object_version, strict_json, valid_bucket_separation,
    bucket_region, verify_bucket,
)
from verify_test_release import (
    CONSOLE_SWITCH, RELEASE_FUNCTIONS, RELEASE_FUNCTION_NAMES, ReleaseRefused, check_lambda_release_plan, parse,
    product_release, require, require_live_trace_inputs, sha256, state_version, verify_run_bundle, verify_target,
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


def verify_acl_identity(inputs, account, read=None):
    acl = inputs["test_acl_identity"]
    name, version = acl["parameter_name"], acl["parameter_version"]
    args = ("ssm", "get-parameter", "--name", f"{name}:{version}", "--no-with-decryption",
            "--query", "Parameter.{ARN:ARN,Version:Version,Type:Type}")
    metadata = read(*args) if read else parse(aws(*args))
    require(metadata == {"ARN": f"arn:aws:ssm:us-east-2:{account}:parameter{name}",
                         "Version": version, "Type": "SecureString"},
            "pinned test ACL identity parameter metadata differs")


def read_state(tf, backend):
    raw = tf("state", "pull")
    state = parse(raw)
    require(state["lineage"] == backend["lineage"] and type(state["serial"]) is int
            and state["serial"] >= 0, "unexpected lineage or unprovisioned test stack")
    return raw, state


def serving_code(state):
    resources = [item for item in state["resources"]
                 if item.get("module") == "module.console" and item["mode"] == "managed"
                 and item["type"] == "aws_cloudfront_function" and item["name"] == "spa_fallback"]
    (resource,) = resources
    (instance,) = resource["instances"]
    attributes = instance["attributes"]
    require(attributes["name"] == "acq-sim-test-spa-fallback" and attributes["publish"] is True,
            "unexpected test serving function")
    return attributes["code"]


def check_live_code(path, expected):
    aws("cloudfront", "get-function", "--name", "acq-sim-test-spa-fallback", "--stage", "LIVE", str(path))
    require(path.read_bytes() == expected.encode(), "live serving code differs from Terraform")
    path.unlink()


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


def check_lambda_readback(plan, receipt, account):
    for item in plan["resource_changes"]:
        artifact = RELEASE_FUNCTIONS.get(item["address"])
        if artifact is None:
            continue
        name = RELEASE_FUNCTION_NAMES[item["address"]]
        arn = f"arn:aws:lambda:us-east-2:{account}:function:{name}"
        aws("lambda", "wait", "function-updated-v2", "--function-name", arn)
        actual = parse(aws("lambda", "get-function-configuration", "--function-name", arn))
        require(actual["FunctionArn"] == arn and actual["State"] == "Active"
                and actual["LastUpdateStatus"] == "Successful"
                and actual["CodeSha256"] == receipt["lambda_inputs"][artifact]["sha256_b64"],
                "test Lambda readback mismatch")


def resolve_smoke_runner():
    # staged_test_smoke.StagedSmokeRunner has only local fake ports. There is no
    # deployment configuration or transport that can bind it to approved test services.
    raise ReleaseRefused("approved staged test smoke runner and identity are unavailable: "
                         "missing isolated preview binding and authoritative claim/send reader")


def release_network(inputs, state):
    require(not any(k.endswith("_certificate_arn") or k in ("existing_certificate", "viewer_certificate", "external_validation", "availability_zones")
                    for k in inputs), "manual test network bindings forbidden")
    return discover(lambda *args: parse(aws(*args)), inputs, existing(state, inputs))


def deploy(bundle, digest, inventory, policy, inputs, *, smoke_runner):
    require(callable(smoke_runner), "missing staged test smoke runner")
    require(product_release(inputs) == inventory["dependencies"], "unverified product dependencies")
    account, backend = inventory["account_id"], inventory["backend"]
    bound_account, bound_role = test_identity(os.environ)
    require((account, inventory["apply_role_arn"]) == (bound_account, bound_role),
            "release evidence does not match the bound test role")
    role = bound_role.rsplit("/", 1)[1]
    identity = parse(aws("sts", "get-caller-identity"))
    require(identity["Account"] == account
            and identity["Arn"] == f"arn:aws:sts::{account}:assumed-role/{role}/test-release",
            "unexpected AWS test pipeline session")
    verify_dependencies(inventory)
    verify_acl_identity(inputs, account)
    backend_bucket = ("--bucket", backend["bucket"], "--expected-bucket-owner", account)
    region = bucket_region(lambda *args: parse(aws(*args)), backend_bucket, ReleaseRefused)
    backend_bucket = (*backend_bucket, "--region", region)
    verify_bucket(lambda *args: parse(aws(*args)), backend_bucket, region, ReleaseRefused)

    def current_state_version():
        require(bucket_region(lambda *args: parse(aws(*args)), backend_bucket, ReleaseRefused) == region,
                "backend region changed")
        obj = parse(aws("s3api", "head-object", *backend_bucket, "--key", backend["key"]))
        version = obj.get("VersionId")
        require(is_sse_s3(obj) and not obj.get("DeleteMarker") and object_version(version)
                and type(obj.get("ContentLength")) is int and 0 < obj["ContentLength"] <= MAX_STATE_BYTES,
                "current test state is not a versioned SSE-S3 object")
        return version

    version = current_state_version()
    require(state_version(lambda *args: parse(aws(*args)), backend_bucket, backend["key"]) == version,
            "ambiguous test state history")
    with TemporaryDirectory(prefix="test-release-") as directory:
        work = Path(directory)
        root = materialize(work)
        env = {key: value for key, value in os.environ.items()
               if not key.startswith(("TF_", "TEST_STACK_INPUTS", "AWS_ENDPOINT_URL", "AWS_SSE_CUSTOMER_KEY"))}
        env.update(TF_DATA_DIR=str(work / "terraform"), TF_IN_AUTOMATION="true",
                   TF_INPUT="false", TF_WORKSPACE="default", AWS_IGNORE_CONFIGURED_ENDPOINT_URLS="true")

        def tf(*args):
            return command("terraform", f"-chdir={root}", *args, env=env, timeout=900)

        tf("init", "-input=false", "-lockfile=readonly", f"-backend-config=bucket={backend['bucket']}",
           f"-backend-config=key={backend['key']}", f"-backend-config=region={region}",
           f'-backend-config=allowed_account_ids=["{account}"]',
           "-backend-config=encrypt=true", "-backend-config=use_lockfile=true")
        original, state = read_state(tf, backend)
        guard_state(state, bound_role, ReleaseRefused, backend["bucket"])
        network = release_network(inputs, state)
        require(current_state_version() == version, "test state changed during initialization")
        code = serving_code(state)
        check_live_code(work / "live.js", code)
        active = set(re.findall(r"/releases/test/([a-f0-9]{64})", code))
        require(len(active) <= 1 and digest not in active, "release is active or serving prefixes conflict")
        require_current_main()

        # An interrupted release leaves the marker in place for state reconciliation.
        # This lock spans both Terraform backend lock acquisitions and provider readback.
        marker = work / "release.json"
        marker.write_text(json.dumps({"commit": os.environ["GITHUB_SHA"], "manifest_sha256": digest,
                                      "run": os.environ["GITHUB_RUN_ID"], "serial": state["serial"]}))
        lock = (*backend_bucket, "--key", backend["key"] + RELEASE_MARKER_SUFFIX)
        held = parse(aws("s3api", "put-object", *lock, "--if-none-match", "*", "--body", str(marker),
                         "--server-side-encryption", "AES256"))
        require(is_sse_s3(held) and isinstance(held.get("ETag"), str) and held["ETag"],
                "writer reservation has invalid encryption or no ETag")

        def require_reservation():
            obj = parse(aws("s3api", "head-object", *lock))
            require(is_sse_s3(obj) and not obj.get("DeleteMarker") and obj.get("ETag") == held["ETag"],
                    "test writer reservation changed")

        require_reservation()
        receipt = stage(bundle, inventory, policy, digest)
        config = network | receipt["lambda_inputs"]
        varfile = work / "inputs.tfvars.json"

        def apply_phase(phase, expected_state, prefix, *, authorize_cutover=None):
            activation_only = phase == "static"
            require(not activation_only or callable(authorize_cutover), "missing static cutover guard")
            require(read_state(tf, backend)[0] == expected_state, "test state changed before planning")
            varfile.write_text(json.dumps(config | {"test_console_release_sha256": prefix}, allow_nan=False))
            saved = work / f"{phase}.plan"
            tf("plan", "-input=false", "-no-color", "-lock-timeout=1m",
               f"-var-file={varfile}", f"-out={saved}")
            plan_hash = sha256(saved)
            plan = parse(tf("show", "-json", str(saved)))
            guard_plan(plan, bound_role, ReleaseRefused, backend["bucket"])
            check_lambda_release_plan(plan, receipt["lambda_inputs"], prefix if activation_only else None,
                                      activation_only=activation_only,
                                      runtime_plan_sha256=policy.get("runtime_plan_sha256"))
            for item in plan["resource_changes"]:
                address = item["address"]
                if address in RELEASE_FUNCTION_NAMES:
                    require(item["change"]["after"]["function_name"] == RELEASE_FUNCTION_NAMES[address],
                            "saved plan contains a non-test Lambda target")
                elif address == CONSOLE_SWITCH:
                    require(item["change"]["after"]["name"] == "acq-sim-test-spa-fallback",
                            "saved plan contains a non-test serving target")
            require(plan.get("applyable") is True, "test plan has no authorized changes")
            observed_payloads = check_payloads(receipt, account)
            verify_dependencies(inventory)
            verify_acl_identity(inputs, account)
            require(release_network(inputs, state) == network, "test network changed")
            check_live_code(work / "live.js", code)
            require(read_state(tf, backend)[0] == expected_state, "test state changed after planning")
            require_reservation()
            require_current_main()
            require(sha256(saved) == plan_hash, "saved test plan changed")
            if activation_only:
                authorize_cutover(observed_payloads)
            print(f"Applying guarded test {phase} plan SHA-256: {plan_hash}", flush=True)
            tf("apply", "-input=false", "-no-color", "-lock-timeout=1m", str(saved))
            return plan

        installed = apply_phase("lambda", original, next(iter(active), None))
        check_lambda_readback(installed, receipt, account)
        post_code, post_state = read_state(tf, backend)
        stage_receipt = json.dumps(receipt, sort_keys=True).encode()
        request = RunnerSmokeRequest(
            repository=os.environ["GITHUB_REPOSITORY"], run_id=os.environ["GITHUB_RUN_ID"],
            reservation=held["ETag"], account=account, region=inventory["region"], environment="test",
            backend=backend["bucket"] + "/" + backend["key"], lineage=backend["lineage"],
            serial=post_state["serial"], source_commit=os.environ["GITHUB_SHA"],
            candidate_sha256=digest, stage_receipt_sha256=hash_bytes(stage_receipt).hexdigest(),
            started_at=int(time()),
        )
        check_staged_payloads(request, stage_receipt, check_payloads(receipt, account))
        check_live_code(work / "live.js", code)
        require_reservation()
        require_current_main()
        smoke = smoke_runner(request, stage_receipt)

        def authorize_cutover(observed_payloads):
            check_runner_cutover(request, stage_receipt=stage_receipt, observed_payloads=observed_payloads,
                                 smoke=smoke, now=int(time()))

        activation = apply_phase("static", post_code, digest, authorize_cutover=authorize_cutover)
        expected = next(item["change"]["after"]["code"] for item in activation["resource_changes"]
                        if item["address"] == CONSOLE_SWITCH)
        _, final_state = read_state(tf, backend)
        require(serving_code(final_state) == expected, "test state did not record the activation")
        check_live_code(work / "live.js", expected)
        check_payloads(receipt, account)
        require_current_main()
        require_reservation()
        aws("s3api", "delete-object", *lock, "--if-match", held["ETag"])
        print(f"Test release applied and static bytes activated: {digest}; browser acceptance pending.")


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
        smoke_runner = resolve_smoke_runner()
        if args.preflight:
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
                account, role = test_identity(os.environ)
                output.write(f"account_id={account}\n")
                output.write(f"role_arn={role}\n")
                output.write(f"region={inventory['region']}\n")
        else:
            deploy(args.bundle, digest, inventory, policy, inputs, smoke_runner=smoke_runner)
    except ReleaseRefused as exc:
        parser.exit(1, f"Test release refused: {exc}. Reconcile any retained writer marker before retry.\n")
    except ValueError:
        parser.exit(1, "Test release refused; check protected inputs or reconcile any retained writer marker.\n")
    except (OSError, KeyError, TypeError, AttributeError, subprocess.SubprocessError, BadZipFile, StopIteration):
        parser.exit(1, "Test release failed; inspect target state before any retry. Private plans are not published.\n")


if __name__ == "__main__":
    raise SystemExit("Retired release entry point. Use the protected deploy-product workflow.")
