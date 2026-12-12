#!/usr/bin/env python3
"""Prepare and run the manual test plan. Diagnostics never contain input values."""

import base64
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory


REGION = "us-east-2"
STATE_KEY = "acq-sim/test/stack/terraform.tfstate"
SUBJECT = "repo:pazfernando@819418/acquiring-simulator@1464183820:environment:test"
SESSION = "terraform-test-plan"

# Fill these independently of GitHub input enrollment, in reviewed source,
# from the AWS custodian's evidence. An observed Actions value is not approval.
APPROVED = {
    "account": None,
    "role": None,
    "state_bucket": None,
    "state_kms": None,
    "policy": None,
    "policy_version": None,
}

DOMAINS = ("console", "auth", "ws", "api", "acl", "processor")
AUDIENCES = ("console", "acl", "simulator", "ws")
ARTIFACTS = ("console_api", "mtls_authorizer", "ws_authorizer", "ws_notifier")
BACKENDS = ("acl", "processor")
SUPPLIED = {
    "availability_zones", "dns_zone_id", "console_bucket_name", "demo_subject",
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

UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
NAME = r"[A-Za-z0-9_+=,.@-]+"
BUCKET = r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]"
FQDN = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+"


class PlanError(Exception):
    pass


def input_name(field):
    return f"TF_TEST_{field.upper()}"


def matches(pattern, value):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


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

    return json.loads(raw, object_pairs_hook=unique, parse_constant=reject_constant)


def parse_input(field, raw, validator, inputs, failures, *, structured=False):
    try:
        value = strict_json(raw) if structured else raw
        if not validator(value):
            raise ValueError
        inputs[field] = value
    except (ValueError, TypeError, RecursionError):
        failures.append(f"invalid {input_name(field)}")


def binding_errors(binding):
    account = re.escape(binding["account"]) if matches(r"[0-9]{12}", binding["account"]) else r"[0-9]{12}"
    patterns = {
        "account": r"[0-9]{12}",
        "role": rf"arn:aws:iam::{account}:role/(?:{NAME}/)*{NAME}",
        "state_bucket": BUCKET,
        "state_kms": rf"arn:aws:kms:{REGION}:{account}:key/(?:{UUID}|mrk-[0-9a-f]{{32}})",
        "policy": rf"arn:aws:iam::{account}:policy/(?:{NAME}/)*{NAME}",
        "policy_version": r"v[1-9][0-9]*",
    }
    return [
        f"{'invalid' if binding[field] else 'missing'} reviewed test binding: {field}"
        for field, pattern in patterns.items() if not matches(pattern, binding[field])
    ]


def fields(value, validators):
    return (isinstance(value, dict) and value.keys() == validators.keys()
            and all(check(value[key]) for key, check in validators.items()))


def stack_inputs(environ, binding):
    failures = binding_errors(binding)
    account = re.escape(binding["account"]) if matches(r"[0-9]{12}", binding["account"]) else r"[0-9]{12}"
    validators = {
        "dns_zone_id": lambda v: matches(r"Z[A-Z0-9]{1,32}", v),
        "console_bucket_name": lambda v: matches(BUCKET, v) and v != binding["state_bucket"],
        "keycloak_image_digest": lambda v: matches(r"[A-Za-z0-9][A-Za-z0-9._:/-]*@sha256:[a-f0-9]{64}", v),
        "bootstrap_admin_secret_arn": lambda v: matches(
            rf"arn:aws:secretsmanager:{REGION}:{account}:secret:[A-Za-z0-9/_+=.@-]+", v),
        "alarm_topic_arn": lambda v: matches(rf"arn:aws:sns:{REGION}:{account}:[A-Za-z0-9_.-]+", v),
        "test_console_release_sha256": lambda v: matches(r"[a-f0-9]{64}", v),
        "connections_ttl_attribute": lambda v: matches(r"[A-Za-z][A-Za-z0-9_]{0,63}", v),
    }
    structured = {
        "availability_zones": lambda v: (isinstance(v, list) and len(v) == 2
                                         and all(matches(rf"{REGION}[a-z]", az) for az in v)
                                         and v[0] != v[1]),
        "enable_test_live_trace": lambda v: isinstance(v, bool),
        "test_history_cursor": lambda v: fields(v, {
            "key_id": text,
            "key_b64": lambda key: text(key) and len(base64.b64decode(key, validate=True)) >= 32,
        }),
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
        validators[f"{backend}_truststore_uri"] = lambda v: matches(rf"s3://{BUCKET}/[^\s?#]+", v)
        validators[f"{backend}_truststore_version"] = object_version
        validators[f"{backend}_backend_lambda_invoke_arn"] = lambda v: matches(
            rf"arn:aws:apigateway:{REGION}:lambda:path/2015-03-31/functions/"
            rf"arn:aws:lambda:{REGION}:{account}:function:[A-Za-z0-9_-]+:[1-9][0-9]*/invocations", v)

    inputs = {}
    for field in sorted(SUPPLIED | OPTIONAL):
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
    if failures:
        raise PlanError("\n".join(failures))

    return inputs | {
        "environment": "test", "aws_region": REGION, "aws_account_id": binding["account"],
        "github_oidc_subject": SUBJECT, "create_oidc_provider": False,
        "existing_oidc_provider_arn": (
            f"arn:aws:iam::{binding['account']}:oidc-provider/token.actions.githubusercontent.com"
        ),
        "state_bucket_arn": f"arn:aws:s3:::{binding['state_bucket']}",
        "state_kms_key_arn": binding["state_kms"],
    }


def session_guard(binding):
    lock_arn = f"arn:aws:s3:::{binding['state_bucket']}/{STATE_KEY}.tflock"
    # The version-pinned managed session policy grants reviewed refresh and
    # backend reads. These additional explicit denials also constrain grants
    # made directly to the assumed-role session by a resource policy.
    return {
        "Version": "2012-10-17",
        "Statement": [
            {"Effect": "Deny", "Action": ["s3:PutObject*", "s3:DeleteObject*"],
             "NotResource": lock_arn},
            {"Effect": "Deny", "Action": "s3:*", "Resource": "*",
             "Condition": {"StringNotEquals": {"s3:ResourceAccount": binding["account"]}}},
            {"Effect": "Deny",
             "Action": ["sts:AssumeRole*", "iam:PassRole", "secretsmanager:GetSecretValue",
                        "secretsmanager:BatchGetSecretValue", "ssm:GetParameter*"],
             "Resource": "*"},
        ],
    }


def aws_json(env, stage, *args):
    result = subprocess.run(
        ["aws", "--region", REGION, "--no-cli-pager", "--output", "json", *args],
        env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        timeout=30, check=False,
    )
    if result.returncode:
        raise PlanError(f"{stage} request failed")
    try:
        return json.loads(result.stdout)
    except (ValueError, UnicodeError):
        raise PlanError(f"{stage} returned invalid metadata") from None


def verify_backend(env, binding):
    account, role = binding["account"], binding["role"].rsplit("/", 1)[1]
    expected_session = f"arn:aws:sts::{account}:assumed-role/{role}/{SESSION}"
    identity = aws_json(env, "Test identity", "sts", "get-caller-identity")
    if identity.get("Account") != account or identity.get("Arn") != expected_session:
        raise PlanError("unexpected AWS test role session")

    policy = aws_json(env, "Plan session policy", "iam", "get-policy", "--policy-arn", binding["policy"])
    if policy.get("Policy", {}).get("DefaultVersionId") != binding["policy_version"]:
        raise PlanError("plan session policy is not at the reviewed version")

    bucket = ("--bucket", binding["state_bucket"], "--expected-bucket-owner", account)
    region = aws_json(env, "State bucket ownership and region", "s3api", "get-bucket-location", *bucket)
    if region.get("LocationConstraint") != REGION:
        raise PlanError("unexpected test state bucket region")
    versioning = aws_json(env, "State bucket versioning", "s3api", "get-bucket-versioning", *bucket)
    if versioning.get("Status") != "Enabled":
        raise PlanError("test state bucket is not versioned")
    encryption = aws_json(env, "State bucket encryption", "s3api", "get-bucket-encryption", *bucket)
    rules = encryption.get("ServerSideEncryptionConfiguration", {}).get("Rules", [])
    expected = {"SSEAlgorithm": "aws:kms", "KMSMasterKeyID": binding["state_kms"]}
    if len(rules) != 1 or rules[0].get("ApplyServerSideEncryptionByDefault") != expected:
        raise PlanError("test state bucket encryption does not match the reviewed CMK")
    state = aws_json(env, "Existing test state", "s3api", "head-object", *bucket, "--key", STATE_KEY)
    if (state.get("DeleteMarker") or not object_version(state.get("VersionId"))
            or state.get("ServerSideEncryption") != "aws:kms"
            or state.get("SSEKMSKeyId") != binding["state_kms"]
            or not isinstance(state.get("ContentLength"), int) or state["ContentLength"] <= 0):
        raise PlanError("expected a nonempty, versioned test state object encrypted by the reviewed CMK")


def run_plan(environ, binding, inputs):
    aws_keys = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN")
    if not all(environ.get(key) for key in aws_keys):
        raise PlanError("missing temporary AWS session credentials")
    with TemporaryDirectory(prefix="terraform-test-plan-", dir=environ["RUNNER_TEMP"]) as directory:
        work = Path(directory)
        env = {key: environ[key] for key in ("PATH", *aws_keys)}
        env.update(
            HOME=directory, AWS_EC2_METADATA_DISABLED="true", AWS_IGNORE_CONFIGURED_ENDPOINT_URLS="true",
            AWS_REGION=REGION, TF_IN_AUTOMATION="true", TF_INPUT="false", TF_WORKSPACE="default",
            TF_DATA_DIR=str(work / "data"),
        )
        verify_backend(env, binding)

        # Copy only the checked-out HCL and dependency lock. Keep provider
        # caches, local backend data and any crash file in the private directory.
        source = Path("infra/terraform")
        stack = Path("envs/stack")
        for path in (*source.joinpath(stack).glob("*.tf"), *source.joinpath("modules").rglob("*.tf"),
                     source / stack / ".terraform.lock.hcl"):
            output = work / path.relative_to(source)
            output.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, output)

        def terraform(*args, timeout):
            with subprocess.Popen(
                ["terraform", *args], cwd=work / stack, env=env,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            ) as process:
                try:
                    return process.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    # Give Terraform a chance to release its own backend lock.
                    process.send_signal(signal.SIGINT)
                    try:
                        process.wait(timeout=15)
                    except subprocess.TimeoutExpired:
                        process.kill()
                    raise PlanError(f"test Terraform {args[0]} timed out") from None

        if terraform(
            "init", "-input=false", "-lockfile=readonly", "-no-color",
            f"-backend-config=bucket={binding['state_bucket']}",
            f"-backend-config=key={STATE_KEY}", f"-backend-config=region={REGION}",
            f"-backend-config=kms_key_id={binding['state_kms']}",
            f'-backend-config=allowed_account_ids=["{binding["account"]}"]',
            "-backend-config=encrypt=true", "-backend-config=use_lockfile=true",
            timeout=240,
        ):
            raise PlanError("test Terraform init failed")

        for name, value in inputs.items():
            # Primitive strings are literal. HCL parses structured TF_VARs as
            # expressions, so escape template openers inside their JSON strings.
            env[f"TF_VAR_{name}"] = value if isinstance(value, str) else (
                json.dumps(value, ensure_ascii=False, separators=(",", ":"))
                .replace("${", "$${").replace("%{", "%%{")
            )
        code = terraform(
            "plan", "-input=false", "-no-color", "-lock=true", "-lock-timeout=60s",
            "-detailed-exitcode", timeout=780,
        )
        if code not in (0, 2):
            raise PlanError("test Terraform plan failed")
        print("Test plan succeeded: changes proposed." if code == 2 else "Test plan succeeded: no changes.")


def main():
    try:
        (mode,) = sys.argv[1:]
        inputs = stack_inputs(os.environ, APPROVED)
        if mode == "bind":
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
                for name in ("role", "account", "policy"):
                    print(f"{name}={APPROVED[name]}", file=output)
                print("guard=" + json.dumps(session_guard(APPROVED), separators=(",", ":")), file=output)
        elif mode == "plan":
            run_plan(os.environ, APPROVED, inputs)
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
    sys.exit(main())
