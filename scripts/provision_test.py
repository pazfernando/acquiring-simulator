#!/usr/bin/env python3
"""Plan the test stack or apply the same private plan on protected main, in GitHub Actions."""
import base64
from collections import Counter
from contextlib import contextmanager
import errno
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
from terraform_test_plan import MissingBucket, missing_bucket, release_bucket, same_value
from tempfile import mkdtemp, TemporaryDirectory
from zipfile import BadZipFile

from deploy_test_release import TEST_REPOSITORY, provenance_env, require_current_main, resolve_smoke_runner
from terraform_test_plan import (
    BACKENDS, BUCKET, INIT_TIMEOUT, LOCK_CLEANUP_TIMEOUT, PLAN_TIMEOUT, NoBucketPolicy, PlanError, REGION, SESSION, check_scope,
    aws_json, backend_binding, interrupted, is_sse_s3, matches, object_version, read_state, stack_inputs, strict_json,
    TEST_VARIABLES, backend_args, verify_bucket, current_matches, SESSION_SECONDS, AWS_TIMEOUT, ORIGIN, fingerprint,
    initial_outputs,
)
from test_terraform_root import (guard_plan, materialize, check_issuer_plan, inactive_archive,
                                 INACTIVE_B64, ISSUER, SOURCE_DENY)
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
            and environ.get("GITHUB_REF_PROTECTED") == "true",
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


def protect_state(read, bucket, key):
    config = read("s3api", "get-bucket-lifecycle-configuration", *bucket)
    if config is release_storage.NO_LIFECYCLE:
        return
    require(isinstance(config["Rules"], list), "invalid state lifecycle")
    for rule in config["Rules"]:
        if rule["Status"] == "Disabled":
            continue
        require(rule["Status"] == "Enabled" and not ("Filter" in rule and "Prefix" in rule),
                "ambiguous state lifecycle")
        if rule.keys() & {"Expiration", "NoncurrentVersionExpiration", "Transitions", "NoncurrentVersionTransitions"}:
            prefix = rule.get("Filter", rule).get("Prefix")
            require(isinstance(prefix, str) and not (key + ".tflock").startswith(prefix)
                    and not key.startswith(prefix), "unsafe state or lock lifecycle")


def observe_backend(read, env, work, binding, bucket, *, located=False):
    verify_private_bucket(read, bucket, backend=True, located=located)
    if binding.get("product") or binding.get("release_outputs"):
        protect_state(read, bucket, binding["state_key"])
    version = state_version(read, bucket, binding["state_key"])
    if binding.get("product"):
        require(backend_snapshot(binding) == binding["discovery"], "backend protections changed")
    if version is None:
        return None
    state = read_state(env, binding | {"state_version": version}, work)
    return state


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


# Includes the certificate predicates, provider aliases/account restrictions,
# attachment references and overrides. Re-review before changing the pin.
ACM_ROOT = "f29038213ea2782ee6d91b747ba1e544cfcf93f0cd3cfc2e2f0c69ebbc961d5f"
MANAGED_ROOT = "c55a7e219643c254ec1caaa7485d544a73ee91d5e174a7c3aa2cdc485c99882a"


def expected_root(binding):
    return MANAGED_ROOT if binding.get("create_storage") or (binding.get("state") or {}).get("managed_storage") else ACM_ROOT


def root_identity(root):
    inactive_archive(root)
    base = root.parents[1]
    files = [*root.iterdir(), *(base / "modules").glob("*/*")]
    return fingerprint({str(p.relative_to(base)): sha256(p) for p in files
                        if p.name.endswith((".tf", ".tf.json", ".lock.hcl", ".zip"))})


def inventory_summary(environ, plan, binding):
    # Never render producer-controlled values, nested map keys or diagnostics.
    def unknown(mask):
        if isinstance(mask, (dict, list)):
            values = mask.values() if isinstance(mask, dict) else mask
            return any([unknown(value) for value in values])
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
              "environment", "security_groups", "subnet_ids", "vpc_id", "certificate_arn", "value",
              "alias", "regional_certificate_arn", "domain_name_configuration", "viewer_certificate",
              "route", "default_action", "action"}

    def labels(keys):
        return ", ".join(sorted(fields & keys) + (["other"] if keys - fields else [])) or "—"

    def add(address, change, component, kind):
        # A prior-state for_each key need not come from today's configuration.
        base, marker, index = address.partition("[")
        if marker and not matches(r"[0-9]+\]", index) and index not in {
            '"journal"]', '"events"]', '"issuer_truth"]', '"connections"]', '"assertion_replay"]', '"registry"]'
        }:
            address = base + "[redacted]"
        require(matches(r"[a-zA-Z0-9_.-]+", base)
                and matches(r"[a-z_0-9]+", component) and matches(r"[a-z_0-9]+", kind),
                "unsupported Terraform summary label")
        action = " → ".join(change["actions"])
        totals[component, kind, action] += 1
        mask = change.get("after_unknown", {})
        if kind == "output":
            pending = {"value"} if unknown(mask) else set()
            changed = set() if action == "no-op" else {"value"}
        else:
            before, after = change.get("before") or {}, change.get("after") or {}
            pending = {k for k, v in mask.items() if unknown(v)}
            changed = {k for k in before.keys() | after.keys() if not same_value(before.get(k), after.get(k))}
        lines.append(f"| `{address}` | {action} | {labels(changed)} | {labels(pending)} |")

    for row in sorted(plan["resource_changes"], key=lambda r: r["address"]):
        add(row["address"], row["change"], row.get("module_address", "stack").removeprefix("module."), row["type"])
    for name, change in sorted(plan.get("output_changes", {}).items()):
        add("output." + name, change, "stack", "output")
    if plan.get("resource_drift"):
        lines.extend(["", "### Resource drift", "", "| Address | Changed fields |", "|---|---|"])
        for row in plan["resource_drift"]:
            address = row["address"]
            base, marker, index = address.partition("[")
            if not matches(r"(?:module\.[A-Za-z_][A-Za-z0-9_-]*\.)*(?:data\.)?"
                           r"[a-z_][a-z_0-9]*\.[A-Za-z_][A-Za-z0-9_-]*", base):
                address = "[redacted]"
            elif marker and not matches(r"[0-9]+\]", index):
                address = base + "[redacted]"
            change = row["change"]
            before, after = change["before"] or {}, change["after"] or {}
            changed = {k for k in before.keys() | after.keys()
                       if k not in before or k not in after or not same_value(before[k], after[k])}
            lines.append(f"| `{address}` | {labels(changed)} |")
    with open(environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
        print(*lines, "", sep="\n", file=summary)
    return totals


def summarize(environ, run, counts, changed, pending=False, restrictions=()):
    require(matches("[a-f0-9]{40}", environ["GITHUB_SHA"]) and matches("[1-9][0-9]*", run),
            "invalid summary identity")
    result = "Changes detected." if changed else "No changes."
    if pending:
        result += " Pending Terraform checks resolve during APPLY."
    lines = ["### Terraform test / stack", f"Commit: `{environ['GITHUB_SHA']}` · Run: `{run}`",
             result, "",
             "APPLY requires valid issued external certificates and matching challenge evidence for mixed reuse.",
             "Release requires verified installed code, issued certificates, storage and complete outputs.", "",
             "| Component | Resource type | Action | Count |", "|---|---|---|---:|"]
    for (component, kind, action), number in sorted(counts.items()):
        lines.append(f"| {component} | {kind} | {action} | {number} |")
    for reason in dict.fromkeys(restrictions):
        lines.extend(["", f"**APPLY blocked:** {reason}"])
    with open(environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
        print(*lines, sep="\n", file=summary)
    print(*lines, sep="\n")


def single_block(blocks, message):
    require(isinstance(blocks, list) and len(blocks) == 1 and isinstance(blocks[0], dict), message)
    return blocks[0]


def check_boundary(item, inputs, targets, creating_ingress):
    """Pinned modules own wiring. Reject changes to protected live boundaries."""
    kind, change = item["type"], item["change"]
    after = change["after"]
    unknown = change.get("after_unknown", {})
    attachment = {
        "aws_lb_listener": (None, "certificate_arn"),
        "aws_api_gateway_domain_name": (None, "regional_certificate_arn"),
        "aws_apigatewayv2_domain_name": ("domain_name_configuration", "certificate_arn"),
        "aws_cloudfront_distribution": ("viewer_certificate", "acm_certificate_arn"),
    }.get(kind)
    if attachment and change["before"] is not None:
        block, key = attachment
        message = "changed or unresolved TEST TLS attachment"
        old, new, mask = change["before"], after, unknown
        if block:
            old = single_block(old.get(block), message)
            new = single_block(new.get(block), message)
            mask = single_block(mask[block], message) if mask.get(block) else {}
        require(old.get(key) and old[key] == new.get(key) and not mask.get(key), message)
    if item["address"].startswith(("module.network.", "module.keycloak.")):
        message = "unsafe TEST Keycloak public boundary"
        app = targets["module.network.aws_security_group.app"].get("id")
        alb = targets["module.network.aws_security_group.alb"].get("id")
        if change["actions"] == ["update"]:
            for key in ("vpc_id", "security_group_id", "referenced_security_group_id", "subnet_id",
                        "subnets", "subnet_ids", "route_table_id", "security_groups", "network_configuration",
                        "listener_arn", "target_group_arn", "resource_arn", "web_acl_arn", "load_balancer_arn"):
                if key in change["before"]:
                    require(same_value(change["before"][key], after.get(key))
                            and not release_storage.pending(unknown.get(key, False)), "TEST network or Keycloak retarget")
        if kind == "aws_security_group" and item["name"] == "app":
            if unknown.get("ingress") is True and change["actions"] == ["create"] and not app:
                return
            rules = after.get("ingress") or []
            if after.get("ingress") == [] and creating_ingress:
                # The separate ingress resource may still be pending.
                return
            require(len(rules) == 1 and not release_storage.pending(unknown.get("ingress", False))
                    and alb and app != alb, message)
            rule = rules[0]
            require(rule["security_groups"] == [alb] and rule["protocol"] == "tcp"
                    and rule["from_port"] == rule["to_port"] == 8080
                    and not any(rule.get(k) for k in ("self", "cidr_blocks", "ipv6_cidr_blocks", "prefix_list_ids")), message)
        if kind == "aws_subnet":
            require(after.get("map_public_ip_on_launch") is False, message)
        if kind == "aws_route_table" and item["name"] == "public" and unknown.get("route") is not True:
            route = single_block(after.get("route"), message)
            require(route.get("cidr_block") == "0.0.0.0/0" and route.get("gateway_id") ==
                    targets["module.network.aws_internet_gateway.this"].get("id"), message)
        if kind == "aws_ecs_service":
            network = single_block(after.get("network_configuration"), message)
            require(network["assign_public_ip"] is True and after["launch_type"] == "FARGATE", message)
            private = {v["id"] for address, v in targets.items()
                       if address.startswith("module.network.aws_subnet.private[") and v.get("id")}
            require(not private.intersection(network.get("subnets") or []), message)
        if kind == "aws_vpc_security_group_egress_rule" and item["name"] == "app_to_https":
            require(after.get("security_group_id") == app and after.get("cidr_ipv4") == "0.0.0.0/0"
                    and after.get("from_port") == after.get("to_port") == 443, message)
        if kind == "aws_vpc_security_group_ingress_rule" and item["name"] == "app_from_alb":
            require(not any(after.get(k) or unknown.get(k) for k in ("cidr_ipv4", "cidr_ipv6", "prefix_list_id"))
                    and after.get("from_port") == after.get("to_port") == 8080 and after.get("security_group_id") == app
                    and after.get("referenced_security_group_id") == alb, "unsafe TEST task ingress")
        if kind == "aws_lb_listener":
            default = single_block(after.get("default_action"), message)
            require(after.get("protocol") == "HTTPS" and after.get("port") == 443 and default.get("type") == "fixed-response"
                    and single_block(default.get("fixed_response"), message).get("status_code") == "403"
                    and not default.get("forward"), message)
        if kind == "aws_lb_listener_rule":
            action = single_block(after.get("action"), message)
            paths = {"/realms/acq-test/protocol/openid-connect/*", "/realms/acq-test/login-actions/*",
                     "/realms/acq-test/.well-known/*", "/resources/*", "/.well-known/*"}
            conditions = {}
            for condition in after.get("condition") or []:
                for key, values in condition.items():
                    if values:
                        require(key not in conditions, message)
                        conditions[key] = single_block(values, message)
            require(conditions.get("host_header", {}).get("values") == [inputs["auth_fqdn"]]
                    and conditions.get("path_pattern", {}).get("values") in [[path] for path in paths]
                    and not any(v.get("regex_values") for v in conditions.values()) and not after.get("transform")
                    and after.get("listener_arn") == targets["module.keycloak.aws_lb_listener.https"].get("arn")
                    and action.get("type") == "forward" and not action.get("redirect"), message)
            target = targets["module.keycloak.aws_lb_target_group.keycloak"].get("arn")
            if action.get("forward"):
                forward = single_block(action["forward"], message)
                group = single_block(forward.get("target_group"), message)
                require("arn" in group and group["arn"] == target, message)
            if action.get("target_group_arn") or not action.get("forward"):
                require(action.get("target_group_arn") == target, message)
        if kind == "aws_wafv2_web_acl_association":
            require(after.get("resource_arn") == targets["module.keycloak.aws_lb.keycloak"].get("arn")
                    and after.get("web_acl_arn") == targets["module.keycloak.aws_wafv2_web_acl.keycloak[0]"].get("arn"), message)
        if kind == "aws_rds_cluster_instance":
            require(after.get("publicly_accessible") is False and not unknown.get("publicly_accessible"),
                    "public TEST database")
        if kind == "aws_ecs_task_definition" and after.get("container_definitions"):
            container, = strict_json(after["container_definitions"])
            require(container["image"] == inputs["keycloak_image_digest"], "unexpected TEST task image")
    if kind == "aws_api_gateway_integration":
        from terraform_test_plan import backend_uri
        backend = item["module_address"].removeprefix("module.mtls_")
        require(backend in BACKENDS and after.get("uri") == backend_uri(inputs["aws_account_id"], backend)
                and not unknown.get("uri"), "TEST integration retarget")


def check_console_creates(changes, read, bucket, account):
    # Bucket creation already requires proven absence. On a partial bucket
    # these two PUTs could otherwise replace objects outside Terraform state.
    if changes.get("module.console.aws_s3_bucket.console") == ["create"]:
        return
    target = ("--bucket", bucket, "--expected-bucket-owner", account)
    if changes.get("module.console.aws_s3_bucket_policy.console") == ["create"]:
        try:
            read("s3api", "get-bucket-policy-status", *target)
        except NoBucketPolicy:
            pass
        except PlanError:
            raise PlanError("cannot verify TEST console policy absence") from None
        else:
            raise PlanError("TEST console policy absence not proven")
    if changes.get("module.console.aws_s3_object.config") == ["create"]:
        try:
            versions, deletes = history(read, target, "config.json")
        except (PlanError, ReleaseRefused, KeyError, TypeError, AttributeError):
            raise PlanError("cannot verify TEST console config.json absence") from None
        require(not versions and not deletes, "TEST console config.json history exists")


def first_install(state):
    return state is None or state.get("initial_inventory") is not None


def check_plan(plan, binding, inputs, fresh, read, env, *, restrictions=None):
    """Require a consistent document on both routes. Only effects can be advisory."""
    require(fresh == first_install(binding.get("state")), "inconsistent stack observation")
    require(matches(r"1\.[0-9]+", plan["format_version"]) and plan["terraform_version"] == "1.17.2"
            and plan.get("complete") is True and plan.get("errored") is False
            and plan.get("deferred_changes", []) == [] and plan.get("action_invocations", []) == []
            and isinstance(plan["resource_changes"], list) and isinstance(plan.get("resource_drift", []), list)
            and isinstance(plan.get("output_changes", {}), dict)
            and isinstance(plan.get("checks", []), list)
            and all(c["status"] in ("pass", "unknown") for c in plan.get("checks", [])),
            "incomplete plan or unsupported actions")
    require(plan["resource_changes"] or plan.get("output_changes"), "empty Terraform change document")
    for rows in (plan["resource_changes"], plan.get("resource_drift", [])):
        seen = set()
        for row in rows:
            require(isinstance(row, dict) and isinstance(row.get("change"), dict)
                    and all(isinstance(row.get(k), str) and row[k] for k in ("address", "type", "mode")),
                    "invalid Terraform resource")
            change = row["change"]
            identity = (row["address"], row.get("deposed"))
            actions = change["actions"]
            require(identity not in seen and row["mode"] in ("managed", "data")
                    and actions in (["no-op"], ["read"], ["create"], ["update"], ["delete"],
                                    ["delete", "create"], ["create", "delete"], ["forget"], ["create", "forget"])
                    and (change["before"] is None if actions == ["create"] else
                         isinstance(change["before"], dict) or actions == ["read"] and change["before"] is None)
                    and (change["after"] is None if actions in (["delete"], ["forget"]) else
                         isinstance(change["after"], dict))
                    and isinstance(change.get("after_unknown", {}), dict), "invalid Terraform change")
            if actions == ["no-op"]:
                require(same_value(change["before"], change["after"]), "inconsistent TEST no-op")
            seen.add(identity)
    if binding.get("product"):
        require(isinstance(plan["variables"], dict), "invalid TEST variables")
        for key in ("aws_account_id", "aws_region", "base_domain", "dns_zone_id", "existing_certificate",
                    "viewer_certificate", "external_validation", "reused_challenge", "keycloak_image_digest",
                    "keycloak_task_cpu_architecture"):
            expected = "X86_64" if key == "keycloak_task_cpu_architecture" else inputs[key]
            require(plan["variables"][key]["value"] == expected, "unexpected TEST target input")
    try:
        return check_effects(plan, binding, inputs, fresh, read, env)
    except (ReleaseRefused, PlanError) as exc:
        if restrictions is None:
            raise
        restrictions.append(str(exc))


def check_effects(plan, binding, inputs, fresh, read, env):
    state = binding.get("state") or {}
    require(not plan.get("resource_drift"), "Terraform detected resource drift")
    creating = binding.get("create_storage", False)
    if creating or state.get("managed_storage"):
        release_storage.changes(plan, binding, creating)
    require(not creating or fresh, "unexpected storage transition")
    retained = state.get("initial_inventory")
    if retained is not None:
        prior = (plan.get("prior_state") or {}).get("values", {})
        root = prior.get("root_module", {})
        old = [r for module in [root, *root.get("child_modules", [])]
               for r in module.get("resources", []) if r["mode"] != "data"]
        previous = {name: {"value": change["before"]} for name, change in plan.get("output_changes", {}).items()
                    if change.get("before") is not None}
        require(initial_outputs(prior.get("outputs", {}), inputs["base_domain"])
                and initial_outputs(previous, inputs["base_domain"])
                and not any(m.get("child_modules") for m in root.get("child_modules", []))
                and [r["address"] for r in old] == list(retained)
                and all(r["mode"] == "managed" and r["type"] == "random_password"
                        and fingerprint(r["values"]) == retained[ORIGIN]
                        for r in old), "unexpected prior TEST inventory")
    if binding.get("product"):
        require(not state.get("incomplete_storage") and not state.get("storage_only") and (fresh or state.get("journal", True)),
                "incomplete protected storage or missing journal; reconcile privately")
        targets = {r["address"]: r["change"].get("after") or {} for r in plan["resource_changes"]}
        creating_ingress = any(r["address"] == "module.network.aws_vpc_security_group_ingress_rule.app_from_alb"
                               and r["change"]["actions"] == ["create"] for r in plan["resource_changes"])
    guard_plan(plan, binding["role"], PlanError, binding["state_bucket"])
    check_issuer_plan(plan, binding["account"], fresh, PlanError, state.get("issuer"))
    if "issuer" in state and SOURCE_DENY not in state["issuer"]:
        digest = plan.get("output_changes", {}).get("issuer_key_sha256")
        require(digest is not None, "missing TEST issuer digest")
        arn = state["issuer"].get(ISSUER)
        if arn:
            expected = hashlib.sha256(arn.encode()).hexdigest()
            require(digest.get("before") in (None, expected) and digest.get("after") == expected
                    and digest["after_unknown"] is False, "changed TEST issuer digest")
        else:
            require(digest["actions"] == ["create"] and digest.get("before") is None
                    and digest.get("after") is None and digest["after_unknown"] is True,
                    "unexpected prior TEST issuer digest")
    changes, dns, installs = {}, set(), []
    for item in plan["resource_changes"]:
        address, change = item["address"], item["change"]
        actions = change["actions"]
        require(not item.get("previous_address") and change.get("importing") is None
                and address not in changes, "move, import or duplicate resource")
        if item["mode"] == "data":
            require(actions in (["read"], ["no-op"]), "unexpected data action")
            continue
        create = actions == ["create"]
        before, after = change["before"], change["after"]
        if retained is not None and (address == ORIGIN or item["type"] == "random_password"):
            require(address == ORIGIN and item["type"] == "random_password" and "deposed" not in item
                    and actions == (["no-op"] if retained else ["create"]), "unexpected TEST origin change")
        if retained and address == ORIGIN:
            projected = [r["values"] for r in plan["planned_values"]["root_module"]["resources"]
                         if r["address"] == ORIGIN]
            require(fingerprint(before) == retained[ORIGIN]
                    and len(projected) == 1 and isinstance(projected[0], dict)
                    and all(same_value(projected[0][key], before[key]) for key in projected[0].keys() & before.keys())
                    and not release_storage.pending(change.get("after_unknown", {}))
                    and all(change.get(side, {}).get("result") is True
                            for side in ("before_sensitive", "after_sensitive")), "unverified TEST origin password")
            changes[address] = actions
            continue
        if (creating or state.get("managed_storage")) and address == item["type"] + ".release" and item["type"] in release_storage.KINDS:
            changes[address] = actions
            continue
        require(item["mode"] == "managed" and isinstance(after, dict) and (
            (create and before is None) or
            (not fresh and isinstance(before, dict) and actions in (["no-op"], ["update"]))
        ), "unsupported managed change or existing resource in fresh plan")
        if binding.get("product"):
            check_boundary(item, inputs, targets, creating_ingress)
            if not create:
                for key in ("id", "arn", "function_name", "rest_api_id", "domain_name", "zone_id", "table_name"):
                    if before.get(key):
                        require(before[key] == after.get(key) and not change.get("after_unknown", {}).get(key),
                                "TEST resource retarget")
            if item["type"] == "aws_dynamodb_table":
                require(not change.get("after_unknown", {}).get("name")
                        and (create or before["name"] == after["name"]), "TEST table retarget")
            if not fresh and create and item["type"] in ("aws_dynamodb_table", "aws_rds_cluster"):
                raise PlanError("possible TEST data loss; reconcile privately")
            if item["type"] == "aws_acm_certificate":
                require(actions in (["create"], ["no-op"]) and after.get("domain_name") == "*." + inputs["base_domain"]
                        and not change.get("after_unknown", {}).get("domain_name"), "TEST certificate retarget")
            if item["type"] == "aws_acm_certificate_validation" and inputs.get("external_validation"):
                require(after.get("validation_record_fqdns") == [inputs["external_validation"][0]]
                        and not any(change.get("after_unknown", {}).get("validation_record_fqdns", [])),
                        "unproven pending ACM external validation")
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
            if address == "module.console.aws_s3_object.config":
                require(after.get("key") == "config.json" and not change.get("after_unknown", {}).get("key")
                        and (create or before.get("key") == "config.json"), "TEST console config.json retarget")
        if item["type"] == "aws_route53_record":
            unknown = change.get("after_unknown", {})
            if create and binding.get("discover_network") and address == "aws_route53_record.validation[0]":
                # ACM selects the challenge name after issuance is requested.
                # Only native CREATE is safe here: never UPSERT an unknown name.
                require(None in (inputs["existing_certificate"], inputs["viewer_certificate"])
                        and inputs["external_validation"] is None and after.get("allow_overwrite") is False
                        and after.get("type") == "CNAME" and after.get("zone_id") == inputs["dns_zone_id"]
                        and not any(unknown.get(k) for k in ("allow_overwrite", "zone_id", "type"))
                        and (unknown.get("name") is True or after.get("name")), "unsafe ACM challenge")
                if unknown.get("name") is True:
                    continue
            if not create and address == "aws_route53_record.validation[0]":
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
                if address != "aws_route53_record.validation[0]":
                    message = "changed or unresolved TEST DNS alias destination"
                    alias = single_block(before.get("alias"), message)
                    require(alias.get("name") and alias.get("zone_id") and before["alias"] == after.get("alias")
                            and not release_storage.pending(unknown.get("alias", False)), message)
        if address in RELEASE_FUNCTIONS:
            if binding.get("product"):
                expected = dict(function_name=RELEASE_FUNCTION_NAMES[address], runtime="java25",
                                handler=handlers(ROOT)[RELEASE_FUNCTIONS[address]], architectures=["arm64"],
                                filename="./inactive.zip", source_code_hash=INACTIVE_B64)
                require(create == (RELEASE_FUNCTION_NAMES[address] not in state["functions"] if "functions" in state else fresh)
                        and (create or actions == ["no-op"] and before == after)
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
    if retained is not None:
        require(ORIGIN in changes, "missing TEST origin password")
    if binding.get("product"):
        check_console_creates(changes, read, inputs["console_bucket_name"], binding["account"])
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


def github(path):
    return strict_json(command("gh", "api", f"repos/{TEST_REPOSITORY}/{path}"))


def matches_id(value, expected):
    return type(value) is int and value > 0 and value == expected


def operation(environ):
    """Verify the active dispatch; GitHub gates each job through its Environment."""
    run, job = environ["GITHUB_RUN_ID"], environ["GITHUB_JOB"]
    action = environ["OPERATION"]
    attempt = environ["GITHUB_RUN_ATTEMPT"]
    require(action in ("PLAN", "APPLY") and re.fullmatch("[1-9][0-9]*", run)
            and re.fullmatch("[1-9][0-9]*", attempt), "invalid dispatch")
    record = github(f"actions/runs/{run}")
    require(matches_id(record["id"], int(run)) and all(record[k] == v for k, v in {
        "event": "workflow_dispatch", "head_branch": "main",
        "head_sha": environ["GITHUB_SHA"], "path": ".github/workflows/deploy-product.yml",
        "status": "in_progress", "conclusion": None,
    }.items()) and all(matches_id(record[key]["id"], 1464183820) for key in ("repository", "head_repository"))
            and matches_id(record["run_attempt"], int(attempt)), "invalid current run")
    require(job == "writer", "outside protected TEST writer")
    return run


def put_once(read, bucket, key, path):
    checksum = base64.b64encode(bytes.fromhex(sha256(path))).decode()
    result = read("s3api", "put-object", *bucket, "--key", key, "--body", str(path),
                  "--if-none-match", "*", "--server-side-encryption", "AES256", "--checksum-sha256", checksum)
    version = result.get("VersionId", "null")
    require(is_sse_s3(result) and result["ChecksumSHA256"] == checksum
            and object_version(version),
            "private conditional write could not be verified")
    return result


def clear_except_state(work, state):
    """Keep only the emergency file and its private parents, never following links."""
    directory = work
    for part in state.relative_to(work).parts:
        keep = directory / part
        for entry in directory.iterdir():
            if entry == keep:
                continue
            if entry.is_symlink() or not entry.is_dir():
                entry.unlink()
            else:
                shutil.rmtree(entry)
        require(not keep.is_symlink(), "Unsafe emergency state path; reconcile privately")
        directory = keep


@contextmanager
def private_root(environ, inputs):
    work = Path(mkdtemp(prefix="test-stack-", dir=environ["RUNNER_TEMP"]))
    root = None
    try:
        root = materialize(work)
        yield work, root
    finally:
        if root is not None and (root / "errored.tfstate").exists():
            state = root / "errored.tfstate"
            try:
                clear_except_state(work, state)
            except OSError as exc:
                raise ReleaseRefused("Private scratch cleanup incomplete; reconcile emergency state in place") from exc
            recovery = None
            try:
                recovery = Path(mkdtemp(prefix="test-recovery-", dir=work.parent))
                state.replace(recovery / state.name)
            except OSError as exc:
                if recovery is not None:
                    try:
                        recovery.rmdir()
                    except OSError:
                        print("Private recovery directory cleanup incomplete", file=sys.stderr)
                raise ReleaseRefused("Private derivatives removed; emergency state relocation failed; "
                                     "stop writers and reconcile in place") from exc
        try:
            shutil.rmtree(work)
        except OSError as exc:
            raise ReleaseRefused("Private TEST scratch cleanup incomplete; stop writers") from exc
        print("Private TEST scratch removed", flush=True)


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
# not a verified call. Never combine fragments to infer a category.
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


def diagnostic_sources(root):
    """Snapshot only materialized declarations, before Terraform writes anything."""
    work = root.parents[1]
    sources = {}
    for path in (*root.glob("*.tf"), *(work / "modules").glob("*/*.tf")):
        relative = path.relative_to(work)
        if path.is_symlink() or not re.fullmatch(r"[a-zA-Z0-9_/-]+\.tf", str(relative)):
            continue
        body = path.read_bytes()
        repo = ROOT / "infra/terraform-test" / relative
        label = "repo infra/terraform-test/" if repo.is_file() and repo.read_bytes() == body else "scratch "
        sources[os.path.relpath(path, root)] = (label + str(relative), body.decode().splitlines())
    return sources


SENSITIVE_DIAGNOSTIC = re.compile(
    r"secret|pass[ _-]?(?:word|wd|phrase|code)|credential|token|bearer|\bbasic\b|"
    r"\b(?:mfa|otp|authentication|encryption|key|keys)\b|"
    r"authorization\s*:|access.?key|api.?key|private.?key|signature|sensitive|cookie|"
    r"payload|header|origin.?verify|client.?id|\b(?:AKIA|ASIA|ghp|eyJ)[A-Za-z0-9]+", re.I)
VALUE_CONTEXT = re.compile(r"\b(?:inputs?|values?|variables?|arguments?|parameters?|identifiers?)\b", re.I)
OS_ERRORS = {os.strerror(code).lower() for code in errno.errorcode}
TYPE_REQUIREMENT = re.compile(
    r"(?:A|An) (?:string|number|bool|boolean|list|set|map|tuple|object) is required\.?", re.I)
API_FAILURE = re.compile(
    r"\b(operation error ([A-Za-z][A-Za-z0-9]*): [A-Za-z][A-Za-z0-9]*)"
    r"(, (?:https response error )?StatusCode: [0-9]{3})?"
    r"(?:, (?:RequestID|HostID): [^,]*)*"
    r"(, api error [A-Za-z][A-Za-z0-9]*)?(?:: (.*))?$")
POLICY_DENIAL = re.compile(
    r"User: .+? (is not authorized to perform: [a-zA-Z0-9-]+:[a-zA-Z0-9]+)"
    r"( on resource: .+?)?"
    r" ((?:(?:with|because of) an explicit deny(?: in (?:a|an) [a-z -]+ policy)?"
    r"|because no [a-z -]+ policy allows the [a-zA-Z0-9-]+:[a-zA-Z0-9]+ action)\.?)$")


def provider_prose(match):
    # Rebuild from structural fields; the prefix, request IDs and API message
    # can all contain unquoted resource names, principals or submitted values.
    operation, service, status, code, message = match.groups("")
    result = operation + status + code
    suffix = ""
    denial = POLICY_DENIAL.fullmatch(message)
    if denial:
        result += ": User: [redacted] " + denial[1]
        if denial[2]:
            result += " on resource: [redacted]"
        result += " " + denial[3]
    elif code:
        # Only a numeric quota slot may bypass the long-number scrubber.
        quota = re.fullmatch(r"(Cannot exceed quota for [A-Za-z]+)(: [0-9]{1,6})?", message)
        if quota:
            result += ": " + quota[1]
            suffix = quota[2] or ""
        # A passive explanation can name the reporting service, not an arbitrary actor.
        elif re.fullmatch(r"The [a-z]+(?: [a-z]+ed (?:for|by|in) the [a-z]+)? (?:cannot|must|can only) be [a-z]+ed"
                          rf"(?: by {service})?\.?", message) and not VALUE_CONTEXT.search(message):
            result += ": " + message
    return result, suffix


def diagnostic_prose(text):
    """Keep a bounded line of prose, not continuations, identifiers or value dumps."""
    line = text.split("\n", 1)[0].split("\r", 1)[0].strip(" ")
    if (len(line) > 4096 or not line.isascii() or not line.isprintable()
            or "[" in line or "]" in line or SENSITIVE_DIAGNOSTIC.search(text)):
        return ""
    if line.removesuffix(".").lower() in OS_ERRORS:
        return line[:360]
    suffix = ""
    failure = API_FAILURE.search(line)
    if failure:
        line, suffix = provider_prose(failure)
    elif "operation error " in line or "api error " in line or "::" in line or "arn:" in line:
        return ""
    else:
        # Unstructured labels introduce arbitrary values, not trusted prose.
        line, separator, reason = line.partition(":")
        if reason.strip().removesuffix(".").lower() in OS_ERRORS or TYPE_REQUIREMENT.fullmatch(reason.strip()):
            suffix = separator + reason
        elif separator and line.lower() == "error writing state":
            return ""
        line = re.sub(r"(?i)(\b(?:got|received|but was|(?:found|provided|supplied) value)\b) .*",
                      r"\1 [redacted]", line)
        line = re.sub(r"(?i)(\b(?:bucket|zone)(?: with)?(?:[ -]?id)?) +.+", r"\1 [redacted]", line)
    line = re.sub(r"\([^()]*\)|\"[^\"\\]*\"|(?<!\w)'[^'\\]*'|\b\d{4,}\b",
                  "[redacted]", line)
    # Opaque unquoted identifiers can also occur without a field label.
    line = re.sub(r"\b(?=[A-Za-z0-9-]{8,}\b)(?=[A-Za-z-]*\d)(?=[0-9-]*[A-Za-z])[A-Za-z0-9-]+"
                  r"|\b[A-Z]{10,}\b", "[redacted]", line)
    # Permit internal apostrophes in prose, never unmatched quote delimiters.
    checked = re.sub(r"(?<=[A-Za-z])'(?=[A-Za-z])", "", line)
    if re.search(r"::|[^A-Za-z0-9 .,;:!?\[\]-]|\w\.\w|\d{4}|[A-Za-z0-9-]{32,}", checked):
        return ""
    if re.search(r"(?i)private|request.?id|host.?id|session.?id", checked):
        return ""
    if not re.search(r"[A-Za-z]", line.replace("[redacted]", "")):
        return ""
    line += suffix
    return line if len(line) <= 360 else line[:357] + "..."


def diagnostic_hint(diagnostic, sources):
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
    priority = (hint is None, location == "source unavailable")
    if not hint and isinstance(summary, str) and summary.strip() and isinstance(detail, str):
        # The summary can label an otherwise innocuous-looking detail as a credential.
        hint = diagnostic_prose(summary)
        if hint and (TYPE_REQUIREMENT.fullmatch(detail) or
                     (not VALUE_CONTEXT.search(summary) and ":" not in summary)):
            reason = diagnostic_prose(detail)
            # SDK summaries without a delimited target can include arbitrary names.
            if reason.startswith("operation error ") and not hint.endswith(" [redacted]"):
                hint = reason
            elif reason != hint and " " in reason:
                hint += "; " + reason
    if not hint and location != "source unavailable":
        hint = "unknown error; inspect the declaration and inputs privately"
    return priority, f"{location}; {hint or UNKNOWN_DIAGNOSTIC}"


def report_failure(work, phase, sources):
    """Render at most three sanitized errors, never raw streams or malformed records."""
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
                    hints.append(diagnostic_hint(error, sources))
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


def apply_local(work, sources, root):
    previous = signal.signal(signal.SIGTERM, interrupted)
    try:
        native_phase(work, "apply", sources)
    finally:
        signal.signal(signal.SIGTERM, previous)
        if (root / "errored.tfstate").exists():
            raise ReleaseRefused("Emergency state on runner only; stop writers and reconcile privately")


def run_stack(environ, binding, inputs, plan_run):
    keys = ("PATH", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN")
    require(all(environ.get(key) for key in keys), "missing temporary GitHub OIDC session")
    account, role = binding["account"], binding["role"]
    standalone = environ["OPERATION"] == "PLAN"
    require(operation(environ) == plan_run, "inactive dispatch")
    with private_root(environ, inputs) as (work, root):
        env = {key: environ[key] for key in keys}
        env.update(HOME=str(work), AWS_REGION=REGION, AWS_PAGER="", AWS_EC2_METADATA_DISABLED="true",
                   AWS_IGNORE_CONFIGURED_ENDPOINT_URLS="true", TF_IN_AUTOMATION="true",
                   TF_WORKSPACE="default", CHECKPOINT_DISABLE="1", TMPDIR=str(work))

        def read(*args):
            return aws_json(env, "Test provisioning readback", *args)

        caller = read("sts", "get-caller-identity")
        require(caller["Account"] == account and caller["Arn"] ==
                f"arn:aws:sts::{account}:assumed-role/{role.rsplit('/', 1)[-1]}/{SESSION}",
                "unexpected test OIDC session")
        bucket, key = binding["state_bucket"], binding["state_key"]
        bucket_args = backend_args(read, binding)
        if binding.get("product"):
            require(backend_snapshot(binding) == binding["discovery"], "backend protections changed")
        observed = observe_backend(read, env, work, binding, bucket_args, located=True)
        initial_stack = first_install(observed)
        require(not initial_stack or not ((inputs.get("enable_test_live_trace") and not binding.get("product"))
                                             or inputs.get("test_console_release_sha256")),
                "initial stack must leave LIVE and console release inactive")
        product = binding.get("product")
        inspection = bool(product and standalone)
        restrictions = [] if inspection else None
        inputs = test_preview.discover(read, inputs, observed, restrictions)
        storage = False
        if product:
            from stage_initial_zip import stage
            incomplete = (observed or {}).get("incomplete_storage", False)
            args = ("--bucket", release_bucket(binding), "--expected-bucket-owner", account)
            require(inputs["release_artifact_bucket_name"] == args[1], "foreign release bucket")
            try:
                location = read("s3api", "get-bucket-location", *args)
            except MissingBucket:
                require(initial_stack or inspection, "missing existing release storage")
                storage = True
                incomplete = not initial_stack
            else:
                require(location == {"LocationConstraint": REGION},
                        "release storage collision or foreign location")
            require(inputs["keycloak_image_digest"] == installation.keycloak_image(), "unapproved TEST Keycloak image")
            run, artifact_id, manifest = product.split(":")
            require(run == candidate_run(environ["GITHUB_SHA"]) and run != plan_run, "CI run changed")
            if storage or (observed or {}).get("managed_storage"):
                release_storage.render(root)
                inputs = inputs | {"release_policy": json.dumps(release_storage.policy(binding), sort_keys=True)}
            if storage:
                verify_absent_bucket(env, args)
            package = stage(read, work, account, environ["GITHUB_SHA"], (args[1], run, artifact_id, manifest),
                            role=role, absent=storage, incomplete=incomplete, inspection=restrictions,
                            managed=(observed or {}).get("managed_storage", False))
            require(package["run"] == run and package["artifact_id"] == artifact_id, "CI identity changed")
            binding = binding | {"candidate": [run, artifact_id], "state": observed,
                                 "create_storage": storage}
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
            realm = sha256(work / "realm.json")
            require(root_identity(root) == expected_root(binding), "changed TEST root")
        sources = diagnostic_sources(root)
        checkpoint(work.name)
        for phase in ("init", "validate"):
            require_budget(environ, INIT_TIMEOUT)
            native_phase(work, phase, sources)
        path, plan = work / "inputs.tfvars.json", work / "review.tfplan"
        path.write_text(json.dumps(inputs, allow_nan=False).replace("${", "$${").replace("%{", "%%{"))
        require_budget(environ, PLAN_TIMEOUT + LOCK_CLEANUP_TIMEOUT + 8 * AWS_TIMEOUT)
        require_current_main()
        require(operation(environ) == plan_run, "inactive dispatch before plan")
        status = native_phase(work, "plan", sources)
        require(plan.is_file() and not plan.is_symlink(), "missing private plan")
        reviewed = sha256(plan)
        require_budget(environ, INIT_TIMEOUT)
        rendered = native_phase(work, "show", sources)
        require(sha256(plan) == reviewed, "plan changed during review")
        if product:
            require(sha256(work / "realm.json") == realm and root_identity(root) == expected_root(binding),
                    "changed TEST root")
        require(not (root / "errored.tfstate").exists(), "emergency state requires reconciliation")
        require_current_main()
        require(observe_backend(read, env, work, binding, bucket_args) == observed, "backend changed")
        if product:
            if bootstrap_scope.get() is not None:
                bootstrap_scope.get().cache_clear()
            require(backend_snapshot(binding) == binding["discovery"], "backend protections changed")
        require(operation(environ) == plan_run, "inactive plan run")
        if product and (incomplete or not initial_stack and observed.get("journal") is False):
            message = "incomplete protected storage or missing journal; reconcile privately"
            require(inspection, message)
            restrictions.append(message)
        installs = check_plan(rendered, binding, inputs, initial_stack, read, env, restrictions=restrictions)
        validate_exit(status, rendered, installs, restrictions=restrictions)
        require(inspection or not initial_stack or installs is not None, "first stack requires creation")
        if product:
            counts = inventory_summary(environ, rendered, binding)
            pending = any(c["status"] == "unknown" for c in rendered.get("checks", []))
            summarize(environ, plan_run, counts, status == 2, pending, restrictions or ())
        else:
            summarize(environ, plan_run, Counter(), installs is not None)
            if installs:
                require(all(binding["candidate"]) and binding["candidate"][0] != plan_run,
                        "code installation requires independent CI run and artifact ID")
                if environ.get("LAMBDA_PACKAGE"):
                    verify_installs(environ, work, read, installs, plan_run, account)
        if standalone:
            with open(environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
                print("outcome=inspected", file=output)
            return

        def confirm(current):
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

        require(product and product == environ["CANDIDATE"], "unverified TEST candidate")
        from deploy_product import handoff, prior_installation

        def serving_state():
            mode = "prior_outputs" if SOURCE_DENY not in observed["issuer"] else "release_outputs"
            prior = observe_backend(read, env, work, binding | {mode: True}, bucket_args)
            require(prior and all(prior[k] == observed[k] for k in ("lineage", "version", "serial")),
                    "prior state changed")
            return prior

        ownership = prior_installation(read, environ, binding, observed, work / "bundle", serving_state)
        if storage:
            verify_absent_bucket(env, args)
        else:
            verify_private_bucket(read, args)
            release_storage.verify(read, binding)
        require_current_main()
        require(operation(environ) == plan_run and candidate_run(environ["GITHUB_SHA"]) == run,
                "inactive or superseded dispatch")
        require(observe_backend(read, env, work, binding, bucket_args) == observed, "state changed before execution")
        require(sha256(work / "realm.json") == realm and root_identity(root) == expected_root(binding),
                "changed TEST apply material")
        test_preview.ready_certificates(read, inputs, owned=(observed or {}).get("certs", ()))
        require_budget(environ, APPLY_TIMEOUT + APPLY_GRACE + RECOVERY_TIMEOUT, "before apply")
        require(not plan.is_symlink() and sha256(plan) == reviewed, "local plan changed before apply")
        try:
            apply_local(work, sources, root)
            current = observe_backend(read, env, work, binding | {"release_outputs": True, "certificate_inputs": inputs}, bucket_args)
            require(current and bool(current.get("managed_storage")) ==
                    bool(storage or (observed or {}).get("managed_storage")), "incomplete storage creation")
            confirm(current)
            verify_private_bucket(read, args)
            release_storage.verify(read, binding)
            require_current_main()
            require(operation(environ) == plan_run, "inactive dispatch before release")
            require(observe_backend(read, env, work, binding | {"release_outputs": True}, bucket_args) == current,
                    "state changed during handoff")
            # A prior interruption can leave recently enabled versioning even on an existing bucket.
            propagation = package["version"] is None
            data = handoff(environ, current, package, ownership, propagation=propagation)
        except BaseException:
            print("::error::TEST APPLY incomplete; stop writers and reconcile privately", file=sys.stderr)
            raise
    with open(environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        print(f"outcome=applied\nrelease={data}", file=output)
        print(f"propagation={str(propagation).lower()}", file=output)


def validate_exit(status, rendered, installs, *, restrictions=None):
    inspection = restrictions is not None
    changed = status == 2 if inspection else installs is not None
    require(type(status) is int and status == (2 if changed else 0)
            and rendered["applyable"] is changed, "inconsistent detailed plan exit")
    outputs = rendered.get("output_changes", {})
    actions = [item["change"]["actions"] for item in rendered["resource_changes"]]
    for item in outputs.values():
        action = item["actions"]
        if inspection and action == ["delete"]:
            restrictions.append("Terraform output removal")
        else:
            require(action in (["no-op"], ["create"], ["update"]), "unexpected output action")
        if (inspection and action == ["no-op"] and item.get("after_unknown") is False
                and "before" in item and "after" in item):
            require(same_value(item["before"], item["after"]), "inconsistent TEST output no-op")
        actions.append(action)
    relocation = inspection and any(item.get("previous_address") or item["change"].get("importing") is not None
                                    for item in rendered["resource_changes"])
    require(changed == (relocation or any(action not in (["no-op"], ["read"]) for action in actions)),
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
    binding.update(product=candidate, discover_network=True)
    binding.update(base_domain=inputs["base_domain"], dns_zone_id=inputs["dns_zone_id"])
    return inputs


def bind_plan(environ, binding):
    validate_request(environ, binding)
    installation.supply()
    if environ["OPERATION"] == "APPLY":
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
        plan_run = operation(os.environ)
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
            run_stack(os.environ, binding, inputs, plan_run)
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
