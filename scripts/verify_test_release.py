#!/usr/bin/env python3
"""Verify reviewed test inputs and immutable release bytes without acquiring AWS credentials."""
import base64
from contextvars import ContextVar
import hashlib
import json
import os
from pathlib import Path
import re
import sys
from time import time
from zipfile import ZipFile

from package_candidate import CONSOLE_FILES, LAMBDA_INPUTS, PROVENANCE, ROOT, files, handlers
from package_candidate import TEST_BACKEND_HANDLERS, PRIVATE_HANDLERS
from terraform_test_plan import (
    BACKENDS, IDENTITY, REGION, derived_hosts, input_name, live_trace_validators, object_version, valid_state_key,
)
from test_aws_binding import test_identity, valid_role
import test_terraform_root

DEPENDENCIES = {
    "acl": "console.dispatch",
    "processor": "sim.iso87a.authorize",
}
RELEASE_FUNCTIONS = {
    "module.api.aws_lambda_function.console": "console_api_artifact",
    "module.ws.aws_lambda_function.authorizer": "ws_authorizer_artifact",
    "module.ws.aws_lambda_function.notifier": "ws_notifier_artifact",
    "module.mtls_acl.aws_lambda_function.authorizer": "mtls_authorizer_artifact",
    "module.mtls_processor.aws_lambda_function.authorizer": "mtls_authorizer_artifact",
}
RELEASE_FUNCTION_NAMES = dict(zip(RELEASE_FUNCTIONS, (
    "acq-sim-test-console-api", "acq-sim-test-ws-authorizer", "acq-sim-test-ws-notifier",
    "acq-sim-test-acl-mtls-authorizer", "acq-sim-test-processor-mtls-authorizer",
), strict=True))
CONSOLE_SWITCH = "module.console.aws_cloudfront_function.spa_fallback"
RUNTIME_CREATES = {
    'module.api.aws_iam_policy.test_acl_identity[0]',
    'module.api.aws_iam_role_policy_attachment.test_acl_identity[0]',
    'module.ws.aws_sfn_state_machine.idle[0]',
    'module.ws.aws_cloudwatch_event_rule.idle[0]',
    'module.ws.aws_cloudwatch_event_target.idle[0]',
    *(f'module.ws.aws_iam_{kind}.idle["{caller}"]'
      for kind in ("role", "policy", "role_policy_attachment") for caller in ("events", "states")),
    *(f'module.ws.aws_cloudwatch_metric_alarm.idle["{alarm}"]'
      for alarm in ("schedule-failed", "sweep-failed", "sweep-timed-out")),
}
CONSOLE_API = "module.api.aws_lambda_function.console"
CODE_FIELDS = {"s3_bucket": "bucket", "s3_key": "key",
               "s3_object_version": "version", "source_code_hash": "sha256_b64"}
CODE_COMPUTED = {"code_sha256", "last_modified", "source_code_size"}
ACL_CONFIGURATION_FIELDS = {"environment", "layers"}


class ReleaseRefused(ValueError):
    pass


def require(condition, label):
    if not condition:
        raise ReleaseRefused(label)


def history(read, bucket, prefix, *, backend=False):
    listing = read("s3api", "list-object-versions", *bucket, "--prefix", prefix, "--no-paginate")
    require(listing.get("Name") == bucket[1] and listing.get("Prefix") == prefix
            and listing.get("IsTruncated") is False and not any(listing.get(field) for field in (
        "NextToken", "NextKeyMarker", "NextVersionIdMarker", "CommonPrefixes", "KeyMarker", "VersionIdMarker",
        "Delimiter",
    )), "incomplete object history")
    versions, deletes = listing.get("Versions", []), listing.get("DeleteMarkers", [])
    require(isinstance(versions, list) and isinstance(deletes, list)
            and all(item["Key"].startswith(prefix) and type(item["IsLatest"]) is bool
                    and (object_version(item["VersionId"]) or backend and item["VersionId"] == "null")
                    for item in versions + deletes),
            "ambiguous object history")
    return versions, deletes


def state_version(read, bucket, key):
    versions, deletes = history(read, bucket, key, backend=True)
    require(all(item["Key"] in {key, key + ".tflock", key + ".test-release"} for item in versions + deletes)
            and not any(item["Key"] == key for item in deletes), "incompatible state history")
    states = [item for item in versions if item["Key"] == key]
    for suffix in (".tflock", ".test-release"):
        entries = [item for item in versions + deletes if item["Key"] == key + suffix]
        if entries:
            latest = [item for item in entries if item["IsLatest"]]
            require(len(latest) == 1 and latest[0] not in versions, "active or ambiguous test writer lock")
            require(len({item["VersionId"] for item in entries}) == len(entries), "ambiguous lock metadata")
    if not states:
        require(not any(item["Key"] == key + ".test-release" for item in versions + deletes),
                "release history without test state; reconcile privately")
        return None
    require(len({item["VersionId"] for item in states}) == len(states), "duplicate state version")
    current = [item for item in states if item["IsLatest"]]
    require(len(current) == 1, "ambiguous current state version")
    item = current[0]
    if item["VersionId"] == "null":
        return {"etag": item["ETag"], "size": item["Size"]}
    return item["VersionId"]


def require_live_trace_inputs(inputs, account):
    require("bootstrap_admin_secret_arn" not in inputs, "omit bootstrap_admin_secret_arn")
    enabled = inputs.get("enable_test_live_trace", False)
    require(type(enabled) is bool, "invalid enable_test_live_trace")
    for key, validate in live_trace_validators(account).items():
        if key == "test_live_demo_context" and not enabled:
            continue
        require(validate(inputs.get(key)), f"missing or invalid {key}")


bootstrap_scope = ContextVar("test_federated_readback", default=None)


def bootstrap_evidence(section):
    load = bootstrap_scope.get()
    require(load is not None, "missing federated bootstrap evidence: storage, Keycloak and Ohio Arm64 extension")
    return load()[section]


def plan_configuration(inputs):
    """Proposed identity bindings only. No pre-creation claim of registration."""
    pin = test_terraform_root.extension_pin()
    profile = bootstrap_evidence("identity")
    evidence = {
        "account": "account binding", "region": "region binding",
        "keycloak_image_digest": "Keycloak image digest",
        "issuer": "issuer target", "claims": "proposed audiences and demo subject",
        "test_acl_identity": "ACL assertion, SSM version and KMS binding",
        "valid_until": "identity validity",
    }
    missing = [label for key, label in evidence.items() if not profile.get(key)]
    if not pin:
        missing.append("verified Ohio Arm64 extension version")
    require(not missing, "missing reviewed TEST evidence in protected revision (not workflow settings): "
            + ", ".join(missing))
    require(profile.keys() == evidence.keys()
            and profile["account"] == inputs["aws_account_id"]
            and profile["region"] == inputs["aws_region"] == REGION, "verify TEST profile schema, account and region")
    issuer = f"https://{derived_hosts(inputs['base_domain'])['auth_fqdn']}/realms/acq-test"
    require(profile["issuer"] == issuer and profile["claims"] == IDENTITY,
            "verify TEST issuer enrollment and registered claims against derived hosts and identities")
    require(type(profile["valid_until"]) is int and profile["valid_until"] > time() + 1200,
            "renew reviewed TEST identity generation; more than 20 minutes of validity required")
    require(live_trace_validators(profile["account"])["test_acl_identity"](profile["test_acl_identity"])
            and profile["test_acl_identity"]["extension_arn"] == pin, "unverified TEST assertion reference")
    settings = {"KEYCLOAK_IMAGE_DIGEST": profile["keycloak_image_digest"]}
    settings[input_name("test_acl_identity")] = json.dumps(profile["test_acl_identity"], sort_keys=True)
    if test_terraform_root.supply()["live"]:
        from test_realm import CONTEXT
        settings["ENABLE_LIVE_TRACE"] = "true"
        settings["LIVE_DEMO_CONTEXT"] = json.dumps(CONTEXT | {"currency": "USD"})
    return settings


def product_release(inputs, bundle=None):
    plan_configuration(inputs)
    require(bundle is not None and (bundle / "lambda/artifact-manifest.json").is_file()
            and TEST_BACKEND_HANDLERS.keys() == set(BACKENDS) | PRIVATE_HANDLERS.keys()
            and len(set(TEST_BACKEND_HANDLERS.values())) == len(TEST_BACKEND_HANDLERS),
            "verified synthetic backend builds required")
    # candidate_zip authenticates the CI run, source and nested manifests.
    nested = bundle / "lambda/artifact-manifest.json"
    release = bundle / "release-manifest.json"
    manifest = parse(nested.read_bytes())
    path = bundle / "lambda/lambda.zip"
    digest = sha256(path)
    require(sha256(release) == inputs["candidate"].split(":")[2]
            and sha256(nested) == parse(release.read_bytes())["packages"]["lambda"]["manifest_sha256"]
            and manifest.get("test_backend_handlers") == TEST_BACKEND_HANDLERS
            and digest == manifest["sha256"], "unverified backend package")
    builds = {}
    runtime = backend_settings(inputs)
    with ZipFile(path) as archive:
        for name, handler in TEST_BACKEND_HANDLERS.items():
            config = dict(Handler=handler, Runtime="java25", Architectures=["arm64"], Timeout=40,
                          MemorySize=1024, Role=f"arn:aws:iam::{inputs['aws_account_id']}:role/acq-sim-test-{name}",
                          **runtime[name])
            require(handler not in manifest["lambda_handlers_by_stack_artifact_input"].values()
                    and handler.split("::")[0].replace(".", "/") + ".class" in archive.namelist()
                    and valid_role(inputs["aws_account_id"], config["Role"]), "unverified backend contract")
            builds[name] = dict(configuration=config, scope=DEPENDENCIES.get(name, "private-invoke"),
                                sha256_b64=base64.b64encode(bytes.fromhex(digest)).decode())
    return {"backends": builds}


def backend_settings(inputs):
    """Closed, non-secret settings. Only the protected checkout may select runtime dependencies."""
    account = inputs["aws_account_id"]
    profile = bootstrap_evidence("identity")
    settings = bootstrap_evidence("services")
    require(settings.keys() == {"processor_identity", "evidence",
                                "critical_max", "critical_slots", "release_role"}
            and valid_role(account, settings["release_role"])
            and settings["release_role"] == inputs["release_role"]
            and settings["evidence"].keys() == PRIVATE_HANDLERS.keys()
            and all(type(settings[k]) is int for k in ("critical_max", "critical_slots"))
            and 0 < settings["critical_max"] <= settings["critical_slots"] <= 2147483647,
            "invalid TEST service runtime binding")
    identity = settings["processor_identity"]
    other = profile["test_acl_identity"]
    require(live_trace_validators(account)["test_acl_identity"](identity)
            and identity["extension_arn"] == other["extension_arn"]
            and all(identity[k] != other[k] for k in ("parameter_name", "assertion_key_id")),
            "unverified or overlapping TEST service key references")
    subjects = bootstrap_evidence("subjects")
    require(subjects.keys() == {"console", "acl"} and len(set(subjects.values()) | {IDENTITY["demo_subject"]}) == 3
            and all(re.fullmatch("[A-Za-z0-9_.:-]{1,128}", s) for s in subjects.values()),
            "invalid service subject")
    common = dict(ENVIRONMENT="test", REGISTRY_TABLE="acq-sim-test-registry", JOURNAL_TABLE="acq-sim-test-journal",
                  EVENT_TABLE="acq-sim-test-events", DEMO_SUBJECT=IDENTITY["demo_subject"],
                  CONSOLE_SUBJECT=subjects["console"], ACL_SUBJECT=subjects["acl"], OIDC_ISSUER_URL=profile["issuer"],
                  CRITICAL_MAX_EVENTS_PER_OPERATION=str(settings["critical_max"]),
                  CRITICAL_SLOT_BUDGET=str(settings["critical_slots"]))
    hosts = derived_hosts(inputs["base_domain"])
    result = {}
    for name, subject, audience, other_audience in (("acl", "console", "acl", "simulator"),
                                                    ("processor", "acl", "simulator", "acl")):
        boundary = "acq-sim-test-" + name
        env = common | dict(BOUNDARY=boundary, BOOT_INSTANCE_ID=boundary, SERVICE_DOMAIN=hosts[name+"_fqdn"],
                            EXPECTED_AUDIENCE=IDENTITY[audience+"_audience"], REQUIRED_SCOPE=DEPENDENCIES[name],
                            SERVICE_CLIENT="svc-" + subject, OTHER_SERVICE_AUDIENCE=IDENTITY[other_audience+"_audience"])
        result[name] = dict(Environment={"Variables": env})
        if name == "acl":
            role = settings["release_role"].split("/")[-1]
            env.update(VERSION_READER=f"arn:aws:sts::{account}:assumed-role/{role}/test-release",
                       TEST_ACL_FQDN=hosts["processor_fqdn"], TEST_ACL_IDENTITY_PARAMETER=identity["parameter_name"],
                       TEST_ACL_IDENTITY_VERSION=str(identity["parameter_version"]),
                       TEST_ACL_ASSERTION_KEY_ID=identity["assertion_key_id"], SSM_PARAMETER_STORE_TTL="0",
                       PARAMETERS_SECRETS_EXTENSION_LOG_LEVEL="ERROR")
            result[name]["Layers"] = [identity["extension_arn"]]
        else:
            env["MASTERCARD_FUNCTION"] = (f"arn:aws:lambda:{REGION}:{account}:function:"
                                          "acq-sim-test-network:test")
    for name, ref in settings["evidence"].items():
        require(live_trace_validators(account)["test_acl_identity"](ref)
                and ref["parameter_name"] == "/test/acq/evidence-" + name
                and ref["extension_arn"] == identity["extension_arn"]
                and ref["parameter_name"] not in (identity["parameter_name"], other["parameter_name"]),
                "invalid TEST evidence custody")
        env = dict(ENVIRONMENT="test", TEST_ACL_IDENTITY_PARAMETER=ref["parameter_name"],
                   TEST_ACL_IDENTITY_VERSION=str(ref["parameter_version"]),
                   TEST_ACL_ASSERTION_KEY_ID=ref["assertion_key_id"], SSM_PARAMETER_STORE_TTL="0",
                   PARAMETERS_SECRETS_EXTENSION_LOG_LEVEL="ERROR")
        if name == "issuer":
            env["ISSUER_TRUTH_TABLE"] = "acq-sim-test-issuer-truth"
        else:
            env.update(REGISTRY_TABLE=common["REGISTRY_TABLE"],
                       ISSUER_FUNCTION=f"arn:aws:lambda:{REGION}:{account}:function:acq-sim-test-issuer:test")
        result[name] = dict(Environment={"Variables": env}, Layers=[ref["extension_arn"]])
    return result


def unique_fields(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, "duplicate JSON field")
        result[key] = value
    return result


def parse(value):
    return json.loads(value, object_pairs_hook=unique_fields)


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def verify_bundle(directory, provenance):
    entries = files(directory)
    expected_files = {"release-manifest.json"}
    for kind in ("lambda", "console"):
        expected_files.update({f"{kind}/{kind}.zip", f"{kind}/artifact-manifest.json"})
    require(entries.keys() == expected_files, "incomplete or unexpected bundle entries")

    release_path = entries["release-manifest.json"]
    manifest = parse(release_path.read_bytes())
    require(manifest.keys() == {*PROVENANCE, "schema_version", "packages"}
            and type(manifest["schema_version"]) is int and manifest["schema_version"] == 1,
            "unknown release schema")
    require(all(provenance[k] and manifest[k] == provenance[k] for k in PROVENANCE),
            "release producer mismatch")
    require(manifest["packages"].keys() == {"console", "lambda"}, "unexpected package inventory")
    for kind, package in manifest["packages"].items():
        artifact_path = f"{kind}/{kind}.zip"
        nested_path = f"{kind}/artifact-manifest.json"
        require(package.keys() == {"path", "sha256", "size_bytes", "manifest_path", "manifest_sha256"}
                and package["path"] == artifact_path and package["manifest_path"] == nested_path,
                "unexpected artifact locator")
        require(type(package["size_bytes"]) is int
                and package["size_bytes"] == entries[artifact_path].stat().st_size
                and package["sha256"] == sha256(entries[artifact_path])
                and package["manifest_sha256"] == sha256(entries[nested_path]),
                "release artifact digest or size mismatch")
        nested = parse(entries[nested_path].read_bytes())
        require(all(nested[k] == provenance[k] for k in PROVENANCE)
                and nested["schema_version"] == 1 and nested["kind"] == kind
                and nested["product"] == "acquiring-simulator"
                and nested["artifact"] == f"{kind}.zip"
                and nested["sha256"] == package["sha256"]
                and nested["size_bytes"] == package["size_bytes"]
                and nested["sha256_b64"] == base64.b64encode(
                    bytes.fromhex(package["sha256"])).decode("ascii"),
                "nested artifact manifest mismatch")
        with ZipFile(entries[artifact_path]) as archive:
            names = archive.namelist()
            require(len(names) == len(set(names)) and archive.testzip() is None, "invalid ZIP contents")
            if kind == "console":
                require(set(names) == CONSOLE_FILES and nested["static_files"] == sorted(names),
                        "console inventory mismatch")
            else:
                mapping = handlers(ROOT)
                require(nested.get("test_backend_handlers", {}) == TEST_BACKEND_HANDLERS
                        and nested["lambda_handlers_by_stack_artifact_input"] == mapping
                        and mapping.keys() == LAMBDA_INPUTS.keys()
                        and not set(mapping.values()) & set(TEST_BACKEND_HANDLERS.values())
                        and all(f"{handler.split('::')[0].replace('.', '/')}.class" in names
                                for handler in (mapping | TEST_BACKEND_HANDLERS).values()), "Lambda inventory mismatch")
    return sha256(release_path)


def verify_target(inventory, digest, account, role):
    require(re.fullmatch(r"[0-9a-f]{64}", digest or ""), "invalid APPROVED_TEST_INVENTORY_SHA256")
    raw = inventory.read_bytes()
    require(hashlib.sha256(raw).hexdigest() == digest, "unapproved test inventory bytes")
    config = parse(raw)
    validate_target(config, account)
    require(config["apply_role_arn"] == role, "release evidence differs from the bound test role")
    return config


def validate_target(config, account):
    require(config.keys() == {"schema_version", "environment", "region", "account_id",
                              "backend", "apply_role_arn", "dependencies", "stack_inputs_sha256"},
            "unknown inventory fields")
    require(type(config["schema_version"]) is int and config["schema_version"] == 1
             and config["environment"] == "test" and config["region"] == "us-east-2"
             and re.fullmatch(r"[0-9]{12}", account or "") and config["account_id"] == account,
             "unknown test account, region or environment; check AWS_ACCOUNT_ID against the inventory")
    backend = config["backend"]
    require(backend.keys() == {"bucket", "key", "lineage"}
            and re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", backend["bucket"])
            and valid_state_key(backend["key"])
            and re.fullmatch(r"(?:[A-Za-z0-9_-]+/)*test/(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_.-]+\.tfstate",
                             backend["key"])
            and re.fullmatch(r"[a-f0-9-]{36}", backend["lineage"]), "invalid test backend binding")
    require(valid_role(account, config["apply_role_arn"])
            and re.fullmatch(r"[0-9a-f]{64}", config["stack_inputs_sha256"]),
            "missing test role or exact configuration binding")
    validate_builds(config["dependencies"], account)


def validate_builds(builds, account):
    require(isinstance(builds, dict) and builds.keys() == DEPENDENCIES.keys(), "incomplete synthetic dependency inventory")
    for name, scope in DEPENDENCIES.items():
        record = builds[name]
        require(record.keys() == {"function_arn", "code_sha256", "scope", "owner_ref"}
                and re.fullmatch(
                    rf"arn:aws:lambda:us-east-2:{account}:function:[A-Za-z0-9_-]+:[1-9][0-9]*",
                    record["function_arn"])
                and re.fullmatch(r"[0-9a-f]{64}", record["code_sha256"])
                and record["scope"] == scope,
                "dependency must pin exact same-account numeric version, bytes and contract")
        owner_ref = record["owner_ref"]
        require(isinstance(owner_ref, str) and 1 <= len(owner_ref) <= 32
                and re.fullmatch(r"[A-Za-z]+(?:-[A-Za-z0-9]+)*", owner_ref),
                "dependency owner_ref must be a short public ID")
    require(len({r["function_arn"].rsplit(":", 1)[0] for r in builds.values()}) == len(DEPENDENCIES),
            "synthetic integrations must have distinct versions")


def check_saved_plan(plan, approved_addresses, reviewed_additions=frozenset()):
    """A test reconcile may update provisioned, explicitly reviewed resources only."""
    require(plan.get("format_version") == "1.2"
            and plan.get("errored") is False and plan.get("complete") is True
            and not plan.get("deferred_changes") and not plan.get("resource_drift")
            and not plan.get("action_invocations"),
            "incomplete plan, unknown format, or detected drift")
    require(plan.get("resource_changes") is not None, "resource changes absent")
    seen = set()
    for change in plan["resource_changes"]:
        address = change["address"]
        operation = change["change"]
        actions = operation["actions"]
        require(address not in seen and not change.get("previous_address") and not change.get("deposed")
                and operation.get("importing") is None, "cannot move or import during automatic test delivery")
        seen.add(address)
        if actions == ["no-op"] or (change["mode"] == "data" and actions == ["read"]):
            continue
        require(change["mode"] == "managed" and (
            (actions == ["update"] and address in approved_addresses)
            or (actions == ["create"] and address in reviewed_additions)
        ), "unapproved resource change in saved test plan")


def check_lambda_release_plan(plan, artifact_inputs, console_digest=None, *, activation_only=False,
                              runtime_plan_sha256=None):
    """Restrict the plan to candidate code and the exact staged console prefix."""
    functions = RELEASE_FUNCTIONS
    console = CONSOLE_SWITCH
    allowed = (set() if activation_only else set(functions)) | ({console} if console_digest else set())
    changes = plan.get("resource_changes") or []
    runtime = [item for item in changes
               if item["address"] in RUNTIME_CREATES and item["change"]["actions"] != ["no-op"]]
    console_config = {}
    for item in changes:
        if item["address"] == CONSOLE_API:
            change = item["change"]
            before, after = change.get("before") or {}, change.get("after") or {}
            console_config = {key: [before.get(key), after.get(key)]
                              for key in ACL_CONFIGURATION_FIELDS if before.get(key) != after.get(key)}
    # The optional protected pin authorizes just the new wiring. Code changes
    # are independently bound to the staged ZIP, so their versions are excluded.
    additions = set()
    reviewed_runtime = False
    if (runtime or console_config) and not activation_only and runtime_plan_sha256:
        raw = json.dumps({"creates": sorted(runtime, key=lambda item: item["address"]),
                          "console_api": console_config}, sort_keys=True, separators=(",", ":")).encode()
        require(hashlib.sha256(raw).hexdigest() == runtime_plan_sha256,
                "test runtime wiring differs from the approved plan changes")
        additions = {item["address"] for item in runtime}
        reviewed_runtime = True
    check_saved_plan(plan, allowed, additions)
    seen = set()
    for item in plan["resource_changes"]:
        address = item["address"]
        change = item["change"]
        if console_digest and address == console:
            before, after = change["before"], change["after"]
            prefix = f"/releases/test/{console_digest}"
            code = after["code"]
            require(console not in seen and item["type"] == "aws_cloudfront_function"
                    and code.count(prefix) == 2 and "publish" in after and after["publish"] is True,
                    "console activation does not match the staged release")
            # Compare the authored program after removing only the version switch and blank
            # lines; no unrelated behavior can change through this automatic plan.
            def without_prefix(source):
                source = re.sub(
                    r"(?m)^ *if \(request\.uri !== '/config\.json'\) \{\n"
                    r" *request\.uri = '/releases/test/[a-f0-9]{64}' \+ request\.uri;\n *\}\n",
                    "", source)
                return "\n".join(line for line in re.sub(
                    r"'/releases/test/[a-f0-9]{64}/auth/callback\.html'", "'/auth/callback.html'",
                    source).splitlines() if line.strip())

            required = (f"request.uri = '{prefix}/auth/callback.html';",
                        f"request.uri = '{prefix}' + request.uri;")
            require(all(line in code for line in required)
                    and without_prefix(code) == without_prefix(before["code"])
                    and all(key in {"code", "etag", "live_stage_etag"} or before.get(key) == after.get(key)
                            for key in before.keys() | after.keys())
                    and all(key in {"etag", "live_stage_etag"}
                            for key, value in change["after_unknown"].items() if value),
                    "console plan changes more than the verified prefix")
            seen.add(console)
            continue
        if address not in functions:
            continue
        require(address not in seen and item["type"] == "aws_lambda_function",
                "unexpected or repeated Lambda target")
        seen.add(address)
        before, after = change["before"], change["after"]
        artifact = artifact_inputs[functions[address]]
        require(all(after[key] == artifact[field] for key, field in CODE_FIELDS.items()),
                "plan does not install the verified S3 object")
        # Computed digest is read back after applying; other unknowns must be individually reviewed.
        allowed = CODE_FIELDS.keys() | CODE_COMPUTED
        if address == CONSOLE_API and reviewed_runtime:
            allowed |= ACL_CONFIGURATION_FIELDS
        require(all(key in allowed or before.get(key) == after.get(key)
                    for key in before.keys() | after.keys())
                and all(key in CODE_COMPUTED for key, value in change["after_unknown"].items() if value),
                "test apply is restricted to verified Lambda code fields")
    require(seen == (set(functions) | ({console} if console_digest else set())),
            "plan is missing a required release target")


def verify_run_bundle(directory):
    provenance = {key: os.environ.get(key.upper()) for key in PROVENANCE}
    require(os.environ.get("GITHUB_EVENT_NAME") == "push"
            and os.environ.get("GITHUB_REF") == "refs/heads/main"
            and os.environ.get("GITHUB_REF_PROTECTED") == "true"
            and os.environ.get("GITHUB_RUN_ATTEMPT") == "1"
            and provenance["source_ref"] == "refs/heads/main"
            and provenance["workflow_run_attempt"] == "1"
            and provenance["source_commit"] == os.environ.get("GITHUB_SHA")
            and re.fullmatch(r"[0-9a-f]{40}", provenance["source_commit"] or "")
            and provenance["repository"] == os.environ.get("GITHUB_REPOSITORY")
            and provenance["workflow_ref"] ==
            f"{provenance['repository']}/.github/workflows/ci.yml@refs/heads/main"
            and provenance["workflow_run_id"] == os.environ.get("GITHUB_RUN_ID"),
            "test delivery requires initial protected main CI execution")
    digest = verify_bundle(directory, provenance)
    require(digest == os.environ.get("EXPECTED_MANIFEST_SHA256"),
            "release manifest differs from the trusted producer output")
    return digest


def main():
    if len(sys.argv) == 4 and sys.argv[1] == "check-release-plan":
        receipt = parse(Path(sys.argv[3]).read_bytes())
        check_lambda_release_plan(parse(Path(sys.argv[2]).read_bytes()), receipt["lambda_inputs"],
                                  receipt["release_sha256"])
        print("Saved test plan changes only verified Lambda code and the static prefix")
        return
    if len(sys.argv) == 4 and sys.argv[1] == "check-plan":
        # Plan JSON can contain sensitive values. Only report the decision, never the document.
        plan = parse(Path(sys.argv[2]).read_bytes())
        addresses = parse(Path(sys.argv[3]).read_bytes())
        require(isinstance(addresses, list)
                and all(isinstance(address, str) and address for address in addresses),
                "invalid reviewed update-address list")
        check_saved_plan(plan, frozenset(addresses))
        print("Saved-plan change shape matches the supplied test update allowlist")
        return
    require(len(sys.argv) == 3, "expected bundle directory and approved test inventory path")
    digest = verify_run_bundle(Path(sys.argv[1]))
    account, role = test_identity(os.environ)
    verify_target(Path(sys.argv[2]), os.environ.get("APPROVED_TEST_INVENTORY_SHA256"), account, role)
    print(f"Verified local release manifest SHA-256: {digest}; provider readback still required")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError) as exc:
        sys.exit(f"Test release preflight failed: {exc}")
