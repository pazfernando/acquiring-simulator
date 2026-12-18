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
from installation import check_invocation_review, digest as binding_digest, parameter
from cutover_test_release import RunnerSmokeRequest, check_runner_cutover, check_staged_payloads
from deploy_test_release import check_payloads, resolve_smoke_runner
from stage_initial_zip import stage
from stage_test_release import aws, inspect_console, serve_console, stage_console
from terraform_test_plan import (
    BACKENDS, REGION, PlanError, backend_binding, check_scope, console_bucket, matches, release_bucket, strict_json,
)
from verify_test_release import ReleaseRefused, require


def context(env):
    require(matches(stack.CANDIDATE, env["CANDIDATE"]) and env["GITHUB_RUN_ATTEMPT"] == "1"
            and env["GITHUB_WORKFLOW_REF"] == f"{stack.TEST_REPOSITORY}/.github/workflows/deploy-product.yml@refs/heads/main",
            "invalid product invocation")
    return stack.fingerprint(["test", env["GITHUB_RUN_ID"], env["GITHUB_SHA"], env["CANDIDATE"],
                              backend_binding(env), env["BASE_DOMAIN"], env["DNS_ZONE_ID"], env["OUTSIDE_SCOPE"]])


def target(env):
    check_scope(env)
    return stack.fingerprint([backend_binding(env), env["BASE_DOMAIN"], env["DNS_ZONE_ID"],
                              stack.backend_snapshot(backend_binding(env)), env["OUTSIDE_SCOPE"]])


def receipt(env, current, outcome, review, package):
    data = dict(context=context(env), target=target(env), state_digest=stack.fingerprint(current),
                package=stack.fingerprint(package), outcome=outcome, review=review,
                issued=int(time()), **current["resources"])
    return json.dumps(data, separators=(",", ":"))


def validate(env, raw):
    data = strict_json(raw)
    patterns = {"acl_api_id": "[a-z0-9]{10}", "processor_api_id": "[a-z0-9]{10}",
                "console_distribution_id": "E[A-Z0-9]{8,19}", "target": stack.HASH,
                "issuer_key_sha256": stack.HASH, "state_digest": stack.HASH, "package": stack.HASH}
    require(isinstance(data, dict) and data.keys() == patterns.keys() | {"context", "outcome", "review", "issued"}
            and all(matches(pattern, data[key]) for key, pattern in patterns.items())
            and data["acl_api_id"] != data["processor_api_id"] and data["context"] == context(env)
            and type(data["issued"]) is int and 0 <= time() - data["issued"] < 1200
            and ((data["outcome"] == "unchanged" and data["review"] == "")
                 or (data["outcome"] == "applied" and matches(stack.HASH, data["review"]))),
            "missing, stale or incompatible TEST receipt")
    return data


def terminal(env, *, preflight=False):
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
            and (preflight or data["target"] == target(env)), "wrong stack receipt")
    require(stack.operation(env) == (env["GITHUB_RUN_ID"], review or None),
            "run or plan binding changed")
    return data


def matches_configuration(live, config):
    return (all(live.get(k) == v for k, v in config.items() if k != "Layers")
            and [layer["Arn"] for layer in live.get("Layers", [])] == config.get("Layers", []))


def private_authority(call, arn):
    installed, revision = stack.bootstrap_evidence("enrollment")
    target = installed["target"]
    current, generation = parameter(call, target, "enrollment")
    require(revision == generation and binding_digest(current) == binding_digest(installed)
            and time() < current["expires"], "private enrollment changed")
    check_invocation_review(current["invocation_review"], target)
    require(arn + ":test" in current["invocation_review"]["only_allowed"], "unreviewed private invocation target")


def private_grants(call, arn, version):
    private_authority(call, arn)
    require(matches("[1-9][0-9]*", version), "invalid private invocation version")
    fn = ("--function-name", arn)
    for qualifier in ((), ("--qualifier", "test"), ("--qualifier", version)):
        try:
            call("lambda", "get-policy", *fn, *qualifier)
        except subprocess.CalledProcessError as error:
            # AWS CLI service error only. Denials, malformed results and transport
            # failures are not absence. Confirm the queried resources still exist below.
            if (error.returncode == 254 and not error.stdout and isinstance(error.stderr, bytes)
                    and error.stderr.strip() == b"An error occurred (ResourceNotFoundException) when calling "
                    b"the GetPolicy operation: The resource you requested does not exist."):
                continue
            raise ReleaseRefused("private invocation policy unreadable") from None
        raise ReleaseRefused("unexpected private invocation policy")
    alias = call("lambda", "get-alias", *fn, "--name", "test")
    live = call("lambda", "get-function-configuration", *fn, "--qualifier", version)
    require(alias["AliasArn"] == arn+":test" and alias["FunctionVersion"] == version
            and not alias.get("RoutingConfig", {}).get("AdditionalVersionWeights")
            and live["FunctionArn"] == arn+":"+version and live["State"] == "Active",
            "private invocation target changed")


def installed_backend(call, account, api, backend, config):
    arn = f"arn:aws:lambda:{REGION}:{account}:function:acq-sim-test-{backend}"
    alias = call("lambda", "get-alias", "--function-name", arn, "--name", "test")
    version = alias["FunctionVersion"]
    require(matches("[1-9][0-9]*", version) and alias["AliasArn"] == arn + ":test"
            and not alias.get("RoutingConfig", {}).get("AdditionalVersionWeights"), "foreign TEST alias")
    live = call("lambda", "get-function-configuration", "--function-name", arn, "--qualifier", version)
    require(live["FunctionArn"] == arn + ":" + version and live["State"] == "Active"
            and matches_configuration(live, config)
            and matches("[A-Za-z0-9+/]{43}=", live["CodeSha256"]), "unexpected TEST alias target")
    if backend in ("issuer", "network"):
        private_grants(call, arn, version)
    return dict(arn=arn, api=api, version=version, revision=alias["RevisionId"],
                configuration=stack.fingerprint(config), previous_sha256_b64=live["CodeSha256"])


def ownership(call, private, prefix, account, data, specs):
    """Only a prior successful writer can authorize updating either backend."""
    versions, deletes = stack.history(call, private, prefix + "/attempts/", backend=True)
    require(not deletes, "ambiguous product ownership")
    keys = stack.validate_attempts(versions, prefix + "/attempts/")
    if not keys:
        # create-function is conditional on absence, including on first use.
        return {name: spec | {"new": True} for name, spec in specs.items()}
    successes = [v for v in versions if v["Key"].endswith("/success")]
    newest = max(v["LastModified"] for v in successes)
    latest = [v for v in successes if v["LastModified"] == newest]
    require(len(latest) == 1, "ambiguous product completion")
    marker = latest[0]
    previous = {name: installed_backend(call, account, data[name + "_api_id"] if name in BACKENDS else None,
                                        name, spec["configuration"])
                for name, spec in specs.items()}
    head = call("s3api", "head-object", *private, "--key", marker["Key"], "--checksum-mode", "ENABLED")
    require(head.get("VersionId", "null") == marker["VersionId"]
            and head["ChecksumSHA256"] == ownership_checksum(previous), "unproven prior TEST installation")
    return {name: spec | previous[name] | {"new": False} for name, spec in specs.items()}


def ownership_checksum(installed):
    import base64
    return base64.b64encode(hashlib.sha256(stack.fingerprint(installed).encode()).digest()).decode()


def install(call, account, api, backend, spec, package, refresh):
    """Publish to the stable integration alias; never adopt an unknown function."""
    arn = f"arn:aws:lambda:{REGION}:{account}:function:acq-sim-test-{backend}"
    fn = ("--function-name", arn)
    alias = (*fn, "--name", "test")
    prefix = f"arn:aws:execute-api:{REGION}:{account}:{api}/v1/"
    routes = {
        "acl": {"AllowBackendInvoke": "POST/console/v1/authorizations", "AllowVersionRead": "GET/version"},
        "processor": {"AllowBackendInvoke": "POST/internal/sim-iso87a/v1/authorizations"},
        "issuer": {}, "network": {},
    }[backend]
    require((api is None) == (not routes), "wrong TEST integration type")

    def verify_grant(version):
        if not routes:
            return private_grants(call, arn, version)
        policy = strict_json(call("lambda", "get-policy", *fn, "--qualifier", "test")["Policy"])
        expected = [dict(Sid=sid, Effect="Allow",
                Principal={"Service": "apigateway.amazonaws.com"}, Action="lambda:InvokeFunction",
                Resource=arn + ":test", Condition={"ArnLike": {"AWS:SourceArn": prefix + route}})
                    for sid, route in routes.items()]
        require(sorted(policy["Statement"], key=lambda statement: statement["Sid"]) == expected,
                "unverified integration grant")

    code = ("--s3-bucket", package["bucket"], "--s3-key", package["key"],
            "--s3-object-version", package["version"])
    checksum = package["sha256_b64"]
    config = spec["configuration"]
    require(config.keys() <= {"Role", "Handler", "Runtime", "Architectures", "Timeout", "MemorySize",
                              "Environment", "Layers"}
            and config["Role"].startswith(f"arn:aws:iam::{account}:role/")
            and config["Handler"] and config["Runtime"] and spec["sha256_b64"] == checksum,
            "unverified backend configuration or build")
    if spec["new"] is True:
        # Create fails on collision. Never interpret a denied lookup as absence.
        if not routes:
            private_authority(call, arn)
        created = call("lambda", "create-function", *fn, "--cli-input-json", json.dumps(config),
                       "--code", json.dumps(dict(S3Bucket=code[1], S3Key=code[3], S3ObjectVersion=code[5])),
                       "--publish")
        version = created["Version"]
    else:
        require(spec["new"] is False, "ambiguous backend ownership")
        verify_grant(spec["version"])
        old = call("lambda", "get-alias", *alias)
        before = call("lambda", "get-function-configuration", *fn)
        require(old["AliasArn"] == arn + ":test" and old["FunctionVersion"] == spec["version"]
                and old["RevisionId"] == spec["revision"]
                and not old.get("RoutingConfig", {}).get("AdditionalVersionWeights")
                and before["FunctionArn"] == arn and before["CodeSha256"] == spec["previous_sha256_b64"]
                and before["State"] == "Active" and before["LastUpdateStatus"] == "Successful"
                and matches_configuration(before, config), "unexpected existing backend")
        version = old["FunctionVersion"]
        if before["CodeSha256"] != checksum:
            if not routes:
                private_authority(call, arn)
            version = call("lambda", "update-function-code", *fn, *code, "--revision-id",
                           before["RevisionId"], "--publish")["Version"]
    require(matches("[1-9][0-9]*", version), "missing immutable version")
    call("lambda", "wait", "published-version-active", *fn, "--qualifier", version)
    actual = call("lambda", "get-function-configuration", *fn, "--qualifier", version)
    require(actual["FunctionArn"] == arn + ":" + version and actual["State"] == "Active"
            and actual["CodeSha256"] == checksum and matches_configuration(actual, config),
            "published backend mismatch")
    refresh()
    # Neither the waiter nor receipt refresh authenticates current enrollment.
    if not routes and (spec["new"] or version != old["FunctionVersion"]):
        private_authority(call, arn)
    if spec["new"]:
        call("lambda", "create-alias", *alias, "--function-version", version)
        for sid, route in routes.items():
            call("lambda", "add-permission", *fn, "--qualifier", "test", "--statement-id", sid,
                 "--action", "lambda:InvokeFunction", "--principal", "apigateway.amazonaws.com",
                 "--source-arn", prefix + route)
    elif version != old["FunctionVersion"]:
        call("lambda", "update-alias", *alias, "--revision-id", old["RevisionId"], "--function-version", version)
    live = call("lambda", "get-alias", *alias)
    verify_grant(version)
    require(live["AliasArn"] == arn + ":test" and live["FunctionVersion"] == version
            and not live.get("RoutingConfig", {}).get("AdditionalVersionWeights"), "unverified backend alias")
    return dict(arn=arn, api=api, version=version, revision=live["RevisionId"],
                configuration=stack.fingerprint(config), previous_sha256_b64=checksum)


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
        if args[1] in {"put-object", "create-function", "update-function-code", "create-alias",
                       "update-alias", "add-permission", "update-function", "publish-function"}:
            authority()
        raw = aws(*args)
        return strict_json(raw) if raw.strip() else {}

    def authority():
        enrolled, revision = stack.bootstrap_evidence("enrollment")
        target = enrolled["target"]
        image = f"{account}.dkr.ecr.{REGION}.amazonaws.com/keycloak@" + stack.installation.supply()["keycloak"]["linux_amd64"]
        task = stack.installation.verify_task(call, account, image)
        current, generation = parameter(call, target, "enrollment")
        require(task == enrolled["task"] and revision == generation
                and binding_digest(current) == binding_digest(enrolled)
                and time() < current["expires"], "TEST task or enrollment changed")
        check_invocation_review(current["invocation_review"], target)
        stack.installation.check_access_review(current, data)
        fresh()

    def refresh():
        stack.require_current_main()
        fresh()
        current = stack.observe_backend(call, env, work, binding | {"release_outputs": True}, bucket)
        require(current and stack.fingerprint(current) == data["state_digest"]
                and all(data[k] == v for k, v in current["resources"].items()), "deployed outputs changed")
        installed, revision = stack.bootstrap_evidence("enrollment")
        target_scope = installed["target"]
        observed, generation = parameter(call, target_scope, "enrollment")
        require(generation == revision and binding_digest(observed) == binding_digest(installed)
                and time() < installed["expires"], "TEST enrollment changed")
        check_invocation_review(installed["invocation_review"], target_scope)
        stack.installation.check_access_review(installed, data)
        key = installed["issuer_key_arn"]
        require(stack.hashlib.sha256(key.encode()).hexdigest() == data["issuer_key_sha256"]
                and stack.installation.verify_issuer_key(call, account, key) == installed["public_sha256"],
                "TEST issuer key differs from managed state")
        authority()
        return current

    caller = call("sts", "get-caller-identity")
    require(caller["Account"] == account and caller["Arn"] ==
            f"arn:aws:sts::{account}:assumed-role/{binding['role'].split('/')[-1]}/test-release", "wrong writer")
    binding = binding.copy()
    private = bucket = stack.backend_args(call, binding)
    stack.backend_snapshot(binding)
    retention = stack.plan_retention(call, private, binding["state_key"])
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
    specs = ownership(call, private, prefix, account, data, runtime["backends"])
    marker = work / "product"
    marker.write_text(stack.fingerprint(data))
    fresh()
    reservation = stack.put_once(call, private, attempt + "/start", marker, backend=True)
    reservation_id = reservation.get("VersionId", "null")
    if reservation_id == "null":
        reservation_id = stack.fingerprint([attempt + "/start", reservation["ChecksumSHA256"]])
    installed = {}
    for backend in ("issuer", "network", *reversed(BACKENDS)):
        refresh()
        api = data[backend + "_api_id"] if backend in BACKENDS else None
        installed[backend] = install(call, account, api, backend, specs[backend], package, refresh)
    refresh()
    staged = stage_console(bundle, console, account, digest, package, expected=existing, guard=authority)
    fresh()
    raw = json.dumps(staged, sort_keys=True).encode()
    request = RunnerSmokeRequest(stack.TEST_REPOSITORY, env["GITHUB_RUN_ID"], reservation_id,
                                 account, REGION, "test", bucket[1] + "/" + binding["state_key"],
                                 state["lineage"], state["serial"], env["GITHUB_SHA"], digest,
                                 hashlib.sha256(raw).hexdigest(), int(time()))
    check_staged_payloads(request, raw, check_payloads(staged, account))
    refresh()
    serve_console(bundle, console, account, digest, staged, authority, call)
    evidence = smoke(request, raw)
    fresh()
    check_runner_cutover(request, stage_receipt=raw, observed_payloads=check_payloads(staged, account),
                         smoke=evidence, now=int(time()))
    refresh()
    for name in ("issuer", "network"):
        private_grants(call, installed[name]["arn"], installed[name]["version"])
    marker.write_text(stack.fingerprint(installed))
    stack.put_once(call, private, attempt + "/success", marker, backend=True)


def main(env, phase):
    token = stack.bootstrap_scope.set(None)
    try:
        return run_phase(env, phase)
    finally:
        stack.bootstrap_scope.reset(token)


def run_phase(env, phase):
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
        binding = backend_binding(env)
        check_scope(env)
        stack.validate_request(env, binding)
        if phase == "deploy":
            stack.bootstrap_scope.set(stack.federated(env, binding, release=True))
        data = terminal(env, preflight=phase == "bind")
        if phase == "bind" and data is None:
            return
        require(phase in ("bind", "deploy") and data is not None, "nonterminal product invocation")
        smoke = resolve_smoke_runner(env["BASE_DOMAIN"])
        require(callable(smoke), "missing smoke transport")
        if phase == "bind":
            with open(env["GITHUB_OUTPUT"], "a") as out:
                for name in ("role", "account", "region"):
                    print(f"{name}={binding[name]}", file=out)
        else:
            basic = stack.test_preview.basic_inputs(env, binding)
            runtime = stack.verified_runtime(env, basic | {name + "_api_id": data[name + "_api_id"] for name in BACKENDS})
            profile = stack.bootstrap_evidence("identity")
            read = lambda *args: strict_json(aws(*args))
            stack.verify_runtime_pins(read, basic | profile)
            deploy(env, binding, data, runtime, smoke, work)
            print("DEPLOYED; functional acceptance: NOT_RUN")


if __name__ == "__main__":
    try:
        main(dict(os.environ), sys.argv[1])
    except (PlanError, ReleaseRefused) as error:
        sys.exit(f"::error::DEPLOYMENT_FAILED: {error}; functional acceptance: NOT_RUN")
    except (OSError, KeyError, ValueError, TypeError, AttributeError,
            BadZipFile, subprocess.SubprocessError):
        sys.exit("::error::DEPLOYMENT_FAILED. Reconcile candidate, run, state and writer before retry.")
