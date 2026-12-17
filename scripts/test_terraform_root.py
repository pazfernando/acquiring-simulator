"""Materialize only the test stack. Keep deployment trust and state storage external."""
from pathlib import Path
import re
import shutil
import sys
import json

SOURCE = Path(__file__).resolve().parents[1] / "infra/terraform"
DEPLOY_TYPES = {"aws_iam_role", "aws_iam_policy", "aws_iam_role_policy_attachment"}
OIDC_TYPE = "aws_iam_openid_connect_provider"


def supply():
    from verify_test_release import parse, require
    pins = parse((SOURCE / "test-diagnostic/supply.json").read_bytes())
    require(re.fullmatch(r"arn:aws:lambda:us-east-2:590474943231:layer:AWS-Parameters-and-Secrets-Lambda-Extension-Arm64:[1-9][0-9]*",
                         pins["extension"]) and type(pins["live"]) is bool
            and all(re.fullmatch("sha256:[a-f0-9]{64}", pins["keycloak"][k])
                    for k in ("index", "linux_amd64")), "invalid TEST supply pins")
    return pins


def extension_pin():
    return supply()["extension"]


def specialize_services(root, modules):
    """Specialize only the isolated TEST root; preserve deployed address labels."""
    def replace(path, pattern, replacement, expected):
        body, count = re.subn(pattern, replacement, path.read_text(), flags=re.M | re.S)
        if count != expected:
            raise ValueError(f"unexpected TEST service wiring: {path.name}")
        path.write_text(body)

    replace(root / "main.tf", r"^  truststore_\w+ + = [^\n]+\n", "", 5)
    replace(root / "variables_inputs.tf", r'^variable "\w+_truststore_\w+" \{.*?^\}\n', "", 4)
    replace(modules / "identity/variables.tf", r'^variable "truststore_uris" \{.*?^\}\n', "", 1)
    service = modules / "mtls"
    # IAM registry keys use logical client IDs, not the imported user subjects.
    replace(root / "main.tf", r' && var.test_service_subjects != null', '', 2)
    replace(root / "main.tf", r'subject        = var.test_service_subjects.(console|acl)$',
            r'subject        = "svc-\1"', 2)
    replace(root / "variables_inputs.tf", r'^variable "test_service_subjects" \{.*?^\}\n', '', 1)
    replace(service / "main.tf", r'^  disable_execute_api_endpoint = true$',
            '  binary_media_types          = local.test_processor ? ["application/octet-stream"] : []\n'
            '  disable_execute_api_endpoint = true', 1)
    replace(service / "main.tf", r'^      aws_api_gateway_integration.proxy.id,$',
            '      aws_api_gateway_integration.proxy.id,\n      aws_api_gateway_integration.version[*].id,\n'
            '      aws_api_gateway_rest_api.this.binary_media_types,', 1)
    shutil.copyfile(SOURCE / "test-diagnostic/services.tftpl", service / "services.tf")
    grants = {"network_grants": [], "signing_grants": [], "issuer_policy": [], "network_policy": []}
    from verify_test_release import bootstrap_evidence, bootstrap_scope
    if bootstrap_scope.get() is not None:
        profile, services = bootstrap_evidence("identity"), bootstrap_evidence("services")
        account = profile["account"]
        def signing(identity):
            parameter = f"arn:aws:ssm:us-east-2:{account}:parameter{identity['parameter_name']}"
            return [
                dict(Effect="Allow", Action="ssm:GetParameter", Resource=parameter),
                dict(Effect="Allow", Action="kms:Decrypt", Resource=identity["kms_key_arn"],
                     Condition={"StringEquals": {"kms:ViaService": "ssm.us-east-2.amazonaws.com",
                                                 "kms:EncryptionContext:PARAMETER_ARN": parameter}})]

        def invoke(source, target):
            prefix = f"arn:aws:lambda:us-east-2:{account}:function:acq-sim-test-"
            return dict(Effect="Allow", Action="lambda:InvokeFunction", Resource=prefix+target+":test",
                        Condition={"ArnEquals": {"lambda:SourceFunctionArn": prefix+source}})

        def rows(table, actions, key):
            return dict(Effect="Allow", Action=actions,
                        Resource=f"arn:aws:dynamodb:us-east-2:{account}:table/acq-sim-test-{table}",
                        Condition={"ForAllValues:StringLike": {"dynamodb:LeadingKeys": [key]},
                                   "Null": {"dynamodb:LeadingKeys": "false"}})

        grants["network_grants"] = [invoke("processor", "network")]
        grants["signing_grants"] = signing(services["processor_identity"])
        grants["network_policy"] = signing(services["evidence"]["network"]) + [
            invoke("network", "issuer"), rows("registry", ["dynamodb:GetItem"], "ENV#test#EVIDENCE#ISSUER-SIM")]
        grants["issuer_policy"] = signing(services["evidence"]["issuer"]) + [
            rows("issuer-truth", ["dynamodb:GetItem", "dynamodb:PutItem"], "ISSUER#*")]
    (service / "grants.tf").write_text("locals {\n" + "".join(
        f"  {key} = {json.dumps(value, sort_keys=True)}\n" for key, value in grants.items()) + "}\n")
    api = modules / "api/main.tf"
    replace(api, r'^  statement \{\n    sid    = "JournalReadWrite".*?^  \}\n\n  # N-06.*?^  \}\n',
            '''  statement {
    sid       = "ReadTestEvents"
    effect    = "Allow"
    actions   = ["dynamodb:GetItem", "dynamodb:Query"]
    resources = [var.event_table_arn]
  }

  statement {
    sid       = "CreateTestMandate"
    effect    = "Allow"
    actions   = ["dynamodb:PutItem"]
    resources = [var.registry_table_arn]
    condition {
      test     = "ForAllValues:StringLike"
      variable = "dynamodb:LeadingKeys"
      values   = ["ENV#test#MANDATE#*"]
    }
    condition {
      test     = "Null"
      variable = "dynamodb:LeadingKeys"
      values   = ["false"]
    }
  }
''', 1)
    replace(api, r'    actions   = \["dynamodb:GetItem", "dynamodb:Query"\]\n    resources = \[var.registry_table_arn\]',
            '''    actions   = ["dynamodb:GetItem"]
    resources = [var.registry_table_arn]
    condition {
      test     = "ForAllValues:StringEquals"
      variable = "dynamodb:LeadingKeys"
      values   = ["ENV#test#DEMO"]
    }''', 1)
    replace(service / "variables.tf", r'^variable "truststore_\w+" \{.*?^\}\n', "", 2)
    replace(service / "main.tf", r"^  mutual_tls_authentication \{.*?^  \}\n", "", 1)
    for old, new in (("ReadTestCertificateBinding", "ReadTestServiceGrant"),
                     ("ForAllValues:StringLike", "ForAllValues:StringEquals"),
                     ("ENV#test#TLS#*", "ENV#test#SERVICE#${var.test_authority.subject}"),
                     ("MTLS_DOMAIN", "SERVICE_DOMAIN"),
                     ("SERVICE_SUBJECT", "SERVICE_CLIENT"),
                     ("mTLS leaf + OAuth", "OAuth"), ("mTLS + OAuth", "OAuth"),
                     ("mTLS boundary", "HTTPS boundary")):
        replace(service / "main.tf", re.escape(old), new, 1)
    body = (service / "main.tf").read_text()
    for control in ('authorization      = "CUSTOM"', 'authorizer_result_ttl_in_seconds = 0',
                    'security_policy          = "TLS_1_2"', 'disable_execute_api_endpoint = true',
                    'identity_source                  = "method.request.header.Authorization"'):
        if control not in body:
            raise ValueError("missing TEST REST protection")
    for path in (root / "main.tf", root / "variables_inputs.tf", *service.glob("*.tf")):
        if re.search(r"truststore|mutual_tls|#TLS#", path.read_text(), re.I):
            raise ValueError("retired TEST client identity dependency")
    keycloak = modules / "keycloak/main.tf"
    startup = '      command   = ["start"]'
    if bootstrap_scope.get() is not None:
        # Only a locally constructed public realm reaches the task definition.
        # Pass as data, never interpolate the document in shell source.
        realm = json.dumps(bootstrap_evidence("registration"), separators=(",", ":"), sort_keys=True)
        if any(value in realm for value in ("${", "%{", "credentials", "privateKey", "password")):
            raise ValueError("unsafe TEST realm")
        command = """umask 077; mkdir -p /opt/keycloak/data/import; printf '%s' "$1" > /opt/keycloak/data/import/acq-test-realm.json; exec /opt/keycloak/bin/kc.sh start --import-realm"""
        startup = ('      entryPoint = ["/bin/bash", "-ec"]\n      command    = '
                   + json.dumps([command, "test-import", realm]))
    replace(keycloak, r"^      image     = var.keycloak_image_digest$",
            lambda _: '      image     = var.keycloak_image_digest\n' + startup, 1)
    replace(keycloak, r'"/realms/\*/', '"/realms/acq-test/', 3)
    # The forwarding rules associate the target group with the HTTPS listener.
    replace(keycloak, r'^resource "aws_ecs_service" "keycloak" \{$', r"""\g<0>
  depends_on = [
    aws_lb_listener_rule.allowlisted_paths,
    aws_rds_cluster_instance.keycloak,
    aws_iam_role_policy_attachment.execution_managed,
    aws_iam_role_policy.execution_secrets,
  ]
""", 1)
    network = modules / "network/main.tf"
    network.write_text(network.read_text() + '''
resource "aws_vpc_security_group_egress_rule" "app_to_regional_layers" {
  security_group_id = aws_security_group.app.id
  description       = "Regional S3 gateway for private ECR layer downloads"
  prefix_list_id    = aws_vpc_endpoint.s3.prefix_list_id
  from_port         = 443
  to_port           = 443
  ip_protocol       = "tcp"
}
''')


def materialize(destination):
    root = destination / "envs/stack"
    root.mkdir(parents=True)
    source = SOURCE / root.relative_to(destination)
    for path in (*source.glob("*.tf"), source / ".terraform.lock.hcl"):
        shutil.copyfile(path, root / path.name)
    modules = destination / "modules"
    for path in (SOURCE / "modules").glob("*/*.tf"):
        if path.parent.name == "identity" and path.name not in {"runtime.tf", "variables.tf"}:
            continue
        target = modules / path.relative_to(SOURCE / "modules")
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, target)
    # TEST always includes the Keycloak ALB. Its ARN suffix is unknown
    # until creation; keep both alarm addresses at [0] on the first plan.
    alarms = modules / "observability/main.tf"
    condition = "count = var.alb_arn_suffix == null ? 0 : 1"
    if alarms.read_text().count(condition) != 2:
        raise ValueError("unexpected test alarm wiring")
    alarms.write_text(alarms.read_text().replace(condition, "count = 1"))
    shutil.copyfile(SOURCE / "modules/identity/test/outputs.tftpl",
                    modules / "identity/outputs.tf")
    # The isolated root accepts only the reviewed publisher and version.
    api = modules / "api/variables.tf"
    text, count = re.subn(r'^      can\(regex\("\^arn:aws:lambda:us-east-2:.*extension_arn\)\) &&$',
                          f'      var.test_acl_identity.extension_arn == "{extension_pin()}" &&\n'
                          '      length(var.test_acl_identity.extension_arn) > 0 &&', api.read_text(), flags=re.M)
    if count != 1:
        raise ValueError("unexpected extension validation")
    api.write_text(text)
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
        text = text.replace("var." + field, "local.viewer_certificate_arn" if label == "console" else "local.test_certificate_arn")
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
    specialize_services(root, modules)
    (root / "product.tf").write_text(
        'output "acl_api_id" { value = module.mtls_acl.api_id }\n'
        'output "processor_api_id" { value = module.mtls_processor.api_id }\n'
        'output "acl_role_arn" { value = module.mtls_acl.backend_role }\n'
        'output "processor_role_arn" { value = module.mtls_processor.backend_role }\n'
        'output "version_read_arn" { value = "${module.mtls_acl.execution_arn}/v1/GET/version" }\n'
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


def guard_legacy_history(resource, values, error):
    """Do not reconcile retired resources or references through a normal Test run."""
    kind = resource["type"]
    names = {resource.get("name"), resource.get("address", "").split(".")[-1].split("[")[0]}
    message = "legacy cursor state requires private reconciliation"
    if (kind in ("aws_secretsmanager_secret", "aws_secretsmanager_secret_version")
            or "history_cursor" in names or ("cursor" in names and kind in ("random_password", "aws_iam_role_policy"))
            or (kind.startswith("aws_iam_") and (values.get("name") == "read-history-cursor"
                or any(marker in (values.get("policy") or "") for marker in ("history-cursor", "READPASS#test"))))):
        raise error(message)
    if kind == "aws_lambda_function":
        for environment in values.get("environment") or []:
            if any(key.startswith("HISTORY_CURSOR_") for key in environment.get("variables") or {}):
                raise error(message)


def guard_resource(resource, values, role, bucket, error):
    if values.get("mutual_tls_authentication") or "ENV#test#TLS#" in (values.get("policy") or ""):
        raise error("legacy TEST certificate state requires private reconciliation")
    if resource["type"] == "aws_lambda_function" and any(
            "MTLS_DOMAIN" in (item.get("variables") or {}) for item in values.get("environment") or []):
        raise error("legacy TEST authorizer requires private reconciliation")
    guard_legacy_history(resource, values, error)
    if deployment_identity(resource, role, values):
        raise error("test cannot manage a deployment identity")
    if bucket and resource["type"].startswith("aws_s3"):
        arn = f"arn:aws:s3:::{bucket}"
        for field in ("bucket", "bucket_name", "bucket_arn", "id", "arn"):
            value = values.get(field)
            if isinstance(value, str) and value.split("/", 1)[0].split(",", 1)[0] in (bucket, arn):
                raise error("test cannot manage its state backend")


def guard_state(state, role, error, bucket=None):
    journal = []
    account = role.split(":")[4]
    for resource in state["resources"]:
        if resource["mode"] != "managed":
            guard_legacy_history(resource, {}, error)
            for instance in resource.get("instances", []):
                guard_legacy_history(resource, instance["attributes"], error)
        if bucket and (resource["mode"] not in ("managed", "data")
                       or not isinstance(resource.get("instances"), list)):
            raise error("invalid test state resource")
        if resource["mode"] == "managed":
            guard_resource(resource, {}, role, bucket, error)
            for instance in resource["instances"]:
                values = instance["attributes"]
                guard_resource(resource, values, role, bucket, error)
                arn = values.get("arn", "")
                kind = resource["type"]
                viewer = (not resource.get("module") and resource.get("name") == "viewer"
                          and kind in ("aws_acm_certificate", "aws_acm_certificate_validation"))
                edge = resource.get("module") == "module.console" and (
                    kind.startswith(("aws_cloudfront_", "aws_wafv2_")) or
                    (kind.startswith("aws_cloudwatch_log_") and resource.get("name") == "waf"))
                region = "us-east-1" if viewer or edge else "us-east-2"
                if (instance.get("deposed") or instance.get("status") == "tainted"
                        or values.get("region") not in (None, region)
                        or (arn and not re.fullmatch(rf"arn:aws:[^:]+:(?:{region})?:(?:{account})?:.+", arn))):
                    raise error("incompatible managed test state")
                if (resource.get("module"), resource["type"], resource.get("name"),
                        instance.get("index_key")) == ("module.data", "aws_dynamodb_table", "this", "journal"):
                    journal.append(arn)
    if journal != [f"arn:aws:dynamodb:us-east-2:{account}:table/acq-sim-test-journal"]:
        raise error("missing or ambiguous test journal identity")


def guard_plan(plan, role, error, bucket=None):
    def prior(module):
        for resource in module.get("resources", []):
            if resource["mode"] == "managed":
                guard_resource(resource, resource["values"], role, bucket, error)
            else:
                guard_legacy_history(resource, resource.get("values") or {}, error)
        for child in module.get("child_modules", []):
            prior(child)

    prior((plan.get("prior_state") or {}).get("values", {}).get("root_module", {}))
    for resource in plan.get("resource_changes", []):
        if resource["mode"] != "managed":
            for side in ("before", "after"):
                guard_legacy_history(resource, resource["change"].get(side) or {}, error)
            continue
        change = resource["change"]
        if bucket and resource["type"] == "aws_iam_role" and not (change.get("after") or {}).get("name"):
            raise error("cannot establish test role identity")
        for side in ("before", "after"):
            guard_resource(resource, change.get(side) or {}, role, bucket, error)


if __name__ == "__main__":
    destination = Path(sys.argv[1])
    if len(sys.argv) != 2:
        sys.exit("expected only the isolated Test destination")
    materialize(destination)
