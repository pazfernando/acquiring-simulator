#!/usr/bin/env python3
"""Private operator entry point for first provisioning of the canonical test stack."""
import argparse
import base64
import fcntl
from datetime import datetime, timedelta, timezone
from hashlib import sha256 as digest_bytes
from io import BytesIO
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory, mkdtemp
from zipfile import BadZipFile

from deploy_test_release import TEST_OIDC_SUBJECT, TEST_REPOSITORY
from package_candidate import LAMBDA_INPUTS, ROOT
from terraform_test_plan import (
    BUCKET, DOMAINS, FQDN, MAX_STATE_BYTES, REGION, UUID, PlanError, aws_json, is_sse_s3, matches,
    object_version, strict_json, test_deploy_role_arn, valid_bucket_separation, verify_bucket,
)
from test_lifecycle import PENDING, read_mode
from verify_test_release import (
    CONSOLE_SWITCH, DEPENDENCIES, RELEASE_FUNCTIONS, ReleaseRefused, require, require_live_trace_inputs,
    sha256, verify_bundle,
)

STATE_KEY = "acq-sim/test/stack/terraform.tfstate"
ORIGIN = f"https://github.com/{TEST_REPOSITORY}.git"
HASH = r"[a-f0-9]{64}"
OIDC = "token.actions.githubusercontent.com"
COVERAGE = {
    "bootstrap": {"account-and-writer-isolation", "state-bucket-and-history"},
    "stack": {"account-and-writer-isolation", "state-and-history", "regional-and-global-resources",
              "dns-and-certificates", "artifact-and-synthetic-dependencies", "iam-and-shared-resources"},
}


def command(*args, env=None, timeout=90):
    if env is None:
        # Git and gh need a separate provenance channel, never AWS or TF inputs.
        keys = ["PATH", "HOME", "LANG", "LC_ALL", "XDG_CONFIG_HOME"]
        if args[0] == "gh":
            keys += ["GH_CONFIG_DIR", "GH_TOKEN", "GITHUB_TOKEN"]
        env = {key: os.environ[key] for key in keys if key in os.environ}
        env["GH_PROMPT_DISABLED"] = "1"
    result = subprocess.run(args, cwd=ROOT, env=env, check=False, stdin=subprocess.DEVNULL,
                            capture_output=True, timeout=timeout)
    require(result.returncode == 0, f"{args[0]} command failed; reconcile privately before retrying")
    return result.stdout


def private(path, *, directory=False):
    path = path.absolute()
    require(path == path.resolve() and not path.is_relative_to(ROOT)
            and (path.is_dir() if directory else path.is_file())
            and path.stat().st_uid == os.getuid() and path.stat().st_mode & 0o077 == 0,
            "operator inputs and workspace must be private, owned, and outside the checkout")
    return path


def write_json(path, value):
    with path.open("x") as stream:
        json.dump(value, stream, indent=2, sort_keys=True)
        stream.write("\n")


def read_pinned(path, expected):
    path = private(path)
    raw = path.read_bytes()
    require(re.fullmatch(HASH, expected) and digest_bytes(raw).hexdigest() == expected,
            "private input differs from the independently reviewed SHA-256")
    return strict_json(raw)


def validate_target(target):
    require(target.keys() == {
        "environment", "account_id", "region", "source_commit", "state_bucket", "artifact_bucket",
        "console_bucket", "bootstrap_role", "provision_role", "run_id", "artifact_id",
        "manifest_sha256", "artifact_version", "dependency_code_sha256", "writer_freeze",
    }, "unknown first-provisioning target fields")
    account = target["account_id"]
    require(target["environment"] == "test" and target["region"] == REGION
            and re.fullmatch(r"[0-9]{12}", account), "only the pinned isolated test account and region are allowed")
    buckets = [target[name] for name in ("state_bucket", "artifact_bucket", "console_bucket")]
    require(all(re.fullmatch(BUCKET, name) for name in buckets) and len(set(buckets)) == 3,
            "state, artifact and console buckets must be distinct")
    for name in ("bootstrap_role", "provision_role"):
        role = target[name]
        require(re.fullmatch(rf"arn:aws:iam::{account}:role/[A-Za-z0-9+=,.@_-]+", role)
                and role != test_deploy_role_arn(account), "require an operator role other than the CI writer")
    freeze = target["writer_freeze"]
    require(freeze.keys() == {"reader_role", "policy_id", "content_sha256"}
            and re.fullmatch(r"arn:aws:iam::[0-9]{12}:role/[A-Za-z0-9+=,.@_-]+", freeze["reader_role"])
            and freeze["reader_role"].split(":")[4] != account
            and re.fullmatch(r"p-[A-Za-z0-9_]{8,128}", freeze["policy_id"])
            and re.fullmatch(HASH, freeze["content_sha256"]),
            "require an independently reviewed Organizations writer freeze")
    require(re.fullmatch(r"[a-f0-9]{40}", target["source_commit"])
            and re.fullmatch(HASH, target["manifest_sha256"])
            and all(re.fullmatch(r"[1-9][0-9]*", target[key]) for key in ("run_id", "artifact_id"))
            and (target["artifact_version"] is None or object_version(target["artifact_version"])),
            "invalid immutable candidate coordinates")
    pins = target["dependency_code_sha256"]
    require(pins.keys() == DEPENDENCIES.keys() and all(re.fullmatch(HASH, pin) for pin in pins.values()),
            "both reviewed synthetic backend code digests are required")


def verify_source(target):
    require(read_mode() == PENDING, "first provisioning requires the checked-in pending lifecycle")
    require(command("git", "remote", "get-url", "origin").decode().strip() == ORIGIN
            and command("git", "rev-parse", "HEAD").decode().strip() == target["source_commit"]
            and not command("git", "status", "--porcelain", "--untracked-files=all"),
            "require a clean checkout of the pinned canonical main revision")
    prefix = f"repos/{TEST_REPOSITORY}"
    repo = strict_json(command("gh", "api", prefix))
    branch = strict_json(command("gh", "api", f"{prefix}/branches/main"))
    require(repo["id"] == 1464183820 and repo["owner"]["id"] == 819418
            and repo["full_name"] == TEST_REPOSITORY and branch["protected"] is True
            and branch["commit"]["sha"] == target["source_commit"],
            "source must be current protected main in the canonical repository")
    run = strict_json(command("gh", "api", f"{prefix}/actions/runs/{target['run_id']}"))
    require(all(run.get(key) == value for key, value in {
        "id": int(target["run_id"]), "event": "push", "head_branch": "main",
        "head_sha": target["source_commit"], "run_attempt": 1, "status": "completed",
        "conclusion": "success", "path": ".github/workflows/ci.yml",
    }.items()) and run["head_repository"]["id"] == repo["id"] and run["repository"]["id"] == repo["id"],
        "candidate must come from a successful initial main CI push")


def candidate_zip(target, bundle):
    commit, run = target["source_commit"], target["run_id"]
    name = f"bundle-{commit}-{run}"
    found = command("gh", "api", f"repos/{TEST_REPOSITORY}/actions/runs/{run}/artifacts",
                    "--paginate", "--jq", f'.artifacts[] | select(.name == "{name}" and .expired == false) | .id')
    require(found.splitlines() == [target["artifact_id"].encode()], "wrong or expired initial CI artifact")
    if not bundle.exists():
        command("gh", "run", "download", run, "--repo", TEST_REPOSITORY, "--name", name,
                "--dir", str(bundle))
    require(sha256(bundle / "release-manifest.json") == target["manifest_sha256"],
            "initial bundle differs from the CI summary")
    digest = verify_bundle(bundle, {
        "source_commit": commit, "source_ref": "refs/heads/main", "repository": TEST_REPOSITORY,
        "workflow_ref": f"{TEST_REPOSITORY}/.github/workflows/ci.yml@refs/heads/main",
        "workflow_run_id": run, "workflow_run_attempt": "1",
    })
    require(digest == target["manifest_sha256"], "initial bundle changed during verification")
    return bundle / "lambda/lambda.zip"


def check_inventory(evidence, phase, target_sha, inputs_sha, now):
    require(evidence.keys() == {"phase", "target_sha256", "inputs_sha256", "checked_at", "checks"}
            and evidence["phase"] == phase and evidence["target_sha256"] == target_sha
            and evidence["inputs_sha256"] == inputs_sha
            and evidence["checks"].keys() == COVERAGE[phase], "missing target-bound custodian inventory")
    checked = datetime.fromisoformat(evidence["checked_at"])
    require(checked.utcoffset() is not None and timedelta(0) <= now - checked <= timedelta(hours=2),
            "custodian inventory is stale or not timestamped")
    require(all(check.keys() == {"result", "evidence_sha256"} and check["result"] == "clear"
                and re.fullmatch(HASH, check["evidence_sha256"]) for check in evidence["checks"].values()),
            "existing, partial, inaccessible or ambiguous inventory must be reconciled first")


def aws_environment(home, *, prefix=""):
    # Only an externally established short-lived operator session. Strip AWS
    # profiles/endpoints and Terraform overrides, including TF_CLI_ARGS and TF_VAR.
    keys = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN")
    require(all(os.environ.get(prefix + key) for key in keys), "an approved short-lived AWS session is required")
    return {**{key: os.environ[prefix + key] for key in keys}, "PATH": os.environ["PATH"], "HOME": str(home),
            "AWS_REGION": REGION, "AWS_DEFAULT_REGION": REGION, "AWS_PAGER": "",
            "AWS_CONFIG_FILE": os.devnull, "AWS_SHARED_CREDENTIALS_FILE": os.devnull,
            "AWS_IGNORE_CONFIGURED_ENDPOINT_URLS": "true", "AWS_EC2_METADATA_DISABLED": "true",
            "TF_CLI_CONFIG_FILE": os.devnull, "TF_IN_AUTOMATION": "true", "TF_INPUT": "false",
            "TF_WORKSPACE": "default", "CHECKPOINT_DISABLE": "1"}


def verify_identity(read, role_arn):
    account = role_arn.split(":")[4]
    role = role_arn.split("/")[-1]
    identity = read("sts", "get-caller-identity")
    require(identity["Account"] == account
            and re.fullmatch(rf"arn:aws:sts::{account}:assumed-role/{re.escape(role)}/[^/]+", identity["Arn"]),
            "AWS identity is not the pinned role and account")


def verify_writer_freeze(read, target):
    """Verify the separately custodied deny on the member account, even before the role exists."""
    freeze = target["writer_freeze"]
    reader = freeze["reader_role"]
    account = target["account_id"]
    verify_identity(read, reader)
    organization = read("organizations", "describe-organization")["Organization"]
    manager = organization["MasterAccountId"]
    require(organization["FeatureSet"] == "ALL" and manager == reader.split(":")[4] and manager != account,
            "writer freeze must be verified by the management account for an isolated member account")
    roots = read("organizations", "list-roots")
    require(not roots.get("NextToken") and len(roots["Roots"]) == 1
            and {"Type": "SERVICE_CONTROL_POLICY", "Status": "ENABLED"} in roots["Roots"][0]["PolicyTypes"],
            "Organizations service control policies must be enabled")
    policy_id = freeze["policy_id"]
    attached = read("organizations", "list-policies-for-target", "--target-id", account,
                    "--filter", "SERVICE_CONTROL_POLICY")
    require(not attached.get("NextToken") and any(policy["Id"] == policy_id for policy in attached["Policies"]),
            "the reviewed writer freeze is not directly attached to the test account")
    policy = read("organizations", "describe-policy", "--policy-id", policy_id)["Policy"]
    summary = policy["PolicySummary"]
    content = policy["Content"]
    expected = {
        "Version": "2012-10-17",
        "Statement": [{
            "Effect": "Deny", "Action": "*", "Resource": "*",
            "Condition": {"ArnEquals": {"aws:PrincipalArn": test_deploy_role_arn(account)}},
        }],
    }
    require(summary["Id"] == policy_id and summary["Type"] == "SERVICE_CONTROL_POLICY"
            and summary["AwsManaged"] is False and digest_bytes(content.encode("utf-8")).hexdigest()
            == freeze["content_sha256"] and strict_json(content) == expected,
            "the attached writer freeze differs from the independently reviewed scoped deny")


def bucket_args(target, field):
    return ("--bucket", target[field], "--expected-bucket-owner", target["account_id"])


def owned_bucket_absent(read, target, field):
    buckets = read("s3api", "list-buckets")["Buckets"]
    require(all(bucket["Name"] != target[field] for bucket in buckets),
            "target bucket already exists in the test account")


def verify_private_bucket(read, target, field):
    args = bucket_args(target, field)
    verify_bucket(read, args, REGION, ReleaseRefused)
    public = read("s3api", "get-public-access-block", *args)["PublicAccessBlockConfiguration"]
    require(public == dict.fromkeys(("BlockPublicAcls", "IgnorePublicAcls",
                                    "BlockPublicPolicy", "RestrictPublicBuckets"), True)
            and read("s3api", "get-bucket-policy-status", *args)["PolicyStatus"]["IsPublic"] is False,
            "bucket privacy could not be verified")


def verify_fresh_backend(read, target):
    verify_private_bucket(read, target, "state_bucket")
    # Successful owner-bound enumeration of the entire dedicated bucket. A
    # HEAD 404, missing lineage, or inaccessible listing is not evidence.
    listing = read("s3api", "list-object-versions", *bucket_args(target, "state_bucket"))
    require(listing.get("IsTruncated", False) is False and not listing.get("NextToken")
            and not listing.get("CommonPrefixes"), "ambiguous state bucket version listing")
    for entry in listing.get("Versions", []):
        require(entry["Key"] == STATE_KEY + ".tflock" and entry["IsLatest"] is False,
                "state bucket has existing state, an active lock, a marker or other resources")
    for entry in listing.get("DeleteMarkers", []):
        require(entry["Key"] == STATE_KEY + ".tflock",
                "state bucket has historical state, release markers or other resources")


def verify_stack_inputs(inputs, target, variables):
    account = target["account_id"]
    expected = {
        "environment": "test", "aws_account_id": account, "aws_region": REGION,
        "github_oidc_subject": TEST_OIDC_SUBJECT,
        "state_bucket_arn": "arn:aws:s3:::" + target["state_bucket"], "state_key": STATE_KEY,
        "console_bucket_name": target["console_bucket"], "release_artifact_bucket_name": target["artifact_bucket"],
    }
    require(inputs.keys() <= variables - (LAMBDA_INPUTS.keys() | {"test_console_release_sha256"})
            and all(inputs.get(key) == value for key, value in expected.items())
            and valid_bucket_separation(inputs, target["state_bucket"]), "stack inputs escape the reviewed test target")
    require(inputs.get("create_oidc_provider") is False and inputs.get("existing_oidc_provider_arn") ==
            f"arn:aws:iam::{account}:oidc-provider/{OIDC}",
            "first provisioning requires the separately managed account-local OIDC provider")
    require_live_trace_inputs(inputs, account)
    names = [inputs[f"{domain}_fqdn"] for domain in DOMAINS]
    require(all(matches(FQDN, name) for name in names) and "execute-api" not in inputs["api_fqdn"],
            "test DNS names must be canonical lowercase FQDNs")
    require(len(set(names)) == len(names), "test DNS names must be distinct")
    return set(names)


def verify_prerequisites(read, inputs, target, names):
    owned_bucket_absent(read, target, "console_bucket")
    records = read("route53", "list-resource-record-sets", "--hosted-zone-id", inputs["dns_zone_id"])
    require(records.get("IsTruncated", False) is False and not records.get("NextToken")
            and all(record["Name"].rstrip(".").lower() not in names for record in records["ResourceRecordSets"]),
            "planned test DNS names are occupied or could not be enumerated")
    roles = read("iam", "list-roles", "--path-prefix", "/")
    require(not roles.get("NextToken") and all(role["Arn"] != test_deploy_role_arn(target["account_id"])
                for role in roles["Roles"]), "test release role already exists or IAM inventory is incomplete")
    providers = read("iam", "list-open-id-connect-providers")["OpenIDConnectProviderList"]
    found = [provider["Arn"] for provider in providers if provider["Arn"].endswith("/" + OIDC)]
    provider_arn = inputs["existing_oidc_provider_arn"]
    require(found == [provider_arn], "the reviewed external OIDC provider must exist")
    provider = read("iam", "get-open-id-connect-provider", "--open-id-connect-provider-arn", provider_arn)
    require(provider["Url"] == OIDC and "sts.amazonaws.com" in provider["ClientIDList"],
            "the reviewed external OIDC provider must support the test role's issuer and audience")
    for name in DEPENDENCIES:
        prefix = f"arn:aws:apigateway:{REGION}:lambda:path/2015-03-31/functions/"
        matched = re.fullmatch(
            rf"{re.escape(prefix)}(arn:aws:lambda:{REGION}:{target['account_id']}:function:"
            r"[A-Za-z0-9_-]+:[1-9][0-9]*)/invocations", inputs[f"{name}_backend_lambda_invoke_arn"])
        require(matched is not None and inputs[f"{name}_backend_lambda_name"] == matched[1].split(":")[-2],
                "synthetic backend must be pinned to a same-account numeric Lambda version")
        arn = matched[1]
        live = read("lambda", "get-function-configuration", "--function-name", arn)
        code = base64.b64encode(bytes.fromhex(target["dependency_code_sha256"][name])).decode("ascii")
        require(live["FunctionArn"] == arn and live.get("State") == "Active" and live["CodeSha256"] == code,
                "pinned synthetic backend version or code bytes differ")


def artifact_coordinates(read, path, target):
    verify_private_bucket(read, target, "artifact_bucket")
    version = target["artifact_version"]
    require(object_version(version), "supply the custodian-verified initial ZIP object version")
    key = f"releases/test/{target['manifest_sha256']}/lambda.zip"
    checksum = base64.b64encode(bytes.fromhex(sha256(path))).decode("ascii")
    requested = (*bucket_args(target, "artifact_bucket"), "--key", key, "--checksum-mode", "ENABLED")
    metadata = read("s3api", "head-object", *requested, "--version-id", version)
    require(metadata["VersionId"] == version and metadata["ChecksumSHA256"] == checksum
            and metadata["ContentLength"] == path.stat().st_size and is_sse_s3(metadata),
            "initial S3 Lambda ZIP version does not match the verified main ZIP")
    return {"bucket": target["artifact_bucket"], "key": key, "version": version, "sha256_b64": checksum}


def data_only(module):
    return (all(resource["mode"] == "data" for resource in module.get("resources", []))
            and all(data_only(child) for child in module.get("child_modules", [])))


def check_create_plan(plan, phase, artifact=None):
    prior = plan.get("prior_state") or {}
    require(re.fullmatch(r"1\.[0-9]+", plan["format_version"]) and plan["terraform_version"] == "1.17.2"
            and plan.get("applyable") is True and plan.get("complete") is True
            and plan.get("errored") is False and not any(plan.get(key) for key in (
                "resource_drift", "deferred_changes", "action_invocations"))
            and data_only(prior.get("values", {}).get("root_module", {})),
            "plan is incomplete, contains drift/actions, or has prior managed resources")
    changes = {}
    for item in plan["resource_changes"]:
        change = item["change"]
        require(not item.get("previous_address") and not change.get("importing")
                and not item.get("deposed") and item["address"] not in changes,
                "first provisioning cannot move, import or decommission resources")
        if item["mode"] == "data":
            require(change["actions"] in (["read"], ["no-op"]), "unexpected data action")
            continue
        require(item["mode"] == "managed" and change["actions"] == ["create"] and change["before"] is None,
                "first provisioning requires only creates on the fresh root")
        require(item["type"] != "aws_iam_openid_connect_provider",
                "first provisioning cannot manage the separately custodied OIDC provider")
        if item["type"] == "aws_route53_record":
            require(change["after"].get("allow_overwrite") is not True
                    and not change.get("after_unknown", {}).get("allow_overwrite"),
                    "first provisioning cannot overwrite DNS records")
        changes[item["address"]] = change["after"]
    if phase == "bootstrap":
        require("aws_s3_bucket.state" in changes, "bootstrap plan does not create the state bucket")
    else:
        for address in RELEASE_FUNCTIONS:
            require(all(changes[address].get(field) == artifact[key] for field, key in {
                "s3_bucket": "bucket", "s3_key": "key", "s3_object_version": "version",
                "source_code_hash": "sha256_b64",
            }.items()), "planned Lambda does not bind the verified ZIP version")
        require("/releases/test/" not in changes[CONSOLE_SWITCH]["code"],
                "first provisioning cannot activate a console candidate")
    return sorted(changes)


def execute_phase(args, target, work, scratch, bundle):
    phase, operation = args.operation.split("-")
    stack = phase == "stack"
    require((args.inputs is not None) == stack and (args.inputs_sha256 is not None) == stack,
            "only stack operations require separately pinned private stack inputs")
    evidence = read_pinned(args.inventory, args.inventory_sha256)
    check_inventory(evidence, phase, args.target_sha256, args.inputs_sha256, datetime.now(timezone.utc))
    plan_file, receipt_file, attempted = (work / f"{phase}.{suffix}" for suffix in
                                          ("tfplan", "review.json", "apply-attempted"))
    require(not attempted.exists(), "previous apply attempt requires reconciliation; do not retry")
    require(not (work / "bootstrap-sse-s3.tfstate").exists() or stack,
            "existing local bootstrap state requires reconciliation")
    if operation == "apply":
        receipt = read_pinned(receipt_file, args.approved_review_sha256 or "")
        require(all(receipt[key] == value for key, value in {
            "phase": phase, "target_sha256": args.target_sha256, "inventory_sha256": args.inventory_sha256,
            "inputs_sha256": args.inputs_sha256, "plan_sha256": sha256(private(plan_file)),
        }.items()), "approval does not name this exact saved plan and target")
    else:
        require(not plan_file.exists() and not receipt_file.exists() and args.approved_review_sha256 is None,
                "use a fresh workspace for a new plan; never replace a saved plan")
    archive = command("git", "archive", target["source_commit"], "infra/terraform")
    with tarfile.open(fileobj=BytesIO(archive)) as source:
        source.extractall(scratch, filter="data")
    root = scratch / "infra/terraform" / ("envs/stack" if stack else "bootstrap-sse-s3")
    env = aws_environment(scratch)
    freeze_env = aws_environment(scratch, prefix="ACQ_FREEZE_READER_")

    def read(*values):
        return aws_json(env, "Provisioning readback", *values)

    def verify_freeze():
        verify_writer_freeze(
            lambda *values: aws_json(freeze_env, "Organizations writer-freeze readback", *values), target)

    def tf(*values):
        return command("terraform", f"-chdir={root}", *values, env=env, timeout=3600)

    verify_identity(read, target["provision_role" if stack else "bootstrap_role"])
    account = target["account_id"]
    if stack:
        inputs = read_pinned(args.inputs, args.inputs_sha256)
        variables = set().union(*(re.findall(r'^variable "([^"]+)"', file.read_text(), re.M)
                                  for file in root.glob("*.tf")))
        names = verify_stack_inputs(inputs, target, variables)
        artifact = artifact_coordinates(read, candidate_zip(target, bundle), target)
        inputs.update(dict.fromkeys(LAMBDA_INPUTS, artifact))
        backend = (f"-backend-config=bucket={target['state_bucket']}", f"-backend-config=key={STATE_KEY}",
                   f"-backend-config=region={REGION}", f'-backend-config=allowed_account_ids=["{account}"]',
                   "-backend-config=encrypt=true", "-backend-config=use_lockfile=true")
    else:
        inputs = {"aws_account_id": account, "state_bucket_name": target["state_bucket"],
                  "trusted_principal_arns": sorted({target["bootstrap_role"], target["provision_role"],
                                                    test_deploy_role_arn(account)})}
        backend = (f"-backend-config=path={work / 'bootstrap-sse-s3.tfstate'}",)
        artifact = None

    def freshness():
        if stack:
            verify_fresh_backend(read, target)
            verify_prerequisites(read, inputs, target, names)
        else:
            owned_bucket_absent(read, target, "state_bucket")
        verify_freeze()

    freshness()
    tf("init", "-input=false", "-lockfile=readonly", *backend)
    freshness()
    var_file = scratch / "private.tfvars.json"
    write_json(var_file, inputs)
    if operation == "plan":
        tf("plan", "-input=false", "-lock-timeout=30s", f"-var-file={var_file}", f"-out={plan_file}")
    changes = check_create_plan(strict_json(tf("show", "-json", str(plan_file))), phase, artifact)
    if operation == "plan":
        write_json(receipt_file, {
            "phase": phase, "target_sha256": args.target_sha256, "inventory_sha256": args.inventory_sha256,
            "inputs_sha256": args.inputs_sha256, "plan_sha256": sha256(private(plan_file)), "creates": changes,
        })
        print(f"Review {phase}.tfplan and {phase}.review.json privately. Review SHA-256: {sha256(receipt_file)}")
        return
    require(changes == receipt["creates"] and sha256(plan_file) == receipt["plan_sha256"],
            "reviewed plan changed")
    verify_source(target)
    freshness()
    check_inventory(evidence, phase, args.target_sha256, args.inputs_sha256, datetime.now(timezone.utc))
    attempted.touch(exist_ok=False)
    tf("apply", "-input=false", "-lock-timeout=30s", str(plan_file))
    verify_freeze()
    if stack:
        meta = read("s3api", "head-object", *bucket_args(target, "state_bucket"), "--key", STATE_KEY)
        require(is_sse_s3(meta) and object_version(meta["VersionId"])
                and 0 < meta["ContentLength"] <= MAX_STATE_BYTES, "applied state readback failed")
        state = strict_json(tf("state", "pull"))
        require(re.fullmatch(UUID, state["lineage"]) and state["resources"]
                and read("s3api", "head-object", *bucket_args(target, "state_bucket"),
                         "--key", STATE_KEY)["VersionId"] == meta["VersionId"],
                "applied state lineage or version is ambiguous")
        write_json(work / "stack.state-metadata.json", {
            "account_id": account, "region": REGION, "bucket": target["state_bucket"], "key": STATE_KEY,
            "version": meta["VersionId"], "lineage": state["lineage"], "serial": state["serial"],
            "apply_role_arn": test_deploy_role_arn(account), "approved_review_sha256": args.approved_review_sha256,
            "writer_freeze_policy_id": target["writer_freeze"]["policy_id"],
            "writer_freeze_content_sha256": target["writer_freeze"]["content_sha256"],
        })
        print("Initial stack applied and real state metadata captured. Console release activation remains pending.")
    else:
        verify_fresh_backend(read, target)
        print("State bucket initialized. Preserve private bootstrap state; the test stack is not deployed.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("verify-bundle", "bootstrap-plan", "bootstrap-apply",
                                               "stack-plan", "stack-apply"))
    for name in ("work", "target"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    parser.add_argument("--target-sha256", required=True)
    parser.add_argument("--inventory", type=Path)
    parser.add_argument("--inventory-sha256")
    parser.add_argument("--inputs", type=Path)
    parser.add_argument("--inputs-sha256")
    parser.add_argument("--approved-review-sha256")
    args = parser.parse_args()
    os.umask(0o077)
    try:
        require(not os.environ.get("CI") and not os.environ.get("GITHUB_ACTIONS"),
                "first provisioning is operator-only")
        target = read_pinned(args.target, args.target_sha256)
        validate_target(target)
        work = private(args.work, directory=True)
        if args.operation != "verify-bundle":
            require(args.inventory is not None and args.inventory_sha256 is not None,
                    "reviewed custodian inventory is required")
        with (work / "operator.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            verify_source(target)
            bundle = work / "bundle"
            if args.operation == "verify-bundle":
                path = candidate_zip(target, bundle)
                print(f"Verified initial lambda/lambda.zip SHA-256: {sha256(path)}")
            elif args.operation.endswith("-apply"):
                # Preserve Terraform's emergency local state if a remote
                # state write fails, including on an interrupted apply.
                scratch = Path(mkdtemp(prefix=f"{args.operation}-", dir=work))
                execute_phase(args, target, work, scratch, bundle)
            else:
                with TemporaryDirectory(prefix="operator-", dir=work) as directory:
                    execute_phase(args, target, work, Path(directory), bundle)
    except ReleaseRefused as exc:
        print(f"First provisioning refused: {exc}", file=sys.stderr)
        return 1
    except (PlanError, ValueError, KeyError, TypeError, AttributeError, OSError, BadZipFile,
            subprocess.TimeoutExpired, tarfile.TarError):
        # Neither Terraform plan/diagnostics nor service payloads may reach logs.
        print("First provisioning refused: invalid inputs, unavailable readback or failed tool. "
              "If apply was attempted, preserve state and reconcile privately.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
