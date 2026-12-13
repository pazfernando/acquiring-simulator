#!/usr/bin/env python3
"""Prepare and run the manual test plan. Diagnostics never contain input values."""

import base64
import hashlib
import json
from math import isfinite
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory, TemporaryFile

from test_aws_binding import BindingError, test_identity
from test_terraform_root import guard_plan, guard_state, materialize

REGION = "us-east-2"
SESSION = "terraform-test-plan"
MAX_STATE_BYTES = 16 * 1024 * 1024
STATE_LOCK_SUFFIX = ".tflock"
RELEASE_MARKER_SUFFIX = ".test-release"
SESSION_SECONDS = 1200
JOB_MINUTES = 24
AWS_TIMEOUT = 30
INIT_TIMEOUT = 120
PLAN_TIMEOUT = 600
LOCK_CLEANUP_TIMEOUT = 20

# Independent security inputs. The five AWS coordinates come from the job;
# the reviewed digest must cover them without storing a second copy here.
REVIEWED_EVIDENCE = {
    "state_version": None,
    "state_lineage": None,
    "workload_sha256": None,
}
APPROVED_INLINE_POLICY = None
BACKEND_VARIABLES = {
    "AWS_ACCOUNT_ID": "account",
    "AWS_ROLE_ARN": "role",
    "AWS_REGION": "region",
    "TF_STATE_BUCKET": "state_bucket",
    "TF_STATE_KEY": "state_key",
}
SENSITIVE_INPUTS = {"test_history_cursor"}

DOMAINS = ("console", "auth", "ws", "api", "acl", "processor")
AUDIENCES = ("console", "acl", "simulator", "ws")
ARTIFACTS = ("console_api", "mtls_authorizer", "ws_authorizer", "ws_notifier")
BACKENDS = ("acl", "processor")
SUPPLIED = {
    "availability_zones", "dns_zone_id", "console_bucket_name", "demo_subject",
    "release_artifact_bucket_name", "legacy_state_bucket_names",
    "keycloak_image_digest", "test_history_cursor", "connections_ttl_attribute",
    *(f"{name}_fqdn" for name in DOMAINS),
    *(f"{name}_certificate_arn" for name in DOMAINS),
    *(f"{name}_audience" for name in AUDIENCES),
    *(f"{name}_artifact" for name in ARTIFACTS),
    *(f"{name}_{suffix}" for name in BACKENDS for suffix in (
        "backend_lambda_invoke_arn", "backend_lambda_name", "truststore_uri", "truststore_version",
    )),
}
OPTIONAL = {
    "bootstrap_admin_secret_arn", "alarm_topic_arn",
    "test_service_subjects", "test_acl_identity", "enable_test_live_trace",
    "test_live_demo_context", "test_console_release_sha256",
}
# Deliberately use this revision's HCL defaults for these inputs.
HCL_DEFAULTS = {
    "realm_name", "tags", "keycloak_cpu", "keycloak_memory", "keycloak_task_cpu_architecture",
    "aurora_engine_version", "db_min_acu", "db_max_acu", "create_nat_gateways",
    "enable_point_in_time_recovery", "enable_container_insights", "create_keycloak_waf",
    "waf_api_rate_limit", "waf_login_rate_limit", "journal_ttl_attribute",
    "event_ttl_attribute", "log_retention_days",
}
STACK_VARIABLE_FILES = ("variables.tf", "variables_inputs.tf")

UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
BUCKET = r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]"
TRUSTSTORE_URI = rf"s3://{BUCKET}/[A-Za-z0-9_.+/-]+"
FQDN = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+"


class PlanError(Exception):
    pass


def input_name(field):
    return f"TF_TEST_{field.upper()}"


def matches(pattern, value):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def valid_state_key(value):
    return (
        matches(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*", value)
        and not {".", ".."} & set(value.split("/"))
        and not value.endswith((STATE_LOCK_SUFFIX, RELEASE_MARKER_SUFFIX))
        and all(len((value + suffix).encode("utf-8")) <= 1024
                for suffix in (STATE_LOCK_SUFFIX, RELEASE_MARKER_SUFFIX))
    )


def valid_bucket_separation(inputs, state_bucket):
    legacy = inputs.get("legacy_state_bucket_names")
    console = inputs.get("console_bucket_name")
    artifacts = inputs.get("release_artifact_bucket_name")
    truststores = [inputs.get(f"{name}_truststore_uri") for name in BACKENDS]
    if (not isinstance(legacy, list) or not all(matches(BUCKET, bucket) for bucket in legacy)
            or not matches(BUCKET, console) or not matches(BUCKET, artifacts)
            or not all(matches(TRUSTSTORE_URI, uri) for uri in truststores)):
        return False
    publication = {console, artifacts}
    truststore_buckets = {uri.split("/")[2] for uri in truststores}
    return (len(publication) == 2 and state_bucket not in publication | truststore_buckets
            and not set(legacy) & (publication | truststore_buckets | {state_bucket}))


def text(value):
    return isinstance(value, str) and value.strip() == value and matches(r"[^\x00-\x1f\x7f]+", value)


def object_version(value):
    return text(value) and value.lower() not in {"null", "latest"}


def strict_json(raw):
    def unique(items):
        result = dict(items)
        if len(items) != len(result):
            raise ValueError
        return result

    def reject_constant(_):
        raise ValueError

    def finite_float(token):
        value = float(token)
        if not isfinite(value):
            raise ValueError
        return value

    return json.loads(raw, object_pairs_hook=unique, parse_constant=reject_constant, parse_float=finite_float)


def parse_input(field, raw, validator, inputs, failures, *, structured=False):
    try:
        value = strict_json(raw) if structured else raw
        if not validator(value):
            raise ValueError
        inputs[field] = value
    except (ValueError, TypeError, RecursionError):
        failures.append(f"invalid {input_name(field)}")


def backend_binding(environ):
    if environ.get("TF_STATE_KMS_KEY_ARN"):
        raise PlanError("obsolete test variable: TF_STATE_KMS_KEY_ARN")
    binding = {field: environ.get(name, "") for name, field in BACKEND_VARIABLES.items()}
    try:
        test_identity(environ)
    except BindingError as exc:
        raise PlanError(str(exc)) from None
    validators = {
        "region": lambda value: value == REGION,
        "state_bucket": lambda value: (
            matches(BUCKET, value) and ".." not in value and not matches(r"(?:[0-9]+\.){3}[0-9]+", value)
        ),
        "state_key": lambda value: valid_state_key(value) and matches(
            r"(?:[A-Za-z0-9_-]+/)*test/(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_.-]+\.tfstate", value
        ),
    }
    failures = [
        f"{'invalid' if binding[field] else 'missing'} test variable: {name}"
        for name, field in BACKEND_VARIABLES.items() if field in validators and not validators[field](binding[field])
    ]
    if failures:
        raise PlanError("\n".join(failures))
    return binding


def verify_evidence(evidence, *, policy):
    validators = {
        "state_version": object_version,
        "state_lineage": lambda value: matches(UUID, value),
        "workload_sha256": lambda value: matches(r"[0-9a-f]{64}", value),
    }
    failures = [
        f"{'invalid' if evidence[field] else 'missing'} reviewed test binding: {field}"
        for field, valid in validators.items() if not valid(evidence[field])
    ]
    try:
        wire_policy = inline_session_policy(policy)
    except PlanError as exc:
        failures.append(str(exc))
    if failures:
        raise PlanError("\n".join(failures))
    return wire_policy


def fields(value, validators):
    return (isinstance(value, dict) and value.keys() == validators.keys()
            and all(check(value[key]) for key, check in validators.items()))


def verify_workload(inputs, backend, expected_digest):
    # Only hash parsed, nonsecret workload values. Null records omission
    # (and use of the reviewed HCL default), distinct from an explicit value.
    stack = Path(__file__).resolve().parents[1] / "infra/terraform/envs/stack"
    payload = {
        "environment": inputs["environment"],
        "backend": backend,
        "inputs": {field: inputs.get(field) for field in (SUPPLIED | OPTIONAL) - SENSITIVE_INPUTS},
        "variable_files": {
            name: hashlib.sha256((stack / name).read_bytes()).hexdigest()
            for name in STACK_VARIABLE_FILES
        },
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    if hashlib.sha256(canonical.encode("ascii")).hexdigest() != expected_digest:
        raise PlanError("backend, nonsecret workload inputs or HCL defaults do not match the reviewed test binding")


def live_trace_validators(account):
    account = re.escape(account)
    return {
        "test_service_subjects": lambda v: fields(v, {"console": text, "acl": text}),
        "test_acl_identity": lambda v: fields(v, {
            "parameter_name": lambda name: matches(r"/test(?:/[A-Za-z0-9_.-]+)+", name),
            "parameter_version": lambda version: type(version) is int and version > 0,
            "kms_key_arn": lambda arn: matches(rf"arn:aws:kms:{REGION}:{account}:key/{UUID}", arn),
            # This is the AWS-owned extension already pinned by the API module.
            "extension_arn": lambda arn: matches(
                rf"arn:aws:lambda:{REGION}:590474943231:"
                r"layer:AWS-Parameters-and-Secrets-Lambda-Extension-Arm64:[1-9][0-9]*", arn),
            "assertion_key_id": lambda key: matches(r"[A-Za-z0-9_.-]{1,128}", key),
        }),
        "test_live_demo_context": lambda v: fields(v, {
            "acquirerRef": text, "merchantRef": text, "terminalRef": text, "currency": text,
        }),
    }


def stack_inputs(environ, binding, *, first_artifact=None):
    failures = []
    account = re.escape(binding["account"])
    validators = {
        "dns_zone_id": lambda v: matches(r"Z[A-Z0-9]{1,32}", v),
        "console_bucket_name": lambda v: matches(BUCKET, v) and v != binding["state_bucket"],
        "release_artifact_bucket_name": lambda v: matches(BUCKET, v),
        "keycloak_image_digest": lambda v: matches(r"[A-Za-z0-9][A-Za-z0-9._:/-]*@sha256:[a-f0-9]{64}", v),
        "bootstrap_admin_secret_arn": lambda v: matches(
            rf"arn:aws:secretsmanager:{REGION}:{account}:secret:[A-Za-z0-9/_+=.@-]+", v),
        "alarm_topic_arn": lambda v: matches(rf"arn:aws:sns:{REGION}:{account}:[A-Za-z0-9_.-]+", v),
        "test_console_release_sha256": lambda v: matches(r"[a-f0-9]{64}", v),
        "connections_ttl_attribute": lambda v: matches(r"[A-Za-z][A-Za-z0-9_]{0,63}", v),
    }
    structured = {
        "legacy_state_bucket_names": lambda v: isinstance(v, list) and all(matches(BUCKET, b) for b in v),
        "availability_zones": lambda v: (isinstance(v, list) and len(v) == 2
                                         and all(matches(rf"{REGION}[a-z]", az) for az in v)
                                         and v[0] != v[1]),
        "enable_test_live_trace": lambda v: isinstance(v, bool),
        "test_history_cursor": lambda v: fields(v, {
            "key_id": text,
            "key_b64": lambda key: text(key) and len(base64.b64decode(key, validate=True)) >= 32,
        }),
        **live_trace_validators(binding["account"]),
    }
    for domain in DOMAINS:
        region = "us-east-1" if domain == "console" else REGION
        validators[f"{domain}_fqdn"] = lambda v: matches(FQDN, v)
        validators[f"{domain}_certificate_arn"] = (
            lambda v, region=region: matches(rf"arn:aws:acm:{region}:{account}:certificate/{UUID}", v)
        )
    validators["api_fqdn"] = lambda v: matches(FQDN, v) and "execute-api" not in v
    for name in ARTIFACTS:
        structured[f"{name}_artifact"] = lambda v: fields(v, {
            "bucket": lambda b: matches(BUCKET, b),
            "key": text,
            "version": object_version,
            "sha256_b64": lambda digest: matches(r"[A-Za-z0-9+/]{43}=", digest),
        })
    for backend in BACKENDS:
        validators[f"{backend}_backend_lambda_name"] = lambda v: matches(r"[A-Za-z0-9_-]{1,64}", v)
        validators[f"{backend}_truststore_uri"] = lambda v: matches(TRUSTSTORE_URI, v)
        validators[f"{backend}_truststore_version"] = object_version
        validators[f"{backend}_backend_lambda_invoke_arn"] = lambda v: matches(
            rf"arn:aws:apigateway:{REGION}:lambda:path/2015-03-31/functions/"
            rf"arn:aws:lambda:{REGION}:{account}:function:[A-Za-z0-9_-]+:[1-9][0-9]*/invocations", v)

    inputs = {}
    for field in sorted(SUPPLIED | OPTIONAL):
        if first_artifact is not None and (field == "test_console_release_sha256" or
                                           field in {f"{name}_artifact" for name in ARTIFACTS}):
            continue
        raw = environ.get(input_name(field), "")
        if raw:
            validator = structured.get(field) or validators.get(field, text)
            parse_input(field, raw, validator, inputs, failures, structured=field in structured)
        elif field in SUPPLIED:
            failures.append(f"missing {input_name(field)}")

    for backend in BACKENDS:
        name = inputs.get(f"{backend}_backend_lambda_name")
        invoke_arn = inputs.get(f"{backend}_backend_lambda_invoke_arn")
        if name and invoke_arn and f":function:{name}:" not in invoke_arn:
            failures.append(f"mismatched {input_name(f'{backend}_backend_lambda_invoke_arn')}")
    domains = [inputs[f"{domain}_fqdn"] for domain in DOMAINS if f"{domain}_fqdn" in inputs]
    if len(set(domains)) != len(domains):
        failures.append("test FQDNs must be distinct")
    if (inputs.get("acl_backend_lambda_name")
            and inputs["acl_backend_lambda_name"] == inputs.get("processor_backend_lambda_name")):
        failures.append("test Lambda backend names must be distinct")
    if inputs.get("ws_audience") and inputs["ws_audience"] == inputs.get("console_audience"):
        failures.append("test observation and console audiences must be distinct")
    if inputs.get("enable_test_live_trace") and "test_live_demo_context" not in inputs:
        failures.append(f"live trace requires {input_name('test_live_demo_context')}")
    if not valid_bucket_separation(inputs, binding["state_bucket"]):
        failures.append("fresh state, historical state and application bucket bindings must be separate")
    if failures:
        raise PlanError("\n".join(failures))
    if first_artifact is not None:
        if inputs.get("enable_test_live_trace"):
            raise PlanError("first provisioning does not enable LIVE")
        inputs.update({f"{name}_artifact": first_artifact for name in ARTIFACTS})

    return inputs | {
        "environment": "test", "aws_region": binding["region"], "aws_account_id": binding["account"],
        "state_bucket_arn": f"arn:aws:s3:::{binding['state_bucket']}",
        "state_key": binding["state_key"],
    }


def inline_session_policy(policy):
    # This is a wire-format check. Security must review the complete policy
    # and its effectiveness before it can be pinned in source.
    if policy is None:
        raise PlanError("missing reviewed inline test session policy")
    if (not isinstance(policy, dict) or policy.get("Version") != "2012-10-17"
            or not isinstance(policy.get("Statement"), list) or not policy["Statement"]):
        raise PlanError("invalid reviewed inline test session policy")
    encoded = json.dumps(policy, separators=(",", ":"), allow_nan=False)
    if len(encoded) > 2048:
        raise PlanError("reviewed inline test session policy exceeds the STS plaintext limit")
    return encoded


def aws_json(env, stage, *args, pass_fds=()):
    result = subprocess.run(
        ["aws", "--region", REGION, "--output", "json", *args],
        env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        timeout=AWS_TIMEOUT, check=False, pass_fds=pass_fds,
    )
    if result.returncode:
        raise PlanError(f"{stage} request failed")
    try:
        metadata = strict_json(result.stdout)
        if not isinstance(metadata, dict):
            raise ValueError
        return metadata
    except (ValueError, UnicodeError):
        raise PlanError(f"{stage} returned invalid metadata") from None


def state_object_args(binding):
    return ("--bucket", binding["state_bucket"], "--expected-bucket-owner", binding["account"],
            "--key", binding["state_key"])


def is_sse_s3(metadata):
    return (isinstance(metadata, dict) and metadata.get("ServerSideEncryption") == "AES256"
            and metadata.get("BucketKeyEnabled", False) is False
            and not metadata.keys() & {"SSEKMSKeyId", "SSECustomerAlgorithm", "SSECustomerKeyMD5"})


def verify_bucket(read, bucket_args, region, error):
    """Fail closed on the shared owner, region, versioning and SSE-S3 contract."""
    location = read("s3api", "get-bucket-location", *bucket_args)
    if location.get("LocationConstraint") != region:
        raise error("unexpected test state bucket region")
    versioning = read("s3api", "get-bucket-versioning", *bucket_args)
    if versioning.get("Status") != "Enabled":
        raise error("test state bucket is not versioned")
    encryption = read("s3api", "get-bucket-encryption", *bucket_args)
    configuration = encryption.get("ServerSideEncryptionConfiguration")
    rules = configuration.get("Rules") if isinstance(configuration, dict) else None
    if (not isinstance(rules, list) or len(rules) != 1 or not isinstance(rules[0], dict)
            or rules[0].get("ApplyServerSideEncryptionByDefault") != {"SSEAlgorithm": "AES256"}
            or rules[0].get("BucketKeyEnabled", False) is not False):
        raise error("test state bucket must default to SSE-S3 (AES256)")


def verify_current_state(env, binding):
    state = aws_json(env, "Existing test state", "s3api", "head-object", *state_object_args(binding))
    if (state.get("DeleteMarker") or state.get("VersionId") != binding["state_version"]
            or not is_sse_s3(state)
            or type(state.get("ContentLength")) is not int
            or not 0 < state["ContentLength"] <= MAX_STATE_BYTES):
        raise PlanError("current test state does not match the reviewed version, encryption or size bounds")
    return state["ContentLength"]


def verify_state_lineage(env, binding, work):
    size = verify_current_state(env, binding)
    # Linux runner: an anonymous file means there is no state pathname to
    # recover even if the verifier is killed. Request only the attested version.
    with TemporaryFile(dir=work) as state:
        fd = state.fileno()
        metadata = aws_json(
            env, "Versioned test state read", "s3api", "get-object", *state_object_args(binding),
            "--version-id", binding["state_version"], "--range", f"bytes=0-{size - 1}",
            f"/proc/self/fd/{fd}", pass_fds=(fd,),
        )
        if (metadata.get("VersionId") != binding["state_version"]
                or metadata.get("ContentRange") != f"bytes 0-{size - 1}/{size}"
                or metadata.get("ContentLength") != size
                or not is_sse_s3(metadata)
                or os.fstat(fd).st_size != size):
            raise PlanError("versioned test state read did not match the requested object")
        try:
            snapshot = strict_json(state.read(size))
        except (ValueError, RecursionError):
            raise PlanError("versioned test state is not valid JSON") from None
        if not isinstance(snapshot, dict) or snapshot.get("lineage") != binding["state_lineage"]:
            raise PlanError("test state lineage does not match the reviewed lineage")
        guard_state(snapshot, binding["role"], PlanError)


def verify_backend(env, binding, work):
    account, role = binding["account"], binding["role"].rsplit("/", 1)[1]
    expected_session = f"arn:aws:sts::{account}:assumed-role/{role}/{SESSION}"
    identity = aws_json(env, "Test identity", "sts", "get-caller-identity")
    if identity.get("Account") != account or identity.get("Arn") != expected_session:
        raise PlanError("unexpected AWS test role session")

    bucket = ("--bucket", binding["state_bucket"], "--expected-bucket-owner", account)
    verify_bucket(lambda *args: aws_json(env, "State bucket metadata", *args),
                  bucket, binding["region"], PlanError)
    verify_state_lineage(env, binding, work)


def interrupted(signum, frame):
    raise KeyboardInterrupt


def run_plan(environ, binding, inputs):
    aws_keys = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN")
    if not all(environ.get(key) for key in aws_keys):
        raise PlanError("missing temporary AWS session credentials")
    with TemporaryDirectory(prefix="terraform-test-plan-", dir=environ["RUNNER_TEMP"]) as directory:
        work = Path(directory)
        env = {key: environ[key] for key in ("PATH", *aws_keys)}
        env.update(
            HOME=directory, AWS_EC2_METADATA_DISABLED="true", AWS_IGNORE_CONFIGURED_ENDPOINT_URLS="true",
            AWS_REGION=binding["region"], AWS_PAGER="", TF_IN_AUTOMATION="true", TF_INPUT="false",
            TF_WORKSPACE="default",
            TF_DATA_DIR=str(work / "data"), TMPDIR=directory,
        )
        verify_backend(env, binding, work)

        # Copy only the checked-out HCL and dependency lock. Keep provider
        # caches, local backend data and any crash file in the private directory.
        stack = materialize(work)

        def terraform(*args, timeout, command_env=env, stdout=subprocess.DEVNULL):
            with subprocess.Popen(
                ["terraform", *args], cwd=stack, env=command_env,
                stdin=subprocess.DEVNULL, stdout=stdout, stderr=subprocess.DEVNULL,
                start_new_session=True,
            ) as process:
                try:
                    return process.wait(timeout=timeout)
                except (subprocess.TimeoutExpired, KeyboardInterrupt) as exc:
                    # Let Terraform release the native lock before stopping its process group.
                    process.send_signal(signal.SIGINT)
                    try:
                        process.wait(timeout=LOCK_CLEANUP_TIMEOUT)
                    except subprocess.TimeoutExpired:
                        os.killpg(process.pid, signal.SIGKILL)
                    if isinstance(exc, KeyboardInterrupt):
                        raise
                    raise PlanError(f"test Terraform {args[0]} timed out") from None

        verify_current_state(env, binding)
        if terraform(
            "init", "-input=false", "-lockfile=readonly", "-no-color",
            f"-backend-config=bucket={binding['state_bucket']}",
            f"-backend-config=key={binding['state_key']}", f"-backend-config=region={binding['region']}",
            f'-backend-config=allowed_account_ids=["{binding["account"]}"]',
            "-backend-config=encrypt=true", "-backend-config=use_lockfile=true",
            timeout=INIT_TIMEOUT,
        ):
            raise PlanError("test Terraform init failed")

        plan_env = env.copy()
        for name, value in inputs.items():
            # Primitive strings are literal. HCL parses structured TF_VARs as
            # expressions, so escape template openers inside their JSON strings.
            plan_env[f"TF_VAR_{name}"] = value if isinstance(value, str) else (
                json.dumps(value, ensure_ascii=False, separators=(",", ":"))
                .replace("${", "$${").replace("%{", "%%{")
            )
        verify_current_state(env, binding)
        code = terraform(
            "plan", "-input=false", "-no-color", "-lock=true", "-lock-timeout=60s",
            "-detailed-exitcode", f"-out={work / 'tfplan'}", timeout=PLAN_TIMEOUT, command_env=plan_env,
        )
        if code not in (0, 2):
            raise PlanError("test Terraform plan failed")
        with TemporaryFile(dir=work) as rendered:
            if terraform("show", "-json", str(work / "tfplan"), timeout=INIT_TIMEOUT, stdout=rendered):
                raise PlanError("could not inspect test plan")
            rendered.seek(0)
            guard_plan(strict_json(rendered.read()), binding["role"], PlanError)
        # A changed version invalidates the result. These observations cannot
        # rule out write-and-restore; the external writer gate is mandatory.
        verify_current_state(env, binding)
    print("Test plan succeeded: changes proposed." if code == 2 else "Test plan succeeded: no changes.")


def main():
    try:
        (mode,) = sys.argv[1:]
        backend = backend_binding(os.environ)
        policy = verify_evidence(REVIEWED_EVIDENCE, policy=APPROVED_INLINE_POLICY)
        inputs = stack_inputs(os.environ, backend)
        verify_workload(inputs, backend, REVIEWED_EVIDENCE["workload_sha256"])
        if mode == "bind":
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
                for name in ("role", "account", "region"):
                    print(f"{name}={backend[name]}", file=output)
                print(f"policy={policy}", file=output)
        elif mode == "plan":
            run_plan(os.environ, backend | {
                "state_version": REVIEWED_EVIDENCE["state_version"],
                "state_lineage": REVIEWED_EVIDENCE["state_lineage"],
            }, inputs)
        elif mode != "check":
            raise PlanError("unsupported Terraform test plan step")
    except PlanError as exc:
        for line in str(exc).splitlines():
            print(f"::error::{line}", file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError, KeyboardInterrupt):
        print("::error::Test Terraform step could not complete.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, interrupted)
    sys.exit(main())
