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
from stage_test_release import serving_generation, aws, inspect_console, serve_console, stage_console
from terraform_test_plan import (
    BACKENDS, REGION, PlanError, backend_binding, check_scope, console_bucket, matches, release_bucket, strict_json,
)
from verify_test_release import ReleaseRefused, require


def context(env):
    require(matches(stack.CANDIDATE, env["CANDIDATE"])
            and env["GITHUB_WORKFLOW_REF"] == f"{stack.TEST_REPOSITORY}/.github/workflows/deploy-product.yml@refs/heads/main",
            "invalid product invocation")
    return stack.fingerprint(["test", env["GITHUB_RUN_ID"], env["GITHUB_RUN_ATTEMPT"], env["GITHUB_SHA"], env["CANDIDATE"],
                              backend_binding(env), env["BASE_DOMAIN"], env["DNS_ZONE_ID"], env["OUTSIDE_SCOPE"]])


def target(env):
    check_scope(env)
    return stack.fingerprint([backend_binding(env), env["BASE_DOMAIN"], env["DNS_ZONE_ID"],
                              stack.backend_snapshot(backend_binding(env)), env["OUTSIDE_SCOPE"]])


def handoff(env, current, package, ownership, *, propagation=False):
    data = dict(context=context(env), target=target(env), state_digest=stack.fingerprint(current),
                package=stack.fingerprint(package), ownership=ownership,
                issued=int(time()), propagation=propagation, **current["resources"])
    return json.dumps(data, separators=(",", ":"))


def validate(env, raw):
    data = strict_json(raw)
    patterns = {"acl_api_id": "[a-z0-9]{10}", "processor_api_id": "[a-z0-9]{10}",
                "console_distribution_id": "E[A-Z0-9]{8,19}", "target": stack.HASH,
                "issuer_key_sha256": stack.HASH, "state_digest": stack.HASH, "package": stack.HASH,
                "ownership": stack.HASH}
    require(isinstance(data, dict) and data.keys() == patterns.keys() | {"context", "issued", "propagation"}
            and all(matches(pattern, data[key]) for key, pattern in patterns.items())
            and data["acl_api_id"] != data["processor_api_id"] and data["context"] == context(env)
            and type(data["issued"]) is int and type(data["propagation"]) is bool
            and 0 <= time() - data["issued"] - (905 if data["propagation"] else 0) < 1200,
            "missing, stale or incompatible TEST handoff")
    return data


def terminal(env, *, preflight=False):
    """Only the protected APPLY job can acquire a release session."""
    require(env["OPERATION"] == "APPLY" and env["STACK"] == "success", "incomplete stack")
    require(env["GITHUB_JOB"] == "writer" and env["OUTCOME"] == "applied", "missing authorized APPLY")
    data = validate(env, env["RELEASE"])
    require(preflight or data["target"] == target(env), "wrong TEST target")
    require(stack.operation(env) == env["GITHUB_RUN_ID"], "inactive release")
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


def live_functions(call, state, *, partial=False):
    functions = state["functions"]
    require(partial or functions.keys() == set(stack.RELEASE_FUNCTION_NAMES.values()), "missing stack ownership")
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


def verified_backends(call, account, data, specs):
    result = {}
    for name, spec in specs.items():
        api = data[name + "_api_id"] if name in BACKENDS else None
        row = installed_backend(call, account, api, name, spec["configuration"])
        latest = call("lambda", "get-function-configuration", "--function-name", row["arn"])
        require(latest["FunctionArn"] == row["arn"] and latest["State"] == "Active"
                and latest["LastUpdateStatus"] == "Successful" and matches_configuration(latest, spec["configuration"])
                and latest["CodeSha256"] == row["previous_sha256_b64"], "partial backend update")
        if api:
            verify_grant(call, row["arn"], row["version"], row["revision"], integration_routes(account, api, name))
        result[name] = row
    return result


def ownership(call, binding, data, specs, functions):
    account = binding["account"]
    generation, assets = serving_generation(call, console_bucket(binding), account)
    if generation is None:
        require(all(v["previous_sha256_b64"] == stack.INACTIVE_B64 for v in functions.values()),
                "unproven initial TEST code")
        return {name: spec | {"new": True} for name, spec in (specs or {}).items()}, assets, stack.fingerprint(None)
    require(specs is not None, "cannot verify serving TEST installation without issuer key")
    # The exclusive, conditional-write ZIP bucket is the software source. Resolve
    # the serving manifest, never a latest timestamp or a Terraform creation hash.
    stack.release_storage.verify(call, binding)
    args = ("--bucket", release_bucket(binding), "--expected-bucket-owner", account)
    stack.verify_private_bucket(call, args)
    key = f"releases/test/{generation}/lambda.zip"
    versions, deletes = stack.history(call, args, key)
    require(not deletes and len(versions) == 1 and versions[0]["Key"] == key and versions[0]["IsLatest"],
            "ambiguous prior ZIP")
    version = versions[0]["VersionId"]
    head = call("s3api", "head-object", *args, "--key", key, "--version-id", version, "--checksum-mode", "ENABLED")
    previous = verified_backends(call, account, data, specs)
    require(stack.current_matches(head, version) and stack.is_sse_s3(head) and head["ContentLength"] > 0
            and all(v["previous_sha256_b64"] == head["ChecksumSHA256"] for v in (previous | functions).values()),
            "unproven prior TEST installation")
    identity = stack.fingerprint([generation, version, previous, functions, assets])
    return {name: spec | dict(new=False, version=previous[name]["version"], revision=previous[name]["revision"],
                              previous_sha256_b64=previous[name]["previous_sha256_b64"])
            for name, spec in specs.items()}, assets, identity


def prior_installation(call, env, binding, state, bundle, serving_state=None):
    if state is None:
        return stack.fingerprint(None)
    if serving_state:
        account = binding["account"]
        if not state["console"] or serving_generation(call, console_bucket(binding), account)[0] is None:
            issuer = state["issuer"]
            verify = (stack.installation.verify_issuer_key if stack.SOURCE_DENY in issuer
                      else stack.installation.verify_prior_issuer)
            verify(call, account, issuer.get(stack.ISSUER))
            live = live_functions(call, state, partial=True)
            require(all(v["previous_sha256_b64"] == stack.INACTIVE_B64 for v in live.values()),
                    "unproven initial TEST code")
            return stack.fingerprint(None)
        require(stack.ISSUER in state["issuer"], "cannot verify serving TEST installation without issuer key")
        state = serving_state()
    data = state["resources"]
    if state.get("issuer") == {}:
        # Without a key we cannot authenticate a serving backend configuration.
        return ownership(call, binding, data, None, live_functions(call, state))[2]
    stack.bootstrap_evidence("services")["issuer_key_arn"] = state["issuer_key_arn"]
    inputs = stack.test_preview.basic_inputs(env, binding) | {n + "_api_id": data[n + "_api_id"] for n in BACKENDS}
    runtime = stack.product_release(inputs | dict(candidate=env["CANDIDATE"], release_role=binding["role"]), bundle)
    return ownership(call, binding, data, runtime["backends"], live_functions(call, state))[2]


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


def read_aws(*args):
    raw = aws(*args)
    if raw is stack.release_storage.NO_LIFECYCLE:
        return raw
    return strict_json(raw) if raw.strip() else {}


def deploy(env, binding, data, runtime, smoke, work):
    account = binding["account"]
    run, artifact, digest = env["CANDIDATE"].split(":")
    def fresh():
        require(validate(env, env["RELEASE"]) == data, "release changed")

    def call(*args):
        # Last boundary before every CLI invocation, including conditional
        # ZIP publication, each Lambda write and permissions after alias creation.
        fresh()
        if args[1] in {"put-object", "create-function", "update-function-code", "create-alias",
                       "update-alias", "add-permission", "update-function", "publish-function"}:
            authority()
        return read_aws(*args)

    def authority():
        task = stack.installation.verify_task(call, account, stack.installation.keycloak_image())
        require(task == stack.bootstrap_evidence("task"), "TEST task changed")
        key = stack.bootstrap_evidence("services")["issuer_key_arn"]
        require(stack.hashlib.sha256(key.encode()).hexdigest() == data["issuer_key_sha256"]
                and stack.installation.verify_issuer_key(call, account, key) == stack.bootstrap_evidence("issuer_public_sha256"),
                "TEST issuer key changed")
        require(stack.operation(env) == env["GITHUB_RUN_ID"], "inactive release")
        fresh()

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
    bucket = stack.backend_args(call, binding)
    stack.backend_snapshot(binding)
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
    specs, assets, identity = ownership(call, binding, data, runtime["backends"], functions)
    require(identity == data["ownership"], "installation changed since apply")
    current = refresh()
    stack.test_preview.ready_certificates(call, {"aws_account_id": account, "base_domain": env["BASE_DOMAIN"]},
                                          bound_arns=current["certificates"])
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
    request = RunnerSmokeRequest(stack.TEST_REPOSITORY, env["GITHUB_RUN_ID"],
                                 account, REGION, "test", bucket[1] + "/" + binding["state_key"],
                                 state["lineage"], state["serial"], env["GITHUB_SHA"], digest,
                                 hashlib.sha256(raw).hexdigest(), int(time()))
    check_staged_payloads(request, raw, check_payloads(staged, account))
    functions = install_functions(call, state, functions, package, refresh)
    installed.update(functions)
    refresh()
    def verify_installed():
        require(installed == live_functions(call, state) | verified_backends(call, account, data, specs)
                and all(row["previous_sha256_b64"] == package["sha256_b64"] for row in installed.values()),
                "installed TEST identity changed")

    verify_installed()
    serve_console(bundle, console, account, digest, staged, authority, call, assets)
    evidence = smoke(request, raw)
    fresh()
    check_runner_cutover(request, stage_receipt=raw, observed_payloads=check_payloads(staged, account),
                         smoke=evidence, now=int(time()))
    refresh()
    verify_installed()
    require(serving_generation(call, console, account)[0] == digest, "serving generation changed")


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
            print(f"TEST candidate {env['GITHUB_SHA']} · CI {run} · artifact {artifact} · manifest {digest}")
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
            read = read_aws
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
