"""Materialize only the test stack. Keep deployment trust and state storage external."""
from pathlib import Path
import re
import shutil
import sys
import json
import hashlib
import io
import os
import zipfile

INACTIVE_HASH = "953a3cada9197fc4fb5c9997aecdc28d2423c5271d3d8d056c533d1cb1dcfc88"
INACTIVE_B64 = "lTo8rakZf8T7XJmXrs3CjSQjxScdPY0FbFM9HLHc/Ig="


def inactive_archive(root):
    path = root / "inactive.zip"
    if (path.is_symlink() or not path.is_file() or path.stat().st_mode != 0o100600
            or path.stat().st_nlink != 1 or path.stat().st_size != 131
            or hashlib.sha256(path.read_bytes()).hexdigest() != INACTIVE_HASH):
        raise ValueError("unverified TEST creation archive")
    return ["./inactive.zip", INACTIVE_HASH, 131]

SOURCE = Path(__file__).resolve().parents[1] / "infra/terraform"
DEPLOY_TYPES = {"aws_iam_role", "aws_iam_policy", "aws_iam_role_policy_attachment"}
OIDC_TYPE = "aws_iam_openid_connect_provider"


def verify_iam_template(path):
    # The first source Deny refers to the not-yet-created key ARN. Bind that
    # expression (and the two role dependencies) to reviewed source bytes.
    if hashlib.sha256(path.read_bytes()).hexdigest() != "29b4738c719cfd63d400f2aa57ba0c1c7e0b5579c6e2ad6429411f454a3b3035":
        raise ValueError("unreviewed TEST issuer policy source")


def issuer_policies(account, arn):
    role = f"arn:aws:iam::{account}:role/acq-sim-test-"
    def allow(sid, principal, action, **extra):
        return dict(Sid=sid, Effect="Allow", Principal={"AWS": principal}, Action=action, Resource="*", **extra)
    key = dict(Version="2012-10-17", Statement=[
        allow("ManageWithoutSigning", f"arn:aws:iam::{account}:root",
              ["kms:DescribeKey", "kms:GetKeyPolicy", "kms:PutKeyPolicy", "kms:ListResourceTags",
               "kms:TagResource", "kms:UntagResource", "kms:GetPublicKey", "kms:ListGrants"]),
        allow("IssuerOnly", role+"issuer", "kms:Sign",
              Condition={"StringEquals": {"kms:SigningAlgorithm": "ED25519_SHA_512"}}),
        allow("VerifyLocally", role+"processor", "kms:GetPublicKey")])
    source = dict(Version="2012-10-17", Statement=[dict(Effect="Deny", Action="kms:Sign", Resource=arn,
        Condition={"ArnNotEquals": {"lambda:SourceFunctionArn":
                   f"arn:aws:lambda:us-east-2:{account}:function:acq-sim-test-issuer"}})])
    return key, source


def policy_matches(raw, expected):
    from terraform_test_plan import strict_json
    try:
        actual = strict_json(raw)
        # Policy services may reorder statements and multi-action lists.
        def normalized(policy):
            for row in policy["Statement"]:
                if isinstance(row["Action"], list):
                    row["Action"] = sorted(row["Action"])
            policy["Statement"].sort(key=lambda row: row.get("Sid", ""))
            return policy
        return normalized(actual) == normalized(expected)
    except (KeyError, AttributeError, TypeError, ValueError):
        return False


ISSUER = "aws_kms_key.issuer"
SOURCE_DENY = "aws_iam_role_policy.issuer_source"


def issuer_arn(account, arn):
    return isinstance(arn, str) and re.fullmatch(
        rf"arn:aws:kms:us-east-2:{account}:key/[0-9a-f]{{8}}-(?:[0-9a-f]{{4}}-){{3}}[0-9a-f]{{12}}", arn)


def check_issuer_plan(plan, account, fresh, error, inventory=None):
    rows = {r["address"]: r for r in plan["resource_changes"] if r["mode"] == "managed"}
    prior = (plan.get("prior_state") or {}).get("values", {}).get("root_module", {}).get("resources", [])
    for address, kind in ((ISSUER, "aws_kms_key"), (SOURCE_DENY, "aws_iam_role_policy")):
        row = rows.get(address)
        exists = address in inventory if inventory is not None else not fresh
        if not row or row["type"] != kind or row["change"]["actions"] != (["no-op"] if exists else ["create"]):
            raise error("missing or changed TEST issuer identity")
        old = [r for r in prior if r.get("address") == address]
        if not exists:
            if old or row["change"]["before"] is not None:
                raise error("unexpected prior TEST issuer identity")
            continue
        if (fresh or len(old) != 1 or old[0].get("mode") != "managed"
                or old[0]["type"] != kind or old[0]["values"] != row["change"]["before"]
                or row["change"]["before"] != row["change"]["after"]):
            raise error("unverified prior TEST issuer identity")
    key = rows[ISSUER]["change"]["after"]
    arn = key.get("arn")
    creating = rows[ISSUER]["change"]["actions"] == ["create"]
    if creating:
        if (arn is not None or key.get("key_id") is not None or key.get("id") is not None
                or rows[SOURCE_DENY]["change"]["actions"] != ["create"]):
            raise error("unexpected TEST issuer adoption or retarget")
    elif (not issuer_arn(account, arn) or key.get("key_id") != arn.split("/")[-1]
          or key.get("id", key["key_id"]) != key["key_id"]
          or inventory is not None and arn != inventory[ISSUER]):
        raise error("missing prior TEST issuer ARN")
    key_policy, source_policy = issuer_policies(account, arn)
    source = rows[SOURCE_DENY]["change"]
    after = source["after"]
    unknown = source.get("after_unknown", {})
    if (not policy_matches(key.get("policy"), key_policy)
            or rows[ISSUER]["change"].get("after_unknown", {}).get("policy")
            or after.get("name") != "test-issuer-source"
            or not (after.get("role") == "acq-sim-test-issuer"
                    or source["actions"] == ["create"] and after.get("role") is None and unknown.get("role") is True)
            or not (creating and after.get("policy") is None and unknown.get("policy") is True
                    or arn and not unknown.get("policy") and policy_matches(after.get("policy"), source_policy))):
        raise error("unverified TEST signing or source restriction")
    verify_iam_template(SOURCE / "test-diagnostic/iam.tftpl")


def check_issuer_state(snapshot, account, error):
    rows = {}
    for resource in snapshot["resources"]:
        if resource["mode"] != "managed":
            continue
        address = resource["type"] + "." + resource["name"]
        if address not in (ISSUER, SOURCE_DENY):
            continue
        if resource.get("module") or len(resource["instances"]) != 1 or address in rows:
            raise error("ambiguous TEST signing state")
        instance = resource["instances"][0]
        if "index_key" in instance:
            raise error("unusable TEST signing state")
        rows[address] = instance["attributes"]
    # Keep only the identity needed to bind the refreshed plan to the backend.
    key = rows.get(ISSUER, {})
    arn = key.get("arn")
    if ISSUER in rows and (not issuer_arn(account, arn) or key.get("key_id") != arn.split("/")[-1]
                           or key.get("id", key["key_id"]) != key["key_id"]
                           or not policy_matches(key.get("policy"), issuer_policies(account, arn)[0])):
        raise error("unverified TEST signing key")
    if SOURCE_DENY in rows:
        source = rows[SOURCE_DENY]
        if ISSUER not in rows:
            from terraform_test_plan import strict_json
            try:
                arn = strict_json(source["policy"])["Statement"][0]["Resource"]
            except (ValueError, KeyError, IndexError, TypeError):
                raise error("invalid TEST issuer target") from None
        if (not issuer_arn(account, arn) or source.get("name") != "test-issuer-source"
                or source.get("role") != "acq-sim-test-issuer"
                or not policy_matches(source.get("policy"), issuer_policies(account, arn)[1])):
            raise error("unverified TEST issuer source restriction")
    return dict.fromkeys(rows, arn)


def supply():
    from verify_test_release import parse, require
    raw = (SOURCE / "test-diagnostic/supply.json").read_bytes()
    # Bind origin, release, index and platform together, independently of caller inputs.
    require(hashlib.sha256(raw).hexdigest() == "6d0f6247a6a6f88d0a1631773ea7019dd20c6677b380afdb38b73388bf4197ae",
            "unreviewed TEST supply pins")
    return parse(raw)


def keycloak_image():
    pin = supply()["keycloak"]
    return pin["source"].rsplit(":", 1)[0] + "@" + pin["linux_amd64"]


def specialize_services(root, modules):
    """Specialize only the isolated TEST root; preserve deployed address labels."""
    def replace(path, pattern, replacement, expected):
        body, count = re.subn(pattern, replacement, path.read_text(), flags=re.M | re.S)
        if count != expected:
            raise ValueError(f"unexpected TEST service wiring: {path.name}")
        path.write_text(body)

    # No classes or handlers: invocation fails closed until authorized delivery.
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        entry = zipfile.ZipInfo("INACTIVE.txt")
        entry.create_system = 3
        entry.external_attr = 0o100600 << 16
        archive.writestr(entry, b"INACTIVE\n")
    with (root / "inactive.zip").open("xb") as stream:
        os.fchmod(stream.fileno(), 0o600)
        stream.write(buffer.getvalue())
    inactive_archive(root)
    replace(root / "main.tf", r"^  \w*artifact += var.(?:console_api|ws_authorizer|ws_notifier)_artifact\n", "", 3)
    replace(root / "variables_inputs.tf", r'^variable "(?:console_api|ws_authorizer|ws_notifier)_artifact" \{.*?^\}\n', "", 3)
    for module, count in (("api", 1), ("ws", 2)):
        main = modules / module / "main.tf"
        replace(main, r'^  s3_bucket += var\.\w*artifact.bucket\n.*?^  source_code_hash += var\.\w*artifact.sha256_b64$',
                '  filename          = "./inactive.zip"\n  source_code_hash  = filebase64sha256("./inactive.zip")', count)
        replace(main, r'^  function_name += "\$\{var.name_prefix\}-(?:console-api|ws-authorizer|ws-notifier)".*?^  source_code_hash += [^\n]+$',
                lambda match: match[0].replace("  =", " ="), count)
        replace(modules / module / "variables.tf", r'^variable "\w*artifact" \{.*?^\}\n', "", count)
        ignore = "    ignore_changes = [filename, source_code_hash, s3_bucket, s3_key, s3_object_version]"
        if module == "api":
            replace(main, r"^  lifecycle \{$", "  lifecycle {\n" + ignore, 1)
        else:
            replace(main, r'^resource "aws_lambda_function" "\w+" \{$', r'\g<0>' + "\n  lifecycle {\n" + ignore + "\n  }", 2)
    replace(root / "main.tf", r"^  truststore_\w+ + = [^\n]+\n", "", 5)
    replace(root / "variables_inputs.tf", r'^variable "\w+_truststore_\w+" \{.*?^\}\n', "", 4)
    identity = modules / "identity/variables.tf"
    replace(identity, r'^variable "truststore_uris" \{.*?^\}\n', "", 1)
    replace(identity, "lock and reservation keys", "native lock key", 1)
    replace(identity, r' && !endswith\(var.state_key, "\.test-release"\)', "", 1)
    replace(identity, r'\.test-release', ".tflock", 1)
    replace(identity, "release reservation", "native lock key", 1)
    service = modules / "mtls"
    shutil.copyfile(SOURCE / "test-diagnostic/iam.tftpl", root / "iam.tf")
    verify_iam_template(root / "iam.tf")
    replace(root / "main.tf", r'^  test_acl_identity = .*?^  \}\) : null$', '  test_acl_fqdn       = var.acl_fqdn\n', 1)
    replace(root / "main.tf", r'^  authorizer_artifact = var.mtls_authorizer_artifact.*?^  \} : null$',
            '  test_authority       = { registry_arn = module.data.table_arns["registry"] }', 2)
    replace(root / "main.tf", r'^    module.mtls_\w+.authorizer_function_name,\n', '', 2)
    replace(root / "variables_inputs.tf", r'^variable "(test_service_subjects|test_acl_identity|mtls_authorizer_artifact|acl_audience|simulator_audience)" \{.*?^\}\n', '', 5)
    replace(service / "variables.tf", r'^variable "(authorizer_artifact|authorizer_handler|expected_audience|required_scope)" \{.*?^\}\n', '', 4)
    replace(service / "variables.tf", r'^variable "test_authority" \{.*?^\}',
            'variable "test_authority" { type = object({ registry_arn = string }) }', 1)
    replace(service / "outputs.tf", r'^output "authorizer_function_name" \{.*?^\}', '', 1)
    main = service / "main.tf"
    replace(main, r'^resource "aws_iam_role" "authorizer" .*?(?=^resource "aws_api_gateway_rest_api")', '', 1)
    replace(main, r'^resource "aws_lambda_permission" "authorizer" .*?^\}', '', 1)
    replace(main, r'^resource "aws_api_gateway_authorizer" "mtls" .*?^\}', '', 1)
    replace(main, r'^  (rest_api_id|resource_id)        =', r'  \1   =', 2)
    replace(main, r'^  http_method + = "ANY".*?^  request_parameters = [^\n]+',
            '  http_method   = "POST"\n  authorization = "AWS_IAM"', 1)
    replace(main, r'aws_api_gateway_authorizer.mtls.id,',
            'aws_api_gateway_method.proxy_any.authorization,\n      aws_api_gateway_integration.proxy.uri,', 1)
    replace(main, r'mTLS \+ OAuth boundary', 'IAM boundary', 1)
    api = modules / "api/main.tf"
    replace(api, r'^resource "aws_iam_policy" "test_acl_identity" .*?(?=^resource "aws_lambda_function")',
            'output "console_role_name" { value = aws_iam_role.console.name }\n\n', 1)
    replace(api, r'^  layers + = var.environment[^\n]+\n', '', 1)
    replace(api, r'^      TEST_ACL_ENABLED .*?^      PARAMETERS_SECRETS_EXTENSION_LOG_LEVEL = "ERROR"',
            '      TEST_ACL_ENABLED = "true"\n      TEST_ACL_FQDN    = var.test_acl_fqdn', 1)
    replace(api, r'var.test_acl_identity != null', 'length(var.test_acl_fqdn) > 0', 2)
    replace(api, r', aws_iam_role_policy_attachment.test_acl_identity', '', 1)
    replace(modules / "api/variables.tf", r'^variable "test_acl_identity" \{.*?^\}',
            'variable "test_acl_fqdn" { type = string }', 1)
    replace(service / "main.tf", r'^  disable_execute_api_endpoint = true$',
            '  binary_media_types           = local.test_processor ? ["application/octet-stream"] : []\n'
            '  disable_execute_api_endpoint = true', 1)
    replace(service / "main.tf", r'^      aws_api_gateway_integration.proxy.id,$',
            '      aws_api_gateway_integration.proxy.id,\n      aws_api_gateway_integration.version[*].id,\n'
            '      aws_api_gateway_rest_api.this.binary_media_types,', 1)
    shutil.copyfile(SOURCE / "test-diagnostic/services.tftpl", service / "services.tf")
    grants = {"network_grants": [], "issuer_policy": [], "network_policy": []}
    from verify_test_release import bootstrap_evidence, bootstrap_scope
    if bootstrap_scope.get() is not None:
        profile = bootstrap_evidence("identity")
        account = profile["account"]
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
        grants["network_policy"] = [invoke("network", "issuer")]
        grants["issuer_policy"] = [
            rows("issuer-truth", ["dynamodb:GetItem", "dynamodb:PutItem"], "ISSUER#*")]
    (service / "grants.tf").write_text("locals {\n" + "".join(
        f"  {key:14} = {json.dumps(value, sort_keys=True)}\n" for key, value in grants.items()) + "}\n")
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
    replace(api, r'\n  statement \{\n    sid       = "RegistryReadOnly".*?^  \}\n', "", 1)
    replace(service / "variables.tf", r'^variable "truststore_\w+" \{.*?^\}\n', "", 2)
    replace(service / "main.tf", r"^  mutual_tls_authentication \{.*?^  \}\n", "", 1)
    body = main.read_text()
    for control in ('authorization = "AWS_IAM"', 'http_method   = "POST"',
                    'security_policy          = "TLS_1_2"', 'disable_execute_api_endpoint = true'):
        if control not in body:
            raise ValueError("missing TEST REST protection")
    for path in (root / "main.tf", root / "variables_inputs.tf", *service.glob("*.tf")):
        if re.search(r"truststore|mutual_tls|#TLS#", path.read_text(), re.I):
            raise ValueError("retired TEST client identity dependency")
    keycloak = modules / "keycloak/main.tf"
    variables = modules / "keycloak/variables.tf"
    replace(variables, r'^    condition     = can\(regex\("@sha256:.*?var.keycloak_image_digest\)\)$',
            f'    condition     = var.keycloak_image_digest == "{keycloak_image()}"', 1)
    replace(variables, r'^    condition     = contains\(\["X86_64", "ARM64"\], var.task_cpu_architecture\)$',
            '    condition     = var.task_cpu_architecture == "X86_64"', 1)
    replace(variables, 'must be X86_64 or ARM64', 'must be X86_64', 1)
    replace(root / "main.tf", r'^  create_nat_gateways     = var.create_nat_gateways$',
            '  create_nat_gateways     = false', 1)
    replace(root / "main.tf", r'^  create_waf                 = var.create_keycloak_waf$',
            '  create_waf                 = true', 1)
    for name in ("create_nat_gateways", "create_keycloak_waf"):
        replace(root / "variables_inputs.tf", rf'^variable "{name}" \{{[^}}]*^\}}\n\n', "", 1)
    replace(modules / "network/variables.tf", r'^  description = "(?:Create )?NAT gateways [^\n]+"$',
            '  description = "NAT gateways are disabled for TEST."', 1)
    # The inline policy already grants scoped log writes and secret reads.
    replace(keycloak, r'^resource "aws_iam_role_policy_attachment" "execution_managed" \{.*?^\}\n\n', '', 1)
    replace(keycloak, r'^    subnets          = var.private_subnet_ids$', '    subnets          = var.public_subnet_ids', 1)
    replace(keycloak, r'^    assign_public_ip = false$', '    assign_public_ip = true', 1)
    replace(keycloak, r'^resource "aws_rds_cluster_instance" "keycloak" \{$',
            r'\g<0>\n  publicly_accessible = false\n', 1)
    startup = '      command = ["start"]'
    if bootstrap_scope.get() is not None:
        # Only a locally constructed public realm reaches the task definition.
        # Pass as data, never interpolate the document in shell source.
        realm = json.dumps(bootstrap_evidence("realm"), separators=(",", ":"), sort_keys=True)
        if any(value in realm for value in ("${", "%{", "credentials", "privateKey", "password")):
            raise ValueError("unsafe TEST realm")
        command = """umask 077; mkdir -p /opt/keycloak/data/import; printf '%s' "$1" > /opt/keycloak/data/import/acq-test-realm.json; exec /opt/keycloak/bin/kc.sh start --import-realm"""
        startup = ('      entryPoint = ["/bin/bash", "-ec"]\n      command    = '
                   + json.dumps([command, "test-import", realm]))
    replace(keycloak, r'"/realms/\*/', '"/realms/acq-test/', 3)
    # The forwarding rules associate the target group with the HTTPS listener.
    replace(keycloak, r'^resource "aws_ecs_service" "keycloak" \{$', r"""\g<0>
  depends_on = [
    aws_lb_listener_rule.allowlisted_paths,
    aws_rds_cluster_instance.keycloak,
    aws_iam_role_policy.execution_secrets,
  ]
""", 1)
    network = modules / "network/main.tf"
    replace(network, r'^    "ecr.api",\n    "ecr.dkr",\n', '', 1)
    replace(modules / "network/outputs.tf", r'^  value = aws_security_group.app.id$', r'''\g<0>
  depends_on = [
    aws_route_table_association.public,
    aws_vpc_security_group_egress_rule.app_to_https,
    aws_vpc_security_group_egress_rule.app_to_db,
    aws_vpc_security_group_ingress_rule.app_from_alb,
    aws_vpc_security_group_ingress_rule.db_from_app,
    aws_vpc_endpoint.interface,
  ]''', 1)
    network.write_text(network.read_text() + '''
resource "aws_vpc_security_group_egress_rule" "app_to_https" {
  security_group_id = aws_security_group.app.id
  description       = "TEST Keycloak registry and layer HTTPS"
  cidr_ipv4         = "0.0.0.0/0"
  from_port         = 443
  to_port           = 443
  ip_protocol       = "tcp"
}
''')
    # Pin the complete static boundary before inserting domain-specific realm data.
    if topology_identity(modules) != "92fe691f729136602f017da6d61dd94076ff6ed053a4ba67409403d13666aed4":
        raise ValueError("unreviewed TEST network or Keycloak module")
    replace(keycloak, r"^      image     = var.keycloak_image_digest\n      essential = true$",
            lambda match: match[0] + '\n\n' + startup, 1)


def topology_identity(modules):
    files = {str(p.relative_to(modules)): hashlib.sha256(p.read_bytes()).hexdigest()
             for name in ("network", "keycloak") for p in (modules / name).iterdir()
             if p.name.endswith((".tf", ".tf.json"))}
    return hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()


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
    if resource["type"] == "aws_kms_key" and values:
        if (resource.get("module") or resource.get("module_address")
                or resource.get("address", "aws_kms_key.issuer") != "aws_kms_key.issuer"
                or resource.get("name", "issuer") != "issuer"
                or values.get("key_usage") != "SIGN_VERIFY"
                or values.get("customer_master_key_spec") != "ECC_NIST_EDWARDS25519"
                or values.get("multi_region") is not False or values.get("is_enabled") is not True
                or values.get("enable_key_rotation") or values.get("bypass_policy_lockout_safety_check")
                or values.get("custom_key_store_id")):
            raise error("unexpected TEST issuer key; reconcile privately")
    if resource["type"] in ("aws_kms_grant", "aws_kms_key_policy", "aws_kms_alias"):
        raise error("unexpected TEST key delegation")
    if (resource["type"] == "aws_api_gateway_authorizer" or
            resource["type"] == "aws_api_gateway_method" and values and (
                values.get("authorization") != "AWS_IAM" or values.get("http_method") not in ("GET", "POST")) or
            resource["type"] == "aws_lambda_function" and values.get("layers") or
            resource["type"] == "aws_lambda_function" and any(
                "TEST_ACL_IDENTITY_PARAMETER" in (item.get("variables") or {}) or
                "SERVICE_CLIENT" in (item.get("variables") or {}) for item in values.get("environment") or [])):
        raise error("legacy TEST service identity requires reconciliation")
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
                if (resource.get("module"), resource["type"], resource.get("name"),
                        instance.get("index_key")) == ("module.data", "aws_dynamodb_table", "this", "journal"):
                    journal.append(values.get("arn"))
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
