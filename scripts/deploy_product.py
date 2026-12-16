"""Single TEST release consumer. No Terraform CLI, user receipts or plan transfer."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import time
from zipfile import BadZipFile

import provision_test as stack
from cutover_test_release import RunnerSmokeRequest, check_runner_cutover, check_staged_payloads
from deploy_test_release import check_payloads, resolve_smoke_runner
from stage_initial_zip import stage
from stage_test_release import aws, inspect_console, stage_console
from terraform_test_plan import (
    BACKENDS, REGION, PlanError, backend_binding, check_scope, console_bucket, matches, release_bucket, strict_json,
)
from verify_test_release import ReleaseRefused, require


def context(env):
    require(matches(stack.CANDIDATE, env["CANDIDATE"]) and env["GITHUB_RUN_ATTEMPT"] == "1"
            and env["GITHUB_WORKFLOW_REF"] == f"{stack.TEST_REPOSITORY}/.github/workflows/deploy-product.yml@refs/heads/main",
            "invalid product invocation")
    return stack.fingerprint(["test", env["GITHUB_RUN_ID"], env["GITHUB_SHA"], env["CANDIDATE"]])


def target(env):
    check_scope(env)
    return stack.fingerprint([backend_binding(env), env["BASE_DOMAIN"], env["DNS_ZONE_ID"],
                              stack.backend_review(backend_binding(env)), env["OUTSIDE_SCOPE"]])


def receipt(env, current, outcome, review, package):
    data = dict(context=context(env), target=target(env), state_digest=stack.fingerprint(current),
                package=stack.fingerprint(package), outcome=outcome, review=review,
                issued=int(time()), **current["resources"])
    return json.dumps(data, separators=(",", ":"))


def validate(env, raw):
    data = strict_json(raw)
    patterns = {"acl_api_id": "[a-z0-9]{10}", "processor_api_id": "[a-z0-9]{10}",
                "console_distribution_id": "E[A-Z0-9]{8,19}", "target": stack.HASH,
                "state_digest": stack.HASH, "package": stack.HASH}
    require(isinstance(data, dict) and data.keys() == patterns.keys() | {"context", "outcome", "review", "issued"}
            and all(matches(pattern, data[key]) for key, pattern in patterns.items())
            and data["acl_api_id"] != data["processor_api_id"] and data["context"] == context(env)
            and type(data["issued"]) is int and 0 <= time() - data["issued"] < 1200
            and ((data["outcome"] == "unchanged" and data["review"] == "")
                 or (data["outcome"] == "applied" and matches(stack.HASH, data["review"]))),
            "missing, stale or incompatible TEST receipt")
    return data


def terminal(env):
    """Only a changed PLAN may finish the full stack step without a receipt."""
    require(env["OPERATION"] == "APPLY" and env["STACK"] == "success", "incomplete stack")
    job = env["GITHUB_JOB"]
    review = env.get("REVIEW_DIGEST", "")
    if job == "plan":
        require(not review, "unexpected APPLY inputs")
        if env["OUTCOME"] == "changed":
            require(not env["RELEASE"] and env["READY"] == "true" and matches(stack.HASH, env["REVIEW"]),
                    "invalid saved PLAN")
            return None
        require(env["OUTCOME"] == "unchanged", "invalid PLAN outcome")
    else:
        require(job == "apply" and env["OUTCOME"] == "applied" and matches(stack.HASH, review),
                "missing reviewed APPLY")
    require(not any(env[key] for key in ("REVIEW", "READY")), "ambiguous terminal result")
    data = validate(env, env["RELEASE"])
    require(data["outcome"] == env["OUTCOME"] and data["review"] == review
            and data["target"] == target(env), "wrong stack receipt")
    require(stack.operation(env) == (env["GITHUB_RUN_ID"], review or None),
            "run or plan binding changed")
    return data


def install(call, account, api, backend, spec, package, refresh):
    """Publish to the stable integration alias; never adopt an unknown function."""
    arn = f"arn:aws:lambda:{REGION}:{account}:function:acq-sim-test-{backend}"
    fn = ("--function-name", arn)
    alias = (*fn, "--name", "test")
    source = f"arn:aws:execute-api:{REGION}:{account}:{api}/*/*"

    def verify_grant():
        policy = strict_json(call("lambda", "get-policy", *fn, "--qualifier", "test")["Policy"])
        require(policy["Statement"] == [dict(Sid="AllowBackendInvoke", Effect="Allow",
                Principal={"Service": "apigateway.amazonaws.com"}, Action="lambda:InvokeFunction",
                Resource=arn + ":test", Condition={"ArnLike": {"AWS:SourceArn": source}})],
                "unverified integration grant")

    code = ("--s3-bucket", package["bucket"], "--s3-key", package["key"],
            "--s3-object-version", package["version"])
    checksum = package["sha256_b64"]
    config = spec["configuration"]
    require(config.keys() <= {"Role", "Handler", "Runtime", "Architectures", "Timeout", "MemorySize"}
            and config["Role"].startswith(f"arn:aws:iam::{account}:role/")
            and config["Handler"] and config["Runtime"] and spec["sha256_b64"] == checksum,
            "unverified backend configuration or build")
    if spec["new"] is True:
        # Create fails on collision. Never interpret a denied lookup as absence.
        created = call("lambda", "create-function", *fn, "--cli-input-json", json.dumps(config),
                       "--code", json.dumps(dict(S3Bucket=code[1], S3Key=code[3], S3ObjectVersion=code[5])),
                       "--publish")
        version = created["Version"]
    else:
        require(spec["new"] is False, "ambiguous backend ownership")
        verify_grant()
        old = call("lambda", "get-alias", *alias)
        before = call("lambda", "get-function-configuration", *fn)
        require(old["AliasArn"] == arn + ":test" and old["FunctionVersion"] == spec["version"]
                and not old.get("RoutingConfig", {}).get("AdditionalVersionWeights")
                and before["FunctionArn"] == arn and before["CodeSha256"] == spec["previous_sha256_b64"]
                and before["State"] == "Active" and before["LastUpdateStatus"] == "Successful"
                and all(before[k] == v for k, v in config.items()), "unexpected existing backend")
        version = old["FunctionVersion"]
        if before["CodeSha256"] != checksum:
            version = call("lambda", "update-function-code", *fn, *code, "--revision-id",
                           before["RevisionId"], "--publish")["Version"]
    require(matches("[1-9][0-9]*", version), "missing immutable version")
    call("lambda", "wait", "published-version-active", *fn, "--qualifier", version)
    actual = call("lambda", "get-function-configuration", *fn, "--qualifier", version)
    require(actual["FunctionArn"] == arn + ":" + version and actual["State"] == "Active"
            and actual["CodeSha256"] == checksum and all(actual[k] == v for k, v in config.items()),
            "published backend mismatch")
    refresh()
    if spec["new"]:
        call("lambda", "create-alias", *alias, "--function-version", version)
        call("lambda", "add-permission", *fn, "--qualifier", "test", "--statement-id", "AllowBackendInvoke",
             "--action", "lambda:InvokeFunction", "--principal", "apigateway.amazonaws.com", "--source-arn", source)
    elif version != old["FunctionVersion"]:
        call("lambda", "update-alias", *alias, "--revision-id", old["RevisionId"], "--function-version", version)
    live = call("lambda", "get-alias", *alias)
    verify_grant()
    require(live["AliasArn"] == arn + ":test" and live["FunctionVersion"] == version
            and not live.get("RoutingConfig", {}).get("AdditionalVersionWeights"), "unverified backend alias")


def deploy(env, binding, data, runtime, smoke, work):
    account = binding["account"]
    run, artifact, digest = env["CANDIDATE"].split(":")
    prefix = f"first-test/{binding['state_bucket']}/product"
    attempt = f"{prefix}/attempts/{env['GITHUB_RUN_ID']}"

    def fresh():
        require(validate(env, env["RELEASE"]) == data, "release changed")

    def call(*args):
        # Last boundary before every CLI invocation, including conditional
        # markers, each Lambda write and permissions after alias creation.
        fresh()
        raw = aws(*args)
        return strict_json(raw) if raw.strip() else {}

    def refresh():
        stack.require_current_main()
        fresh()
        current = stack.observe_backend(call, env, work, binding | {"release_outputs": True}, bucket)
        require(current and stack.fingerprint(current) == data["state_digest"]
                and all(data[k] == v for k, v in current["resources"].items()), "deployed outputs changed")
        fresh()
        return current

    caller = call("sts", "get-caller-identity")
    require(caller["Account"] == account and caller["Arn"] ==
            f"arn:aws:sts::{account}:assumed-role/{binding['role'].split('/')[-1]}/test-release", "wrong writer")
    binding = binding.copy()
    private = bucket = stack.backend_args(call, binding)
    review = stack.backend_review(binding)
    require(review["region"] == binding["backend_region"], "backend protections changed")
    retention = stack.plan_retention(call, private, binding["state_key"], review)
    require(retention, "backend protections changed")
    call = stack.custody_reader(call, binding["state_bucket"], retention)
    require(stack.candidate_run(env["GITHUB_SHA"]) == run, "CI candidate changed")
    package = stage(call, work, account, env["GITHUB_SHA"], (release_bucket(binding), run, artifact, digest),
                    publish=False)
    package.pop("run")
    package.pop("artifact_id")
    require(stack.fingerprint(package) == data["package"], "reviewed publication changed")
    console = console_bucket(binding)
    stack.verify_private_bucket(call, ("--bucket", console, "--expected-bucket-owner", account))
    distribution = call("cloudfront", "get-distribution", "--id", data["console_distribution_id"])["Distribution"]
    require(distribution["Id"] == data["console_distribution_id"] and distribution["Status"] == "Deployed"
            and distribution["DistributionConfig"]["Aliases"]["Items"] == ["console." + env["BASE_DOMAIN"]],
            "unexpected console distribution")
    bundle = work / "bundle"
    existing = inspect_console(bundle, console, account, digest)
    state = refresh()
    stack.check_attempts(call, private, binding["state_bucket"], state["version"], env["GITHUB_RUN_ID"],
                         product_writer=True)
    marker = work / "product"
    marker.write_text(stack.fingerprint(data))
    fresh()
    reservation = stack.put_once(call, private, attempt + "/start", marker, backend=True)
    reservation_id = reservation.get("VersionId", "null")
    if reservation_id == "null":
        reservation_id = stack.fingerprint([attempt + "/start", reservation["ChecksumSHA256"]])
    for backend in reversed(BACKENDS):
        refresh()
        install(call, account, data[backend + "_api_id"], backend, runtime["backends"][backend], package, refresh)
    refresh()
    staged = stage_console(bundle, console, account, digest, package, expected=existing, guard=fresh)
    fresh()
    raw = json.dumps(staged, sort_keys=True).encode()
    request = RunnerSmokeRequest(stack.TEST_REPOSITORY, env["GITHUB_RUN_ID"], reservation_id,
                                 account, REGION, "test", bucket[1] + "/" + binding["state_key"],
                                 state["lineage"], state["serial"], env["GITHUB_SHA"], digest,
                                 hashlib.sha256(raw).hexdigest(), int(time()))
    check_staged_payloads(request, raw, check_payloads(staged, account))
    refresh()
    evidence = smoke(request, raw)
    fresh()
    check_runner_cutover(request, stage_receipt=raw, observed_payloads=check_payloads(staged, account),
                         smoke=evidence, now=int(time()))
    refresh()
    stack.put_once(call, private, attempt + "/success", marker, backend=True)


def main(env, phase):
    os.umask(0o077)
    if phase == "bind":
        require(not any(env.get(k) for k in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN")),
                "Terraform session not cleared")
    stack.verify_source(env)
    with TemporaryDirectory(dir=env["RUNNER_TEMP"]) as tmp:
        work = Path(tmp)
        if phase == "candidate":
            run = stack.candidate_run(env["GITHUB_SHA"])
            _, artifact, digest = stack.candidate_zip(work, env["GITHUB_SHA"], run, None, None)
            with open(env["GITHUB_OUTPUT"], "a") as out:
                print(f"candidate={run}:{artifact}:{digest}", file=out)
            return
        data = terminal(env)
        if phase == "bind" and data is None:
            return
        require(phase in ("bind", "deploy") and data is not None, "nonterminal product invocation")
        binding = backend_binding(env)
        runtime = stack.verified_runtime(env, stack.test_preview.basic_inputs(env, binding))
        smoke = resolve_smoke_runner()
        require(callable(smoke), "missing smoke transport")
        if phase == "bind":
            with open(env["GITHUB_OUTPUT"], "a") as out:
                for name in ("role", "account", "region"):
                    print(f"{name}={binding[name]}", file=out)
        else:
            deploy(env, binding, data, runtime, smoke, work)


if __name__ == "__main__":
    try:
        main(dict(os.environ), sys.argv[1])
    except (PlanError, ReleaseRefused, OSError, KeyError, ValueError, TypeError, AttributeError,
            BadZipFile, subprocess.SubprocessError):
        sys.exit("::error::TEST release unverified. Reconcile candidate, run, state and writer before retry.")
