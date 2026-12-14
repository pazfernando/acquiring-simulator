"""Materialize only the test stack. Keep deployment trust and state storage external."""
from pathlib import Path
import re
import shutil
import sys

SOURCE = Path(__file__).resolve().parents[1] / "infra/terraform"
DEPLOY_TYPES = {"aws_iam_role", "aws_iam_policy", "aws_iam_role_policy_attachment"}
OIDC_TYPE = "aws_iam_openid_connect_provider"
# Empty until publisher, region, architecture and exact version are verified.
TEST_EXTENSION_ARN = None


def materialize(destination, *, omit_recovery_input=False, diagnostic=False):
    root = destination / "envs/stack"
    root.mkdir(parents=True)
    source = SOURCE / root.relative_to(destination)
    for path in (*source.glob("*.tf"), source / ".terraform.lock.hcl"):
        if diagnostic and path.name not in {"backend.tf", "versions.tf", "cursor.tf", ".terraform.lock.hcl"}:
            continue
        shutil.copyfile(path, root / path.name)
    modules = destination / "modules"
    for path in (SOURCE / "modules").glob("*/*.tf"):
        if diagnostic and path.parent.name not in {"network", "data"}:
            continue
        if path.parent.name == "identity" and path.name not in {"runtime.tf", "variables.tf"}:
            continue
        target = modules / path.relative_to(SOURCE / "modules")
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, target)
    if diagnostic:
        for path in (SOURCE / "test-diagnostic").glob("*.tftpl"):
            shutil.copyfile(path, root / path.with_suffix(".tf").name)
        versions = root / "versions.tf"
        primary, _, alias = versions.read_text().partition("# CloudFront viewer certificates")
        if alias.count('provider "aws"') != 1 or 'alias  = "us_east_1"' not in alias:
            raise ValueError("unexpected diagnostic providers")
        versions.write_text(primary.rstrip() + "\n")
        return root
    shutil.copyfile(SOURCE / "modules/identity/test/outputs.tftpl",
                    modules / "identity/outputs.tf")
    # Only the private test copy changes region. Never rewrite the bootstrap
    # configuration or the external deployment policy.
    path = root / "variables.tf"
    text = path.read_text()
    if "us-east-2" not in text:
        raise ValueError("unexpected shared region constraints")
    path.write_text(text.replace("us-east-2", "us-east-1"))
    # Never transpose another region's publisher. An empty allowlist denies
    # every extension until an independently verified regional pin is supplied.
    api = modules / "api/variables.tf"
    text, count = re.subn(r'^      can\(regex\("\^arn:aws:lambda:us-east-2:.*extension_arn\)\) &&$',
                          f'      var.test_acl_identity.extension_arn == "{TEST_EXTENSION_ARN or ""}" &&\n'
                          '      length(var.test_acl_identity.extension_arn) > 0 &&', api.read_text(), flags=re.M)
    if count != 1:
        raise ValueError("unexpected extension validation")
    api.write_text(text)
    if omit_recovery_input:
        # The deployment policy that consumes this set is absent in test.
        # Remove its unused wiring rather than asserting an empty inventory.
        for path, pattern in (
            (root / "main.tf", r"^  legacy_state_bucket_names += var\.legacy_state_bucket_names\n"),
            *((directory / "variables.tf", r'^variable "legacy_state_bucket_names" \{.*?^\}\n')
              for directory in (root, modules / "identity")),
        ):
            text, count = re.subn(pattern, "", path.read_text(), flags=re.M | re.S)
            if count != 1 or "legacy_state_bucket_names" in text:
                raise ValueError("unexpected recovery input wiring")
            path.write_text(text)
    records = re.findall(r'^resource "aws_route53_record" "(\w+)" \{$', (root / "dns.tf").read_text(), re.M)
    if len(set(records)) != 7:
        raise ValueError("unexpected test DNS records")
    shutil.copyfile(SOURCE / "test-diagnostic/certificate.tftpl", root / "certificate.tf")
    main = root / "main.tf"
    variables = root / "variables.tf"
    text, names = main.read_text(), variables.read_text()
    for label in ("api", "auth", "console", "ws", "acl", "processor"):
        field = f"{label}_certificate_arn"
        if text.count("var." + field) != 1:
            raise ValueError("unexpected certificate wiring")
        text = text.replace("var." + field, "local.test_certificate_arn")
        names, count = re.subn(rf'^variable "{field}" \{{.*?^\}}\n', "", names, flags=re.M | re.S)
        if count != 1:
            raise ValueError("unexpected certificate declaration")
    text, count = re.subn(r'^  test_backend_version = .*?^  \) : null\n', "\n", text, flags=re.M | re.S)
    if count != 2:
        raise ValueError("unexpected numeric backend bindings")
    text, count = re.subn(r'^  versioned_test_backends = .*?^  \} : null\n', "", text, flags=re.M | re.S)
    if count != 1:
        raise ValueError("unexpected versioned backend block")
    main.write_text(text)
    variables.write_text(names)
    # Only the isolated TEST root points at product-managed aliases. The
    # writer grants invocation after publishing an immutable version. An
    # existing managed permission would plan a delete and must be refused.
    mtls = modules / "mtls/main.tf"
    body, count = re.subn(r'^resource "aws_lambda_permission" "backend" \{.*?^\}\n',
                          "", mtls.read_text(), flags=re.M | re.S)
    if count != 1:
        raise ValueError("unexpected backend permission ownership")
    mtls.write_text(body)
    (root / "product.tf").write_text(
        'output "acl_api_id" { value = module.mtls_acl.api_id }\n'
        'output "processor_api_id" { value = module.mtls_processor.api_id }\n'
    )
    (root / "test_override.tf").write_text(
        '# The private test module never constructs deployment trust.\n'
        'variable "github_oidc_subject" {\n'
        '  default = "unused-by-test"\n'
        '}\n' + "".join(f'\nresource "aws_route53_record" "{name}" {{\n  allow_overwrite = false\n}}\n'
                        for name in records)
    )
    return root


def deployment_identity(resource, role, values):
    kind = resource["type"]
    if kind == OIDC_TYPE or (
        (resource.get("module") or resource.get("module_address") or
         resource.get("address", "").rsplit(".", 2)[0]) == "module.identity"
        and (resource.get("name") == "deploy" or ".deploy" in resource.get("address", ""))
        and kind in DEPLOY_TYPES
    ):
        return True
    role_name = role.rsplit("/", 1)[-1].lower()
    targets = [values.get(key) for key in ("arn", "name", "role", "role_name", "id")]
    return kind.startswith("aws_iam_") and any(
        isinstance(value, str) and value.lower() in {role.lower(), role_name}
        for value in targets + (values.get("roles") or [])
    )


def guard_resource(resource, values, role, bucket, error):
    if resource["type"] == "aws_lambda_function":
        for environment in values.get("environment") or []:
            if "HISTORY_CURSOR_KEY_B64" in (environment.get("variables") or {}):
                raise error("legacy cursor material requires private reconciliation")
    if deployment_identity(resource, role, values):
        raise error("test cannot manage a deployment identity")
    if bucket and resource["type"].startswith("aws_s3"):
        arn = f"arn:aws:s3:::{bucket}"
        for field in ("bucket", "bucket_name", "bucket_arn", "id", "arn"):
            value = values.get(field)
            if isinstance(value, str) and value.split("/", 1)[0].split(",", 1)[0] in (bucket, arn):
                raise error("test cannot manage its state backend")


def guard_cursor(resources, account, error):
    """Only the root count[0] pair in cursor.tf may supply runtime references."""
    secret = "aws_secretsmanager_secret"
    version = secret + "_version"
    pair = {}
    references = []
    message = "incompatible cursor state requires private reconciliation"
    for resource in resources:
        kind = resource["type"]
        if kind == "random_password" and resource.get("name") == "cursor":
            raise error(message)
        if kind == "aws_lambda_function":
            for instance in resource["instances"]:
                for environment in instance["attributes"].get("environment") or []:
                    variables = environment.get("variables") or {}
                    if "HISTORY_CURSOR_SECRET_ARN" in variables or "HISTORY_CURSOR_KEY_ID" in variables:
                        references.append((variables.get("HISTORY_CURSOR_SECRET_ARN"),
                                           variables.get("HISTORY_CURSOR_KEY_ID")))
        if kind not in (secret, version) and resource.get("name") != "history_cursor":
            continue
        instances = resource.get("instances")
        if (kind not in (secret, version) or kind in pair or resource.get("module") is not None
                or resource.get("name") != "history_cursor" or resource["mode"] != "managed"
                or not isinstance(instances, list) or len(instances) != 1):
            raise error(message)
        index = instances[0].get("index_key")
        attrs = instances[0].get("attributes")
        if (type(index) is not int or index != 0 or not isinstance(attrs, dict)
                or any(attrs.get(k) is not None for k in ("secret_string", "secret_binary", "secret_string_wo"))):
            raise error(message)
        pair[kind] = attrs
    if not pair and not references:
        return
    metadata, current = pair.get(secret, {}), pair.get(version, {})
    name = "/acq-sim/test/history-cursor"
    arn, key = metadata.get("arn"), current.get("version_id")
    marker = current.get("secret_string_wo_version")
    if (metadata.get("name") != name or not isinstance(arn, str)
            or not re.fullmatch(rf"arn:aws:secretsmanager:us-east-1:{account}:secret:{name}-[A-Za-z0-9]{{6}}", arn)
            or metadata.get("id") != arn or current.get("secret_id") != arn or current.get("arn") != arn
            or not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9-]{32,64}", key)
            or current.get("id") != f"{arn}|{key}" or current.get("version_stages") != ["AWSCURRENT"]
            or type(marker) is not int or marker != 1 or any(ref != (arn, key) for ref in references)):
        raise error(message)


def guard_state(state, role, error, bucket=None):
    journal = []
    account = role.split(":")[4]
    guard_cursor(state["resources"], account, error)
    for resource in state["resources"]:
        if bucket and (resource["mode"] not in ("managed", "data")
                       or not isinstance(resource.get("instances"), list)):
            raise error("invalid test state resource")
        if resource["mode"] == "managed":
            guard_resource(resource, {}, role, bucket, error)
            for instance in resource["instances"]:
                values = instance["attributes"]
                guard_resource(resource, values, role, bucket, error)
                arn = values.get("arn", "")
                if (instance.get("deposed") or instance.get("status") == "tainted"
                        or values.get("region") not in (None, "us-east-1")
                        or (arn and not re.fullmatch(rf"arn:aws:[^:]+:(?:us-east-1)?:(?:{account})?:.+", arn))):
                    raise error("incompatible managed test state")
                if (resource.get("module"), resource["type"], resource.get("name"),
                        instance.get("index_key")) == ("module.data", "aws_dynamodb_table", "this", "journal"):
                    journal.append(arn)
    if journal != [f"arn:aws:dynamodb:us-east-1:{account}:table/acq-sim-test-journal"]:
        raise error("missing or ambiguous test journal identity")


def guard_plan(plan, role, error, bucket=None):
    def prior(module):
        for resource in module.get("resources", []):
            if resource["mode"] == "managed":
                guard_resource(resource, resource["values"], role, bucket, error)
        for child in module.get("child_modules", []):
            prior(child)

    prior((plan.get("prior_state") or {}).get("values", {}).get("root_module", {}))
    for resource in plan.get("resource_changes", []):
        if resource["mode"] != "managed":
            continue
        change = resource["change"]
        if bucket and resource["type"] == "aws_iam_role" and not (change.get("after") or {}).get("name"):
            raise error("cannot establish test role identity")
        for side in ("before", "after"):
            guard_resource(resource, change.get(side) or {}, role, bucket, error)


if __name__ == "__main__":
    destination = Path(sys.argv[1])
    materialize(destination, diagnostic=sys.argv[2:] == ["--diagnostic"],
                omit_recovery_input=sys.argv[2:] == ["--omit-recovery-input"])
