"""Single TEST release consumer. No Terraform CLI, user receipts or plan transfer."""
import hashlib
import json
import os
import re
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


def receipt(env, current, outcome, review, package, attempts, *, propagation=False):
    data = dict(context=context(env), target=target(env), state_digest=stack.fingerprint(current),
                package=stack.fingerprint(package), outcome=outcome, review=review, attempts=attempts,
                issued=int(time()), propagation=propagation, **current["resources"])
    return json.dumps(data, separators=(",", ":"))


def validate(env, raw):
    data = strict_json(raw)
    patterns = {"acl_api_id": "[a-z0-9]{10}", "processor_api_id": "[a-z0-9]{10}",
                "console_distribution_id": "E[A-Z0-9]{8,19}", "target": stack.HASH,
                "issuer_key_sha256": stack.HASH, "state_digest": stack.HASH, "package": stack.HASH,
                "attempts": stack.HASH}
    require(isinstance(data, dict) and data.keys() == patterns.keys() | {"context", "outcome", "review", "issued", "propagation"}
            and all(matches(pattern, data[key]) for key, pattern in patterns.items())
            and data["acl_api_id"] != data["processor_api_id"] and data["context"] == context(env)
            and type(data["issued"]) is int and type(data["propagation"]) is bool
            and 0 <= time() - data["issued"] - (905 if data["propagation"] else 0) < 1200
            and data["outcome"] == "applied" and matches(stack.HASH, data["review"]),
            "missing, stale or incompatible TEST receipt")
    return data


def terminal(env, *, preflight=False):
    """Only the protected APPLY job can acquire a release session."""
    require(env["OPERATION"] == "APPLY" and env["STACK"] == "success", "incomplete stack")
    job = env["GITHUB_JOB"]
    review = env.get("REVIEW_DIGEST", "")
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


def private_grants(call, arn, version, revision):
    require(matches("[1-9][0-9]*", version), "invalid private invocation version")
    fn = ("--function-name", arn)
    for qualifier in ((), ("--qualifier", "test"), ("--qualifier", version)):
        try:
            call("lambda", "get-policy", *fn, *qualifier)
        except subprocess.CalledProcessError as error:
            # AWS CLI service error only. Denials, malformed results and transport
            # failures are not absence. Confirm the queried resources still exist below.
            if (error.returncode == 254 and error.stdout == b"" and isinstance(error.stderr, bytes)
                    and re.fullmatch(rb"(?:\r?\n)?(?:aws: \[ERROR\]: )?An error occurred "
                                     rb"\(ResourceNotFoundException\) when calling the GetPolicy operation: "
                                     rb"The resource you requested does not exist\.(?:\r?\n)?", error.stderr)):
                continue
            raise ReleaseRefused("private invocation policy unreadable") from None
        raise ReleaseRefused("unexpected private invocation policy")
    alias = call("lambda", "get-alias", *fn, "--name", "test")
    require(alias_revision(alias) == revision, "private TEST alias revision changed")
    live = call("lambda", "get-function-configuration", *fn, "--qualifier", version)
    require(alias["AliasArn"] == arn+":test" and alias["FunctionVersion"] == version
            and not alias.get("RoutingConfig", {}).get("AdditionalVersionWeights")
            and live["FunctionArn"] == arn+":"+version and live["State"] == "Active",
            "private invocation target changed")


def alias_revision(alias):
    require(isinstance(alias, dict) and matches(r"\S+", alias.get("RevisionId")),
            "missing TEST alias revision")
    return alias["RevisionId"]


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
    revision = alias_revision(alias)
    if backend in ("issuer", "network"):
        private_grants(call, arn, version, revision)
    return dict(arn=arn, api=api, version=version, revision=revision,
                configuration=stack.fingerprint(config), previous_sha256_b64=live["CodeSha256"])


def live_functions(call, state):
    functions = state["functions"]
    require(functions.keys() == set(stack.RELEASE_FUNCTION_NAMES.values()), "missing stack ownership")
    result = {}
    for name, config in functions.items():
        fn = ("--function-name", config["FunctionArn"])
        aliases = call("lambda", "list-aliases", *fn)
        live = call("lambda", "get-function-configuration", *fn)
        require(aliases.get("Aliases") == [] and not aliases.get("NextMarker")
                and matches_configuration(live, config) and live["Version"] == "$LATEST"
                and live["State"] == "Active" and live["LastUpdateStatus"] == "Successful"
                and live["RevisionId"] and matches("[A-Za-z0-9+/]{43}=", live["CodeSha256"]),
                "unexpected TEST function configuration or routing")
        result[name] = dict(arn=live["FunctionArn"], revision=live["RevisionId"],
                            configuration=stack.fingerprint(config), previous_sha256_b64=live["CodeSha256"])
    return result


def install_functions(call, state, previous, package, refresh):
    # Update the console API last; an existing installation stays live during updates.
    expected = previous.copy()
    for name in ("acq-sim-test-ws-notifier", "acq-sim-test-ws-authorizer", "acq-sim-test-console-api"):
        refresh()
        require(live_functions(call, state) == expected, "stack function changed before installation")
        prior = previous[name]
        if prior["previous_sha256_b64"] == package["sha256_b64"]:
            continue
        fn = ("--function-name", prior["arn"])
        updated = call("lambda", "update-function-code", *fn, "--s3-bucket", package["bucket"],
                       "--s3-key", package["key"], "--s3-object-version", package["version"],
                       "--revision-id", prior["revision"])
        require(updated["FunctionArn"] == prior["arn"] and updated["CodeSha256"] == package["sha256_b64"]
                and updated["RevisionId"] != prior["revision"], "unexpected TEST code update")
        call("lambda", "wait", "function-updated-v2", *fn)
        expected[name] = prior | dict(revision=updated["RevisionId"], previous_sha256_b64=package["sha256_b64"])
        require(live_functions(call, state) == expected, "unverified TEST code update")
    return expected


def prior_delivery(call, private, marker, *, expected_checksum=None):
    identity = stack.listed_identity(marker)
    require(0 < marker["Size"] <= 8192, "invalid product proof size")
    with TemporaryDirectory() as directory:
        path = Path(directory) / "delivery"
        head = call("s3api", "get-object", *private, "--key", marker["Key"], *stack.object_selector(identity),
                    "--checksum-mode", "ENABLED", str(path))
        require(stack.current_matches(head, identity) and path.stat().st_size == marker["Size"]
                and (expected_checksum is None or head["ChecksumSHA256"] == expected_checksum)
                and head["ChecksumSHA256"] == stack.base64.b64encode(bytes.fromhex(stack.sha256(path))).decode(),
                "changed prior delivery")
        proof = strict_json(path.read_bytes())
    from terraform_test_plan import package_valid
    require(proof.keys() == {"installed", "functions", "package", "lineage", "review"}
            and all(matches(stack.HASH, proof[key]) for key in ("review", "installed", "functions"))
            and package_valid(proof["package"]), "unverified prior delivery")
    return proof


def previous_release(call, private, prefix, account, functions, lineage):
    """Bind live stack code to an intact delivery and its immutable object."""
    versions, deletes = stack.history(call, private, prefix + "/attempts/", backend=True)
    require(not deletes, "ambiguous product ownership")
    keys = stack.validate_attempts(versions, prefix + "/attempts/")
    if not keys:
        require(all(v["previous_sha256_b64"] == stack.INACTIVE_B64 for v in functions.values()),
                "unproven initial TEST code")
        return None
    successes = [v for v in versions if v["Key"].endswith("/success")]
    newest = max(v["LastModified"] for v in successes)
    latest = [v for v in successes if v["LastModified"] == newest]
    require(len(latest) == 1, "ambiguous product completion")
    marker = latest[0]
    proof = prior_delivery(call, private, marker)
    package = proof["package"]
    require(proof["lineage"] == lineage and proof["functions"] == stack.fingerprint(functions)
            and package["bucket"] == release_bucket(dict(account=account))
            and all(v["previous_sha256_b64"] == package["sha256_b64"] for v in functions.values()),
            "unproven prior stack code")
    args = ("--bucket", package["bucket"], "--expected-bucket-owner", account)
    versions, deletes = stack.history(call, args, package["key"])
    require(not deletes and len(versions) == 1 and versions[0]["Key"] == package["key"]
            and versions[0]["IsLatest"] and versions[0]["VersionId"] == package["version"],
            "prior package history changed")
    head = call("s3api", "head-object", *args, "--key", package["key"], "--version-id", package["version"],
                "--checksum-mode", "ENABLED")
    require(stack.current_matches(head, package["version"]) and head["ChecksumSHA256"] == package["sha256_b64"],
            "prior package changed")
    return proof


def ownership(call, private, prefix, account, data, specs, functions, lineage):
    """Only a prior successful writer can authorize updating either backend."""
    proof = previous_release(call, private, prefix, account, functions, lineage)
    if proof is None:
        return {name: spec | {"new": True} for name, spec in specs.items()}
    previous = {name: installed_backend(call, account, data[name + "_api_id"] if name in BACKENDS else None,
                                        name, spec["configuration"])
                for name, spec in specs.items()}
    require(proof["installed"] == stack.fingerprint(previous | functions)
            and all(v["previous_sha256_b64"] == proof["package"]["sha256_b64"]
                    for v in (previous | functions).values()), "unproven prior TEST installation")
    # The prior configuration is a fingerprint, not the executable candidate map.
    return {name: spec | dict(new=False, version=previous[name]["version"],
                              revision=previous[name]["revision"],
                              previous_sha256_b64=previous[name]["previous_sha256_b64"])
            for name, spec in specs.items()}


def integration_routes(account, api, backend):
    prefix = f"arn:aws:execute-api:{REGION}:{account}:{api}/v1/"
    routes = {
        "acl": {"AllowBackendInvoke": "POST/console/v1/authorizations", "AllowVersionRead": "GET/version"},
        "processor": {"AllowBackendInvoke": "POST/internal/sim-iso87a/v1/authorizations"},
        "issuer": {}, "network": {},
    }[backend]
    require((api is None) == (not routes), "wrong TEST integration type")
    return {sid: prefix + route for sid, route in routes.items()}


def verify_grant(call, arn, version, revision, routes):
    if not routes:
        return private_grants(call, arn, version, revision)
    policy = strict_json(call("lambda", "get-policy", "--function-name", arn, "--qualifier", "test")["Policy"])
    expected = [dict(Sid=sid, Effect="Allow",
                     Principal={"Service": "apigateway.amazonaws.com"}, Action="lambda:InvokeFunction",
                     Resource=arn + ":test", Condition={"ArnLike": {"AWS:SourceArn": source}})
                for sid, source in routes.items()]
    require(sorted(policy["Statement"], key=lambda statement: statement["Sid"]) == expected,
            "unverified integration grant")


def install(call, account, api, backend, spec, package, refresh):
    """Publish to the stable integration alias; never adopt an unknown function."""
    arn = f"arn:aws:lambda:{REGION}:{account}:function:acq-sim-test-{backend}"
    fn = ("--function-name", arn)
    alias = (*fn, "--name", "test")
    routes = integration_routes(account, api, backend)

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
        created = call("lambda", "create-function", *fn, "--cli-input-json", json.dumps(config),
                       "--code", json.dumps(dict(S3Bucket=code[1], S3Key=code[3], S3ObjectVersion=code[5])),
                       "--publish")
        version = created["Version"]
    else:
        require(spec["new"] is False, "ambiguous backend ownership")
        verify_grant(call, arn, spec["version"], spec["revision"], routes)
        old = call("lambda", "get-alias", *alias)
        before = call("lambda", "get-function-configuration", *fn)
        require(old["AliasArn"] == arn + ":test" and old["FunctionVersion"] == spec["version"]
                and alias_revision(old) == spec["revision"]
                and not old.get("RoutingConfig", {}).get("AdditionalVersionWeights")
                and before["FunctionArn"] == arn and before["CodeSha256"] == spec["previous_sha256_b64"]
                and before["State"] == "Active" and before["LastUpdateStatus"] == "Successful"
                and matches_configuration(before, config), "unexpected existing backend")
        version = old["FunctionVersion"]
        if before["CodeSha256"] != checksum:
            version = call("lambda", "update-function-code", *fn, *code, "--revision-id",
                           before["RevisionId"], "--publish")["Version"]
    require(matches("[1-9][0-9]*", version), "missing immutable version")
    call("lambda", "wait", "published-version-active", *fn, "--qualifier", version)
    actual = call("lambda", "get-function-configuration", *fn, "--qualifier", version)
    require(actual["FunctionArn"] == arn + ":" + version and actual["State"] == "Active"
            and actual["CodeSha256"] == checksum and matches_configuration(actual, config),
            "published backend mismatch")
    refresh()
    if spec["new"]:
        revision = alias_revision(call("lambda", "create-alias", *alias, "--function-version", version))
        for sid, source in routes.items():
            call("lambda", "add-permission", *fn, "--qualifier", "test", "--statement-id", sid,
                 "--action", "lambda:InvokeFunction", "--principal", "apigateway.amazonaws.com",
                 "--source-arn", source)
    elif version != old["FunctionVersion"]:
        revision = alias_revision(call("lambda", "update-alias", *alias, "--revision-id",
                                       spec["revision"], "--function-version", version))
        require(revision != spec["revision"], "unchanged TEST alias revision")
    else:
        revision = spec["revision"]
    live = call("lambda", "get-alias", *alias)
    verify_grant(call, arn, version, revision, routes)
    require(alias_revision(live) == revision
            and live["AliasArn"] == arn + ":test" and live["FunctionVersion"] == version
            and not live.get("RoutingConfig", {}).get("AdditionalVersionWeights"), "unverified backend alias")
    return dict(arn=arn, api=api, version=version, revision=revision,
                configuration=stack.fingerprint(config), previous_sha256_b64=checksum)


def deploy(env, binding, data, runtime, smoke, work):
    account = binding["account"]
    run, artifact, digest = env["CANDIDATE"].split(":")
    prefix = f"first-test/{binding['state_bucket']}/product"
    attempt = f"{prefix}/attempts/{env['GITHUB_RUN_ID']}"
    outstanding = None
    state = None

    def fresh():
        require(validate(env, env["RELEASE"]) == data, "release changed")

    def call(*args):
        # Last boundary before every CLI invocation, including conditional
        # markers, each Lambda write and permissions after alias creation.
        fresh()
        if args[1] in {"put-object", "create-function", "update-function-code", "create-alias",
                       "update-alias", "add-permission", "update-function", "publish-function"}:
            authority()
        from release_storage import NO_LIFECYCLE
        raw = aws(*args)
        if raw is NO_LIFECYCLE:
            return raw
        return strict_json(raw) if raw.strip() else {}

    def authority():
        task = stack.installation.verify_task(call, account, stack.installation.keycloak_image())
        require(task == stack.bootstrap_evidence("task"), "TEST task changed")
        key = stack.bootstrap_evidence("services")["issuer_key_arn"]
        require(stack.hashlib.sha256(key.encode()).hexdigest() == data["issuer_key_sha256"]
                and stack.installation.verify_issuer_key(call, account, key) == stack.bootstrap_evidence("issuer_public_sha256"),
                "TEST issuer key changed")
        if state is not None:
            history_guard()
        fresh()

    def history_guard():
        require(stack.product_history(call, private, binding["state_bucket"], state, env["GITHUB_RUN_ID"],
                                      data["review"], reservation=outstanding) == data["attempts"],
                "attempt history changed")

    def refresh():
        stack.require_current_main()
        fresh()
        current = stack.observe_backend(call, env, work, binding | {"release_outputs": True}, bucket)
        require(current and stack.fingerprint(current) == data["state_digest"]
                and all(data[k] == v for k, v in current["resources"].items()), "deployed outputs changed")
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
    coordinates = (release_bucket(binding), run, artifact, digest)
    intent = stage(call, work, account, env["GITHUB_SHA"], coordinates, role=binding["role"])
    require(stack.fingerprint(intent) == data["package"], "reviewed publication changed")
    console = console_bucket(binding)
    stack.verify_private_bucket(call, ("--bucket", console, "--expected-bucket-owner", account))
    distribution = call("cloudfront", "get-distribution", "--id", data["console_distribution_id"])["Distribution"]
    require(distribution["Id"] == data["console_distribution_id"] and distribution["Status"] == "Deployed"
            and distribution["DistributionConfig"]["Aliases"]["Items"] == ["console." + env["BASE_DOMAIN"]],
            "unexpected console distribution")
    bundle = work / "bundle"
    existing = inspect_console(bundle, console, account, digest)
    state = refresh()
    functions = live_functions(call, state)
    specs = ownership(call, private, prefix, account, data, runtime["backends"], functions, state["lineage"])
    history_guard()
    marker = work / "product"
    marker.write_text(stack.fingerprint(data))
    fresh()
    reservation = stack.put_once(call, private, attempt + "/start", marker, backend=True)
    outstanding = (reservation, {})
    reservation_id = reservation.get("VersionId", "null")
    if reservation_id == "null":
        reservation_id = stack.fingerprint([attempt + "/start", reservation["ChecksumSHA256"]])
    refresh()
    with TemporaryDirectory(dir=work) as scratch:
        published = stage(call, Path(scratch), account, env["GITHUB_SHA"], coordinates,
                          role=binding["role"], authorized=intent)
    package = {key: published[key] for key in ("bucket", "key", "version", "sha256_b64")}
    require(package["version"] and package["version"] != "null"
            and all(spec["sha256_b64"] == package["sha256_b64"] for spec in specs.values()),
            "package differs from verified runtime")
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
    functions = install_functions(call, state, functions, package, refresh)
    installed.update(functions)
    refresh()
    serve_console(bundle, console, account, digest, staged, authority, call)
    evidence = smoke(request, raw)
    fresh()
    check_runner_cutover(request, stage_receipt=raw, observed_payloads=check_payloads(staged, account),
                         smoke=evidence, now=int(time()))
    refresh()
    for name in specs:
        routes = integration_routes(account, data.get(name+"_api_id"), name)
        row = installed[name]
        verify_grant(call, row["arn"], row["version"], row["revision"], routes)
    require(installed == live_functions(call, state) | {
        name: installed_backend(call, account, data.get(name+"_api_id"), name, spec["configuration"])
        for name, spec in specs.items()}, "installed TEST identity changed")
    marker.write_text(json.dumps(dict(installed=stack.fingerprint(installed), functions=stack.fingerprint(functions),
                                      package=package, lineage=state["lineage"], review=data["review"]), sort_keys=True))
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
        require(phase in ("bind", "deploy") and data is not None, "nonterminal product invocation")
        smoke = resolve_smoke_runner(env["BASE_DOMAIN"])
        require(callable(smoke), "missing smoke transport")
        if phase == "bind":
            with open(env["GITHUB_OUTPUT"], "a") as out:
                for name in ("role", "account", "region"):
                    print(f"{name}={binding[name]}", file=out)
        else:
            basic = stack.test_preview.basic_inputs(env, binding)
            read = lambda *args: strict_json(aws(*args))
            bucket = stack.backend_args(read, binding)
            current = stack.observe_backend(read, env, work, binding | {"release_outputs": True}, bucket)
            require(current and stack.fingerprint(current) == data["state_digest"]
                    and all(data[k] == v for k, v in current["resources"].items()),
                    "deployed outputs changed before runtime construction")
            scope = stack.bootstrap_scope.get()()
            scope["services"]["issuer_key_arn"] = current["issuer_key_arn"]
            scope["issuer_public_sha256"] = current["issuer_public_sha256"]
            runtime = stack.verified_runtime(env, basic | {name + "_api_id": data[name + "_api_id"] for name in BACKENDS})
            profile = stack.bootstrap_evidence("identity")
            require(profile["account"] == binding["account"] and profile["region"] == REGION
                    and profile["keycloak_image_digest"] == stack.installation.keycloak_image()
                    and scope["task"] == stack.installation.verify_task(read, binding["account"],
                                                                       profile["keycloak_image_digest"]),
                    "runtime identity changed")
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
