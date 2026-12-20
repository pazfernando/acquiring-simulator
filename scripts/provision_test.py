#!/usr/bin/env python3
"""Plan the test stack or apply independently approved bytes on protected main, in GitHub Actions."""
import base64
from collections import Counter
from contextlib import contextmanager
from datetime import datetime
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
import installation
import release_storage
from release_candidate import Candidate
from terraform_test_plan import MissingBucket, UUID, missing_bucket, release_bucket, reconcile, same_value
from tempfile import mkdtemp, TemporaryDirectory
from zipfile import BadZipFile

from deploy_test_release import TEST_REPOSITORY, provenance_env, require_current_main, resolve_smoke_runner
from terraform_test_plan import (
    BACKENDS, BUCKET, INIT_TIMEOUT, LOCK_CLEANUP_TIMEOUT, PLAN_TIMEOUT, NoBucketPolicy, PlanError, REGION, SESSION, check_scope,
    aws_json, backend_binding, interrupted, is_sse_s3, matches, object_version, read_state, stack_inputs, strict_json,
    PLAN_PREFIX, TEST_VARIABLES, backend_args, verify_bucket, current_matches, object_selector, SESSION_SECONDS, AWS_TIMEOUT,
)
from test_terraform_root import guard_plan, materialize, check_issuer_plan, topology_identity, inactive_archive, INACTIVE_B64
from verify_test_release import RELEASE_FUNCTION_NAMES
from package_candidate import handlers, ROOT
from verify_test_release import (
    CODE_FIELDS, CONSOLE_SWITCH, RELEASE_FUNCTIONS, ReleaseRefused, product_release, require,
    bootstrap_evidence, bootstrap_scope, history, plan_configuration, sha256, state_version, validate_builds, verify_bundle,
)

HASH = r"[a-f0-9]{64}"
CANDIDATE = rf"[1-9][0-9]*:[1-9][0-9]*:{HASH}"
APPLY_TIMEOUT = 720
APPLY_GRACE = 60
RECOVERY_TIMEOUT = 180  # Preserve the conservative recovery budget.


def require_budget(environ, seconds, phase=None):
    start = environ.get("TEST_BUDGET_START", "")
    require(matches(r"[0-9]+", start), "missing test job clock")
    elapsed = time.clock_gettime(time.CLOCK_BOOTTIME) - int(start)
    if phase:
        print(f"TEST {phase}: elapsed {elapsed:.3f}s; session remaining {SESSION_SECONDS-elapsed:.3f}s; "
              f"required with margin {seconds+30}s", flush=True)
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
    identity, digest, _ = Candidate(command, commit, run).download(work, artifact_id, manifest, verifier=verify_bundle)
    return work / "bundle/lambda/lambda.zip", identity, digest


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
        return product_release(basic | {"candidate": candidate, "release_role": env["AWS_ROLE_ARN"]},
                               Path(tmp) / "bundle")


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
    require(missing_bucket(result), "bucket exists or its absence could not be established")


def verify_private_bucket(read, bucket_args, *, backend=False, located=False):
    region = bucket_args[bucket_args.index("--region") + 1] if "--region" in bucket_args else REGION
    verify_bucket(read, bucket_args, region, PlanError, backend=backend, located=located)
    role = "backend" if backend else "release"
    public = read("s3api", "get-public-access-block", *bucket_args).get("PublicAccessBlockConfiguration")
    require(isinstance(public, dict) and public.keys() == {
        "BlockPublicAcls", "IgnorePublicAcls", "BlockPublicPolicy", "RestrictPublicBuckets"
    } and all(value is True for value in public.values()),
            f"test {role} bucket requires all four public access blocks")
    try:
        status = read("s3api", "get-bucket-policy-status", *bucket_args)
    except NoBucketPolicy:
        if backend is True:
            return
        raise
    policy = status.get("PolicyStatus") if isinstance(status, dict) else None
    require(isinstance(policy, dict) and policy.keys() == {"IsPublic"} and policy["IsPublic"] is False
            and status.keys() == {"PolicyStatus"},
            f"test {role} bucket policy status must explicitly confirm non-public access")


def storage_observations():
    return bootstrap_evidence("storage")


def backend_snapshot(binding):
    """Bind discovery and all known account exclusions; completeness is unknown."""
    exclusions = set()
    selected = None
    locations = {}
    seen = set()
    for item in storage_observations():
        if item["account"] != binding["account"]:
            continue
        require(item.keys() <= {"account", "role", "state_bucket", "state_key", "region",
                                "domain", "zone", "backend_region", "dependencies", "history"},
                "unexpected backend binding")
        name, region = item["state_bucket"], item["backend_region"]
        require(item["region"] == binding["region"] and matches(BUCKET, name)
                and region and locations.setdefault(name, region) == region,
                "conflicting backend location")
        if name != binding["state_bucket"]:
            exclusions.add(name)
        key = (item["role"], name, item["state_key"])
        require(key not in seen, "ambiguous TEST backend binding")
        seen.add(key)
        if key == (binding["role"], binding["state_bucket"], binding["state_key"]):
            selected = item
        if "history" in item:
            known = item["history"]
            require(isinstance(known, list) and all(matches(BUCKET, b) for b in known),
                    "ambiguous historical exclusions")
            test_preview.check_exclusions(binding, known)
            exclusions.update(known)
    require(selected and matches(HASH, selected["dependencies"]), "missing TEST backend discovery")
    test_preview.check_exclusions(binding, exclusions)
    region = selected["backend_region"]
    require(binding.get("backend_region", region) == region, "conflicting backend location")
    return dict(backend_region=region, dependencies=selected["dependencies"], history=sorted(exclusions))


def journal(read, bucket, state_bucket):
    prefix = f"first-test/{state_bucket}/"
    versions, markers = history(read, bucket, prefix, backend=True)
    require(not markers, "previous apply incident or missing state; reconcile privately")
    records = {}
    for row in versions:
        key = row["Key"]
        require(key not in records and row["IsLatest"] and type(row["Size"]) is int and row["Size"] > 0
                and re.fullmatch(
            re.escape(prefix) + r"(storage|stack|product)/attempts/[1-9][0-9]*/(start|success)", key),
            "previous apply incident; reconcile privately")
        head = read("s3api", "head-object", *bucket, "--key", key, "--checksum-mode", "ENABLED")
        checksum = head.get("ChecksumSHA256")
        require(current_matches(head, listed_identity(row)) and matches("[A-Za-z0-9+/]{43}=", checksum),
                "attempt receipt changed")
        records[key] = (row, checksum)
    return records


def verify_transition(records, prior, writes):
    """Allow only our exact conditional writes. Pin their first observed listing too."""
    require(records.keys() == prior.keys() | writes.keys(), "attempt history changed")
    for key, (row, checksum) in records.items():
        if key in prior:
            require(same_value(records[key][0], prior[key][0]) and checksum == prior[key][1],
                    "attempt history changed")
        else:
            receipt = writes[key]
            require(row["VersionId"] == receipt.get("VersionId", "null")
                    and checksum == receipt["ChecksumSHA256"]
                    and (row["VersionId"] != "null" or row["ETag"] == receipt["ETag"]),
                    "attempt receipt changed")
            prior[key] = records[key]


def check_attempts(read, bucket, state_bucket, version, plan_run=None, *, product_writer=False, records=None):
    prefix = f"first-test/{state_bucket}/"
    if records is None:
        records = journal(read, bucket, state_bucket)
    versions = [row for row, _ in records.values()]
    require(version is not None or not versions,
            "previous apply incident or missing state; reconcile privately")
    phases = ("storage", "stack", "product")
    require(all(v["Key"].startswith(tuple(prefix + p + "/" for p in phases)) for v in versions),
            "unknown recovery records; reconcile privately")
    completed = {}
    for phase in phases:
        scope = prefix + phase + "/"
        keys = validate_attempts([v for v in versions if v["Key"].startswith(scope)], scope + "attempts/")
        # Product follows the completed stack attempt in the same workflow run.
        completed[phase] = [v for v in versions if v["Key"] in keys and v["Key"].endswith("/success")]
        if plan_run and not (product_writer and phase == "stack"):
            require(f"{scope}attempts/{plan_run}/start" not in keys, "previous apply consumed this plan")
    require(len(completed["storage"]) <= 1, "duplicate storage claims")
    return completed, versions


def check_predecessors(state, completed):
    require(bool(completed["storage"] or completed.get("combined")) == bool(state.get("managed_storage")),
            "missing storage state or completed attempt")
    if state.get("managed_storage") and not state["storage_only"]:
        require(completed["stack"], "missing completed stack transition")


def listed_identity(row):
    if row["VersionId"] == "null":
        return dict(etag=row["ETag"], size=row["Size"])
    return row["VersionId"]


def checksum_of(body):
    return base64.b64encode(hashlib.sha256(body).digest()).decode()


def read_marker(read, bucket, row, records):
    require(type(row["Size"]) is int and 0 < row["Size"] <= 512, "invalid attempt receipt size")
    with TemporaryDirectory() as tmp:
        path = Path(tmp) / "proof"
        head = read("s3api", "get-object", *bucket, "--key", row["Key"], *object_selector(listed_identity(row)),
                    "--checksum-mode", "ENABLED", str(path))
        body = path.read_bytes()
        require(len(body) == row["Size"] and current_matches(head, listed_identity(row))
                and head["ChecksumSHA256"] == records[row["Key"]][1] == checksum_of(body), "attempt receipt changed")
        return body


def combined_proof(read, bucket, state_bucket, state, completed, records):
    # Legacy markers contain just run:review. Combined creation also seals
    # the resulting lineage and target. Never infer combined from absence.
    for row in completed["storage"]:
        run = row["Key"].split("/")[-2]
        start = records[row["Key"].removesuffix("success")+"start"][0]
        require(matches(f"{run}:{HASH}", read_marker(read, bucket, start, records).decode())
                and len(read_marker(read, bucket, row, records)) == 32, "invalid legacy storage receipt")
    reviews = {}
    for row in completed["stack"]:
        run = row["Key"].split("/")[-2]
        body = read_marker(read, bucket, row, records)
        review = body.decode().partition(":")[2].partition(":")[0]
        require(matches(HASH, review), "invalid stack review")
        reviews[run] = review
        start = f"{run}:{review}".encode()
        require(records[row["Key"].removesuffix("success")+"start"][1] == checksum_of(start),
                "attempt receipt changed")
        if body == start:
            continue
        require(matches(UUID, state["lineage"]) and body == combined_marker(run, review, state_bucket, state),
                "foreign combined stack completion")
        require(not completed.get("combined") and not completed["storage"], "conflicting storage provenance")
        completed["combined"] = row
    for row in completed["product"]:
        from deploy_product import prior_delivery
        run = row["Key"].split("/")[-2]
        proof = prior_delivery(read, bucket, row, expected_checksum=records[row["Key"]][1])
        require(proof["lineage"] == state["lineage"] and proof["review"] == reviews.get(run),
                "missing or foreign stack approval for prior product")


def combined_marker(run, review, bucket, state):
    return f"{run}:{review}:full:{bucket}:{state['lineage']}".encode()


def product_history(read, bucket, state_bucket, state, run, review, *, storage_proof=None,
                    reservation=None, expected=None):
    """Bind both halves of the observed attempts across the stack/product job boundary."""
    require(matches(HASH, review), "approved APPLY required")
    records = journal(read, bucket, state_bucket)
    if expected is not None:
        require(fingerprint(records) == fingerprint(expected), "stack history changed before handoff")
    if reservation:
        key = f"first-test/{state_bucket}/product/attempts/{run}/start"
        receipt, pinned = reservation
        require(key in records, "product reservation lost")
        verify_transition({key: records.pop(key)}, pinned, {key: receipt})
    completed, _ = check_attempts(read, bucket, state_bucket, state["version"], run,
                                  product_writer=True, records=records)
    combined_proof(read, bucket, state_bucket, state, completed, records)
    check_predecessors(state, completed)
    require(not state.get("storage_only"), "missing full stack")
    prefix = f"first-test/{state_bucket}/stack/attempts/{run}/"
    require(any(v["Key"] == prefix + "success" for v in completed["stack"]),
            "stack completion does not match this run")
    require(records[prefix+"start"][1] == checksum_of(f"{run}:{review}".encode()), "attempt receipt changed")
    if storage_proof:
        key, marker = storage_proof
        require(key in records and records[key][1] == checksum_of(marker),
                "storage receipt changed during stack transition")
    return fingerprint(records)


def storage_receipt(binding, state):
    target = installation.scope(binding, binding["base_domain"], binding["dns_zone_id"])
    return bytes.fromhex(fingerprint([target, state]))


def observe_backend(read, env, work, binding, bucket, *, located=False, plan_run=None, evidence=None):
    verify_private_bucket(read, bucket, backend=True, located=located)
    version = state_version(read, bucket, binding["state_key"])
    if binding.get("product"):
        require(backend_snapshot(binding) == binding["discovery"], "backend protections changed")
    completed = None
    if binding.get("product") or plan_run:
        records = journal(read, bucket, binding["state_bucket"])
        completed, _ = check_attempts(read, bucket, binding["state_bucket"], version, plan_run, records=records)
        if evidence is not None:
            evidence.update(records)
    if version is None:
        return None
    state = read_state(env, binding | {"state_version": version}, work)
    if completed is not None:
        combined_proof(read, bucket, binding["state_bucket"], state, completed, records)
        if plan_run and completed.get("combined"):
            modified = datetime.fromisoformat(completed["combined"]["LastModified"])
            require(modified.tzinfo and modified.timestamp() + 905 <= time.time(),
                    "allow ZIP versioning to propagate before a new dispatch")
        check_predecessors(state, completed)
        if state.get("storage_only"):
            require(not completed["stack"] and not completed["product"], "lost full stack state")
            success, = completed["storage"]
            modified = datetime.fromisoformat(success["LastModified"])
            require(modified.tzinfo and modified.timestamp() + 900 <= time.time(),
                    "allow 15 minutes for release versioning before a new dispatch")
            head = read("s3api", "head-object", *bucket, "--key", success["Key"], "--checksum-mode", "ENABLED")
            require(head.get("VersionId", "null") == success["VersionId"]
                    and head["ChecksumSHA256"] == base64.b64encode(hashlib.sha256(storage_receipt(binding, state)).digest()).decode(),
                    "storage state changed since creation")
            state["storage_run"] = success["Key"].split("/")[-2]
    return state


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


def expansions(inputs):
    """Closed set of loops in this Test revision, independent of plan JSON."""
    tables = ("journal", "events", "issuer_truth", "registry", "connections", "assertion_replay")
    functions = ("console-api", "ws-authorizer", "ws-notifier")
    zones = range(len(inputs["availability_zones"]))
    regional = inputs["existing_certificate"] is None
    viewer = inputs["viewer_certificate"] is None
    validation = inputs["external_validation"] is None and (regional or viewer)
    live = inputs.get("enable_test_live_trace", False)
    controls = ("ready", "subscribe", "unsubscribe") if live else ()
    lifecycle = ("$connect", "$disconnect", *controls) if live else ()
    return {
        "local.idle_callers": ("events", "states") if live else (),
        "var.test_live == null ? 0 : 1": range(live),
        "var.test_live == null ? {} : {": ("schedule-failed", "sweep-failed", "sweep-timed-out") if live else (),
        'var.test_live == null ? toset([]) : toset(["ready", "subscribe", "unsubscribe"])': controls,
        'var.test_live == null ? toset([]) : toset(["$connect", "$disconnect", "ready", "subscribe", "unsubscribe"])': lifecycle,
        "local.az_count": zones,
        "local.nat_required ? local.az_count : 0": (),  # Test default: no NAT
        "local.interface_endpoints": ("logs", "secretsmanager", "ssm", "ssmmessages", "kms"),
        "local.tables": tables,
        "length(local.allowed_paths)": range(5),
        "var.create_waf ? 1 : 0": (0,),  # Test default: enabled
        "var.api_ids": ("console", "ws"),
        "var.lambda_function_names": tuple("acq-sim-test-" + name for name in functions),
        "var.dynamodb_table_names": tuple("acq-sim-test-" + key.replace("_", "-") for key in tables),
        "1": (0,),
        "var.ecs_cluster_name == null || var.ecs_service_name == null ? 0 : 1": (0,),
        'var.environment == "test" ? 1 : 0': (0,),
        "var.test_oidc == null ? 0 : 1": (0,),
        "var.existing_certificate == null ? 1 : 0": range(regional),
        "var.viewer_certificate == null ? 1 : 0": range(viewer),
        "length(aws_acm_certificate.test)": range(regional),
        "length(aws_acm_certificate.viewer)": range(viewer),
        "var.external_validation == null && length(local.challenges) > 0 ? 1 : 0": range(validation),
    }


def inventory(root, inputs):
    """Expand the isolated root's formatted declarations, never the producer's inventory."""
    modules = {"stack": root}
    for name in re.findall(r'^module "(\w+)"', (root / "main.tf").read_text(), re.M):
        modules[name] = root.parents[1] / "modules" / ("mtls" if name.startswith("mtls_") else name)
    require(set(modules) == {"stack", "network", "data", "identity", "api", "console", "ws",
                             "keycloak", "mtls_acl", "mtls_processor", "observability"},
            "unexpected Test module inventory")
    resources, checks, outputs = {}, {}, set()
    loops = expansions(inputs)
    for component, directory in modules.items():
        loops["local.test_processor ? 0 : 1"] = (0,) if component == "mtls_acl" else ()
        prefix = "" if component == "stack" else f"module.{component}."
        for path in directory.glob("*.tf"):
            if path.name.endswith("_override.tf"):
                continue
            text = path.read_text()
            if not prefix:
                outputs.update(re.findall(r'^output "(\w+)"', text, re.M))
            for name, body in re.findall(r'^variable "(\w+)" \{([^\n]*\}$|\n.*?^\})', text, re.M | re.S):
                if re.search(r"^  validation \{", body, re.M):
                    address = prefix + "var." + name
                    checks[address] = {address: None}
            for mode, kind, name, body in re.findall(
                    r'^(resource|data) "(\w+)" "(\w+)" \{(\}|\n.*?^\})', text, re.M | re.S):
                address = prefix + ("data." if mode == "data" else "") + kind + "." + name
                loop = re.search(r"^  (?:count|for_each)\s*=\s*(.+)$", body, re.M)
                require(not loop or loop[1] in loops, "unrecognized Test resource expansion")
                keys = loops[loop[1]] if loop else (None,)
                instances = {address if key is None else f"{address}[{json.dumps(key)}]": key for key in keys}
                for instance, key in instances.items():
                    resources[instance] = (component, kind, name, "data" if mode == "data" else "managed", key)
                if re.search(r"^    (?:pre|post)condition \{", body, re.M):
                    checks[address] = instances
    return resources, checks, outputs


def check_coverage(rows, expected):
    """Terraform groups validations by configuration; count=0 has no instances."""
    message = "missing, duplicate or inconsistent Terraform checks"
    require(expected and isinstance(rows, list) and len(rows) == len(expected), message)
    remaining = expected.copy()
    unresolved = set()
    for row in rows:
        address = row["address"]["to_display"]
        require(address in remaining, message)
        instances = remaining.pop(address).copy()
        path, _, name = address.rpartition(".")
        module, _, kind = path.rpartition(".")
        identity = {"to_display": address, "name": name, "kind": "var" if kind == "var" else "resource"}
        if module:
            identity["module"] = module
        if kind != "var":
            identity.update(mode="managed", type=kind)
        require(row["address"] == identity, message)
        actual = row.get("instances", [])
        require(isinstance(actual, list) and len(actual) == len(instances), message)
        statuses = set()
        for item in actual:
            target = item["address"]["to_display"]
            require(target in instances, message)
            key = instances.pop(target)
            instance = {"to_display": target}
            if module:
                instance["module"] = module
            if key is not None:
                instance["instance_key"] = key
            require(item["address"] == instance and type(item["address"].get("instance_key")) is type(key),
                    message)
            statuses.add(item["status"])
            if item["status"] == "unknown":
                require(not item.get("problems") and not row.get("problems"), message)
                unresolved.add(target)
        require(statuses <= {"pass", "unknown"} and row["status"] == (
            "unknown" if "unknown" in statuses else "pass"), "failed or inconsistent Terraform checks")
    return unresolved


def output_type(name, value, spec):
    """Only the public shapes declared by the pinned TEST root."""
    if name == "deploy_role_arn":
        return value is None and spec in ("dynamic", "string")
    if name == "console_api_endpoint_disabled":
        return type(value) is bool and spec == "bool"
    if name == "table_names":
        return (isinstance(value, dict) and all(isinstance(v, str) for v in value.values())
                and spec in (["map", "string"], ["object", dict.fromkeys(value, "string")]))
    if name == "alarm_names":
        return (isinstance(value, list) and all(isinstance(v, str) for v in value)
                and spec in (["list", "string"], ["tuple", ["string"] * len(value)]))
    return isinstance(value, str) and spec == "string"


def check_action(change, pending):
    action, = change["actions"]
    before, after = change["before"], change.get("after")
    equal = same_value(before, after)
    require((action == "no-op" and equal and not pending)
            or (action in ("create", "read") and before is None and (pending or after is not None))
            or (action == "update" and before is not None and (pending or not equal)),
            "inconsistent Terraform action")


def check_output(name, change, view):
    require(view["sensitive"] is change["after_sensitive"] is False
            and change["before_sensitive"] is False, "inconsistent output sensitivity")
    message = "inconsistent planned output"
    after, mask = change.get("after"), change["after_unknown"]
    # Terraform can omit the whole planned output when only part is known.
    pending = reconcile(after, view.get("value", after), mask)
    if pending:
        require(name != "deploy_role_arn", message)
        if mask is not True:
            require((name == "table_names" and isinstance(mask, dict))
                    or (name == "alarm_names" and isinstance(mask, list)), message)
            if after is not None:
                values = after.values() if isinstance(after, dict) else after
                require(all(v is None or isinstance(v, str) for v in values), message)
        if "type" in view:
            spec = view["type"]
            if name in ("table_names", "alarm_names"):
                kinds = ("map", "object") if name == "table_names" else ("tuple", "list")
                require(isinstance(spec, list) and len(spec) == 2 and spec[0] in kinds, message)
            else:
                require(spec == ("bool" if name == "console_api_endpoint_disabled" else "string"), message)
    else:
        require("after" in change and "value" in view and output_type(name, after, view["type"]), message)
    check_action(change, pending)


def breakdown(plan, root, inputs):
    declarations, checks, outputs = inventory(root, inputs)
    required = {a for a, fields in declarations.items() if fields[3] == "managed"}
    counts = Counter()
    message = "incomplete or inconsistent full Test inventory"

    def validate(item, seen, parent):
        address = item["address"]
        require(address not in seen and address in declarations, message)
        seen.add(address)
        component, kind, name, mode, key = declarations[address]
        require((kind, name, mode) == (item["type"], item["name"], item["mode"])
                and parent == (None if component == "stack" else "module." + component)
                and type(item.get("index")) is type(key) and item.get("index") == key, message)
        return component, kind

    seen = set()
    changes = {}
    for item in plan["resource_changes"]:
        component, kind = validate(item, seen, item.get("module_address"))
        changes[item["address"]] = item["change"]
        counts[component, kind, item["change"]["actions"][0]] += 1
    planned = plan["planned_values"]["root_module"]
    values, modules = set(), set()
    expected_modules = {None if c == "stack" else "module." + c for c, *_ in declarations.values()}
    for module in [planned, *planned.get("child_modules", [])]:
        parent = module.get("address")
        require(parent not in modules and (module is planned or not module.get("child_modules")), message)
        modules.add(parent)
        for item in module.get("resources", []):
            component, kind = validate(item, values, parent)
            address = item["address"]
            if address not in changes:
                require(item["mode"] == "data" and isinstance(item.get("values"), dict), message)
                counts[component, kind, "resolved"] += 1
                continue
            change = changes[address]
            after = change["after"]
            known = item.get("values")
            mask = change.get("after_unknown", {})
            require(isinstance(known, dict) and isinstance(after, dict) and isinstance(mask, dict), message)
            try:
                check_action(change, reconcile(after, known, mask))
            except PlanError as error:
                if kind.startswith("aws_acm_") or address == "aws_route53_record.validation[0]":
                    raise PlanError("unproven pending ACM challenge: inconsistent values or mask") from error
                raise
    # Data sources resolved during planning need not have a pending read.
    require(modules == expected_modules and required <= seen <= values, message)
    require(plan["output_changes"].keys() == plan["planned_values"]["outputs"].keys() == outputs,
            "incomplete full Test outputs")
    for name, output in plan["output_changes"].items():
        check_output(name, output, plan["planned_values"]["outputs"][name])
        counts["stack", "output", output["actions"][0]] += 1
    return counts, check_coverage(plan.get("checks"), checks)


# Includes the certificate predicates, provider aliases/account restrictions,
# attachment references and overrides. Re-review before changing the pin.
ACM_ROOT = "ae6416f09ac5301b06f6751c71afb08e26d696e5c1c7e50aca38ae7d34c40e14"
MANAGED_ROOT = "02042ba00893a178815470746bda510db86b700da86e392d6a8e54db46d60b95"


def expected_root(binding):
    return MANAGED_ROOT if binding.get("create_storage") or (binding.get("state") or {}).get("managed_storage") else ACM_ROOT


def root_identity(root, *, dynamic=False):
    inactive_archive(root)
    base = root.parents[1]
    files = [*root.iterdir(), *(base / "modules").glob("*/*")]
    return fingerprint({str(p.relative_to(base)): sha256(p) for p in files
                        if (p.parent.name == "keycloak" or p.relative_to(base).as_posix() == "modules/mtls/grants.tf") == dynamic
                        and p.name.endswith((".tf", ".tf.json", ".lock.hcl", ".zip"))})


ORIGIN_CHECKS = {"module.api.var.edge_origin_verify", "module.console.var.origin_verify_secret"}


def pending_origin(plan, root, binding, unresolved):
    if not unresolved & ORIGIN_CHECKS:
        return set()
    message = "unproven generated TEST origin"
    require(unresolved >= ORIGIN_CHECKS and plan["applyable"] is True
            and binding["root"] == root_identity(root) == expected_root(binding), message)
    rows = [item for item in plan["resource_changes"] if item["address"] == "random_password.origin_verify"]
    require(len(rows) == 1 and rows[0]["mode"] == "managed" and rows[0]["type"] == "random_password", message)
    change = rows[0]["change"]
    require(change["actions"] == ["create"] and change["before"] is None
            and change["after_unknown"]["result"] is True and change["after_sensitive"]["result"] is True
            and change["after"].get("result") is None and change["after"]["length"] == 48
            and change["after"]["special"] is False, message)
    calls = plan["configuration"]["root_module"]["module_calls"]
    for field in ORIGIN_CHECKS:
        _, module, _, name = field.split(".")
        require(calls[module]["expressions"][name]["references"] ==
                ["random_password.origin_verify.result", "random_password.origin_verify"], message)
    return ORIGIN_CHECKS


def pending_acm(plan, root, binding, inputs, unresolved):
    """Only after full inventory, action, discovery and detailed-exit checks."""
    record = "aws_route53_record.validation[0]"
    external = inputs["external_validation"]
    regions = {"test": ("existing_certificate", REGION, "aws"),
               "viewer": ("viewer_certificate", "us-east-1", "aws.us_east_1")}
    enabled = {name for name, (key, _, _) in regions.items() if inputs[key] is None}
    validations = {f"aws_acm_certificate_validation.{name}[0]" for name in enabled}
    expected = validations if external is not None else {record}
    if not enabled or unresolved != expected or plan["applyable"] is not True:
        return False
    message = "unproven pending ACM challenge"
    require(binding["discover_network"] and binding["root"] == root_identity(root) == expected_root(binding)
            and inputs["aws_region"] == binding["region"] == REGION
            and inputs["aws_account_id"] == binding["account"]
            and inputs["dns_zone_id"] == binding["dns_zone_id"]
            and inputs["base_domain"] == binding["base_domain"], message)
    for key in ("aws_account_id", "aws_region", "dns_zone_id", "base_domain",
                "existing_certificate", "viewer_certificate", "external_validation", "reused_challenge"):
        require(plan["variables"][key]["value"] == inputs[key], message)
    base = inputs["base_domain"]
    reused = inputs["reused_challenge"]
    if len(enabled) == 1:
        require(isinstance(reused, list) and len(reused) == 3 and reused[1] == "CNAME"
                and matches(r"_[a-f0-9]{32}\." + re.escape(base), reused[0])
                and matches(r"_[a-f0-9]{32}(\.[a-z0-9-]+)*\.acm-validations\.aws", reused[2])
                and (external is None or external == [reused[0], reused[2]]), message)
    else:
        require(reused is None and external is None, message)

    changes = {item["address"]: item for item in plan["resource_changes"]}
    planned = {item["address"]: item for item in plan["planned_values"]["root_module"]["resources"]}
    previous = (plan.get("prior_state") or {}).get("values", {}).get("root_module", {})
    prior = {item["address"] for item in previous.get("resources", [])}
    config = plan["configuration"]["root_module"]["resources"]
    aws = "registry.terraform.io/hashicorp/aws"

    def creation(address, provider, dependencies):
        item, view = changes[address], planned[address]
        change = item["change"]
        resource, = [r for r in config if r["address"] == address.removesuffix("[0]")]
        # breakdown already reconciled known fields and masked placeholders.
        require(resource["provider_config_key"] == provider and item["provider_name"] == view["provider_name"] == aws
                and address not in prior and change["before"] is None and change["actions"] == ["create"], message)
        for field, reference in dependencies.items():
            refs = resource["expressions"][field]["references"]
            require(isinstance(refs, list) and reference in refs
                    and all(ref == reference or reference.startswith(ref + "[") or reference.startswith(ref + ".")
                            for ref in refs), message)
        return change["after"], change["after_unknown"]

    def unknown_singleton(mask):
        return mask is True or (isinstance(mask, list) and len(mask) == 1 and mask[0] is True)

    state = binding["state"] or {}
    for name, (key, region, provider) in regions.items():
        if name not in enabled:
            require(matches(rf"arn:aws:acm:{region}:{binding['account']}:certificate/{test_preview.UUID}",
                            inputs[key]), message)
            continue
        address = f"aws_acm_certificate.{name}[0]"
        require(not any(arn.startswith(f"arn:aws:acm:{region}:") for arn in state.get("certs", [])), message)
        after, unknown = creation(address, provider, {"domain_name": "var.base_domain"})
        wildcard = "*." + base
        options = unknown["domain_validation_options"]
        require(after["domain_name"] == wildcard and after["validation_method"] == "DNS"
                and after.get("region", region) == region and all(unknown.get(k, False) is False for k in
                    ("region", "domain_name", "validation_method"))
                and unknown["arn"] is True and after.get("arn") is None
                and after["domain_validation_options"] == [{"domain_name": wildcard}]
                and isinstance(options, list) and len(options) == 1 and isinstance(options[0], dict)
                and options[0].keys() == {"resource_record_name", "resource_record_type", "resource_record_value"}
                and all(value is True for value in options[0].values()), message)
        validation, computed = creation(f"aws_acm_certificate_validation.{name}[0]", provider, {
            "certificate_arn": address + ".arn", "validation_record_fqdns": "local.validation_names"})
        require(computed["certificate_arn"] is True and validation.get("certificate_arn") is None
                and validation.get("region", region) == region and computed.get("region", False) is False, message)
        mask = computed.get("validation_record_fqdns")
        if external is not None:
            require(validation["validation_record_fqdns"] == [external[0]]
                    and ("validation_record_fqdns" not in computed or
                         (isinstance(mask, list) and len(mask) == 1 and mask[0] is False)), message)
        else:
            require(unknown_singleton(mask)
                    and validation.get("validation_record_fqdns") in (None, [None]), message)
    if external is None:
        after, unknown = creation(record, "aws", {"zone_id": "var.dns_zone_id",
                                                "name": "local.challenges[0][0]", "records": "local.challenges[0][1]"})
        require(not state.get("challenges") and unknown["name"] is True and unknown_singleton(unknown["records"])
                and all(unknown.get(k, False) is False for k in ("allow_overwrite", "zone_id", "type"))
                and after.get("name") is None and after.get("records") in (None, [None]), message)
    return True


def inventory_summary(environ, plan, binding, counts):
    # Addresses have already been matched to the independently expanded root.
    # Never render producer-controlled values, nested map keys or diagnostics.
    def unknown(mask):
        if isinstance(mask, dict):
            return any(map(unknown, mask.values()))
        if isinstance(mask, list):
            return any(map(unknown, mask))
        require(type(mask) is bool, "invalid unknown mask")
        return mask

    mode = "create" if binding["create_storage"] else (
        "managed" if (binding["state"] or {}).get("managed_storage") else "external")
    candidate = binding["product"]
    require(matches(CANDIDATE, candidate), "invalid review candidate")
    lines = [f"TEST · release storage: {mode} · external state backend · CI `{candidate}`",
             "", "| Address | Action | Changed fields | Unknown at plan |", "|---|---|---|---|"]
    totals = Counter()
    fields = {"name", "bucket", "arn", "id", "role", "policy", "version", "domain_name",
              "function_name", "runtime", "handler", "architectures", "tags", "tags_all", "region",
              "source_code_hash", "filename", "memory_size", "timeout", "zone_id", "records", "type",
              "environment", "security_groups", "subnet_ids", "vpc_id", "certificate_arn", "value"}

    def labels(keys):
        return ", ".join(sorted(fields & keys) + (["other"] if keys - fields else [])) or "—"

    def add(address, change, component, kind):
        action, = change["actions"]
        totals[component, kind, action] += 1
        mask = change.get("after_unknown", {})
        if kind == "output":
            pending = {"value"} if unknown(mask) else set()
            changed = set() if action == "no-op" else {"value"}
        else:
            before, after = change.get("before") or {}, change["after"]
            pending = {k for k, v in mask.items() if unknown(v)}
            changed = {k for k in before.keys() | after.keys() if not same_value(before.get(k), after.get(k))}
        lines.append(f"| `{address}` | {action} | {labels(changed)} | {labels(pending)} |")

    changed_addresses = set()
    for row in sorted(plan["resource_changes"], key=lambda r: r["address"]):
        changed_addresses.add(row["address"])
        add(row["address"], row["change"], row.get("module_address", "stack").removeprefix("module."), row["type"])
    root = plan["planned_values"]["root_module"]
    for module in [root, *root.get("child_modules", [])]:
        for item in module.get("resources", []):
            if item["address"] not in changed_addresses:
                totals[module.get("address", "stack").removeprefix("module."), item["type"], "resolved"] += 1
                lines.append(f'| `{item["address"]}` | resolved | — | — |')
    for name, change in sorted(plan["output_changes"].items()):
        add("output." + name, change, "stack", "output")
    require(totals == counts and totals, "inconsistent summary inventory")
    with open(environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
        print(*lines, "", sep="\n", file=summary)


def summarize(environ, run, counts, changed, unresolved=None, pending=None):
    require(matches("[a-f0-9]{40}", environ["GITHUB_SHA"]) and matches("[1-9][0-9]*", run),
            "invalid summary identity")
    result = "Changes detected." if changed else "No changes."
    if unresolved:
        labels = {"module.api.var.edge_origin_verify": "origin verification",
                  "module.console.var.origin_verify_secret": "origin verification",
                  "module.api.aws_lambda_function.console": "ACL and audience",
                  "aws_route53_record.validation": "regional ACM challenge agreement",
                  "aws_acm_certificate_validation.test": "regional ACM validation",
                  "aws_acm_certificate_validation.viewer": "viewer ACM validation"}
        groups = sorted({labels.get(a.removesuffix("[0]"), "other Terraform checks") for a in unresolved})
        result = "**INCOMPLETE — blocked.** Unresolved: " + "; ".join(groups) + ". Provisional counts only."
    if pending:
        label = "ACM and origin" if pending & ORIGIN_CHECKS else "ACM"
        result = f"**PENDING {label} — checked during APPLY**: " + ", ".join(sorted(pending)) + ". No release yet."
    lines = ["### Terraform test / stack", f"Commit: `{environ['GITHUB_SHA']}` · Run: `{run}`",
             result, "",
             "| Component | Resource type | Action | Count |", "|---|---|---|---:|"]
    for (component, kind, action), number in sorted(counts.items()):
        lines.append(f"| {component} | {kind} | {action} | {number} |")
    with open(environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
        print(*lines, sep="\n", file=summary)
    print(*lines, sep="\n")


def check_public_boundary(plan, rows, host):
    """The caller pins generated modules before either show. Defer only create-time IDs."""
    message = "unsafe TEST Keycloak public boundary"
    network, issuer = "module.network.", "module.keycloak."
    app, alb = (network + "aws_security_group." + name for name in ("app", "alb"))
    table = network + "aws_route_table.public"
    gateway = network + "aws_internet_gateway.this"
    lb = issuer + "aws_lb.keycloak"
    listener = issuer + "aws_lb_listener.https"
    target = issuer + "aws_lb_target_group.keycloak"
    acl = issuer + "aws_wafv2_web_acl.keycloak[0]"
    association = issuer + "aws_wafv2_web_acl_association.keycloak[0]"
    paths = ("/realms/acq-test/protocol/openid-connect/*", "/realms/acq-test/login-actions/*",
             "/realms/acq-test/.well-known/*", "/resources/*", "/.well-known/*")

    def values(address):
        return rows[address]["after"]

    def computed(address, key):
        return rows[address].get("after_unknown", {}).get(key) is True

    def contains_unknown(mask):
        if isinstance(mask, dict):
            return any(contains_unknown(v) for v in mask.values())
        if isinstance(mask, list):
            return any(contains_unknown(v) for v in mask)
        return mask is True

    def known_fields(address, *keys):
        mask = rows[address].get("after_unknown", {})
        require(not any(contains_unknown(mask.get(k)) for k in keys), message)

    def identity(address, key):
        value = values(address).get(key)
        require((isinstance(value, str) and value.strip() and not computed(address, key))
                or (value is None and rows[address]["actions"] == ["create"] and computed(address, key)), message)
        return value

    def link(address, path, destination, field="arn"):
        expected = identity(destination, field)
        data, mask = values(address), rows[address].get("after_unknown", {})
        for key in path:
            data = data[key] if isinstance(key, int) else data.get(key)
            if mask:
                require(mask is not True and (not isinstance(key, int) or len(mask) == 1), message)
                mask = mask[key] if isinstance(key, int) else mask.get(key)
        require(data == expected and (not mask if expected else
                rows[address]["actions"] == ["create"] and mask is True), message)

    groups = [identity(network + "aws_security_group." + name, "id")
              for name in ("app", "alb", "db", "endpoints")]
    known = [group for group in groups if group]
    require(len(known) == len(set(known)), message)
    if computed(app, "ingress"):
        require(groups[0] is None and values(app).get("ingress") is None, message)
    else:
        known_fields(app, "ingress")
        ingress = values(app).get("ingress")
        require(isinstance(ingress, list) and len(ingress) == 1, message)
        rule = ingress[0]
        require(groups[1] and rule["protocol"] == "tcp" and rule["from_port"] == rule["to_port"] == 8080
                and rule["security_groups"] == [groups[1]] and rule.get("self", False) is False
                and not any(rule.get(k) for k in ("cidr_blocks", "ipv6_cidr_blocks", "prefix_list_ids",
                                                 "cidr_ipv4", "cidr_ipv6", "prefix_list_id")), message)

    # A set can be wholly unknown while its element hashes depend on the new IGW.
    if computed(table, "route"):
        require(rows[table]["actions"] == ["create"] and values(table).get("route") is None
                and identity(gateway, "id") is None, message)
    else:
        route, = values(table)["route"]
        require(route["cidr_block"] == "0.0.0.0/0" and
                not any(v for k, v in route.items() if k not in ("cidr_block", "gateway_id")), message)
        link(table, ("route", 0, "gateway_id"), gateway, "id")

    https = values(listener)
    known_fields(listener, "protocol", "port")
    # Action order may be computed; there must still be exactly one known denial.
    default_mask, = rows[listener].get("after_unknown", {}).get("default_action", [{}])
    require(not any(contains_unknown(default_mask.get(k))
                    for k in ("type", "fixed_response", "forward", "redirect", "target_group_arn")), message)
    require(https["protocol"] == "HTTPS" and https["port"] == 443, message)
    link(listener, ("load_balancer_arn",), lb)
    link(association, ("resource_arn",), lb)
    link(association, ("web_acl_arn",), acl)
    default, = https["default_action"]
    fixed, = default["fixed_response"]
    require(default["type"] == "fixed-response" and fixed["status_code"] == "403"
            and not default.get("target_group_arn") and not default.get("forward")
            and not default.get("redirect"), message)
    fields = {app: ("id", "ingress"), alb: ("id",), table: ("id", "route"), gateway: ("id",),
              listener: ("arn", "load_balancer_arn", "protocol", "port", "default_action"),
              association: ("resource_arn", "web_acl_arn"), lb: ("arn", "security_groups"),
              target: ("arn",), acl: ("arn",)}
    fields[network + "aws_vpc_security_group_ingress_rule.app_from_alb"] = (
        "security_group_id", "referenced_security_group_id", "ip_protocol", "from_port", "to_port",
        "cidr_ipv4", "cidr_ipv6", "prefix_list_id")
    for index in range(2):
        fields[network + f"aws_route_table_association.public[{index}]"] = ("subnet_id", "route_table_id")
    for index, path in enumerate(paths):
        address = issuer + f"aws_lb_listener_rule.allowlisted_paths[{index}]"
        fields[address] = ("listener_arn", "priority", "condition", "action", "transform")
        rule = values(address)
        known_fields(address, "priority", "condition", "transform")
        link(address, ("listener_arn",), listener)
        require(rule["priority"] == 10 + index and not rule.get("transform"), message)
        conditions = {}
        for condition in rule["condition"]:
            (kind, blocks), = [(k, v) for k, v in condition.items() if v]
            block, = blocks
            require(kind not in conditions and not block.get("regex_values"), message)
            conditions[kind] = block["values"]
        require(conditions == {"host_header": [host], "path_pattern": [path]}, message)
        action, = rule["action"]
        require(action["type"] == "forward" and not action.get("redirect") and not action.get("fixed_response"), message)
        if action.get("forward"):
            forward, = action["forward"]
            require(len(forward["target_group"]) == 1, message)
            link(address, ("action", 0, "forward", 0, "target_group", 0, "arn"), target)
        if action.get("target_group_arn") or not action.get("forward"):
            link(address, ("action", 0, "target_group_arn"), target)

    # Do not accept a clean change alongside a contradictory rendered or prior view.
    def agrees(address, other):
        for key in fields[address]:
            left, right = values(address).get(key), other.get(key)
            if key == "condition":  # Unordered provider set.
                require(len(right) == len(left) and all(block in right for block in left), message)
            else:
                require(left == right, message)

    for address in fields:
        change = rows[address]
        if change["actions"] != ["create"]:
            known_fields(address, *fields[address])
            agrees(address, change["before"])
    for view in (plan["planned_values"], (plan.get("prior_state") or {}).get("values", {})):
        for module in view.get("root_module", {}).get("child_modules", []):
            for item in module.get("resources", []):
                address = item["address"]
                if address in fields:
                    agrees(address, item["values"])


def check_keycloak(plan, host):
    """Check observable values on both initial show and saved-plan readback."""
    message = "unsafe TEST Keycloak plan"
    image = installation.keycloak_image()
    variables = plan["variables"]
    require(variables["keycloak_image_digest"]["value"] == image
            and variables["keycloak_task_cpu_architecture"]["value"] == "X86_64", message)
    rows = {item["address"]: item["change"] for item in plan["resource_changes"]}
    network = "module.network."
    issuer = "module.keycloak."
    check_public_boundary(plan, rows, host)

    def after(address):
        return rows[address]["after"]

    def reference(address, key, targets, *, nested=False):
        # IDs may be unknown only while creating their target resources.
        change = rows[address]
        values = change["after"]
        mask = change.get("after_unknown", {})
        if nested:
            values, = values["network_configuration"]
            mask = mask.get("network_configuration", [{}])[0]
        ids = [after(network + target).get("id") for target in targets]
        if all(ids):
            if key in ("subnets", "subnet_ids", "security_groups"):
                require(sorted(values[key]) == sorted(ids) and len(set(ids)) == len(ids), message)
            else:
                require(values[key] == ids[0], message)
        else:
            unknown = mask.get(key)
            require(change["actions"] == ["create"] and not any(ids)
                    and (unknown is True or (isinstance(unknown, list) and len(unknown) == len(ids)
                                             and all(flag is True for flag in unknown)))
                    and values.get(key) in (None, [None] * len(ids))
                    and all(rows[network + target]["actions"] == ["create"]
                            and rows[network + target]["after_unknown"]["id"] is True for target in targets), message)

    service = issuer + "aws_ecs_service.keycloak"
    config, = after(service)["network_configuration"]
    require(config["assign_public_ip"] is True and after(service)["launch_type"] == "FARGATE"
            and after(issuer + "aws_rds_cluster_instance.keycloak")["publicly_accessible"] is False, message)
    reference(service, "security_groups", ["aws_security_group.app"], nested=True)
    reference(issuer + "aws_lb.keycloak", "security_groups", ["aws_security_group.alb"])
    reference(network + "aws_vpc_security_group_ingress_rule.alb_https", "security_group_id",
              ["aws_security_group.alb"])
    reference(network + "aws_vpc_security_group_ingress_rule.endpoints_from_vpc", "security_group_id",
              ["aws_security_group.endpoints"])
    for tier in ("public", "private"):
        subnets = [f"aws_subnet.{tier}[{i}]" for i in range(2)]
        require(all(after(network + s)["map_public_ip_on_launch"] is False for s in subnets), message)
        if tier == "public":
            reference(service, "subnets", subnets, nested=True)
            for index, subnet in enumerate(subnets):
                association = network + f"aws_route_table_association.public[{index}]"
                reference(association, "subnet_id", [subnet])
                reference(association, "route_table_id", ["aws_route_table.public"])
        else:
            reference(issuer + "aws_db_subnet_group.keycloak", "subnet_ids", subnets)
    task = rows[issuer + "aws_ecs_task_definition.keycloak"]
    platform, = task["after"]["runtime_platform"]
    require(platform == {"cpu_architecture": "X86_64", "operating_system_family": "LINUX"}, message)
    definitions = task["after"].get("container_definitions")
    if definitions is None:
        require(task["actions"] == ["create"] and task["after_unknown"]["container_definitions"] is True, message)
    else:
        container, = strict_json(definitions)
        require(container["name"] == "keycloak" and container["image"] == image, message)
    for name, port, target, source in (
            ("ingress_rule.app_from_alb", 8080, "app", "alb"),
            ("ingress_rule.db_from_app", 5432, "db", "app"),
            ("egress_rule.alb_to_tasks", 8080, "alb", "app"),
            ("egress_rule.app_to_https", 443, "app", None)):
        address = network + "aws_vpc_security_group_" + name
        rule = after(address)
        require(rule["ip_protocol"] == "tcp" and rule["from_port"] == rule["to_port"] == port
                and not rule.get("cidr_ipv6") and not rule.get("prefix_list_id"), message)
        reference(address, "security_group_id", ["aws_security_group." + target])
        if source:
            require(not rule.get("cidr_ipv4"), message)
            reference(address, "referenced_security_group_id", ["aws_security_group." + source])
        else:
            require(rule["cidr_ipv4"] == "0.0.0.0/0" and not rule.get("referenced_security_group_id"), message)


def check_plan(plan, binding, inputs, fresh, read, env):
    state = binding.get("state") or {}
    require(fresh == (binding.get("state") is None or state.get("storage_only", False)), "inconsistent stack observation")
    require(matches(r"1\.[0-9]+", plan["format_version"]) and plan["terraform_version"] == "1.17.2"
            and plan.get("complete") is True and plan.get("errored") is False
            and not any(plan.get(key) for key in ("resource_drift", "deferred_changes", "action_invocations")),
            "incomplete plan, drift or unsupported actions")
    creating = binding.get("create_storage", False)
    require(not creating or fresh and not state, "unexpected storage transition")
    if creating or state.get("managed_storage"):
        release_storage.changes(plan, binding, creating)
    if binding.get("product"):
        check_keycloak(plan, inputs["auth_fqdn"])
        require(isinstance(plan.get("output_changes"), dict)
                and {"console_bucket_name", "console_distribution_id", "acl_api_id", "processor_api_id"}
                <= plan["output_changes"].keys(), "missing full Test outputs")
    guard_plan(plan, binding["role"], PlanError, binding["state_bucket"])
    check_issuer_plan(plan, binding["account"], fresh, PlanError)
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
        if (creating or state.get("managed_storage")) and address == item["type"] + ".release" and item["type"] in release_storage.KINDS:
            changes[address] = actions
            continue
        require(item["mode"] == "managed" and isinstance(after, dict) and (
            (create and before is None) or
            (not fresh and isinstance(before, dict) and actions in (["no-op"], ["update"]))
        ), "unsupported managed change or existing resource in fresh plan")
        if item["type"] == "aws_kms_key":
            require(address == "aws_kms_key.issuer" and actions in (["create"], ["no-op"])
                    and after.get("customer_master_key_spec") == "ECC_NIST_EDWARDS25519"
                    and after.get("key_usage") == "SIGN_VERIFY" and after.get("multi_region") is False
                    and after.get("enable_key_rotation") is False and after.get("is_enabled") is True,
                    "unsafe TEST issuer key change")
        if item["type"] == "aws_api_gateway_method":
            require(after.get("authorization") == "AWS_IAM" and not after.get("authorizer_id")
                    and after.get("http_method") == ("GET" if address.endswith(".version[0]") else "POST"),
                    "unsafe TEST REST method")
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
            if binding.get("product"):
                expected = dict(function_name=RELEASE_FUNCTION_NAMES[address], runtime="java25",
                                handler=handlers(ROOT)[RELEASE_FUNCTIONS[address]], architectures=["arm64"],
                                filename="./inactive.zip", source_code_hash=INACTIVE_B64)
                require(create == fresh and (create or actions == ["no-op"] and before == after)
                        and all(after.get(k) == v for k, v in expected.items())
                        and not any(after.get(k) for k in CODE_FIELDS if k != "source_code_hash")
                        and not any(change.get("after_unknown", {}).get(k) is True for k in expected.keys() | CODE_FIELDS.keys()),
                        "unexpected TEST Lambda creation or update")
                continue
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
    return strict_json(command("gh", "api", f"repos/{TEST_REPOSITORY}/{path}"))


def matches_id(value, expected):
    return type(value) is int and value > 0 and value == expected


def operation(environ):
    """Verify the active dispatch; GitHub gates each job through its Environment."""
    run, job = environ["GITHUB_RUN_ID"], environ["GITHUB_JOB"]
    action = environ["OPERATION"]
    require(action in ("PLAN", "APPLY") and re.fullmatch("[1-9][0-9]*", run)
            and environ["GITHUB_RUN_ATTEMPT"] == "1", "invalid dispatch")
    record = github(f"actions/runs/{run}")
    require(matches_id(record["id"], int(run)) and all(record[k] == v for k, v in {
        "event": "workflow_dispatch", "head_branch": "main",
        "head_sha": environ["GITHUB_SHA"], "path": ".github/workflows/deploy-product.yml",
        "run_attempt": 1, "status": "in_progress", "conclusion": None,
    }.items()) and all(matches_id(record[key]["id"], 1464183820) for key in ("repository", "head_repository"))
            and type(record["run_attempt"]) is int, "invalid current run")
    if job == "plan":
        require(not environ.get("REVIEW_DIGEST"), "unexpected review digest")
        return run, None
    digest = environ.get("REVIEW_DIGEST", "")
    require(job == "apply" and action == "APPLY" and re.fullmatch(HASH, digest), "missing reviewed plan binding")
    return run, digest


def review_digest(run, commit, binding, inputs, plan):
    payload = ["test", "stack", run, commit, binding, inputs, sha256(plan)]
    return fingerprint(payload)


def put_once(read, bucket, key, path, *, backend=False):
    checksum = base64.b64encode(bytes.fromhex(sha256(path))).decode()
    result = read("s3api", "put-object", *bucket, "--key", key, "--body", str(path),
                  "--if-none-match", "*", "--server-side-encryption", "AES256", "--checksum-sha256", checksum)
    version = result.get("VersionId", "null")
    require(is_sse_s3(result) and result["ChecksumSHA256"] == checksum
            and (object_version(version) or backend and version == "null"),
            "private conditional write could not be verified")
    return result


def plan_retention(read, private, state_key):
    """Return the verified expiry coverage ('both' or 'current'), or False."""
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
        # A null object alone cannot distinguish suspended from never versioned.
        if len(found) == 2:
            return "both"
        if (found == {"Expiration"}
                and read("s3api", "get-bucket-versioning", *private) == {}):
            return "current"
        return False
    except (PlanError, KeyError, TypeError, AttributeError, subprocess.SubprocessError):
        return False


def custody_reader(read, bucket, retention):
    """Check every backend observation, including noncurrent and companion records."""
    if retention != "current":
        return read

    def checked(*args):
        result = read(*args)
        if args[0] == "s3api" and "--bucket" in args and args[args.index("--bucket") + 1] == bucket:
            require(result.get("VersionId", "null") == "null" and not result.get("DeleteMarkers")
                    and all(item["VersionId"] == "null" for item in result.get("Versions", [])),
                    "backend history contradicts current-only expiry; reconcile privately")
        return result

    return checked


def check_plan_removal(metadata, observations):
    """Absent lock fields are not evidence of permission to delete."""
    reason = "saved plan removal blocked or uncertain; reconcile privately"
    require(metadata.get("DeleteMarker", False) is False, "plan cleanup unconfirmed; reconcile privately")
    require(metadata.get("ObjectLockLegalHoldStatus", "OFF") == "OFF", reason)
    if "ObjectLockMode" in metadata or "ObjectLockRetainUntilDate" in metadata:
        until = metadata.get("ObjectLockRetainUntilDate")
        require(metadata.get("ObjectLockMode") in ("GOVERNANCE", "COMPLIANCE")
                and matches(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)", until),
                reason)
        try:
            expiry = datetime.fromisoformat(until)
            require(expiry.timestamp() < time.time(), reason)
        except (ValueError, OverflowError):
            raise ReleaseRefused(reason) from None
        retention = metadata["ObjectLockMode"], expiry
        require(observations.setdefault("retention", retention) == retention, reason)
    if "Expiration" in metadata:
        require(observations.setdefault("expiration", metadata["Expiration"]) == metadata["Expiration"], reason)


def check_plan_prefix(read, private, key=None, expected=None):
    versions, markers = history(read, private, PLAN_PREFIX, backend=True)
    require(not markers and len(versions) == int(key is not None)
            and all(item["Key"] == key and item["IsLatest"] for item in versions),
            "unexpected temporary prefix history; reconcile privately")
    if versions:
        require(expected is None or versions[0] == expected, "saved plan changed; reconcile privately")
        return versions[0]


def remove_plan(read, private, key, version):
    require(re.fullmatch(re.escape(PLAN_PREFIX) + r"[1-9][0-9]*(?:\.storage)?\.tfplan", key)
            and (object_version(version) or isinstance(version, dict) and matches(r'"[a-zA-Z0-9._-]+"', version["etag"])),
            "invalid plan cleanup target")
    result = read("s3api", "delete-object", *private, "--key", key, *object_selector(version))
    confirmed = result in ({}, {"VersionId": "null"}) if isinstance(version, dict) else result.get("VersionId") == version
    require(confirmed and not result.get("DeleteMarker"), "plan cleanup unconfirmed; reconcile privately")
    check_plan_prefix(read, private)
    print("Private plan removed; empty history verified.", flush=True)


def plan_identity(read, private, key, *, uploaded=None, reserved=False):
    # After reservation the complete listing serves as the exact version
    # readback too. Keep HEAD and the final listing within the two-read budget.
    expected = None
    if not reserved:
        versions, markers = history(read, private, key, backend=True)
        require(not markers and len(versions) == 1 and versions[0]["Key"] == key and versions[0]["IsLatest"],
                "missing or ambiguous saved plan; reconcile privately")
        expected = versions[0]
    head = read("s3api", "head-object", *private, "--key", key)
    item = check_plan_prefix(read, private, key, expected)
    version = item["VersionId"]
    require(uploaded is None or version == uploaded.get("VersionId", "null"), "private plan version changed")
    if version == "null":
        version = {"etag": item["ETag"], "size": item["Size"], "modified": item["LastModified"]}
        require(isinstance(version["modified"], str) and version["modified"]
                and (uploaded is None or uploaded["ETag"] == version["etag"]), "private plan changed")
    require(current_matches(head, version), "unverified plan storage; reconcile privately")
    try:
        match = re.fullmatch(r'expiry-date="([^"]+ GMT)", rule-id="[^"]+"', head.get("Expiration", ""))
        require(match, "unverified plan expiry")
        expiry = int(parsedate_to_datetime(match[1]).timestamp())
    except (ReleaseRefused, TypeError, ValueError):
        if uploaded is not None:
            remove_plan(read, private, key, version)
        raise
    if uploaded is not None and time.time() >= expiry:
        remove_plan(read, private, key, version)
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
    require(matches(BUCKET, custody)
            and custody not in excluded,
            "invalid or overlapping private test custody or state bucket")
    require("legacy_state_bucket_names" in inputs, "missing exclusion inputs")
    return custody


@contextmanager
def private_root(environ, inputs):
    work = Path(mkdtemp(prefix="test-stack-", dir=environ["RUNNER_TEMP"]))
    root = None
    try:
        root = materialize(work)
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


DIAGNOSTIC_HINTS = {
    "Unreadable module directory": "module directory unreadable; check materialized module paths",
    "Module not installed": "module missing; verify init and module sources",
    "Failed to download module": "module download failed; verify the pinned source and access",
    "Invalid module source address": "invalid module source; check the module declaration",
    "No value for required variable": "missing required input; compare prepared inputs with root variables",
    "Missing required argument": "missing argument; compare declaration with module or provider schema",
    "Reference to undeclared input variable": "undeclared input; check root and module variable declarations",
    "Error acquiring the state lock": "state lock; check active writers privately",
    "Invalid count argument": "invalid count; check plan-time inputs",
    "Invalid for_each argument": "invalid for_each; check plan-time keys",
    "Invalid index": "invalid index; check collection keys",
    "Unsupported attribute": "unsupported attribute; check module inputs",
    "Invalid value for variable": "invalid variable; check reviewed inputs",
    "Invalid provider configuration": "provider configuration; check provider settings",
    "Plugin did not respond": "provider unresponsive; check provider health",
    "No valid credential sources found": "provider credentials; check session privately",
}

# A single complete SDK error in an error diagnostic is reported context,
# not a verified call. Never combine fragments or emit the captured text.
BUCKET_CONTEXT = r"reading S3 Bucket(?: \([a-zA-Z0-9._-]{1,255}\))?"
PROVIDER_DENIAL = re.compile(
    rf"(?:(?:{BUCKET_CONTEXT}: )?operation error (?P<bucket>S3: HeadBucket)"
    r"|operation error [A-Za-z][A-Za-z0-9]{0,63}: [A-Za-z][A-Za-z0-9]{0,127}), "
    r"(?:https response error )?StatusCode: 403, "
    r"(?:RequestID: [a-zA-Z0-9_-]{1,256}, )?(?:HostID: [a-zA-Z0-9+/=_-]{1,1024}, )?"
    r"api error (?:(?P<denied>AccessDenied)(?:: Access Denied)?|Forbidden(?:: Forbidden)?)"
)
UNKNOWN_DIAGNOSTIC = ("unknown error; no raw diagnostic retained; check the bound revision "
                      "with synthetic inputs offline")


def diagnostic_sources(root, inputs=None):
    """Snapshot only materialized declarations, before Terraform writes anything."""
    work = root.parents[1]
    sources = {}
    for path in (*root.glob("*.tf"), *(work / "modules").glob("*/*.tf")):
        relative = path.relative_to(work)
        if path.is_symlink() or not re.fullmatch(r"[a-zA-Z0-9_/-]+\.tf", str(relative)):
            continue
        body = path.read_bytes()
        repo = ROOT / "infra/terraform" / relative
        label = "repo infra/terraform/" if repo.is_file() and repo.read_bytes() == body else "generated "
        sources[os.path.relpath(path, root)] = (label + str(relative), body.decode().splitlines())
    addresses = inventory(root, inputs)[0] if inputs is not None else {}
    return sources, {name: name.partition("[")[0] for name in addresses}


def diagnostic_hint(diagnostic, sources, addresses):
    location = "source unavailable"
    span = diagnostic.get("range")
    if isinstance(span, dict) and isinstance(span.get("filename"), str) and isinstance(span.get("start"), dict):
        filename = span["filename"].removeprefix("./")
        label, lines = sources.get(filename, ("", ()))
        line, column = span["start"].get("line"), span["start"].get("column")
        if (type(line) is int and type(column) is int and 1 <= line <= len(lines)
                and 1 <= column <= len(lines[line-1]) + 1):
            location = f"{label}:{line}:{column}"
    summary = diagnostic.get("summary")
    detail = diagnostic.get("detail", "")
    hint = DIAGNOSTIC_HINTS.get(summary) if isinstance(summary, str) else None
    if isinstance(summary, str) and isinstance(detail, str):
        denial = PROVIDER_DENIAL.fullmatch(detail or summary)
        if denial and (not detail or (denial["bucket"] and re.fullmatch(BUCKET_CONTEXT, summary)
                                      and detail.startswith("operation error "))):
            if denial["bucket"] and denial["denied"]:
                hint = "provider-reported S3 HeadBucket 403 AccessDenied; verify bucket target and session access"
            else:
                hint = "provider-reported 403 authorization failure; verify target and session access"
    address = diagnostic.get("address")
    if isinstance(address, str) and address in addresses:
        location += f"; declaration {addresses[address]}"
    priority = (hint is None, location == "source unavailable")
    if not hint and location != "source unavailable":
        hint = "unknown error; inspect the declaration and inputs privately"
    return priority, f"{location}; {hint or UNKNOWN_DIAGNOSTIC}"


def report_failure(work, phase, sources):
    """Render at most three safe errors. Never echo tool text, even on parse failure."""
    hints = []
    truncated = False
    for stream in ("out", "err"):
        if phase in ("show", "output") and stream == "out":
            continue  # Private plan and output documents are never diagnostics.
        try:
            path = work / f"{phase}.{stream}"
            if path.is_symlink() or not path.is_file():
                continue
            with path.open("rb") as source:
                # UI events are newline-delimited. Prefer the tail on verbose
                # failures, discarding a possible partial first record.
                limit = 4 * 1024 * 1024
                if path.stat().st_size > limit:
                    truncated = True
                    if phase == "validate":
                        continue
                    source.seek(-limit, os.SEEK_END)
                    source.readline(limit)
                data = source.read(limit)
            if phase == "validate":
                errors = strict_json(data)["diagnostics"]
            else:
                errors = []
                lines = data.rstrip(b"\n").rsplit(b"\n", 4096)
                truncated |= len(lines) > 4096
                for line in lines[-4096:]:
                    try:
                        event = strict_json(line)
                    except (ValueError, RecursionError):
                        continue
                    if (isinstance(event, dict) and event.get("type") == "diagnostic"
                            and event.get("@level", "error") == "error"):
                        errors.append(event.get("diagnostic"))
            truncated |= len(errors) > 4096
            for error in errors[:4096]:
                if isinstance(error, dict) and error.get("severity") == "error":
                    hints.append(diagnostic_hint(error, *sources))
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            continue
    ranked = sorted(dict.fromkeys(hints), key=lambda item: item[0])
    if not ranked:
        print(f"::error::Terraform {phase}: source unavailable; {UNKNOWN_DIAGNOSTIC}", file=sys.stderr)
    for _, hint in ranked[:3]:
        print(f"::error::Terraform {phase}: {hint}", file=sys.stderr)
    if truncated or len(ranked) > 3:
        print("Terraform diagnostic output truncated; additional records omitted.", file=sys.stderr)


def checkpoint(value):
    os.write(3, (value + "\n").encode())


def native_phase(work, phase, sources):
    """Release exactly one workflow checkpoint and require its own exit code."""
    checkpoint(phase)
    status = sys.stdin.readline(5)
    if status != "0\n" and not (phase == "plan" and status == "2\n"):
        report_failure(work, phase, sources)
        raise ReleaseRefused(f"Terraform {phase} failed or interrupted")
    if phase in ("show", "output"):
        path = work / f"{phase}.out"
        require(path.is_file() and not path.is_symlink(), "missing private Terraform document")
        return strict_json(path.read_bytes())
    return int(status)


def apply_saved(work, sources, root, read, stack, prefix, apply_run):
    require(matches(r"[1-9][0-9]*", apply_run), "invalid apply run")
    emergency = root / "errored.tfstate"
    previous = signal.signal(signal.SIGTERM, interrupted)
    try:
        native_phase(work, "apply", sources)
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
                    verify_private_bucket(read, stack, backend=True)
                    put_once(read, stack, key, emergency, backend=True)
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
    standalone = environ["OPERATION"] == "PLAN"
    require(not standalone or not approval, "standalone inspection cannot apply")
    with private_root(environ, inputs) as (work, root):
        topology = topology_identity(work / "modules")
        env = {key: environ[key] for key in keys}
        env.update(HOME=str(work), AWS_REGION=REGION, AWS_PAGER="", AWS_EC2_METADATA_DISABLED="true",
                   AWS_IGNORE_CONFIGURED_ENDPOINT_URLS="true", TF_IN_AUTOMATION="true",
                   TF_WORKSPACE="default", CHECKPOINT_DISABLE="1", TMPDIR=str(work))

        saved_key = f"{PLAN_PREFIX}{plan_run}.tfplan"
        observations = {}

        def read(*args):
            result = aws_json(env, "Test provisioning readback", *args)
            if args[0] == "s3api" and (saved_key in args or PLAN_PREFIX in args):
                check_plan_removal(result, observations)
                for item in result.get("Versions", []):
                    check_plan_removal(item, observations)
            return result

        def recover(*args):
            return aws_json(env, "Test state recovery", *args, timeout=12)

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
            require(backend_snapshot(binding) == binding["discovery"], "backend protections changed")
        prefix = f"first-test/{bucket}/stack"
        retention = not standalone and custody and plan_retention(read, private, key)
        raw_read = read
        read = custody_reader(read, bucket, retention)
        evidence, writes = {}, {}
        observed = observe_backend(read, env, work, binding, bucket_args, located=True, plan_run=plan_run,
                                   evidence=evidence)

        def continuity():
            if binding.get("product"):
                verify_transition(journal(read, private, bucket), evidence, writes)
        require(standalone or retention, "verified custody and retention required; APPLY unavailable")
        require(observed is not None or not ((inputs.get("enable_test_live_trace") and not binding.get("product"))
                                             or inputs.get("test_console_release_sha256")),
                "initial stack must leave LIVE and console release inactive")
        initial_stack = observed is None or observed.get("storage_only", False)
        inputs = test_preview.discover(read, inputs, None if initial_stack else observed)
        product = binding.get("product")
        storage = False
        if product:
            from stage_initial_zip import stage
            args = ("--bucket", release_bucket(binding), "--expected-bucket-owner", account)
            require(inputs["release_artifact_bucket_name"] == args[1], "foreign release bucket")
            try:
                location = read("s3api", "get-bucket-location", *args)
            except MissingBucket:
                require(observed is None, "missing existing release storage")
                storage = True
            else:
                require(location == {"LocationConstraint": REGION},
                        "release storage collision or foreign location")
            if not standalone:
                check_plan_prefix(read, private, saved_key if approval else None)
            require(inputs["keycloak_image_digest"] == installation.keycloak_image(), "unapproved TEST Keycloak image")
            run, artifact_id, manifest = product.split(":")
            require(run == candidate_run(environ["GITHUB_SHA"]) and run != plan_run, "CI run changed")
            if storage or (observed or {}).get("managed_storage"):
                release_storage.render(root)
                inputs = inputs | {"release_policy": json.dumps(release_storage.policy(binding), sort_keys=True)}
            if storage:
                verify_absent_bucket(env, args)
            package = stage(read, work, account, environ["GITHUB_SHA"], (args[1], run, artifact_id, manifest),
                            role=role, absent=storage)
            require(package["run"] == run and package["artifact_id"] == artifact_id, "CI identity changed")
            binding = binding | {"candidate": [run, artifact_id], "state": observed, "retention": retention,
                                 "attempts": fingerprint(evidence),
                                 "create_storage": storage, "intent": package, "archive": inactive_archive(root)}
        else:
            if not environ.get("LAMBDA_PACKAGE"):
                artifact, candidate = resolve_package(read, work, binding, inputs, environ["GITHUB_SHA"])
                inputs = inputs | dict.fromkeys(RELEASE_FUNCTIONS.values(), artifact)
                binding = binding | {"candidate": candidate}
            binding = binding | {"state": observed, "dependencies": dependencies(read, inputs, binding["builds"])}
        backend = dict(bucket=bucket, key=key, region=binding["backend_region"],
                       allowed_account_ids=[account], encrypt=True, use_lockfile=True)
        with (work / "backend.tfbackend").open("x") as config:
            for name, value in backend.items():
                literal = json.dumps(value).replace("${", "$${").replace("%{", "%%{")
                print(f"{name} = {literal}", file=config)
        if product:
            binding["root"] = root_identity(root)
            binding["specialization"] = root_identity(root, dynamic=True)
            require(binding["root"] == expected_root(binding), "changed TEST root")
            binding["topology"] = topology
        sources = diagnostic_sources(root, inputs if product else None)
        checkpoint(work.name)
        for phase in ("init", "validate"):
            require_budget(environ, INIT_TIMEOUT)
            native_phase(work, phase, sources)
        path, plan = work / "inputs.tfvars.json", work / "review.tfplan"
        if approval:
            identity = plan_identity(read, private, saved_key)
            binding["plan"] = identity
            receipt = read("s3api", "get-object", *private, "--key", saved_key,
                           *object_selector(identity["version"]), "--checksum-mode", "ENABLED", str(plan))
            require(current_matches(receipt, identity["version"])
                    and receipt["ChecksumSHA256"] == base64.b64encode(bytes.fromhex(sha256(plan))).decode(),
                    "invalid private plan storage")
            digest = review_digest(plan_run, environ["GITHUB_SHA"], binding, inputs, plan)
            require(digest == approval, "saved plan or reviewed inputs changed; reconcile privately")
            check_reviewed_expiry(read, private, saved_key, identity)
        else:
            path.write_text(json.dumps(inputs, allow_nan=False).replace("${", "$${").replace("%{", "%%{"))
            require_budget(environ, PLAN_TIMEOUT + LOCK_CLEANUP_TIMEOUT + 8 * AWS_TIMEOUT)
            if not product and not standalone:
                require(history(read, private, saved_key, backend=True) == ([], []), "previous saved plan history")
            status = native_phase(work, "plan", sources)
        require(plan.is_file() and not plan.is_symlink(), "missing private plan")
        reviewed = sha256(plan)
        require_budget(environ, INIT_TIMEOUT)
        rendered = native_phase(work, "show", sources)
        require(sha256(plan) == reviewed, "plan changed during review")
        if product:
            require(binding["root"] == root_identity(root) == expected_root(binding)
                    and binding["specialization"] == root_identity(root, dynamic=True)
                    and topology_identity(work / "modules") == topology, "changed TEST root")
        installs = check_plan(rendered, binding, inputs, initial_stack, read, env)
        validate_exit((0 if installs is None else 2) if approval else status, rendered, installs)
        counts, unresolved = breakdown(rendered, root, inputs) if product else (Counter(), set())
        require(not initial_stack or installs is not None, "first stack requires creation")
        pending = pending_origin(rendered, root, binding, unresolved)
        unresolved = unresolved - pending
        if unresolved and pending_acm(rendered, root, binding, inputs, unresolved):
            pending = pending | unresolved
        elif unresolved:
            summarize(environ, plan_run, counts, installs is not None, unresolved)
            raise PlanError("unresolved Terraform checks; no verified plan")
        require(not (root / "errored.tfstate").exists(), "emergency state requires reconciliation")
        if installs:
            require(all(binding["candidate"]) and binding["candidate"][0] != plan_run,
                    "code installation requires independent CI run and artifact ID")
        if approval:
            require(product or installs is not None, "no changes to apply")
        if installs and not product and environ.get("LAMBDA_PACKAGE"):
            verify_installs(environ, work, read, installs, plan_run, account)
        require_current_main()
        require(observe_backend(read, env, work, binding, bucket_args) == observed, "backend changed")
        continuity()

        if product:
            if bootstrap_scope.get() is not None:
                bootstrap_scope.get().cache_clear()
            require((standalone or plan_retention(read, private, key) == retention)
                    and backend_snapshot(binding) == binding["discovery"],
                    "backend protections changed")
            require(operation(environ) == (plan_run, approval), "inactive plan run")
            inventory_summary(environ, rendered, binding, counts)

        if standalone:
            summarize(environ, plan_run, counts, installs is not None, pending=pending)
            with open(environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
                print("outcome=inspected", file=output)
            return

        def confirm(current):
            require(approval, "missing approved APPLY")
            if installs is not None:
                require(not observed or (current["lineage"] == observed["lineage"]
                                         and current["serial"] > observed["serial"]
                                         and current["version"] != observed["version"]), "invalid post-apply state")
            else:
                require(all(current[k] == observed[k] for k in ("version", "serial", "lineage")),
                        "state changed after no-op")
            require_budget(environ, INIT_TIMEOUT)
            outputs = native_phase(work, "output", sources)
            selected = current["resources"] | {"console_bucket_name": inputs["console_bucket_name"]}
            require(all(outputs.get(k) == {"type": "string", "sensitive": False, "value": v}
                        and outputs[k]["sensitive"] is False
                        for k, v in selected.items()), "missing, sensitive or inconsistent stack outputs")

        def publish(current):
            from deploy_product import receipt
            require(not (root / "errored.tfstate").exists(), "emergency state requires reconciliation")
            require(operation(environ) == (plan_run, approval), "run or plan binding changed before handoff")
            require_current_main()
            require(observe_backend(read, env, work, binding | {"release_outputs": True}, bucket_args) == current,
                    "state changed during handoff")
            storage_proof = None
            if (observed or {}).get("storage_only"):
                prior = observed.copy()
                storage_run = prior.pop("storage_run")
                storage_proof = (f"first-test/{bucket}/storage/attempts/{storage_run}/success",
                                 storage_receipt(binding, prior))
            attempts = product_history(read, private, bucket, current, plan_run, approval,
                                       storage_proof=storage_proof, expected=evidence)
            data = receipt(environ, current, "applied", approval, package, attempts, propagation=storage)
            check_plan_prefix(read, private)
            with open(environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
                print(f"outcome=applied\nrelease={data}", file=output)
                print(f"propagation={str(storage).lower()}", file=output)

        if not approval:
            if not product and installs is None:
                summarize(environ, plan_run, counts, False)
                print("No changes. No saved plan or APPLY required.")
                return
            # A mode change can race the last status check. Only a verified PUT
            # receipt authorizes cleanup of a newly discovered real version.
            check_plan_prefix(read, private)
            require(not plan.is_symlink() and sha256(plan) == reviewed, "plan changed before custody")
            receipt = put_once(raw_read, private, saved_key, plan, backend=True)
            if retention == "current" and object_version(receipt.get("VersionId")):
                try:
                    remove_plan(raw_read, private, saved_key, receipt["VersionId"])
                except (PlanError, ReleaseRefused, KeyError, TypeError, AttributeError, OSError,
                        subprocess.SubprocessError) as exc:
                    raise ReleaseRefused("unexpected plan version; cleanup uncertain; reconcile privately") from exc
                raise ReleaseRefused("unexpected plan version removed; review backend custody")
            identity = plan_identity(read, private, saved_key, uploaded=receipt)
            if product:
                require(plan_retention(read, private, key) == retention,
                        "plan retention changed after upload; reconcile privately")
            binding["plan"] = identity
            require(sha256(plan) == reviewed, "plan changed during custody")
            digest = review_digest(plan_run, environ["GITHUB_SHA"], binding, inputs, plan)
            require(plan_identity(read, private, saved_key) == identity, "saved plan changed; reconcile privately")
            check_reviewed_expiry(read, private, saved_key, identity)
            continuity()
            summarize(environ, plan_run, counts, installs is not None, pending=pending)
            with open(environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
                print(f"\nExpires (Unix seconds): {identity['expiry']}", f"Plan SHA-256: `{sha256(plan)}`",
                      f"Review SHA-256: `{digest}`", sep="\n\n", file=summary)
                print("\nA separate test approval is required for this exact plan.", file=summary)
            with open(environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
                print("outcome=review", file=output)
                print(f"review_digest={digest}\napply_ready=true", file=output)
            return
        require(operation(environ) == (plan_run, digest), "run or plan binding changed")
        attempt = f"{prefix}/attempts/{plan_run}"
        marker = work / "attempt"
        marker.write_text(f"{environ['GITHUB_RUN_ID']}:{digest}")
        budget = APPLY_TIMEOUT + APPLY_GRACE + RECOVERY_TIMEOUT
        require(plan_identity(read, private, saved_key) == identity, "saved plan changed; reconcile privately")
        check_reviewed_expiry(read, private, saved_key, identity)
        # Fixed allowance for the entire reservation-to-apply window, not a call count.
        cleanup_budget = 5 * AWS_TIMEOUT
        require(time.time() + APPLY_TIMEOUT + APPLY_GRACE + cleanup_budget < identity["expiry"],
                "insufficient time before plan expiry")
        require_budget(environ, budget + cleanup_budget, "reservation preflight")
        if storage:
            verify_absent_bucket(env, args)
        continuity()
        if product:
            require(operation(environ) == (plan_run, approval), "inactive apply run")
            require_budget(environ, budget + cleanup_budget, "before reservation")
        confirmed = "review verified; reservation unconfirmed"
        try:
            writes[f"{attempt}/start"] = put_once(read, private, f"{attempt}/start", marker, backend=True)
            confirmed = "reservation verified; plan removal unconfirmed"
            print("TEST reservation verified; saved plan removal pending.", flush=True)
            continuity()
            # Consume the remote plan before mutation. Even an interrupted
            # apply then leaves only the private runner copy and the audit trail.
            require(plan_identity(read, private, saved_key, reserved=True) == identity,
                    "saved plan changed; reconcile privately")
            continuity()
            remove_plan(read, private, saved_key, identity["version"])
            confirmed = "reservation verified; private plan removed and empty history verified"
            require(review_digest(plan_run, environ["GITHUB_SHA"], binding, inputs, plan) == approval,
                    "approved bytes changed")
            if storage:
                require(state_version(read, bucket_args, key) is None, "state appeared before storage creation")
                verify_absent_bucket(env, args)
            if product:
                if not storage:
                    verify_private_bucket(read, args)
                    release_storage.verify(read, binding)
                latest = state_version(read, bucket_args, key)
                expected = (observed or {}).get("version")
                if isinstance(expected, dict):
                    expected = {k: expected[k] for k in ("etag", "size")}
                require(latest == expected, "state changed before execution")
                require(root_identity(root) == expected_root(binding) and binding["archive"] == inactive_archive(root)
                        and binding["specialization"] == root_identity(root, dynamic=True),
                        "changed TEST apply material")
            continuity()
            if product:
                require(operation(environ) == (plan_run, approval), "inactive apply run")
            require_budget(environ, budget, "before apply")
            require(time.time() + APPLY_TIMEOUT + APPLY_GRACE < identity["expiry"], "insufficient time before plan expiry")
            require(not plan.is_symlink() and sha256(plan) == reviewed, "approved plan changed before apply")
            apply_saved(work, sources, root, recover, bucket_args, prefix, environ["GITHUB_RUN_ID"])
            if product:
                version = state_version(read, bucket_args, key)
                require(version is not None, "missing full state")
                current = read_state(env, binding | {"state_version": version, "release_outputs": True}, work)
                require(not current.get("storage_only") and bool(current.get("managed_storage")) ==
                        bool(storage or (observed or {}).get("managed_storage")), "incomplete storage creation")
                confirm(current)
                verify_private_bucket(read, args)
                release_storage.verify(read, binding)
                require(state_version(read, bucket_args, key) == version, "storage state changed")
                if storage:
                    marker.write_bytes(combined_marker(plan_run, digest, bucket, current))
            continuity()
            if product:
                require(operation(environ) == (plan_run, approval), "inactive apply run")
            writes[f"{attempt}/success"] = put_once(read, private, f"{attempt}/success", marker, backend=True)
            confirmed = "plan removal and stack success marker verified; handoff unconfirmed"
            continuity()
            if product:
                publish(current)
        except BaseException:
            # Also report cancellation, without guessing the outcome of an in-flight write.
            print(f"::error::TEST APPLY incident; last confirmed custody: {confirmed}; "
                  "stop writers and reconcile the attempt privately", file=sys.stderr, flush=True)
            raise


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
    require(changed or all(action == ["no-op"] for action in actions), "pending reads on unchanged plan")


def validate_request(environ, binding):
    require(environ.get("GITHUB_WORKFLOW_REF") == f"{TEST_REPOSITORY}/.github/workflows/deploy-product.yml@refs/heads/main",
            "unexpected product caller")
    candidate = environ.get("CANDIDATE", "")
    require(environ["OPERATION"] in ("PLAN", "APPLY") and matches(CANDIDATE, candidate), "missing CI candidate")
    return test_preview.basic_inputs(environ, binding)


def configure(environ, binding):
    """Only reviewed internal settings may supplement the seven TEST variables."""
    basic = validate_request(environ, binding)
    candidate = environ["CANDIDATE"]
    settings = plan_configuration(basic)
    binding["discovery"] = backend_snapshot(binding)
    external = {key: environ[key] for key in TEST_VARIABLES}
    inputs = stack_inputs(external | settings, binding, discover_package=True,
                          discover_network=True, product=True, history=binding["discovery"]["history"])
    binding.update(product=candidate, discover_network=True, custody=custody_bucket(environ, binding, inputs))
    binding.update(base_domain=inputs["base_domain"], dns_zone_id=inputs["dns_zone_id"])
    return inputs


def bind_plan(environ, binding):
    validate_request(environ, binding)
    installation.supply()
    if environ["GITHUB_JOB"] == "apply":
        require(environ["OPERATION"] == "APPLY" and matches(HASH, environ.get("REVIEW_DIGEST", "")),
                "missing reviewed APPLY")
        with TemporaryDirectory(dir=environ["RUNNER_TEMP"]) as tmp:
            candidate_zip(Path(tmp), environ["GITHUB_SHA"], *environ["CANDIDATE"].split(":"))
        require(callable(resolve_smoke_runner(environ["BASE_DOMAIN"])), "missing verified product smoke transport")


def federated(env, binding, *, release=False):
    basic = validate_request(env, binding)
    keys = ("PATH", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN")
    require(all(env.get(k) for k in keys), "missing temporary GitHub OIDC session")
    safe = {k: env[k] for k in keys}
    safe.update(AWS_REGION=REGION, AWS_PAGER="", AWS_EC2_METADATA_DISABLED="true",
                AWS_IGNORE_CONFIGURED_ENDPOINT_URLS="true", HOME=env["RUNNER_TEMP"])
    target = installation.scope(binding, basic["base_domain"], basic["dns_zone_id"])
    return installation.discovery(lambda *args: aws_json(safe, "Test provisioning readback", *args),
                                  target, release)


def main():
    token = bootstrap_scope.set(None)
    try:
        (mode,) = sys.argv[1:]
        require(mode in {"bind", "guard"}, "unknown provisioning step")
        os.umask(0o077)
        binding = backend_binding(os.environ)
        check_scope(os.environ)
        verify_source(os.environ)
        plan_run, approval = operation(os.environ)
        if mode == "bind":
            bind_plan(os.environ, binding)
        else:
            if os.environ.get("CANDIDATE"):
                bootstrap_scope.set(federated(os.environ, binding))
            inputs = configure(dict(os.environ), binding)
        if mode == "bind":
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
                for name in ("role", "account", "region"):
                    print(f"{name}={binding[name]}", file=output)
        else:
            run_stack(os.environ, binding, inputs, plan_run, approval)
            checkpoint("complete")
    except (PlanError, ReleaseRefused) as exc:
        print(f"::error::{exc}", file=sys.stderr)
        return 1
    except (OSError, KeyError, TypeError, ValueError, AttributeError, BadZipFile, subprocess.SubprocessError):
        print("::error::Test Terraform could not verify inputs, tools or readback.", file=sys.stderr)
        return 1
    finally:
        bootstrap_scope.reset(token)
    return 0


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, interrupted)
    sys.exit(main())
