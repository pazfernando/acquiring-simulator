#!/usr/bin/env python3
"""Shared test input and backend validators. Never log input values."""

import base64
import hashlib
import json
from math import isfinite
import os
import re
import subprocess
from tempfile import TemporaryFile

from test_aws_binding import BindingError, scope_digest, target_identity, test_identity
from test_terraform_root import guard_state, check_issuer_state, keycloak_image, ISSUER, SOURCE_DENY

REGION = "us-east-2"
SESSION = "terraform-test-plan"
MAX_STATE_BYTES = 16 * 1024 * 1024
STATE_LOCK_SUFFIX = ".tflock"
SESSION_SECONDS = 2700
JOB_MINUTES = 80
AWS_TIMEOUT = 30
INIT_TIMEOUT = 120
PLAN_TIMEOUT = 600
LOCK_CLEANUP_TIMEOUT = 20

BACKEND_VARIABLES = {
    "AWS_ACCOUNT_ID": "account",
    "AWS_ROLE_ARN": "role",
    "AWS_REGION": "region",
    "TF_STATE_BUCKET": "state_bucket",
    "TF_STATE_KEY": "state_key",
}
TEST_VARIABLES = frozenset(BACKEND_VARIABLES) | {"DNS_ZONE_ID", "BASE_DOMAIN"}

DOMAINS = ("console", "auth", "ws", "api", "acl", "processor")
AUDIENCES = ("console", "ws")
ARTIFACTS = ("console_api", "ws_authorizer", "ws_notifier")
BACKENDS = ("acl", "processor")
IDENTITY = {
    "console_audience": "acq-test-console",
    "ws_audience": "acq-test-observation",
    "demo_subject": "acq-test-console-demo",
}
DERIVED = {"console_bucket_name", "connections_ttl_attribute", *IDENTITY, *(f"{name}_fqdn" for name in DOMAINS)}
SUPPLIED = {
    "availability_zones", "dns_zone_id", "base_domain",
    "lambda_package",
    "keycloak_image_digest",
    *(f"{name}_certificate_arn" for name in DOMAINS),
    *(f"{name}_{suffix}" for name in BACKENDS for suffix in (
        "backend_lambda_invoke_arn",
    )),
}
OPTIONAL = {
    "legacy_state_bucket_names",
    "bootstrap_admin_secret_arn", "alarm_topic_arn",
    "enable_test_live_trace",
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
BUCKET = r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]"
FQDN = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+"


class PlanError(Exception):
    def __init__(self, message, *, operation=None):
        super().__init__(message)
        self.operation = operation


def same_value(left, right):
    """JSON equality without Python's True == 1 coercion."""
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(same_value(left[k], right[k]) for k in left)
    if isinstance(left, list):
        return len(left) == len(right) and all(map(same_value, left, right))
    return left == right


def input_name(field):
    if field == "enable_test_live_trace":
        return "ENABLE_LIVE_TRACE"
    return field.removeprefix("test_").upper()




def outside_scope(environ):
    return {name: scope_digest(environ[name]) for name in sorted(TEST_VARIABLES)}


def check_scope(environ):
    try:
        outside = strict_json(environ.get("OUTSIDE_SCOPE", ""))
    except (ValueError, RecursionError):
        raise PlanError("missing outside Environment scope evidence") from None
    if not isinstance(outside, dict) or outside.keys() != TEST_VARIABLES:
        raise PlanError("incomplete outside Environment scope evidence")
    for name, digest in outside.items():
        value = environ.get(name, "")
        shared_region = name == "AWS_REGION" and value == REGION
        if (not matches("[a-f0-9]{64}", digest)
                or (name in {"AWS_ACCOUNT_ID", "AWS_ROLE_ARN"} and environ.get("OUTSIDE_" + name) != digest)
                or (not shared_region and value and digest == scope_digest(value))):
            raise PlanError(f"cannot prove test Environment scope for {name}; remove fallback or supply distinct value")


def matches(pattern, value):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def valid_state_key(value):
    return (
        matches(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*", value)
        and not {".", ".."} & set(value.split("/"))
        and not value.endswith(STATE_LOCK_SUFFIX)
        and len((value + STATE_LOCK_SUFFIX).encode()) <= 1024
    )


def valid_bucket_separation(inputs, state_bucket, *, allow_missing_history=False):
    legacy = inputs.get("legacy_state_bucket_names")
    console = inputs.get("console_bucket_name")
    artifacts = inputs.get("release_artifact_bucket_name")
    if not (allow_missing_history and "legacy_state_bucket_names" not in inputs):
        if not isinstance(legacy, list) or not all(matches(BUCKET, bucket) for bucket in legacy):
            return False
    if not matches(BUCKET, console) or not matches(BUCKET, artifacts):
        return False
    publication = {console, artifacts}
    return (len(publication) == 2 and state_bucket not in publication
            and (legacy is None or not set(legacy) & (publication | {state_bucket})))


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
    try:
        test_identity(environ)
    except BindingError as exc:
        raise PlanError(str(exc)) from None
    return target_binding(environ)


def target_binding(environ):
    """Derivation only. Workflow entrypoints require backend_binding and check_scope."""
    binding = {field: environ.get(name, "") for name, field in BACKEND_VARIABLES.items()}
    try:
        target_identity(environ)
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


def fields(value, validators):
    return (isinstance(value, dict) and value.keys() == validators.keys()
            and all(check(value[key]) for key, check in validators.items()))


def live_trace_validators(account):
    return {
        "test_live_demo_context": lambda v: fields(v, {
            "acquirerRef": text, "merchantRef": text, "terminalRef": text, "currency": text,
        }),
    }


def valid_sha256_b64(value):
    return (matches(r"[A-Za-z0-9+/]{43}=", value)
            and base64.b64encode(base64.b64decode(value, validate=True)).decode() == value)


def package_valid(value):
    coordinate = {
        "bucket": lambda b: matches(BUCKET, b),
        "key": lambda k: matches(r"releases/test/[a-f0-9]{64}/lambda\.zip", k),
        "version": lambda v: object_version(v) and len(v.encode()) <= 1024,
        "sha256_b64": valid_sha256_b64,
    }
    ids = dict.fromkeys(("run", "artifact_id"), lambda v: matches("[1-9][0-9]{0,19}", v))
    return fields(value, coordinate) or fields(value, coordinate | ids)


def release_bucket(binding):
    return f"acq-sim-test-releases-{binding['account']}-{REGION}"


def backend_uri(account, name):
    return (f"arn:aws:apigateway:{REGION}:lambda:path/2015-03-31/functions/"
            f"arn:aws:lambda:{REGION}:{account}:function:acq-sim-test-{name}:test/invocations")


def console_bucket(binding):
    return f"acq-sim-test-console-{binding['account']}-{REGION}"


def derived_hosts(base):
    if not base:
        raise PlanError("missing BASE_DOMAIN")
    if (not matches(FQDN, base) or len(base) + len("processor.") > 253
            or base.split(".")[-1].isdigit() or "execute-api" in base):
        raise PlanError("invalid BASE_DOMAIN")
    return {f"{name}_fqdn": f"{name}.{base}" for name in DOMAINS}


def derived_inputs(environ, binding):
    values = derived_hosts(environ.get("BASE_DOMAIN", ""))
    values.update(IDENTITY, console_bucket_name=console_bucket(binding),
                  connections_ttl_attribute="expiresAt")
    return values


def stack_inputs(environ, binding, *, discover_package=False, discover_network=False, product=False, history=None):
    failures = []
    if any(key.endswith(("_TRUSTSTORE_URI", "_TRUSTSTORE_VERSION")) for key in environ):
        raise PlanError("retired TEST truststore input")
    account = re.escape(binding["account"])
    validators = {
        "dns_zone_id": lambda v: matches(r"Z[A-Z0-9]{1,32}", v),
        "console_bucket_name": lambda v: matches(BUCKET, v) and v != binding["state_bucket"],
        "keycloak_image_digest": lambda v: v == keycloak_image(),
        "bootstrap_admin_secret_arn": lambda v: False,
        "alarm_topic_arn": lambda v: matches(rf"arn:aws:sns:{REGION}:{account}:[A-Za-z0-9_.-]+", v),
        "test_console_release_sha256": lambda v: matches(r"[a-f0-9]{64}", v),
        "connections_ttl_attribute": lambda v: matches(r"[A-Za-z][A-Za-z0-9_]{0,63}", v),
    }
    structured = {
        "lambda_package": package_valid,
        "legacy_state_bucket_names": lambda v: isinstance(v, list) and all(matches(BUCKET, b) for b in v),
        "availability_zones": lambda v: (isinstance(v, list) and len(v) == 2
                                         and all(matches(rf"{REGION}[a-z]", az) for az in v)
                                         and v[0] != v[1]),
        "enable_test_live_trace": lambda v: isinstance(v, bool),
        **live_trace_validators(binding["account"]),
    }
    for domain in DOMAINS:
        validators[f"{domain}_fqdn"] = lambda v: matches(FQDN, v)
        validators[f"{domain}_certificate_arn"] = (
            lambda v, region="us-east-1" if domain == "console" else REGION:
            matches(rf"arn:aws:acm:{region}:{account}:certificate/{UUID}", v)
        )
    validators["api_fqdn"] = lambda v: matches(FQDN, v) and "execute-api" not in v
    for backend in BACKENDS:
        validators[f"{backend}_backend_lambda_invoke_arn"] = lambda v: matches(
            rf"arn:aws:apigateway:{REGION}:lambda:path/2015-03-31/functions/"
            rf"arn:aws:lambda:{REGION}:{account}:function:[A-Za-z0-9_-]{{1,64}}:[1-9][0-9]*/invocations", v)

    inputs = derived_inputs(environ, binding)
    required = SUPPLIED - {"base_domain"}
    if product:
        if not isinstance(history, list):
            raise PlanError("invalid known exclusions")
        inputs["legacy_state_bucket_names"] = history
        for backend in BACKENDS:
            field = f"{backend}_backend_lambda_invoke_arn"
            required.remove(field)
            inputs[field] = backend_uri(account, backend)
    if discover_network:
        network = {"availability_zones", *(f"{domain}_certificate_arn" for domain in DOMAINS)}
        if any(environ.get(input_name(field)) for field in network):
            raise PlanError("manual test network bindings forbidden")
        required -= network
        inputs["base_domain"] = environ["BASE_DOMAIN"]
    if discover_package:
        required.remove("lambda_package")
        inputs["release_artifact_bucket_name"] = release_bucket(binding)
    selected = required | OPTIONAL
    if product:
        selected.remove("legacy_state_bucket_names")  # Internal exclusions only, not an assertion of completeness.
    for field in sorted(selected):
        raw = environ.get(input_name(field), "")
        if raw:
            validator = structured.get(field) or validators.get(field, text)
            parse_input(field, raw, validator, inputs, failures, structured=field in structured)
        elif field in required:
            failures.append(f"missing {input_name(field)}")

    if package := inputs.pop("lambda_package", None):
        inputs["release_artifact_bucket_name"] = package["bucket"]
        for name in ARTIFACTS:
            inputs[f"{name}_artifact"] = {k: package[k] for k in ("bucket", "key", "version", "sha256_b64")}
    for backend in BACKENDS:
        if arn := inputs.get(f"{backend}_backend_lambda_invoke_arn"):
            inputs[f"{backend}_backend_lambda_name"] = arn.split(":")[-2]
    domains = [inputs[f"{domain}_fqdn"] for domain in DOMAINS if f"{domain}_fqdn" in inputs]
    if len({inputs.get(f"{domain}_certificate_arn") for domain in DOMAINS if domain != "console"}) > 1:
        failures.append("test requires one regional wildcard certificate")
    if len(set(domains)) != len(domains):
        failures.append("test FQDNs must be distinct")
    if (inputs.get("acl_backend_lambda_name")
            and inputs["acl_backend_lambda_name"] == inputs.get("processor_backend_lambda_name")):
        failures.append("test Lambda backend names must be distinct")
    if inputs.get("ws_audience") and inputs["ws_audience"] == inputs.get("console_audience"):
        failures.append("test observation and console audiences must be distinct")
    if inputs.get("enable_test_live_trace") and "test_live_demo_context" not in inputs:
        failures.append(f"live trace requires {input_name('test_live_demo_context')}")
    if not valid_bucket_separation(inputs, binding["state_bucket"], allow_missing_history=True):
        failures.append("fresh state, historical state and application bucket bindings must be separate")
    if failures:
        raise PlanError("\n".join(failures))
    return inputs | {
        "environment": "test", "aws_region": binding["region"], "aws_account_id": binding["account"],
        "state_bucket_arn": f"arn:aws:s3:::{binding['state_bucket']}",
        "state_key": binding["state_key"],
    }


# Only fixed labels may reach the workflow annotation, never command arguments.
READBACK_LABELS = {
    tuple(label.split()): label for label in (
        "acm describe-certificate", "acm list-certificates",
        "ec2 describe-availability-zones", "lambda get-function-configuration",
        "route53 get-hosted-zone", "route53 list-resource-record-sets",
        "s3api get-bucket-encryption",
        "s3api get-bucket-lifecycle-configuration", "s3api get-bucket-location",
        "s3api get-bucket-ownership-controls",
        "s3api get-bucket-policy", "s3api get-bucket-policy-status",
        "s3api get-bucket-versioning", "s3api get-object", "s3api get-public-access-block",
        "s3api head-object", "s3api list-object-versions", "s3api put-object",
        "kms describe-key", "kms get-key-policy", "kms list-grants", "iam get-role-policy",
        "sts get-caller-identity", "kms get-public-key",
    )
}


POLICY_STATUS = ("s3api", "get-bucket-policy-status")
ISSUER_SOURCE_READ = ("iam", "get-role-policy", "--role-name", "acq-sim-test-issuer",
                      "--policy-name", "test-issuer-source")


class MissingIssuerSource(PlanError):
    """A service-confirmed missing inline policy, never an authorization failure."""


class MissingBucket(PlanError):
    """Only an exact location miss is eligible for fresh storage planning."""


def missing_bucket(result):
    return result.returncode == 254 and result.stdout == b"" and isinstance(result.stderr, bytes) and re.fullmatch(
        rb"(?:\r?\n)?(?:aws: \[ERROR\]: )?An error occurred \(NoSuchBucket\) when calling "
        rb"the GetBucketLocation operation: The specified bucket does not exist(?:\r?\n)?", result.stderr)


def absent_lifecycle(result, args):
    if (len(args) not in (6, 8) or args[2] != "--bucket" or args[4] != "--expected-bucket-owner"
            or not matches("[0-9]{12}", args[5]) or (len(args) == 8 and args[6] != "--region")
            or (len(args) == 6 and args[3] != release_bucket({"account": args[5]}))):
        return False
    return result.returncode == 254 and result.stdout == b"" and isinstance(result.stderr, bytes) and re.fullmatch(
        rb"(?:\r?\n)?(?:aws: \[ERROR\]: )?An error occurred \(NoSuchLifecycleConfiguration\) when calling "
        rb"the GetBucketLifecycleConfiguration operation: The lifecycle configuration does not exist(?:\r?\n)?",
        result.stderr)


class NoBucketPolicy(PlanError):
    """Exact policy-status absence, distinct from a failed or denied read."""


def check_policy_result(result, stage, operation=None):
    if not result.returncode and not result.stderr:
        return
    # CLI v2 service errors: one record, with or without the newer prefix.
    # Only the complete known absence message can establish a missing policy.
    if result.returncode == 254 and result.stdout == b"":
        record = re.fullmatch(
            rb"(?:\r?\n)?(?:aws: \[ERROR\]: )?An error occurred \((NoSuchBucketPolicy|AccessDenied)\) "
            rb"when calling the GetBucketPolicyStatus operation: ([!-~][ -~]{0,1023})(?:\r?\n)?",
            result.stderr or b"",
        )
        if record:
            if record[1] == b"AccessDenied":
                raise PlanError(f"{stage} request failed (AccessDenied)", operation=operation)
            if record[1] == b"NoSuchBucketPolicy" and record[2] == b"The bucket policy does not exist":
                raise NoBucketPolicy(f"{stage} reported no bucket policy", operation=operation)
    raise PlanError(f"{stage} request failed", operation=operation)


def aws_json(env, stage, *args, pass_fds=(), timeout=AWS_TIMEOUT):
    issuer_source = args == ISSUER_SOURCE_READ
    lambda_lookup = args[:2] in (("lambda", "get-policy"), ("lambda", "get-function-configuration"))
    policy = args[:2] == POLICY_STATUS
    versioning = args[:2] == ("s3api", "get-bucket-versioning")
    location = args[:2] == ("s3api", "get-bucket-location")
    lifecycle = args[:2] == ("s3api", "get-bucket-lifecycle-configuration")
    readback = stage == "Test provisioning readback"
    operation = READBACK_LABELS.get(args[:2]) if readback else None
    if readback:
        stage = f"{stage} ({operation or 'unknown operation'})"
    try:
        result = subprocess.run(
            ["aws", *([] if "--region" in args else ["--region", REGION]), "--output", "json", *args],
            env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE if (lambda_lookup or policy or versioning or lifecycle or location
                                       or issuer_source) else subprocess.DEVNULL,
            timeout=timeout, check=False, pass_fds=pass_fds,
        )
    except subprocess.TimeoutExpired:
        if not readback:
            raise
        raise PlanError(f"{stage} timed out", operation=operation) from None
    if issuer_source and result.returncode == 254 and result.stdout == b"" and re.fullmatch(
                rb"(?:\r?\n)?(?:aws: \[ERROR\]: )?An error occurred \(NoSuchEntity\) when calling "
                rb"the GetRolePolicy operation: [!-~][ -~]{0,1023}(?:\r?\n)?", result.stderr or b""):
        raise MissingIssuerSource("missing TEST issuer restriction")
    if lambda_lookup and result.returncode:
        result.check_returncode()  # Only exact service absence responses qualify.
    if policy:
        check_policy_result(result, stage, operation)
    if location and missing_bucket(result):
        raise MissingBucket("missing TEST bucket", operation=operation)
    if lifecycle and absent_lifecycle(result, args):
        from release_storage import NO_LIFECYCLE
        return NO_LIFECYCLE
    if result.returncode or ((versioning or lifecycle or location) and result.stderr):
        raise PlanError(f"{stage} request failed", operation=operation)
    if readback and not result.stdout.strip() and versioning:
        return {}
    if readback and not result.stdout.strip():
        raise PlanError(f"{stage} returned blank output", operation=operation)
    try:
        metadata = strict_json(result.stdout)
    except RecursionError:
        if not readback:
            raise
        raise PlanError(f"{stage} returned invalid JSON", operation=operation) from None
    except (ValueError, UnicodeError):
        reason = "invalid JSON" if readback else "invalid metadata"
        raise PlanError(f"{stage} returned {reason}", operation=operation) from None
    if not isinstance(metadata, dict):
        reason = "non-object JSON" if readback else "invalid metadata"
        raise PlanError(f"{stage} returned {reason}", operation=operation)
    return metadata


def state_object_args(binding):
    return ("--bucket", binding["state_bucket"], "--expected-bucket-owner", binding["account"],
            "--region", binding["backend_region"], "--key", binding["state_key"])


def is_sse_s3(metadata):
    return (isinstance(metadata, dict) and metadata.get("ServerSideEncryption") == "AES256"
            and metadata.get("BucketKeyEnabled", False) is False
            and not metadata.keys() & {"SSEKMSKeyId", "SSEKMSEncryptionContext",
                                       "SSECustomerAlgorithm", "SSECustomerKeyMD5"})


def bucket_region(read, bucket_args, error):
    location = read("s3api", "get-bucket-location", *bucket_args)
    if not isinstance(location, dict) or "LocationConstraint" not in location:
        raise error("missing bucket region")
    value = location["LocationConstraint"]
    region = "us-east-1" if value is None else "eu-west-1" if value == "EU" else value
    if not matches(r"(?:us|eu|ap|ca|af|me|sa|il|mx)-(?:central|north|south|east|west|northeast|southeast|southwest)-[1-9]", region):
        raise error("invalid bucket region")
    return region


def backend_args(read, binding):
    args = ("--bucket", binding["state_bucket"], "--expected-bucket-owner", binding["account"])
    region = bucket_region(read, args, PlanError)
    if binding.setdefault("backend_region", region) != region:
        raise PlanError("backend region changed")
    return (*args, "--region", region)


def sse_s3_default(encryption):
    if not isinstance(encryption, dict) or encryption.keys() != {"ServerSideEncryptionConfiguration"}:
        return False
    configuration = encryption["ServerSideEncryptionConfiguration"]
    if not isinstance(configuration, dict) or configuration.keys() != {"Rules"}:
        return False
    rules = configuration["Rules"]
    if not isinstance(rules, list) or len(rules) != 1 or not isinstance(rules[0], dict):
        return False
    rule = rules[0]
    # The bucket preference is independent of the default algorithm. Object receipts are stricter.
    return (rule.keys() <= {"ApplyServerSideEncryptionByDefault", "BucketKeyEnabled", "BlockedEncryptionTypes"}
            and rule.get("ApplyServerSideEncryptionByDefault") == {"SSEAlgorithm": "AES256"}
            and type(rule.get("BucketKeyEnabled", False)) is bool
            and ("BlockedEncryptionTypes" not in rule or rule["BlockedEncryptionTypes"] in (
                {"EncryptionType": ["SSE-C"]}, {"EncryptionType": ["NONE"]})))


def verify_bucket(read, bucket_args, region, error, *, backend=False, located=False):
    if not located and bucket_region(read, bucket_args, error) != region:
        raise error("unexpected test bucket region")
    if not backend and read("s3api", "get-bucket-versioning", *bucket_args).get("Status") != "Enabled":
        raise error("test bucket requires enabled versioning for exact asset identity; "
                    "the external state exception does not apply")
    encryption = read("s3api", "get-bucket-encryption", *bucket_args)
    if not sse_s3_default(encryption):
        role = "backend" if backend else "release"
        raise error(f"test {role} bucket requires a single valid SSE-S3 (AES256) default")


def current_matches(metadata, identity):
    if metadata.get("DeleteMarker") or not is_sse_s3(metadata):
        return False
    if isinstance(identity, dict):
        return (metadata.get("VersionId", "null") == "null"
                and matches(r'"[a-zA-Z0-9._-]+"', identity["etag"])
                and metadata.get("ETag") == identity["etag"]
                and ("modified" not in identity or metadata.get("LastModified") == identity["modified"])
                and type(identity["size"]) is int and identity["size"] > 0
                and type(metadata.get("ContentLength")) is int and metadata["ContentLength"] == identity["size"])
    return object_version(identity) and metadata.get("VersionId") == identity


def object_selector(identity):
    if isinstance(identity, dict):
        return "--if-match", identity["etag"]
    return "--version-id", identity


def verify_current_state(env, binding):
    state = aws_json(env, "Existing test state", "s3api", "head-object", *state_object_args(binding))
    if (not current_matches(state, binding["state_version"])
            or type(state.get("ContentLength")) is not int
            or not 0 < state["ContentLength"] <= MAX_STATE_BYTES):
        raise PlanError("current test state does not match the listed version, encryption or size bounds")
    return state["ContentLength"]


ORIGIN = "random_password.origin_verify"


def fingerprint(payload):
    return hashlib.sha256(json.dumps(payload, sort_keys=True, allow_nan=False).encode()).hexdigest()


def initial_outputs(outputs, base):
    """Only public URLs derived without managed resources can predate installation."""
    if not isinstance(outputs, dict):
        return False
    if not outputs:
        return True
    if not base:
        return False
    hosts = derived_hosts(base)
    urls = {"console_url": "https://" + hosts["console_fqdn"],
            "issuer_url": "https://" + hosts["auth_fqdn"] + "/realms/acq-test",
            "ws_url": "wss://" + hosts["ws_fqdn"],
            "acl_api_url": "https://" + hosts["acl_fqdn"],
            "processor_api_url": "https://" + hosts["processor_fqdn"]}
    return all(name in urls and isinstance(output, dict) and output.get("value") == urls[name]
               and output.get("type", "string") == "string" and output.get("sensitive", False) is False
               for name, output in outputs.items())


def initial_inventory(resources):
    """Return only identities, never the origin credential or raw attributes."""
    inventory = {}
    for row in resources:
        if row["mode"] == "data":
            if (row["type"] not in ("aws_region", "aws_iam_policy_document")
                    or row.get("provider") != 'provider["registry.terraform.io/hashicorp/aws"]'
                    or not matches(r"\w+", row.get("name"))
                    or not all(isinstance(i["attributes"], dict) and i["attributes"]
                               and not i.keys() & {"deposed", "status"} for i in row["instances"])):
                return None
            continue
        if (inventory or row["mode"] != "managed" or "module" in row or row["type"] != "random_password"
                or row["name"] != "origin_verify" or len(row["instances"]) != 1
                or row.get("provider") != 'provider["registry.terraform.io/hashicorp/random"]'):
            return None
        instance = row["instances"][0]
        attrs = instance["attributes"]
        secret = attrs.get("result")
        if (instance.keys() & {"index_key", "deposed", "status"} or attrs.get("id") != "none"
                or attrs.get("length") != 48 or attrs.get("special") is not False
                or not matches("[A-Za-z0-9]{48}", secret)
                or any(not same_value(attrs.get(key, 8), 8) or sum(map(check, secret)) < 8
                       for key, check in (("min_upper", str.isupper), ("min_lower", str.islower),
                                          ("min_numeric", str.isdigit)))):
            return None
        inventory[ORIGIN] = fingerprint(attrs)
    return inventory


def read_state(env, binding, work):
    size = verify_current_state(env, binding)
    # Linux runner: an anonymous file means there is no state pathname to
    # recover even if the verifier is killed.
    identity = binding["state_version"]
    with TemporaryFile(dir=work) as state:
        fd = state.fileno()
        metadata = aws_json(
            env, "Test state read", "s3api", "get-object", *state_object_args(binding),
            *object_selector(identity), "--range", f"bytes=0-{size - 1}",
            f"/proc/self/fd/{fd}", pass_fds=(fd,),
        )
        if (not current_matches(metadata, identity)
                or metadata.get("ContentRange") != f"bytes 0-{size - 1}/{size}"
                or metadata.get("ContentLength") != size
                or os.fstat(fd).st_size != size):
            raise PlanError("test state read did not match the requested object")
        try:
            raw = state.read(size)
            snapshot = strict_json(raw)
        except (ValueError, RecursionError):
            raise PlanError("test state is not valid JSON") from None
        if (not isinstance(snapshot, dict) or not same_value(snapshot.get("version"), 4)
                or not matches(UUID, snapshot.get("lineage"))
                or type(snapshot.get("serial")) is not int or snapshot["serial"] < 0
                or not isinstance(snapshot.get("resources"), list)):
            raise PlanError("invalid test state structure or lineage")
        from release_storage import state as storage_state
        inspecting = bool(binding.get("product") and not binding.get("release_outputs"))
        storage = storage_state(snapshot, binding, partial=inspecting) if inspecting or binding.get("release_outputs") else {}
        journal = guard_state(snapshot, binding["role"], PlanError, binding["state_bucket"], partial=inspecting)
        if isinstance(identity, dict):
            identity = identity | {"sha256": hashlib.sha256(raw).hexdigest()}
        result = {"version": identity, "lineage": snapshot["lineage"], "serial": snapshot["serial"]} | storage
        if inspecting:
            if not journal and initial_outputs(snapshot.get("outputs"), binding.get("base_domain", env.get("BASE_DOMAIN"))):
                result["initial_inventory"] = initial_inventory(snapshot["resources"])
            result["journal"] = journal
            result["functions"] = stack_functions(snapshot, binding["account"], partial=True)
            result["console"] = any(r.get("module") == "module.console" and r["type"] == "aws_s3_bucket"
                                    and r["instances"] for r in snapshot["resources"])
        retained = (binding.get("state") or {}).get("initial_inventory")
        if binding.get("release_outputs") and retained:
            passwords = [r for r in snapshot["resources"] if r["type"] == "random_password"]
            if initial_inventory(passwords) != retained:
                raise PlanError("changed TEST origin password")
        prior = binding.get("prior_outputs", False) and not binding.get("release_outputs")
        if binding.get("product") or binding.get("release_outputs") or prior:
            issuer = check_issuer_state(snapshot, binding["account"], PlanError)
            if not binding.get("release_outputs"):
                result["issuer"] = issuer
        if prior or binding.get("release_outputs"):
            if binding.get("release_outputs"):
                # Keep the exact checked identities in the private state digest across sessions.
                result["certificates"] = {key: snapshot["outputs"][key]["value"]
                                          for key in ("test_certificate_arn", "viewer_certificate_arn")
                                          if key in snapshot["outputs"]}
            if binding.get("certificate_inputs"):
                from test_preview import existing, ready_certificates
                ready_certificates(lambda *args: aws_json(env, "TEST certificate readback", *args),
                                   binding["certificate_inputs"], snapshot["outputs"], existing(snapshot, binding)["certs"])
            if prior != (SOURCE_DENY not in issuer):
                raise PlanError("unexpected TEST issuer source restriction inventory")
            resources = release_outputs(snapshot, binding, writer_base=env.get("BASE_DOMAIN"), prior=prior)
            result["functions"] = stack_functions(snapshot, binding["account"])
            from installation import verify_issuer_key, verify_prior_issuer
            verify = verify_prior_issuer if prior else verify_issuer_key
            arn = issuer.get(ISSUER)
            public = verify(lambda *args: aws_json(env, "TEST issuer readback", *args), binding["account"], arn)
            if prior and arn is None:
                return result | {"resources": resources}
            return result | {"resources": resources, "issuer_public_sha256": public, "issuer_key_arn": arn}
        if binding.get("discover_network"):
            from test_preview import existing
            return result | existing(snapshot, binding)
        return result


def stack_functions(snapshot, account, *, partial=False):
    from verify_test_release import RELEASE_FUNCTION_NAMES, RELEASE_FUNCTIONS, require
    from package_candidate import handlers, ROOT
    from test_terraform_root import INACTIVE_B64
    result = {}
    for row in snapshot["resources"]:
        if row["mode"] != "managed" or row["type"] != "aws_lambda_function":
            continue
        if partial and row["instances"] == []:
            continue
        address = f'{row["module"]}.aws_lambda_function.{row["name"]}'
        instance, = row["instances"]
        require(address in RELEASE_FUNCTION_NAMES and
                "index_key" not in instance, "foreign TEST function")
        name = RELEASE_FUNCTION_NAMES[address]
        require(name not in result, "duplicate TEST function")
        v = instance["attributes"]
        arn = f"arn:aws:lambda:{REGION}:{account}:function:{name}"
        require(v["arn"] == arn and v["id"] == v["function_name"] == name and v["runtime"] == "java25"
                and v["architectures"] == ["arm64"] and v["filename"] == "./inactive.zip"
                and v["source_code_hash"] == INACTIVE_B64 and not v.get("layers")
                and v["handler"] == handlers(ROOT)[RELEASE_FUNCTIONS[address]]
                and v["role"] == f"arn:aws:iam::{account}:role/{name}", "unowned TEST function")
        environment, = v["environment"]
        result[name] = dict(FunctionArn=arn, FunctionName=name, Handler=v["handler"], Runtime="java25",
                            Role=v["role"], Architectures=["arm64"], MemorySize=v["memory_size"],
                            Timeout=v["timeout"], Environment=dict(Variables=environment["variables"]))
    require(partial or result.keys() == set(RELEASE_FUNCTION_NAMES.values()), "missing TEST functions")
    return result


def release_outputs(snapshot, binding, *, writer_base=None, prior=False):
    """Validate non-sensitive outputs against the same version's managed instances."""
    # Provisioning binds the base before sanitizing env; the writer retains the protected setting.
    base = binding.get("base_domain", writer_base)
    if writer_base is not None and writer_base != base:
        raise PlanError("conflicting TEST base domain")
    hosts = derived_hosts(base)

    def public_string(key):
        # Raw v4 state omits false. Do not apply this to CLI output JSON.
        output = snapshot["outputs"][key]
        if (not isinstance(output, dict) or set(output) - {"type", "value", "sensitive"}
                or output.get("type") != "string" or not isinstance(output.get("value"), str)
                or output.get("sensitive", False) is not False):
            raise PlanError("invalid TEST resource output")
        return output["value"]

    def managed(module, kind, name, *, indexed=False):
        resources = [r for r in snapshot["resources"] if r["mode"] == "managed"
                     and r.get("module") == "module." + module and r["type"] == kind and r["name"] == name]
        if len(resources) != 1 or len(resources[0]["instances"]) != 1:
            raise PlanError("missing or ambiguous TEST resource")
        instance = resources[0]["instances"][0]
        if (type(instance.get("index_key")) is not int or instance["index_key"] != 0
                if indexed else "index_key" in instance):
            raise PlanError("unexpected TEST instance")
        return instance["attributes"]

    # Check the whole REST inventory, including rows outside the expected modules.
    routes = {"rest_api": "this", "resource": "proxy", "method": "proxy_any",
              "integration": "proxy", "stage": "this", "deployment": "this",
              "base_path_mapping": "this", "domain_name": "this"}
    for row in snapshot["resources"]:
        if row["mode"] != "managed" or not row["type"].startswith("aws_api_gateway_"):
            continue
        kind = row["type"].removeprefix("aws_api_gateway_")
        if kind == "authorizer":
            raise PlanError("unexpected TEST authorizer")
        if kind not in routes:
            continue
        if (row["name"] == "version" and kind in {"resource", "method", "integration"}
                and (row.get("module") == "module.mtls_acl" or
                     row.get("module") == "module.mtls_processor" and row["instances"] == [])):
            continue
        if row.get("module") not in {"module.mtls_acl", "module.mtls_processor"} or row["name"] != routes[kind]:
            raise PlanError("unexpected TEST REST route")
    result = {}
    for key, module, kind, name, pattern in (
        ("acl_api_id", "mtls_acl", "aws_api_gateway_rest_api", "this", "[a-z0-9]{10}"),
        ("processor_api_id", "mtls_processor", "aws_api_gateway_rest_api", "this", "[a-z0-9]{10}"),
        ("console_distribution_id", "console", "aws_cloudfront_distribution", "console", "E[A-Z0-9]{8,19}"),
        ("console_bucket_name", "console", "aws_s3_bucket", "console", re.escape(console_bucket(binding))),
    ):
        primary = managed(module, kind, name)
        value = public_string(key)
        if not matches(pattern, value) or primary["id"] != value:
            raise PlanError("invalid TEST resource output")
        if kind == "aws_api_gateway_rest_api":
            backend = module.removeprefix("mtls_")
            stage = managed(module, "aws_api_gateway_stage", "this")
            deployment = managed(module, "aws_api_gateway_deployment", "this")
            mapping = managed(module, "aws_api_gateway_base_path_mapping", "this")
            domain = managed(module, "aws_api_gateway_domain_name", "this")
            host = hosts[backend + "_fqdn"]
            if domain.get("domain_name") != host or mapping.get("domain_name") != host:
                raise PlanError("unexpected TEST REST domain")
            if (stage.get("stage_name") != "v1" or stage.get("rest_api_id") != value
                    or deployment.get("rest_api_id") != value or not deployment.get("id")
                    or stage.get("deployment_id") != deployment["id"] or stage.get("canary_settings")
                    or mapping.get("api_id") != value or mapping.get("stage_name") != "v1"
                    or mapping.get("base_path") not in (None, "")):
                raise PlanError("unexpected TEST REST stage")
            role = f"arn:aws:iam::{binding['account']}:role/acq-sim-test-{backend}"
            producer = "issuer" if backend == "acl" else "network"
            if (managed(module, "aws_iam_role", "backend")["arn"] != role
                    or managed(module, "aws_iam_role", "producer")["arn"] !=
                    f"arn:aws:iam::{binding['account']}:role/acq-sim-test-{producer}"
                    or public_string(backend+"_role_arn") != role
                    or (primary.get("binary_media_types") or []) != (
                        ["application/octet-stream"] if backend == "processor" else [])):
                raise PlanError("unexpected TEST service role or body encoding")
            if backend == "acl":
                route = managed(module, "aws_api_gateway_resource", "version", indexed=True)
                get = managed(module, "aws_api_gateway_method", "version", indexed=True)
                target = managed(module, "aws_api_gateway_integration", "version", indexed=True)
                arn = f"arn:aws:execute-api:{REGION}:{binding['account']}:{value}/v1/GET/version"
                if (public_string("version_read_arn") != arn
                        or any(item["rest_api_id"] != value for item in (route, get, target))
                        or route["path_part"] != "version" or route.get("path") != "/version"
                        or route["parent_id"] != primary["root_resource_id"]
                        or not matches("[a-z0-9]+", route["id"]) or route["id"] == primary["root_resource_id"]
                        or get["authorization"] != "AWS_IAM" or get.get("authorizer_id") not in (None, "")
                        or get.get("request_parameters") or target["type"] != "AWS_PROXY"
                        or target["integration_http_method"] != "POST"
                        or target["uri"] != backend_uri(binding["account"], backend)
                        or any(item["resource_id"] != route["id"] or item["http_method"] != "GET"
                               for item in (get, target))):
                    raise PlanError("unexpected protected version route")
            proxy = managed(module, "aws_api_gateway_resource", "proxy")
            method = managed(module, "aws_api_gateway_method", "proxy_any")
            attributes = managed(module, "aws_api_gateway_integration", "proxy")
            if (primary["name"] != f"acq-sim-test-{backend}-mtls"
                    or primary["disable_execute_api_endpoint"] is not True
                    or any(item["rest_api_id"] != value for item in (proxy, method, attributes))
                    or not all(matches("[a-z0-9]+", item) for item in (primary["root_resource_id"], proxy["id"]))
                    or proxy["parent_id"] != primary["root_resource_id"] or proxy["id"] == proxy["parent_id"]
                    or proxy["path_part"] != "{proxy+}" or proxy.get("path") != "/{proxy+}"
                    or method["resource_id"] != proxy["id"]
                    or method["http_method"] != "POST" or method["authorization"] != "AWS_IAM"
                    or (backend == "acl" and proxy["id"] == route["id"])
                    or method.get("authorizer_id") not in (None, "") or method.get("request_parameters")
                    or attributes["resource_id"] != proxy["id"] or attributes["http_method"] != "POST"
                    or attributes["integration_http_method"] != "POST" or attributes["type"] != "AWS_PROXY"
                    or attributes["uri"] != backend_uri(binding["account"], backend)):
                raise PlanError("unexpected TEST integration")
        # The derived bucket embeds the masked account. Bind it, never export it.
        if key != "console_bucket_name":
            result[key] = value
    keys = [r for r in snapshot["resources"] if r["mode"] == "managed" and r["type"] == "aws_kms_key"]
    if result["acl_api_id"] == result["processor_api_id"]:
        raise PlanError("ambiguous TEST API outputs")
    if prior and "issuer_key_sha256" not in snapshot["outputs"]:
        # A partial apply can persist the key before writing its derived output.
        # guard_state and check_issuer_state already verified any managed key.
        return result
    if len(keys) != 1 or keys[0].get("module") or keys[0]["name"] != "issuer":
        raise PlanError("unexpected TEST signing inventory")
    instance, = keys[0]["instances"]
    key = instance["attributes"]
    arn = key["arn"]
    if ("index_key" in instance or key["key_usage"] != "SIGN_VERIFY"
            or key["customer_master_key_spec"] != "ECC_NIST_EDWARDS25519" or key["is_enabled"] is not True
            or key["multi_region"] is not False or not matches(f"arn:aws:kms:{REGION}:{binding['account']}:key/{UUID}", arn)
            or public_string("issuer_key_sha256") != hashlib.sha256(arn.encode()).hexdigest()):
        raise PlanError("unverified TEST signing resource")
    result["issuer_key_sha256"] = public_string("issuer_key_sha256")
    return result


def interrupted(signum, frame):
    raise KeyboardInterrupt


if __name__ == "__main__":
    import sys
    from test_aws_binding import publish_outside_scope

    if sys.argv[1:] != ["scope"]:
        sys.exit("expected scope")
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        publish_outside_scope(os.environ, output)
        print("outside_scope=" + json.dumps(outside_scope(os.environ)), file=output)
