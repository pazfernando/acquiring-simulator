#!/usr/bin/env python3
"""Plan the test stack or apply independently approved bytes on protected main, in GitHub Actions."""
import base64
from contextlib import contextmanager
from email.utils import parsedate_to_datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import time
import test_preview
from tempfile import mkdtemp, TemporaryDirectory
from zipfile import BadZipFile

from deploy_test_release import TEST_REPOSITORY, provenance_env, require_current_main, verify_acl_identity
from terraform_test_plan import (
    BACKENDS, BUCKET, INIT_TIMEOUT, LOCK_CLEANUP_TIMEOUT, PLAN_TIMEOUT, PlanError, REGION, SESSION, check_scope,
    aws_json, backend_binding, interrupted, is_sse_s3, matches, object_version, read_state, stack_inputs, strict_json,
    PLAN_PREFIX, TEST_VARIABLES, backend_args, verify_bucket, SESSION_SECONDS, AWS_TIMEOUT, standalone_plan,
)
from test_terraform_root import guard_plan, materialize
from verify_test_release import (
    CODE_FIELDS, CONSOLE_SWITCH, RELEASE_FUNCTIONS, ReleaseRefused, product_release, require,
    history, plan_configuration, sha256, state_version, validate_builds, verify_bundle, verify_truststores,
)

HASH = r"[a-f0-9]{64}"
CANDIDATE = rf"[1-9][0-9]*:[1-9][0-9]*:{HASH}"
APPLY_TIMEOUT = 720
APPLY_GRACE = 60
RECOVERY_TIMEOUT = 180  # Preserve the conservative recovery budget.


def require_budget(environ, seconds):
    start = environ.get("TEST_BUDGET_START", "")
    require(matches(r"[0-9]+", start), "missing test job clock")
    elapsed = time.clock_gettime(time.CLOCK_BOOTTIME) - int(start)
    require(0 <= elapsed <= SESSION_SECONDS - seconds - 30, "insufficient test session or recovery budget")


def command(*args, env=None, timeout=90, cwd=None):
    if env is None or args[0] == "gh":
        env = provenance_env(args[0])
    result = subprocess.run(args, env=env, cwd=cwd, timeout=timeout, check=False, stdin=subprocess.DEVNULL,
                            capture_output=True)
    require(result.returncode == 0, f"{args[0]} did not complete successfully")
    return result.stdout


def verify_source(environ, event="workflow_dispatch"):
    require(environ.get("GITHUB_ACTIONS") == "true" and environ.get("GITHUB_EVENT_NAME") == event
            and environ.get("GITHUB_REPOSITORY") == TEST_REPOSITORY
            and environ.get("GITHUB_REF") == "refs/heads/main"
            and environ.get("GITHUB_REF_PROTECTED") == "true"
            and environ.get("GITHUB_RUN_ATTEMPT") == "1",
            "unexpected trigger or unprotected test revision")
    require(command("git", "rev-parse", "HEAD").decode().strip() == environ["GITHUB_SHA"],
            "checked-out source differs from the dispatch")
    require_current_main()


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
    ids = found.decode().splitlines()
    require(len(ids) == 1 and matches("[1-9][0-9]*", ids[0]) and (artifact_id is None or ids == [artifact_id]),
            "wrong or expired initial CI artifact")
    bundle = work / "bundle"
    command("gh", "run", "download", run, "--repo", TEST_REPOSITORY, "--name", name, "--dir", str(bundle))
    require(command("gh", "api", prefix + "/artifacts", "--paginate", "--jq",
                    f'.artifacts[] | select(.name == "{name}" and .expired == false) | .id') == found,
            "CI artifact changed during download")
    digest = verify_bundle(bundle, {
        "source_commit": commit, "source_ref": "refs/heads/main", "repository": TEST_REPOSITORY,
        "workflow_ref": f"{TEST_REPOSITORY}/.github/workflows/ci.yml@refs/heads/main",
        "workflow_run_id": run, "workflow_run_attempt": "1",
    })
    require(matches(HASH, digest) and (manifest is None or digest == manifest),
            "initial bundle differs from the dispatch manifest")
    return bundle / "lambda/lambda.zip", ids[0], digest


def candidate_run(commit):
    require(matches("[a-f0-9]{40}", commit), "invalid test release revision")
    result = github("actions/workflows/ci.yml/runs?branch=main&event=push&head_sha=" + commit)
    require(result["total_count"] == 1 and len(result["workflow_runs"]) == 1, "ambiguous initial CI run")
    run = str(result["workflow_runs"][0]["id"])
    require(matches("[1-9][0-9]*", run), "invalid initial CI run")
    return run


def verified_runtime(env, basic):
    candidate = env["CANDIDATE"]
    with TemporaryDirectory(dir=env["RUNNER_TEMP"]) as tmp:
        candidate_zip(Path(tmp), env["GITHUB_SHA"], *candidate.split(":"))
        return product_release(basic | {"candidate": candidate}, Path(tmp) / "bundle")


def resolve_package(read, work, binding, inputs, commit):
    run = candidate_run(commit)
    path, artifact_id, digest = candidate_zip(work, commit, run, None, None)
    account = binding["account"]
    bucket = inputs["release_artifact_bucket_name"]
    args = ("--bucket", bucket, "--expected-bucket-owner", account)
    key = f"releases/test/{digest}/lambda.zip"
    versions, deletes = history(read, args, key)
    require(not deletes and len(versions) == 1 and versions[0]["Key"] == key and versions[0]["IsLatest"],
            "missing or ambiguous immutable publication; reconcile before retry")
    artifact = verify_artifact(read, path, {"bucket": bucket, "key": key, "version": versions[0]["VersionId"]},
                               account)
    return artifact, [run, artifact_id]


def verify_absent_bucket(env, bucket_args):
    result = subprocess.run(["aws", "--region", REGION, "--output", "json", "s3api",
                             "get-bucket-location", *bucket_args], env=env, capture_output=True,
                            stdin=subprocess.DEVNULL, timeout=30, check=False)
    require(result.returncode == 254 and re.match(
        rb"\s*An error occurred \(NoSuchBucket\) when calling the GetBucketLocation operation:",
        result.stderr), "console bucket exists or its absence could not be established")


def verify_private_bucket(read, bucket_args):
    region = bucket_args[bucket_args.index("--region") + 1] if "--region" in bucket_args else REGION
    verify_bucket(read, bucket_args, region, PlanError)
    public = read("s3api", "get-public-access-block", *bucket_args)["PublicAccessBlockConfiguration"]
    require(public == dict.fromkeys(("BlockPublicAcls", "IgnorePublicAcls",
                                    "BlockPublicPolicy", "RestrictPublicBuckets"), True)
            and read("s3api", "get-bucket-policy-status", *bucket_args)["PolicyStatus"]["IsPublic"] is False,
            "test bucket privacy could not be verified; check public blocks and bucket policy")


def reject_known_conflicts(binding):
    # Known conflicts can veto inspection, but no review can authorize it.
    for (account, role, name, key), evidence in BACKEND_REVIEWS.items():
        if account != binding["account"]:
            continue
        if evidence.get("history") is not None:
            require(isinstance(evidence["history"], list) and all(matches(BUCKET, name)
                    for name in evidence["history"]), "ambiguous historical exclusions")
            test_preview.check_exclusions(binding, evidence["history"])
        if name == binding["state_bucket"]:
            require(evidence.get("region", binding["backend_region"]) == binding["backend_region"],
                    "conflicting backend location")
            if role == binding["role"] and key == binding["state_key"]:
                require(all(k not in evidence or evidence[k] is True for k in (
                    "active_backend", "transport_enforced", "recovery_denied", "state_equivalent_access")),
                    "conflicting diagnostic isolation evidence")


def diagnostic_isolation(read, binding, bucket, version):
    """Recognize explicit denies only, never infer isolation from a non-public bucket."""
    reject_known_conflicts(binding)
    policy = strict_json(read("s3api", "get-bucket-policy", *bucket)["Policy"])
    arn = "arn:aws:s3:::" + binding["state_bucket"]
    prefix = f"first-test/{binding['state_bucket']}/"
    tls = recovery = False
    for statement in policy["Statement"]:
        if statement.get("Effect") != "Deny" or set(statement) - {
                "Sid", "Effect", "Principal", "Action", "Resource", "Condition"}:
            continue
        principal = statement["Principal"]
        actions = statement["Action"]
        resources = statement["Resource"]
        require(isinstance(actions, (str, list)) and isinstance(resources, (str, list)),
                "ambiguous diagnostic policy")
        actions = {actions} if isinstance(actions, str) else set(actions)
        resources = {resources} if isinstance(resources, str) else set(resources)
        everyone = principal in ("*", {"AWS": "*"})
        if (everyone and "s3:*" in actions and {arn, arn + "/*"} <= resources
                and statement.get("Condition") == {"Bool": {"aws:SecureTransport": "false"}}):
            tls = True
        if ((everyone or principal == {"AWS": binding["role"]}) and "Condition" not in statement
                and (actions & {"s3:*", "s3:GetObject*"} or {"s3:GetObject", "s3:GetObjectVersion"} <= actions)
                and resources & {arn + "/first-test/*", arn + "/" + prefix + "*",
                                 arn + "/" + prefix + "stack/incidents/*"}):
            recovery = True
    require(tls and recovery, "unverified diagnostic transport or recovery isolation")

    # Inspect metadata only. A lost state with surviving writer/incident
    # records is not a new stack, even when the state listing is empty.
    versions, markers = history(read, bucket, prefix)
    require(not markers and (version is not None or not versions),
            "ambiguous recovery history; reconcile privately")
    for phase in ("stack", "product"):
        scope = prefix + phase + "/"
        validate_attempts([v for v in versions if v["Key"].startswith(scope)], scope + "attempts/")
    require(all(v["Key"].startswith((prefix + "stack/", prefix + "product/")) for v in versions),
            "unknown recovery records; reconcile privately")


def observe_backend(read, env, work, binding, bucket, *, native_locks=None):
    verify_private_bucket(read, bucket)
    preview = binding.get("preview", False)
    version = state_version(read, bucket, binding["state_key"], diagnostic=preview, native_locks=native_locks)
    if preview:
        diagnostic_isolation(read, binding, bucket, version)
    if version is None:
        return None
    return read_state(env, binding | {"state_version": version}, work)


def check_attempts(read, private, prefix, plan_run):
    # Retain the old one-shot marker as a stop signal. New attempts are
    # immutable pairs; missing completion (including cancellation) blocks all writers.
    versions, deletes = history(read, private, prefix + "/attempt")
    attempts = prefix + "/attempts/"
    require(not deletes, "previous apply incident; reconcile privately")
    keys = validate_attempts(versions, attempts)
    require(f"{attempts}{plan_run}/start" not in keys, "previous apply consumed this plan")


def validate_attempts(versions, attempts):
    keys = {item["Key"] for item in versions}
    require(len(keys) == len(versions)
            and all(item["IsLatest"] and re.fullmatch(re.escape(attempts) + r"[1-9][0-9]*/(start|success)",
                                                      item["Key"]) for item in versions)
            and {key.rsplit("/", 1)[0] for key in keys if key.endswith("/start")}
            == {key.rsplit("/", 1)[0] for key in keys if key.endswith("/success")},
            "previous apply incident; reconcile privately")
    return keys


def dependencies(read, inputs, expected=None):
    validate_builds(expected, inputs["aws_account_id"])
    observed = {}
    for name in BACKENDS:
        arn = inputs[f"{name}_backend_lambda_invoke_arn"].split("/")[3]
        live = read("lambda", "get-function-configuration", "--function-name", arn)
        build = expected[name]
        require(build["function_arn"] == arn
                and base64.b64encode(bytes.fromhex(build["code_sha256"])).decode() == live["CodeSha256"]
                and live["FunctionArn"] == arn and live.get("State") == "Active"
                and live.get("LastUpdateStatus", "Successful") == "Successful",
                "invalid synthetic dependency version")
        observed[name] = live["CodeSha256"]
    return observed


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


def check_plan(plan, binding, inputs, fresh, read, env):
    require(fresh == (binding.get("state") is None), "inconsistent stack observation")
    require(matches(r"1\.[0-9]+", plan["format_version"]) and plan["terraform_version"] == "1.17.2"
            and plan.get("complete") is True and plan.get("errored") is False
            and not any(plan.get(key) for key in ("resource_drift", "deferred_changes", "action_invocations")),
            "incomplete plan, drift or unsupported actions")
    guard_plan(plan, binding["role"], PlanError, binding["state_bucket"])
    changes, dns, installs = {}, set(), []
    for item in plan["resource_changes"]:
        address, change = item["address"], item["change"]
        actions = change["actions"]
        require(not item.get("previous_address") and change.get("importing") is None
                and not item.get("deposed") and address not in changes, "move, import or deposed resource")
        if item["mode"] == "data":
            require(actions in (["read"], ["no-op"]), "unexpected data action")
            continue
        create = actions == ["create"]
        before, after = change["before"], change["after"]
        require(item["mode"] == "managed" and isinstance(after, dict) and (
            (create and before is None) or
            (not fresh and isinstance(before, dict) and actions in (["no-op"], ["update"]))
        ), "unsupported managed change or existing resource in fresh plan")
        changes[address] = actions
        if item["type"].startswith("aws_s3"):
            # Console settings reference the bucket ID, unknown on creation.
            console = inputs["console_bucket_name"]
            pending = create and item["type"] != "aws_s3_bucket" and change.get("after_unknown", {}).get("bucket")
            require(address.startswith("module.console.") and (create or before.get("bucket") == console)
                    and (after.get("bucket") == console or pending), "unexpected S3 management")
            if create and item["type"] == "aws_s3_bucket":
                verify_absent_bucket(env, ("--bucket", after["bucket"], "--expected-bucket-owner", binding["account"]))
        if item["type"] == "aws_route53_record":
            unknown = change.get("after_unknown", {})
            if create and binding.get("discover_network") and address == "aws_route53_record.validation[0]":
                # ACM selects the challenge name after issuance is requested.
                # Only native CREATE is safe here: never UPSERT an unknown name.
                require(None in (inputs["existing_certificate"], inputs["viewer_certificate"])
                        and inputs["external_validation"] is None and after.get("allow_overwrite") is False
                        and after.get("type") == "CNAME" and after.get("zone_id") == inputs["dns_zone_id"]
                        and not any(unknown.get(k) for k in ("allow_overwrite", "zone_id", "type"))
                        and unknown.get("name") is True, "unsafe ACM challenge")
                continue
            if address == "aws_route53_record.validation[0]":
                require(actions == ["no-op"], "validation record mutation forbidden")
            require(after.get("allow_overwrite") is False
                    and not any(unknown.get(k) for k in ("allow_overwrite", "zone_id", "type", "name"))
                    and isinstance(after.get("name"), str) and after["name"].rstrip(".")
                    and after["zone_id"] == inputs["dns_zone_id"], "DNS overwrite or unexpected zone")
            if create:
                dns.add((after["name"].lower().rstrip("."), after["type"]))
            else:
                require(all(before[field] == after[field] for field in ("name", "type", "zone_id")),
                        "DNS identity change")
        if address in RELEASE_FUNCTIONS:
            artifact = inputs[RELEASE_FUNCTIONS[address]]
            require(all(after.get(field) == artifact[key] for field, key in CODE_FIELDS.items()),
                    "planned Lambda differs from stack artifact")
            if create or any(before.get(field) != after[field] for field in CODE_FIELDS):
                installs.append(artifact)
        if address == CONSOLE_SWITCH and actions != ["no-op"]:
            require("/releases/test/" not in after["code"] and
                    (create or "/releases/test/" not in before["code"]),
                    "manual provisioning cannot switch the active console release")
    require(set(RELEASE_FUNCTIONS) | {CONSOLE_SWITCH} <= changes.keys(), "missing stack release resources")
    if plan.get("applyable") is False and all(action == ["no-op"] for action in changes.values()):
        return None
    require(plan.get("applyable") is True, "plan cannot be applied")
    if dns:
        records = read("route53", "list-resource-record-sets", "--hosted-zone-id", inputs["dns_zone_id"])
        require(not records.get("IsTruncated") and not records.get("NextToken")
                and not any(name == record["Name"].lower().rstrip(".")
                            and (kind == record["Type"] or "CNAME" in (kind, record["Type"]))
                            for name, kind in dns for record in records["ResourceRecordSets"]),
                "test DNS collision")
    return installs


def verify_installs(environ, work, read, installs, plan_run, account):
    if not installs:
        return
    package = strict_json(environ["LAMBDA_PACKAGE"])
    run, artifact_id = package.get("run"), package.get("artifact_id")
    manifest = package["key"].split("/")[2]
    require(all(matches(r"[1-9][0-9]*", value) for value in (run, artifact_id)) and matches(HASH, manifest)
            and run not in {plan_run, environ["GITHUB_RUN_ID"]}, "missing independent CI run/artifact_id in LAMBDA_PACKAGE")
    artifact = installs[0]
    require(all(item == artifact for item in installs)
            and artifact["key"] == f"releases/test/{manifest}/lambda.zip", "unexpected candidate object")
    path, _, _ = candidate_zip(work, environ["GITHUB_SHA"], run, artifact_id, manifest)
    require(verify_artifact(read, path, artifact, account) == artifact, "candidate checksum differs from plan")


def fingerprint(payload):
    return hashlib.sha256(json.dumps(payload, sort_keys=True, allow_nan=False).encode()).hexdigest()


def github(path):
    # Read all pages. Multiple JSON documents fail strict parsing rather
    # than silently treating the first page as complete approval history.
    pages = ("--paginate",) if path.endswith("/approvals") else ()
    return strict_json(command("gh", "api", f"repos/{TEST_REPOSITORY}/{path}", *pages))


def matches_id(value, expected):
    return type(value) is int and value > 0 and value == expected


def human(user, expected_id, login):
    return (user.get("type") == "User" and matches_id(user.get("id"), expected_id)
            and user.get("login") == login)


def reject_bypass(value):
    """Check nested authorization evidence without restricting unrelated metadata."""
    if isinstance(value, dict):
        for key, child in value.items():
            if "bypass" in key.lower():
                require(child is False, "conflicting bypass evidence")
            reject_bypass(child)
    elif isinstance(value, list):
        for child in value:
            reject_bypass(child)


def require_job_attribution(run, history, *, jobs=("plan", "apply")):
    # The run-level list has no trusted link to each dependent job.
    # Even different comments or distinct-looking rows cannot supply it.
    phases = " and ".join(job.upper() for job in jobs)
    raise ReleaseRefused(f"independent native {phases} job attribution unavailable")


def review_baseline(run, *, baseline=None, terminal_plan=False):
    """Bind the PLAN count and stable protection identities, not review metadata."""
    gate = github("environments/test")
    reject_bypass(gate)
    policy = gate["deployment_branch_policy"]
    require(gate["name"] == "test" and type(gate["id"]) is int and gate["id"] > 0
            and gate.get("can_admins_bypass") is False
            and policy["protected_branches"] is True and policy["custom_branch_policies"] is False,
            "unverified test Environment protection")
    rules = {}
    for rule in gate["protection_rules"]:
        kind = rule["type"]
        require(kind in ("required_reviewers", "branch_policy", "wait_timer") and kind not in rules
                and type(rule["id"]) is int and rule["id"] > 0, "invalid protection rule")
        rules[kind] = rule["id"]
        if kind == "required_reviewers":
            reviewers = rule["reviewers"]
            require(rule["prevent_self_review"] is True and len(reviewers) == 1
                    and reviewers[0]["type"] == "User"
                    and human(reviewers[0]["reviewer"], 819418, "pazfernando"), "unsafe native review rules")
        if kind == "wait_timer":
            rules["minutes"] = rule["wait_timer"]
            require(type(rules["minutes"]) is int and rules["minutes"] >= 0, "invalid wait timer")
    require("required_reviewers" in rules, "missing native reviewer rule")
    protection = f"{gate['id']}:{fingerprint(rules)}"
    if baseline is not None:
        require(baseline == f"1:{protection}", "PLAN review baseline changed")
    history = github(f"actions/runs/{run}/approvals")
    # Only the native dependent job gate can attribute the additional approval.
    require(isinstance(history, list) and len(history) == (2 if baseline is not None else 1),
            "missing or ambiguous native review")
    reject_bypass(history)
    for review in history:
        environments = review["environments"]
        require(review["state"] == "approved" and human(review["user"], 819418, "pazfernando")
                and isinstance(environments, list) and len(environments) == 1
                and environments[0]["name"] == "test" and matches_id(environments[0]["id"], gate["id"]),
                "independent native test owner review required")
    if baseline is not None:
        require_job_attribution(run, history)
    elif terminal_plan:
        require_job_attribution(run, history, jobs=("plan",))
    return f"{len(history)}:{protection}"


def operation(environ, *, terminal_plan=False):
    run, job = environ["GITHUB_RUN_ID"], environ["GITHUB_JOB"]
    action = environ["OPERATION"]
    require(action in ("PLAN", "APPLY") and re.fullmatch("[1-9][0-9]*", run)
            and environ["GITHUB_RUN_ATTEMPT"] == "1", "invalid dispatch")
    sender = strict_json(Path(environ["GITHUB_EVENT_PATH"]).read_bytes())["sender"]
    reject_bypass(sender)
    diagnostic = not terminal_plan and standalone_plan(environ)
    require(human(sender, int(environ["GITHUB_ACTOR_ID"]), environ["GITHUB_ACTOR"])
            and str(sender["id"]) == environ["GITHUB_ACTOR_ID"], "verified human sender required")
    require(diagnostic or sender["id"] != 819418, "independent planner required")
    record = github(f"actions/runs/{run}")
    reject_bypass(record)
    require(matches_id(record["id"], int(run)) and all(record[k] == v for k, v in {
        "event": "workflow_dispatch", "head_branch": "main",
        "head_sha": environ["GITHUB_SHA"], "path": ".github/workflows/deploy-product.yml",
        "run_attempt": 1, "status": "in_progress", "conclusion": None,
    }.items()) and all(matches_id(record[key]["id"], 1464183820) for key in ("repository", "head_repository"))
            and type(record["run_attempt"]) is int
            and human(record["actor"], sender["id"], sender["login"]), "invalid current run")
    if job == "plan":
        # GitHub gates the unsaved diagnostic with the configured test Environment.
        if not diagnostic:
            review_baseline(run, terminal_plan=terminal_plan)
        return run, None
    digest = environ.get("REVIEW_DIGEST", "")
    require(job == "apply" and action == "APPLY" and re.fullmatch(HASH, digest), "missing reviewed plan binding")
    review_baseline(run, baseline=environ["PLAN_REVIEW"])
    return run, digest


def review_digest(run, commit, binding, inputs, plan):
    payload = ["test", "stack", run, commit, binding, inputs, sha256(plan)]
    return fingerprint(payload)


def put_once(read, bucket, key, path):
    checksum = base64.b64encode(bytes.fromhex(sha256(path))).decode()
    result = read("s3api", "put-object", *bucket, "--key", key, "--body", str(path),
                  "--if-none-match", "*", "--server-side-encryption", "AES256", "--checksum-sha256", checksum)
    require(is_sse_s3(result) and object_version(result["VersionId"]) and result["ChecksumSHA256"] == checksum,
            "private conditional write could not be verified")
    return result


# No reviewed deployment evidence is available in this checkout. Never derive
# complete history or effective IAM permissions from bucket metadata or env vars.
BACKEND_REVIEWS = {}


def backend_review(binding):
    key = tuple(binding[k] for k in ("account", "role", "state_bucket", "state_key"))
    review = BACKEND_REVIEWS.get(key, {})
    require(type(review.get("valid_until")) is int and review["valid_until"] > time.time() + SESSION_SECONDS
            and review.get("recovery_denied") is True and review.get("transport_enforced") is True
            and review.get("state_equivalent_access") is True and review.get("active_backend") is True,
            "unverified active backend or recovery isolation")
    history = review.get("history")
    require(isinstance(history, list) and all(matches(BUCKET, b) for b in history)
            and len(history) == len(set(history)) and binding["state_bucket"] not in history,
            "unverified historical exclusions")
    require(all(review.get(k) is True for k in ("complete_history", "isolated_plan_permissions",
                "exclusive_prefix", "no_removal_barriers")), "unverified backend custody")
    return review


def plan_retention(read, private, state_key):
    """Only unconditional expiry at the exact temporary prefix can authorize custody."""
    try:
        rules = read("s3api", "get-bucket-lifecycle-configuration", *private)["Rules"]
        found = set()
        for rule in rules:
            if rule["Status"] == "Disabled":
                continue
            if rule["Status"] != "Enabled" or ("Filter" in rule and "Prefix" in rule):
                return False
            if not set(rule) & {"Expiration", "NoncurrentVersionExpiration", "Transitions", "NoncurrentVersionTransitions"}:
                continue
            scope = rule.get("Filter", {"Prefix": rule.get("Prefix")})
            selector = scope.get("Prefix")
            if not isinstance(selector, str) or not selector:
                return False
            if any(key.startswith(selector) or selector.startswith(key) for key in (state_key, "first-test/")):
                return False
            if not (selector.startswith(PLAN_PREFIX) or PLAN_PREFIX.startswith(selector)):
                continue
            if (scope != {"Prefix": PLAN_PREFIX} or "Transitions" in rule or "NoncurrentVersionTransitions" in rule):
                return False
            for field, days in (("Expiration", "Days"), ("NoncurrentVersionExpiration", "NoncurrentDays")):
                if field in rule:
                    if (field in found or set(rule[field]) != {days} or type(rule[field][days]) is not int
                            or rule[field][days] <= 0):
                        return False
                    found.add(field)
        return len(found) == 2
    except (PlanError, KeyError, TypeError, AttributeError, subprocess.SubprocessError):
        return False


def remove_plan(read, private, key, version):
    require(re.fullmatch(re.escape(PLAN_PREFIX) + r"[1-9][0-9]*\.tfplan", key)
            and object_version(version), "invalid plan cleanup target")
    result = read("s3api", "delete-object", *private, "--key", key, "--version-id", version)
    require(result.get("VersionId") == version and not result.get("DeleteMarker")
            and history(read, private, key) == ([], []), "plan cleanup unconfirmed; reconcile privately")
    print("Private plan version removed; empty history verified.")


def plan_identity(read, private, key, *, uploaded=None):
    versions, markers = history(read, private, key)
    require(not markers and len(versions) == 1 and versions[0]["Key"] == key and versions[0]["IsLatest"],
            "missing or ambiguous saved plan; reconcile privately")
    version = versions[0]["VersionId"]
    require(uploaded is None or version == uploaded, "private plan version changed")
    head = read("s3api", "head-object", *private, "--key", key)
    require(head["VersionId"] == version and not head.get("DeleteMarker") and is_sse_s3(head),
            "unverified plan storage; reconcile privately")
    try:
        match = re.fullmatch(r'expiry-date="([^"]+ GMT)", rule-id="[^"]+"', head.get("Expiration", ""))
        require(match, "unverified plan expiry")
        expiry = int(parsedate_to_datetime(match[1]).timestamp())
    except (ReleaseRefused, TypeError, ValueError):
        if uploaded is not None:
            remove_plan(read, private, key, uploaded)
        raise
    if uploaded is not None and time.time() >= expiry:
        remove_plan(read, private, key, uploaded)
        raise ReleaseRefused("saved plan expired")
    return {"version": version, "expiry": expiry}


def check_reviewed_expiry(read, private, key, identity):
    # Only called after the approval digest authenticates bytes, version and expiry.
    if time.time() >= identity["expiry"]:
        require(plan_identity(read, private, key) == identity, "saved plan changed; reconcile privately")
        remove_plan(read, private, key, identity["version"])
        raise ReleaseRefused("saved plan expired")


def custody_bucket(environ, binding, inputs):
    custody = binding["state_bucket"]
    excluded = set(inputs.get("legacy_state_bucket_names", ()))
    excluded.update((inputs["release_artifact_bucket_name"], inputs["console_bucket_name"]))
    for backend in BACKENDS:
        excluded.add(inputs[f"{backend}_truststore_uri"].split("/")[2])
    require(matches(BUCKET, custody)
            and custody not in excluded,
            "invalid or overlapping private test custody or state bucket")
    if "legacy_state_bucket_names" not in inputs:
        require(environ["OPERATION"] == "PLAN", "unverified recovery isolation; APPLY unavailable")
        return ""
    return custody


@contextmanager
def private_root(environ, inputs, *, preview=False):
    work = Path(mkdtemp(prefix="test-stack-", dir=environ["RUNNER_TEMP"]))
    root = None
    try:
        root = materialize(work, omit_recovery_input="legacy_state_bucket_names" not in inputs,
                           diagnostic=preview)
        yield work, root
    finally:
        (work / "review.tfplan").unlink(missing_ok=True)
        # Never let temporary-directory cleanup destroy the last known copy.
        if root is not None and (root / "errored.tfstate").exists():
            # Same filesystem, private sibling. If the move fails, leave
            # the original private directory intact rather than deleting it.
            recovery = Path(mkdtemp(prefix="first-recovery-", dir=work.parent))
            (root / "errored.tfstate").replace(recovery / "errored.tfstate")
        shutil.rmtree(work)


def locked_process(operation, root, env, *options, output=subprocess.DEVNULL):
    applying = operation == "apply"
    args = ["terraform", operation, "-input=false", "-lock=true", "-lock-timeout=60s", *options]
    with subprocess.Popen(args, env=env, cwd=root, start_new_session=True, stdin=subprocess.DEVNULL,
                          stdout=output, stderr=subprocess.DEVNULL) as process:
        try:
            status = process.wait(timeout=APPLY_TIMEOUT if applying else PLAN_TIMEOUT)
            require(status == 0 or (status == 2 and "-detailed-exitcode" in options), f"{operation} failed")
            return status
        except (subprocess.TimeoutExpired, KeyboardInterrupt):
            # Give Terraform time to persist state and release its native lock.
            process.send_signal(signal.SIGINT)
            try:
                process.wait(timeout=APPLY_GRACE if applying else LOCK_CLEANUP_TIMEOUT)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
            raise


def apply_saved(env, plan, root, read, stack, prefix, apply_run):
    require(matches(r"[1-9][0-9]*", apply_run), "invalid apply run")
    emergency = root / "errored.tfstate"
    previous = signal.signal(signal.SIGTERM, interrupted)
    try:
        locked_process("apply", root, env, str(plan))
    except (ReleaseRefused, OSError, subprocess.SubprocessError, KeyboardInterrupt):
        raise ReleaseRefused(f"Apply incident {apply_run}: stop and reconcile the reserved attempt privately") from None
    finally:
        signal.signal(signal.SIGTERM, previous)
        if emergency.exists() or emergency.is_symlink():
            # Keep recovery outside both the live key and the temporary plan prefix.
            key = f"{prefix}/incidents/{apply_run}/errored.tfstate"
            location = "runner only; durable storage unconfirmed"
            if not emergency.is_symlink() and emergency.is_file():
                emergency.chmod(0o600)
                try:
                    verify_private_bucket(read, stack)
                    put_once(read, stack, key, emergency)
                except (PlanError, ReleaseRefused, OSError, subprocess.SubprocessError,
                        KeyError, TypeError, ValueError, AttributeError, KeyboardInterrupt):
                    pass
                else:
                    location = "test state bucket"
                    emergency.unlink()
            raise ReleaseRefused(f"Apply incident {apply_run}: emergency state ({location}); "
                                 "stop and reconcile privately") from None


def run_stack(environ, binding, inputs, plan_run, approval):
    keys = ("PATH", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN")
    require(all(environ.get(key) for key in keys), "missing temporary GitHub OIDC session")
    account, role = binding["account"], binding["role"]
    custody = binding["custody"]
    preview = binding.get("preview", False)
    with private_root(environ, inputs, preview=preview) as (work, root):
        env = {key: environ[key] for key in keys}
        env.update(HOME=str(work), AWS_REGION=REGION, AWS_PAGER="", AWS_EC2_METADATA_DISABLED="true",
                   AWS_IGNORE_CONFIGURED_ENDPOINT_URLS="true", TF_IN_AUTOMATION="true",
                   TF_WORKSPACE="default", CHECKPOINT_DISABLE="1", TMPDIR=str(work))

        def read(*args):
            return aws_json(env, "Test provisioning readback", *args)

        def recover(*args):
            return aws_json(env, "Test state recovery", *args, timeout=12)

        def tf(*args):
            return command("terraform", f"-chdir={root}", *args, env=env, timeout=INIT_TIMEOUT, cwd=root)

        caller = read("sts", "get-caller-identity")
        require(caller["Account"] == account and caller["Arn"] ==
                f"arn:aws:sts::{account}:assumed-role/{role.rsplit('/', 1)[-1]}/{SESSION}",
                "unexpected test OIDC session")
        bucket, key = binding["state_bucket"], binding["state_key"]
        bucket_args = backend_args(read, binding)
        private = bucket_args
        if custody:
            require(custody == bucket, "foreign custody")
        if binding.get("product"):
            review = backend_review(binding)
            require(review["region"] == binding["backend_region"], "unreviewed backend location")
        prefix = f"first-test/{bucket}/stack"
        saved_key = f"{PLAN_PREFIX}{plan_run}.tfplan"
        before_locks = []
        observed = observe_backend(read, env, work, binding, bucket_args, native_locks=before_locks)
        if custody:
            check_attempts(read, private, prefix, plan_run)
        diagnostic = not custody or not plan_retention(read, private, key)
        require(not approval or not diagnostic, "unverified plan custody or retention; APPLY unavailable")
        require(observed is not None or not (inputs.get("enable_test_live_trace")
                                             or inputs.get("test_console_release_sha256")),
                "initial stack must leave LIVE and console release inactive")
        inputs = test_preview.discover(read, inputs, observed)
        product = binding.get("product")
        if product:
            from stage_initial_zip import stage
            require(not diagnostic and not preview, "full plan requires verified custody and history")
            versions, deletes = history(read, private, PLAN_PREFIX)
            require(not deletes and all(item["Key"] == saved_key and item["IsLatest"] for item in versions)
                    and len(versions) == int(bool(approval)), "unexpected temporary prefix history")
            verify_acl_identity(inputs, account, read)
            verify_truststores(read, inputs)
            check_attempts(read, private, f"first-test/{bucket}/product", plan_run)
            run, artifact_id, manifest = product.split(":")
            require(run == candidate_run(environ["GITHUB_SHA"]) and run != plan_run, "CI run changed")
            package = stage(read, work, account, environ["GITHUB_SHA"],
                            (inputs["release_artifact_bucket_name"], run, artifact_id, manifest),
                            publish=not approval)
            require(package.pop("run") == run and package.pop("artifact_id") == artifact_id, "CI identity changed")
            inputs = inputs | dict.fromkeys(RELEASE_FUNCTIONS.values(), package)
            binding = binding | {"candidate": [run, artifact_id], "state": observed}
        elif preview:
            require(not custody and not approval and environ["OPERATION"] == "PLAN", "diagnostic only")
        else:
            if not environ.get("LAMBDA_PACKAGE"):
                artifact, candidate = resolve_package(read, work, binding, inputs, environ["GITHUB_SHA"])
                inputs = inputs | dict.fromkeys(RELEASE_FUNCTIONS.values(), artifact)
                binding = binding | {"candidate": candidate}
            binding = binding | {"state": observed, "dependencies": dependencies(read, inputs, binding["builds"])}
        backend = (f"-backend-config=bucket={bucket}", f"-backend-config=key={key}",
                   f"-backend-config=region={binding['backend_region']}", f'-backend-config=allowed_account_ids=["{account}"]',
                   "-backend-config=encrypt=true", "-backend-config=use_lockfile=true")
        tf("init", "-input=false", "-lockfile=readonly", *backend)
        path, plan = work / "inputs.tfvars.json", work / "review.tfplan"
        if approval:
            identity = plan_identity(read, private, saved_key)
            binding["plan"] = identity
            receipt = read("s3api", "get-object", *private, "--key", saved_key,
                           "--version-id", identity["version"], "--checksum-mode", "ENABLED", str(plan))
            require(is_sse_s3(receipt) and not receipt.get("DeleteMarker") and receipt["VersionId"] == identity["version"]
                    and receipt["ChecksumSHA256"] == base64.b64encode(bytes.fromhex(sha256(plan))).decode(),
                    "invalid private plan storage")
            digest = review_digest(plan_run, environ["GITHUB_SHA"], binding, inputs, plan)
            require(digest == approval, "saved plan or reviewed inputs changed; reconcile privately")
            check_reviewed_expiry(read, private, saved_key, identity)
        else:
            path.write_text(json.dumps(inputs, allow_nan=False).replace("${", "$${").replace("%{", "%%{"))
            require_budget(environ, PLAN_TIMEOUT + LOCK_CLEANUP_TIMEOUT + 8 * AWS_TIMEOUT)
            if diagnostic:
                from tempfile import TemporaryFile
                with TemporaryFile(dir=work) as events:
                    status = locked_process("plan", root, env, f"-var-file={path}", "-detailed-exitcode",
                                            "-json", output=events)
                    events.seek(0)
                    counts = test_preview.validate_events(events.read(), observed is None, status)
                require_current_main()
                after_locks = []
                require(observe_backend(read, env, work, binding, bucket_args, native_locks=after_locks) == observed,
                        "backend changed")
                if preview:
                    require(after_locks and after_locks[0][0] == ".tflock" and after_locks[1:] == before_locks,
                            "unexpected native lock history")
                print("Diagnostic:", counts["add"], "creates,", counts["change"], "updates.")
                print("Diagnostic only: no saved plan; APPLY unavailable.",
                      "Changes detected." if status == 2 else "No changes.")
                return
            require(history(read, private, saved_key) == ([], []), "previous saved plan history")
            status = locked_process("plan", root, env, "-detailed-exitcode", f"-var-file={path}", f"-out={plan}")
        rendered = strict_json(tf("show", "-json", str(plan)))
        installs = check_plan(rendered, binding, inputs, observed is None, read, env)
        if not approval:
            validate_exit(status, rendered, installs)
        if installs:
            require(all(binding["candidate"]) and binding["candidate"][0] != plan_run,
                    "code installation requires independent CI run and artifact ID")
        if approval:
            require(installs is not None, "no changes to apply")
        if installs and not product and environ.get("LAMBDA_PACKAGE"):
            verify_installs(environ, work, read, installs, plan_run, account)
        require_current_main()
        require(observe_backend(read, env, work, binding, bucket_args) == observed, "backend changed")

        if product:
            require(plan_retention(read, private, key) and backend_review(binding) == binding["storage_review"],
                    "backend protections changed")

        def publish(outcome):
            from deploy_product import receipt
            require(not (root / "errored.tfstate").exists(), "emergency state requires reconciliation")
            current = observe_backend(read, env, work, binding | {"release_outputs": True}, bucket_args)
            require(current is not None, "missing deployed TEST state")
            outputs = strict_json(tf("output", "-json"))
            selected = current["resources"] | {"console_bucket_name": inputs["console_bucket_name"]}
            require(all(outputs.get(k) == {"type": "string", "sensitive": False, "value": v}
                        for k, v in selected.items()), "missing, sensitive or inconsistent stack outputs")
            if approval:
                require(not observed or (current["lineage"] == observed["lineage"]
                                         and current["serial"] > observed["serial"]
                                         and current["version"] != observed["version"]), "invalid post-apply state")
            else:
                require(all(current[k] == observed[k] for k in ("version", "serial", "lineage")),
                        "state changed after no-op")
            require(operation(environ) == (plan_run, approval), "approval changed before handoff")
            require_current_main()
            require(state_version(read, bucket_args, key) == current["version"], "state changed during handoff")
            data = receipt(environ, current, outcome, approval or "", package)
            with open(environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
                print(f"outcome={outcome}\nrelease={data}", file=output)

        if not approval:
            if installs is None:
                if product:
                    publish("unchanged")
                print("No changes. No saved plan or APPLY required.")
                return
            if environ["OPERATION"] == "APPLY":
                binding["plan_review"] = review_baseline(plan_run)
            receipt = put_once(read, private, saved_key, plan)
            identity = plan_identity(read, private, saved_key, uploaded=receipt["VersionId"])
            binding["plan"] = identity
            digest = review_digest(plan_run, environ["GITHUB_SHA"], binding, inputs, plan)
            actions = [item["change"]["actions"] for item in rendered["resource_changes"]]
            with open(environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
                print("### Terraform test / stack", f"Commit: `{environ['GITHUB_SHA']}` · Run: `{plan_run}`",
                      f"Create: {actions.count(['create'])} · Update: {actions.count(['update'])} · Delete: 0",
                      f"Expires (Unix seconds): {identity['expiry']}", f"Plan SHA-256: `{sha256(plan)}`",
                      f"Review SHA-256: `{digest}`", sep="\n\n", file=summary)
                if "plan_review" in binding:
                    print("\nA separate test approval is required for this exact plan.", file=summary)
            if environ["OPERATION"] == "APPLY":
                with open(environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
                    print("outcome=changed", file=output)
                    print(f"review_digest={digest}\nplan_review={binding['plan_review']}\napply_ready=true", file=output)
            return
        require(operation(environ) == (plan_run, digest), "approval changed")
        attempt = f"{prefix}/attempts/{plan_run}"
        marker = work / "attempt"
        marker.write_text(f"{environ['GITHUB_RUN_ID']}:{digest}")
        budget = APPLY_TIMEOUT + APPLY_GRACE + RECOVERY_TIMEOUT
        require(plan_identity(read, private, saved_key) == identity, "saved plan changed; reconcile privately")
        check_reviewed_expiry(read, private, saved_key, identity)
        # Reserve, list/head the reviewed identity again, remove and confirm history.
        cleanup_budget = 5 * AWS_TIMEOUT
        require(time.time() + APPLY_TIMEOUT + APPLY_GRACE + cleanup_budget < identity["expiry"],
                "insufficient time before plan expiry")
        require_budget(environ, budget + cleanup_budget)
        put_once(read, private, f"{attempt}/start", marker)
        # Consume the remote version before mutation. Even an interrupted
        # apply then leaves only the private runner copy and the audit trail.
        require(plan_identity(read, private, saved_key) == identity, "saved plan changed; reconcile privately")
        remove_plan(read, private, saved_key, identity["version"])
        require(review_digest(plan_run, environ["GITHUB_SHA"], binding, inputs, plan) == approval,
                "approved bytes changed")
        require_budget(environ, budget)
        require(time.time() + APPLY_TIMEOUT + APPLY_GRACE < identity["expiry"], "insufficient time before plan expiry")
        apply_saved(env, plan, root, recover, bucket_args, prefix, environ["GITHUB_RUN_ID"])
        put_once(read, private, f"{attempt}/success", marker)
        if product:
            publish("applied")


def validate_exit(status, rendered, installs):
    changed = installs is not None
    require(type(status) is int and status == (2 if changed else 0)
            and rendered["applyable"] is changed, "inconsistent detailed plan exit")
    outputs = rendered.get("output_changes", {})
    require(isinstance(outputs, dict) and all(
        item["actions"] in (["no-op"], ["create"], ["update"]) for item in outputs.values()),
        "unexpected output action")
    actions = [item["change"]["actions"] for item in rendered["resource_changes"]]
    actions.extend(item["actions"] for item in outputs.values())
    require(changed == any(action in (["create"], ["update"]) for action in actions),
            "ambiguous plan actions")


def configure(environ, binding):
    """Only reviewed internal settings may supplement the seven TEST variables."""
    require(environ.get("GITHUB_WORKFLOW_REF") == f"{TEST_REPOSITORY}/.github/workflows/deploy-product.yml@refs/heads/main",
            "unexpected product caller")
    if environ["OPERATION"] == "PLAN":
        require(not environ.get("CANDIDATE"), "unexpected diagnostic candidate")
        inputs = test_preview.bind(environ, binding)
        binding.update(preview=True, custody="")
    else:
        candidate = environ.get("CANDIDATE", "")
        require(environ["OPERATION"] == "APPLY" and matches(CANDIDATE, candidate), "missing CI candidate")
        basic = test_preview.basic_inputs(environ, binding)
        settings = plan_configuration(basic)
        binding["storage_review"] = backend_review(binding)
        external = {key: environ[key] for key in TEST_VARIABLES}
        inputs = stack_inputs(external | settings, binding, discover_package=True,
                              discover_network=True, product=True, history=binding["storage_review"]["history"])
        if environ.get("GITHUB_JOB") == "apply":
            verified_runtime(environ, basic)
        binding.update(product=candidate, discover_network=True, custody=custody_bucket(environ, binding, inputs))
    binding.update(base_domain=inputs["base_domain"], dns_zone_id=inputs["dns_zone_id"])
    return inputs


def main():
    try:
        (mode,) = sys.argv[1:]
        require(mode in {"bind", "execute"}, "unknown provisioning step")
        os.umask(0o077)
        binding = backend_binding(os.environ)
        check_scope(os.environ)
        inputs = configure(dict(os.environ), binding)
        verify_source(os.environ)
        plan_run, approval = operation(os.environ)
        if approval:
            binding["plan_review"] = os.environ["PLAN_REVIEW"]
        if mode == "bind":
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
                for name in ("role", "account", "region"):
                    print(f"{name}={binding[name]}", file=output)
        else:
            run_stack(os.environ, binding, inputs, plan_run, approval)
    except (PlanError, ReleaseRefused) as exc:
        print(f"::error::{exc}", file=sys.stderr)
        return 1
    except (OSError, KeyError, TypeError, ValueError, AttributeError, BadZipFile, subprocess.SubprocessError):
        print("::error::Test Terraform could not verify inputs, tools or readback.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, interrupted)
    sys.exit(main())
