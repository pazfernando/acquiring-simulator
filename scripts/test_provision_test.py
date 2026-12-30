"""Synthetic dispatch and saved-plan checks. No live providers."""
import base64
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from copy import deepcopy
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, patch
from zipfile import ZipFile

import yaml

import deploy_product
import provision_test as provision
from test_terraform_test_plan import BACKEND, enrolled, workload_fixture
from test_terraform_root import guard_state, guard_plan, issuer_policies, ISSUER, SOURCE_DENY, check_issuer_state
from verify_test_release import DEPENDENCIES, ReleaseRefused

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github/workflows"

ISSUER_CURVE = "ECC_NIST_EDWARDS25519"
ARTIFACT = {"bucket": "fixture-artifacts", "key": "releases/test/" + "b"*64 + "/lambda.zip",
            "version": "fixture-version", "sha256_b64": "A"*43 + "="}


def change(address, after, kind="aws_s3_bucket"):
    return {"address": address, "mode": "managed", "type": kind,
            "change": {"before": None, "actions": ["create"], "after": after}}


def storage_fixture():
    encryption = [{"apply_server_side_encryption_by_default": [{"sse_algorithm": "AES256"}]}]
    values = {
        "aws_s3_bucket": dict(force_destroy=False),
        "aws_s3_bucket_policy": dict(policy=json.dumps(provision.release_storage.policy(BACKEND))),
        "aws_s3_bucket_versioning": dict(versioning_configuration=[dict(status="Enabled")]),
        "aws_s3_bucket_public_access_block": dict.fromkeys(provision.release_storage.BLOCKS, True),
        "aws_s3_bucket_ownership_controls": dict(rule=[dict(object_ownership="BucketOwnerEnforced")]),
        "aws_s3_bucket_server_side_encryption_configuration": dict(rule=encryption),
    }
    return {kind: attrs | dict(bucket=provision.release_bucket(BACKEND)) for kind, attrs in values.items()}


def computed_encryption(plan):
    """AWS 6.74.0: omitted Optional+Computed key, with a known SSE-S3 algorithm."""
    address = "aws_s3_bucket_server_side_encryption_configuration.release"
    change = next(r["change"] for r in plan["resource_changes"] if r["address"] == address)
    planned = next(r["values"] for r in plan["planned_values"]["root_module"]["resources"]
                   if r["address"] == address)
    field = "apply_server_side_encryption_by_default"
    change["after_unknown"] = {"id": True, "rule": [
        {"bucket_key_enabled": True, field: [{"kms_master_key_id": True}]}]}
    change["after"]["rule"][0][field][0]["kms_master_key_id"] = None
    return change, planned


def saved_plan(changes):
    return {"format_version": "1.2", "terraform_version": "1.17.2",
            "applyable": True, "complete": True, "errored": False, "resource_changes": changes}


def signing_fixture(plan, existing):
    account = BACKEND["account"]
    key_id = "12345678-0000-0000-0000-000000000001"
    arn = f"arn:aws:kms:us-east-2:{account}:key/{key_id}"
    policy, deny = issuer_policies(account, arn)
    key = dict(customer_master_key_spec=ISSUER_CURVE, key_usage="SIGN_VERIFY",
               multi_region=False, enable_key_rotation=False, is_enabled=True, policy=json.dumps(policy))
    source = dict(name="test-issuer-source", role="acq-sim-test-issuer")
    if existing:
        key.update(arn=arn, key_id=key_id)
        source.update(policy=json.dumps(deny))
    changes = plan["resource_changes"]
    for address, values in ((ISSUER,key), (SOURCE_DENY,source)):
        kind = address.split(".")[0]
        row = next((r for r in changes if r["address"] == address), None)
        if not row:
            row = change(address, values, kind)
            changes.append(row)
        row["change"]["after"] = values
        if "planned_values" in plan:
            for resource in plan["planned_values"]["root_module"]["resources"]:
                if resource["address"] == address:
                    resource["values"] = values
        if existing:
            row["change"].update(actions=["no-op"],before=deepcopy(values))
            prior = plan.setdefault("prior_state", {"values":{"root_module":{"resources":[]}}})
            prior["values"]["root_module"]["resources"].append(
                dict(mode="managed",address=address,type=kind,values=deepcopy(values)))
        elif address == SOURCE_DENY:
            row["change"]["after_unknown"] = {"policy":True}


def passing_check(address, keys=(None,)):
    parts = address.split(".")
    kind, name = parts[-2:]
    parent = {"module": ".".join(parts[:-2])} if len(parts) > 2 else {}
    details = dict(kind="var") if kind == "var" else dict(kind="resource", mode="managed", type=kind)
    row = dict(address=dict(to_display=address, name=name, **details, **parent), status="pass")
    for key in keys:
        instance = dict(to_display=address, **parent)
        if key is not None:
            instance.update(instance_key=key, to_display=f"{address}[{json.dumps(key)}]")
        row.setdefault("instances", []).append(dict(address=instance, status="pass"))
    return row


def full_render(changes, existing):
    children = {}
    root = {"resources": []}
    for item in changes:
        base, _, index = item["address"].partition("[")
        item["name"] = base.split(".")[-1]
        if index:
            item["index"] = json.loads(index[:-1])
        module = root
        if base.startswith("module."):
            parent = item["module_address"] = base.rsplit(".", 2)[0]
            module = children.setdefault(parent, dict(address=parent, resources=[]))
        view = {k: v for k, v in item.items() if k not in ("change", "module_address")}
        view["values"] = item["change"]["after"]
        module["resources"].append(view)
    children["module.network"]["resources"].append(dict(address="module.network.data.aws_region.current",
        type="aws_region", mode="data", name="current", values={"name": "us-east-2"}))
    root["child_modules"] = list(children.values())
    variables = {
        "": "api_fqdn auth_fqdn aws_account_id aws_region console_fqdn dns_zone_id "
            "environment github_oidc_subject log_retention_days test_console_release_sha256",
        "api": "api_fqdn edge_origin_verify",
        "console": "console_fqdn http_api_domain_name origin_verify_secret price_class",
        "identity": "console_bucket_name environment github_oidc_subject legacy_state_bucket_names "
                    "release_artifact_bucket_name state_bucket_arn state_key",
        "keycloak": "keycloak_image_digest task_cpu_architecture",
        "network": "availability_zones",
    }
    for side in ("mtls_acl", "mtls_processor"):
        variables[side] = "api_fqdn test_backend_version"
    checks = [passing_check((f"module.{module}." if module else "") + "var." + name)
              for module, names in variables.items() for name in names.split()]
    checks.append(passing_check("module.api.aws_lambda_function.console"))
    checks.extend(passing_check(name, [0]) for name in (
        "aws_acm_certificate_validation.test", "aws_acm_certificate_validation.viewer", "aws_route53_record.validation"))
    names = ("issuer_key_sha256 acl_role_arn processor_role_arn version_read_arn "
             "acl_api_id acl_api_url alarm_names console_api_endpoint_disabled console_api_origin console_bucket_name "
             "console_distribution_id console_url deploy_role_arn issuer_url keycloak_alb_dns_name keycloak_service_name "
             "processor_api_id processor_api_url table_names test_certificate_arn viewer_certificate_arn ws_url").split()
    image = workload_fixture()["keycloak_image_digest"]
    for row in changes:
        kind, name = row["type"], row["name"]
        value = row["change"]["after"]
        if kind == "aws_subnet":
            value.update(id=name+str(row["index"]), map_public_ip_on_launch=False)
        if kind == "aws_security_group":
            value.update(id=name)
            if name == "app":
                value.update(ingress=[dict(protocol="tcp", from_port=8080, to_port=8080, self=False,
                                           security_groups=["alb"], cidr_blocks=[], ipv6_cidr_blocks=[],
                                           prefix_list_ids=[])])
        if kind == "aws_internet_gateway":
            value.update(id="igw-test")
        if kind == "aws_route_table":
            value.update(id="route-"+name)
            if name == "public":
                value.update(route=[dict(cidr_block="0.0.0.0/0", gateway_id="igw-test", nat_gateway_id="")])
        if kind == "aws_route_table_association":
            value.update(subnet_id=name+str(row["index"]), route_table_id="route-"+name)
        if kind == "aws_lb":
            value.update(security_groups=["alb"], arn="lb")
        if kind == "aws_lb_target_group":
            value.update(arn="target")
        if kind == "aws_wafv2_web_acl":
            value.update(arn="acl")
        if kind == "aws_wafv2_web_acl_association":
            value.update(resource_arn="lb", web_acl_arn="acl")
        if kind == "aws_lb_listener":
            value.update(arn="https", load_balancer_arn="lb", protocol="HTTPS", port=443, certificate_arn="regional",
                         default_action=[dict(type="fixed-response", fixed_response=[dict(status_code="403")],
                                              forward=[], target_group_arn=None)])
        if kind == "aws_api_gateway_domain_name":
            value.update(regional_certificate_arn="regional")
        if kind == "aws_apigatewayv2_domain_name":
            value.update(domain_name_configuration=[dict(certificate_arn="regional")])
        if kind == "aws_cloudfront_distribution":
            value.update(viewer_certificate=[dict(acm_certificate_arn="viewer")])
        if kind == "aws_s3_object" and name == "config":
            value.update(key="config.json")
        if kind == "aws_route53_record" and name != "validation":
            value.update(alias=[dict(name="old.example", zone_id="ZTARGET", evaluate_target_health=False)])
        if kind == "aws_lb_listener_rule":
            paths = ("/realms/acq-test/protocol/openid-connect/*", "/realms/acq-test/login-actions/*",
                     "/realms/acq-test/.well-known/*", "/resources/*", "/.well-known/*")
            value.update(listener_arn="https", priority=10+row["index"],
                         action=[dict(type="forward", target_group_arn="target", forward=[])],
                         condition=[dict(path_pattern=[dict(values=[paths[row["index"]]])], host_header=[]),
                                    dict(host_header=[dict(values=["auth.test.example"])], path_pattern=[])])
            if existing and row["index"] == 4:
                value["action"] = [dict(type="forward", forward=[dict(target_group=[dict(arn="target", weight=1)])])]
        if name in ("alb_https", "endpoints_from_vpc"):
            value.update(security_group_id=name.split("_")[0])
        if kind == "aws_ecs_service":
            value.update(launch_type="FARGATE", network_configuration=[
                dict(assign_public_ip=True, security_groups=["app"], subnets=["public0","public1"])])
        if kind == "aws_ecs_task_definition":
            value.update(runtime_platform=[dict(cpu_architecture="X86_64", operating_system_family="LINUX")],
                         container_definitions=json.dumps([dict(name="keycloak", image=image)]))
        if kind == "aws_db_subnet_group":
            value.update(subnet_ids=["private0","private1"])
        if kind == "aws_rds_cluster_instance":
            value.update(publicly_accessible=False)
        if name in ("app_from_alb", "db_from_app", "app_to_https", "alb_to_tasks"):
            port, group, peer = {"app_from_alb": (8080,"app","alb"), "db_from_app": (5432,"db","app"),
                                 "alb_to_tasks": (8080,"alb","app"),
                                 "app_to_https": (443,"app",None)}[name]
            value.update(ip_protocol="tcp", from_port=port, to_port=port, security_group_id=group,
                         referenced_security_group_id=peer, cidr_ipv4=None if peer else "0.0.0.0/0")
    outputs = {key: dict(sensitive=False, type="string", value=key) for key in names}
    outputs["deploy_role_arn"].update(type="dynamic", value=None)
    outputs["console_api_endpoint_disabled"].update(type="bool", value=True)
    outputs["table_names"].update(type=["object", {"events": "string"}], value={"events": "test-events"})
    outputs["alarm_names"].update(type=["tuple", ["string"]], value=["alarm"])
    return dict(checks=checks, variables=dict(keycloak_image_digest=dict(value=image),
                                              keycloak_task_cpu_architecture=dict(value="X86_64")),
                planned_values=dict(root_module=root, outputs=outputs),
                output_changes={key: dict(actions=["no-op" if existing or key == "deploy_role_arn" else "create"],
                                          before=outputs[key]["value"] if existing else None,
                                          after=outputs[key]["value"], after_unknown=False,
                                          before_sensitive=False, after_sensitive=False)
                                for key in names})


def pending_render(plan, inputs):
    """Synthetic first request: only ACM's DNS tuple is not yet available."""
    external = inputs["external_validation"]
    config = []
    plan["configuration"] = {"root_module": {"resources": config}}
    resources = plan["planned_values"]["root_module"]["resources"]
    checks = {row["address"]["to_display"]: row for row in plan["checks"]}
    for item in list(plan["resource_changes"]):
        kind, name = item["type"], item["name"]
        address = item["address"]
        if kind not in ("aws_acm_certificate", "aws_acm_certificate_validation") and address != "aws_route53_record.validation[0]":
            continue
        view = next(r for r in resources if r["address"] == address)
        group = address[:-3]
        dns = kind == "aws_route53_record"
        no_record = external or (inputs["existing_certificate"] and inputs["viewer_certificate"])
        if (no_record if dns else inputs["existing_certificate" if name == "test" else "viewer_certificate"]):
            resources.remove(view)
            plan["resource_changes"].remove(item)
            if group in checks:
                del checks[group]["instances"]
            continue
        config.append(dict(address=group, provider_config_key="aws.us_east_1" if name == "viewer" else "aws"))
        item["provider_name"] = view["provider_name"] = "registry.terraform.io/hashicorp/aws"
        if item["change"]["actions"] == ["no-op"]:
            continue
        if dns:
            refs = dict(name="local.challenges[0][0]", records="local.challenges[0][1]", zone_id="var.dns_zone_id")
            item["change"]["after_unknown"].update(records=[True])
        elif kind == "aws_acm_certificate":
            refs = dict(domain_name="var.base_domain")
            wildcard = "*." + inputs["base_domain"]
            item["change"].update(after=dict(domain_name=wildcard, validation_method="DNS",
                                             domain_validation_options=[dict(domain_name=wildcard)]),
                                  after_unknown=dict(arn=True, domain_validation_options=[
                                      dict(resource_record_name=True, resource_record_type=True, resource_record_value=True)]))
        else:
            refs = dict(certificate_arn=f"aws_acm_certificate.{name}[0].arn",
                        validation_record_fqdns="local.validation_names")
            item["change"].update(after={"validation_record_fqdns": [external[0]]} if external else {},
                                  after_unknown={"certificate_arn": True, "validation_record_fqdns": [False]} if external else
                                  {"certificate_arn": True, "validation_record_fqdns": [True]})
        config[-1]["expressions"] = {k: {"references": [v]} for k, v in refs.items()}
        view["values"] = item["change"]["after"].copy()
        if dns or (external and group in checks):
            checks[group]["status"] = checks[group]["instances"][0]["status"] = "unknown"


class ChallengePredicates(unittest.TestCase):
    @unittest.skipUnless(shutil.which("terraform"), "offline Terraform console unavailable")
    def test_lifecycle_predicates_before_dns_use(self):
        # Evaluate the shipped locals and conditions with literal ACM responses.
        # No provider, backend, initialization or product plan.
        source = (Path(__file__).resolve().parents[1] / "infra/terraform/test-diagnostic/certificate.tftpl").read_text()
        body = source[source.index("  options ="):source.index("  validation_names")]
        body = body.replace("concat(aws_acm_certificate.test, aws_acm_certificate.viewer)", "local.certificates")
        conditions = re.findall(r"^      condition\s+= (.+)$", source, re.M)
        destination = re.findall(r"^  (?:name|records)\s+= (.+)$", source, re.M)
        count, = re.findall(r"^  count\s+= (.+)$", source[source.index('resource "aws_route53_record"'):].split("  zone_id")[0], re.M)
        self.assertEqual(len(conditions), 3)
        self.assertEqual(len(destination), 2)
        option = dict(domain_name="*.test.example", resource_record_type="CNAME",
                      resource_record_name="_" + "a"*32 + ".test.example.",
                      resource_record_value="_" + "b"*32 + ".xyz.acm-validations.aws.")
        external = [option[k][:-1] for k in ("resource_record_name", "resource_record_value")]
        with TemporaryDirectory() as directory:
            def evaluate(options, evidence=None, reused=None, expressions=conditions):
                certs = [dict(domain_validation_options=[] if option is None else [option]) for option in options]
                text = ('variable "base_domain" { default = "test.example" }\n'
                        'variable "external_validation" {\n  type = tuple([string,string])\n'
                        f'  default = {json.dumps(evidence)}\n}}\n'
                        'variable "reused_challenge" {\n  type = tuple([string,string,string])\n'
                        f'  default = {json.dumps(reused)}\n}}\n'
                        f'locals {{\n  certificates = {json.dumps(certs)}\n{body}}}\n')
                (Path(directory) / "main.tf").write_text(text)
                response = subprocess.run(["terraform", "console"], cwd=directory, check=True,
                                          env=dict(HOME=directory, CHECKPOINT_DISABLE="1", PATH=os.environ["PATH"]),
                                          input="jsonencode([" + ",".join(expressions) + "])\n",
                                          text=True, capture_output=True)
                return json.loads(json.loads(response.stdout))

            self.assertEqual(evaluate([option, option]), [True, True, True])
            self.assertEqual(evaluate([option, option], expressions=destination), [external[0], [external[1]]])
            # Null required arguments still fail provider PLAN if count is one.
            for options in ([option, None], [None, option], [None, None], [None], []):
                self.assertEqual(evaluate(options, expressions=[count]), [0])
            for options in ([option], [option, option]):
                self.assertEqual(evaluate(options, expressions=[count]), [1])
                self.assertEqual(evaluate(options, external, expressions=[count]), [0])
            self.assertEqual(evaluate([None, option | dict(resource_record_type="TXT")])[1:], [False, False])
            reused = [external[0], "CNAME", external[1]]
            self.assertEqual(evaluate([option], external, reused), [True, True, True])
            self.assertEqual(evaluate([option], reused=reused), [True, True, True])
            self.assertEqual(evaluate([option]), [True, True, True])
            self.assertEqual(evaluate([option], external), [True, True, True])
            for missing in (None, option | {"resource_record_name": None}, option | {"resource_record_value": None}):
                self.assertEqual(evaluate([missing], external), [True, True, True])
                self.assertEqual(evaluate([missing, option]), [True, True, True])
                self.assertEqual(evaluate([option, missing], expressions=destination), [None, None])
            partial = option | {"resource_record_value": None, "resource_record_name": "_" + "c"*32 + ".test.example"}
            self.assertFalse(evaluate([partial, option])[0])
            self.assertFalse(evaluate([partial], external)[1])
            self.assertFalse(evaluate([None], external, [external[0], "CNAME", "other"])[1])
            self.assertFalse(evaluate([option], reused=[external[0], "TXT", external[1]])[0])
            for field, value in (("resource_record_type", "TXT"), ("domain_name", "*.other.example"),
                                 ("resource_record_name", "_" + "a"*32 + ".other.example."),
                                 ("resource_record_value", "_" + "b"*32 + ".acm-validations.aws.invalid."),
                                 ("resource_record_name", "_" + "c"*32 + ".test.example."),
                                 ("resource_record_value", "_" + "c"*32 + ".xyz.acm-validations.aws.")):
                with self.subTest(field=field, value=value):
                    other = option | {field: value}
                    self.assertEqual(evaluate([option, other]), [False, True, True])
                    self.assertEqual(evaluate([other], external, reused)[1:], [False, False])
                    self.assertFalse(evaluate([other], reused=reused)[0])


class PolicyStatusChecks(unittest.TestCase):
    absent = ("An error occurred (NoSuchBucketPolicy) when calling the "
              "GetBucketPolicyStatus operation: The bucket policy does not exist")
    private = '{"PolicyStatus":{"IsPublic":false}}'

    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.cli = root / "aws"
        self.env = {"PATH": str(root)}
        self.enterContext(patch.dict(os.environ, self.env, clear=True))
        self.blocks = dict.fromkeys(("BlockPublicAcls", "IgnorePublicAcls",
                                     "BlockPublicPolicy", "RestrictPublicBuckets"), True)

    def policy_reader(self, reader, code, out, err):
        # Real process, isolated PATH. Only the policy call reaches the executable.
        self.cli.write_text(f"""#!{sys.executable}
import sys
assert 's3api' in sys.argv and 'get-bucket-policy-status' in sys.argv
sys.stdout.write({out!r})
sys.stderr.write({err!r})
sys.exit({code})
""")
        self.cli.chmod(0o700)
        self.calls = []

        def read(service, action, *args):
            self.calls.append(action)
            if action == "get-bucket-policy-status":
                if reader == "product":
                    raw = deploy_product.aws(service, action, *args)
                    return provision.strict_json(raw) if raw.strip() else {}
                return provision.aws_json(self.env, reader, service, action, *args,
                                          timeout=12 if reader == "Test state recovery" else 30)
            return {
                "get-bucket-location": {"LocationConstraint": provision.REGION},
                "get-bucket-versioning": {"Status": "Enabled"},
                "get-bucket-encryption": {"ServerSideEncryptionConfiguration": {"Rules": [
                    {"ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}]}},
                "get-public-access-block": {"PublicAccessBlockConfiguration": self.blocks},
            }[action]

        return read

    def verify(self, reader, code, out, err, *, backend=True):
        checked = self.policy_reader(reader, code, out, err)
        provision.verify_private_bucket(checked, ("--bucket", "fixture"), backend=backend)

    def test_policy_readers(self):
        denied = self.absent.replace("NoSuchBucketPolicy", "AccessDenied") + " private-detail"
        for reader in ("Test provisioning readback", "Test state recovery", "product"):
            with self.subTest(reader=reader):
                self.verify(reader, 0, self.private, "")
                self.verify(reader, 254, "", self.absent)
                self.verify(reader, 254, "", "\naws: [ERROR]: " + self.absent + "\n")
                self.verify(reader, 254, "", "\r\n" + self.absent + "\r\n")
                with self.assertRaises(provision.NoBucketPolicy):
                    self.verify(reader, 254, "", self.absent, backend=False)
                with self.assertRaisesRegex(provision.PlanError, "AccessDenied") as exc:
                    self.verify(reader, 254, "", denied)
                self.assertNotIn("private-detail", str(exc.exception))
                for code, out, err in (
                    (0, self.private.replace("false", "true"), ""), (0, "", ""), (0, "{", ""),
                    (0, '{"PolicyStatus":{"IsPublic":true,"IsPublic":false}}', ""),
                    (0, self.private, self.absent), (255, "", self.absent),
                    (254, self.private, self.absent), (254, "", "404"),
                    (254, "", self.absent.replace("NoSuchBucketPolicy", "NoSuchBucket")),
                    (254, "", self.absent.replace("GetBucketPolicyStatus", "GetBucketPolicy")),
                    (254, "", self.absent + "\n" + denied), (254, "", self.absent + " " + denied),
                    (254, "", self.absent.split(":")[0] + ": Access Denied"),
                    (254, "", self.absent.split(":")[0] + ": Not found."),
                    (254, "", self.absent + " "), (254, "", "\n\n" + self.absent),
                    (254, "", self.absent + "\n\n"), (254, "", self.absent + "\0"),
                    (254, "", "aws: [ERROR]: " + self.absent + "; unknown"),
                    (254, "", "private-detail\n" + self.absent), (254, "", self.absent.split(":")[0]),
                ):
                    logs = io.StringIO()
                    with (self.subTest(code=code, out=out, err=err), redirect_stdout(logs), redirect_stderr(logs),
                          self.assertRaises((provision.PlanError, ReleaseRefused, ValueError)) as exc):
                        self.verify(reader, code, out, err)
                    self.assertNotIn("private-detail", logs.getvalue() + str(exc.exception))

    def test_uncertain_policy_stops_before_state_on_first_read_and_recheck(self):
        header, absence = self.absent.split(": ")
        for reader in ("Test provisioning readback", "Test state recovery", "product"):
            for message in (
                "HTTP 403: Permission denied",
                absence + "; HTTP 503 Service Unavailable",
                "RequestTimeout: Your socket connection to the server was not read from or written to "
                "within the timeout period.",
                "User is not authorized to perform: s3:GetBucketPolicyStatus on resource: CANARY",
                absence + "; HTTP 403 CANARY",
                absence + "; RequestTimeout CANARY",
                absence + "; (ExpiredToken) CANARY",
            ):
                for recheck in (False, True):
                    logs = io.StringIO()
                    with (self.subTest(reader=reader, message=message, recheck=recheck),
                          patch.object(provision, "state_version", return_value=None) as state,
                          redirect_stdout(logs), redirect_stderr(logs)):
                        args = (self.env, None, {"state_key": "fixture"}, ("--bucket", "fixture"))
                        if recheck:
                            provision.observe_backend(self.policy_reader(reader, 254, "", self.absent), *args)
                            state.assert_called_once()
                        read = self.policy_reader(reader, 254, "", header + ": " + message)
                        with self.assertRaisesRegex(provision.PlanError, "request failed$") as exc:
                            provision.observe_backend(read, *args)
                        self.assertEqual(state.call_count, int(recheck))
                        self.assertEqual(logs.getvalue(), "")
                        for detail in (header, message, "CANARY"):
                            self.assertNotIn(detail, str(exc.exception))

    def test_missing_block_stops_before_status(self):
        for key in list(self.blocks):
            del self.blocks[key]
            with self.assertRaisesRegex(ReleaseRefused, "public access blocks"):
                self.verify("Test provisioning readback", 254, "", self.absent)
            self.assertNotIn("get-bucket-policy-status", self.calls)
            self.blocks[key] = True


class ProvisioningChecks(unittest.TestCase):
    def test_only_service_confirmed_missing_issuer_policy_is_distinct(self):
        from terraform_test_plan import MissingIssuerSource
        args = ("iam", "get-role-policy", "--role-name", "acq-sim-test-issuer",
                "--policy-name", "test-issuer-source")
        absent = b"An error occurred (NoSuchEntity) when calling the GetRolePolicy operation: Not found"
        for code, out, err in ((254, b"", absent), (254, b"", absent.replace(b"NoSuchEntity", b"AccessDenied")),
                               (254, b"", absent+b"\nextra"), (1, b"", absent), (254, b"{}", absent)):
            with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], code, out, err)):
                with self.assertRaises(provision.PlanError) as exc:
                    provision.aws_json({}, "TEST issuer readback", *args)
                self.assertEqual(isinstance(exc.exception, MissingIssuerSource), (code, out, err) == (254, b"", absent))

    def test_storage_key_unknown_is_only_for_absent_create_values(self):
        storage = provision.release_storage
        rows, views = [], []
        for kind, values in storage_fixture().items():
            address = kind + ".release"
            rows.append(change(address, values, kind) | {"name": "release", "deposed": "old"})
            views.append(dict(address=address, mode="managed", type=kind, values=deepcopy(values)))
        plan = saved_plan(rows)
        plan["planned_values"] = dict(root_module=dict(resources=views))
        encryption, planned = computed_encryption(plan)
        field = "apply_server_side_encryption_by_default"
        after, view, mask = (values["rule"][0][field][0] for values in
                             (encryption["after"], planned, encryption["after_unknown"]))
        storage.changes(plan, BACKEND, True)
        with patch.dict(plan, prior_state={"values": {"root_module": {"resources": views[:1]}}}):
            with self.assertRaisesRegex(provision.PlanError, "create prior state"):
                storage.changes(plan, BACKEND, True)
        for target, key, invalid in (
            (after, "kms_master_key_id", ("key", " ", "", False, 0, [], {})),
            (view, "kms_master_key_id", ("key", "", False)),
            (mask, "kms_master_key_id", (0, 1, None, "true", {"hidden": True}, [True])),
            (after, "sse_algorithm", ("aws:kms", "aws:kms:dsse", None)),
            (mask, "sse_algorithm", (True, 0)),
            (encryption["after"], "rule", ([], [encryption["after"]["rule"][0]] * 2)),
            (encryption["after_unknown"]["rule"][0], field, (True, [], [mask, mask])),
            (encryption["after_unknown"], "region", (True, None)),
            (encryption, "actions", (["update"], ["delete", "create"])),
        ):
            for value in invalid:
                with (self.subTest(key=key, value=value), patch.dict(target, {key: value}),
                      self.assertRaises(provision.PlanError)):
                    storage.changes(plan, BACKEND, True)

        # A refresh with just the key pending is not a verified no-op.
        del after["kms_master_key_id"]
        encryption["after_unknown"] = {"rule": [{field: [{"kms_master_key_id": True}]}]}
        for row in rows:
            row["change"].update(actions=["no-op"], before=deepcopy(row["change"]["after"]))
        plan["prior_state"] = {"values": deepcopy(plan["planned_values"])}
        with self.assertRaisesRegex(provision.PlanError, "no-op encryption key mask"):
            storage.changes(plan, BACKEND, False)
        encryption["after_unknown"] = {}
        storage.changes(plan, BACKEND, False)
        plan["prior_state"]["values"]["root_module"]["resources"][0]["values"]["bucket"] = "other"
        with self.assertRaisesRegex(provision.PlanError, "no-op prior state"):
            storage.changes(plan, BACKEND, False)

    def check_bucket(self, backend, rules, **overrides):
        responses = {
            "get-bucket-location": {"LocationConstraint": provision.REGION},
            "get-bucket-encryption": {"ServerSideEncryptionConfiguration": {"Rules": rules}},
            "get-public-access-block": {"PublicAccessBlockConfiguration": dict.fromkeys(
                ("BlockPublicAcls", "IgnorePublicAcls", "BlockPublicPolicy", "RestrictPublicBuckets"), True)},
            "get-bucket-policy-status": {"PolicyStatus": {"IsPublic": False}},
        }
        if not backend:
            responses["get-bucket-versioning"] = {"Status": "Enabled"}
        responses.update(overrides)
        provision.verify_private_bucket(lambda service, action, *args: responses[action], (), backend=backend)

    def test_bucket_key_preference_and_sse_c_block_are_independent(self):
        for backend in (True, False):
            for preference in ({}, {"BucketKeyEnabled": True}, {"BucketKeyEnabled": False}):
                for blocked in ({}, {"BlockedEncryptionTypes": {"EncryptionType": ["SSE-C"]}},
                                {"BlockedEncryptionTypes": {"EncryptionType": ["NONE"]}}):
                    with self.subTest(backend=backend, preference=preference, blocked=blocked):
                        rule = {"ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}
                        self.check_bucket(backend, [rule | preference | blocked])

    def test_bucket_rejects_ambiguous_or_malformed_encryption(self):
        default = "ApplyServerSideEncryptionByDefault"
        rule = {default: {"SSEAlgorithm": "AES256"}, "BucketKeyEnabled": True}
        invalid = [
            None, [], rule, [None], [rule, rule], [{}], [{default: None}],
            [{default: {"SSEAlgorithm": "aws:kms"}}], [{default: {"SSEAlgorithm": "aws:kms:dsse"}}],
            [rule | {default: rule[default] | {"KMSMasterKeyID": "private-value"}}],
            [rule | {"KMSMasterKeyID": None}],
        ]
        invalid.extend([rule | {"BucketKeyEnabled": v}] for v in (None, 0, 1, "true", [], {}))
        invalid.extend([rule | {"BlockedEncryptionTypes": v}] for v in (
            None, {}, ["SSE-C"], {"EncryptionType": "SSE-C"}, {"EncryptionType": []},
            {"EncryptionType": ["SSE-C", "NONE"]}, {"EncryptionType": ["aws:kms"]}))
        for backend, role in ((True, "backend"), (False, "release")):
            for rules in invalid:
                with self.subTest(role=role, rules=rules):
                    with self.assertRaisesRegex(provision.PlanError, role) as exc:
                        self.check_bucket(backend, rules)
                    self.assertNotIn("private-value", str(exc.exception))

    def test_bucket_requires_boolean_privacy_proof(self):
        rules = [{"ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}]
        flags = dict.fromkeys(("BlockPublicAcls", "IgnorePublicAcls", "BlockPublicPolicy", "RestrictPublicBuckets"), 1)
        with self.assertRaisesRegex(ReleaseRefused, "public access blocks"):
            self.check_bucket(True, rules, **{"get-public-access-block": {"PublicAccessBlockConfiguration": flags}})
        for response in ({}, {"PolicyStatus": None}, {"PolicyStatus": {}}, {"PolicyStatus": {"IsPublic": 0}}):
            with self.subTest(response=response), self.assertRaisesRegex(ReleaseRefused, "policy status"):
                self.check_bucket(True, rules, **{"get-bucket-policy-status": response})

    def test_legacy_enrollment_cannot_replace_product_pins(self):
        from test_terraform_test_plan import OPTIONAL_FIXTURE
        with self.assertRaisesRegex(ReleaseRefused, "Keycloak"):
            provision.product_release(workload_fixture() | OPTIONAL_FIXTURE)

    def test_resolve_single_publication_without_package_receipt(self):
        run = {"total_count": 1, "workflow_runs": [{"id": 101}]}
        published = {"Key": ARTIFACT["key"], "VersionId": ARTIFACT["version"], "IsLatest": True}
        inputs = {"release_artifact_bucket_name": ARTIFACT["bucket"]}
        with (patch.object(provision, "github", return_value=run),
              patch.object(provision, "candidate_zip", return_value=(Path("lambda.zip"), "105", "b"*64)),
              patch.object(provision, "history", return_value=([published], [])) as history,
              patch.object(provision, "verify_artifact", return_value=ARTIFACT) as verify):
            def resolve():
                return provision.resolve_package(None, None, BACKEND, inputs, "a"*40)
            self.assertEqual(resolve(), (ARTIFACT, ["101", "105"]))
            verify.assert_called_once()
            for invalid in (([], []), ([published, published], []), ([published], [published])):
                history.return_value = invalid
                with self.assertRaisesRegex(ReleaseRefused, "immutable publication"):
                    resolve()
            run["total_count"] = 2
            with self.assertRaisesRegex(ReleaseRefused, "ambiguous initial CI"):
                resolve()

    def test_fresh_create_only_stack_pins_every_function_and_disables_activation(self):
        inputs = dict.fromkeys(provision.RELEASE_FUNCTIONS.values(), ARTIFACT)
        code = {"s3_bucket": ARTIFACT["bucket"], "s3_key": ARTIFACT["key"],
                "s3_object_version": ARTIFACT["version"], "source_code_hash": ARTIFACT["sha256_b64"]}
        plan = saved_plan([change(address, code, "aws_lambda_function") for address in provision.RELEASE_FUNCTIONS]
                          + [change(provision.CONSOLE_SWITCH, {"code": "return request;"}, "aws_cloudfront_function")])
        plan["prior_state"] = {"values": {"root_module": {"resources": [
            {"mode": "data", "type": "aws_region", "name": "current", "values": {"name": "us-east-2"}}
        ]}}}
        signing_fixture(plan, False)
        self.assertEqual(len(provision.check_plan(plan, BACKEND, inputs, True, None, {})), 3)
        with self.assertRaisesRegex(ReleaseRefused, "inconsistent"):
            provision.check_plan(plan, BACKEND, inputs, False, None, {})
        provider = change("module.identity.aws_iam_openid_connect_provider.github[0]", {},
                          "aws_iam_openid_connect_provider")
        with self.assertRaisesRegex(provision.PlanError, "deployment identity"):
            provision.check_plan(saved_plan(plan["resource_changes"] + [provider]), BACKEND, inputs, True, None, {})
        for index, update in (
            (0, {"actions": ["update"]}), (0, {"actions": ["delete", "create"]}),
            (0, {"importing": {"id": "existing"}}),
            (1, {"after": code | {"s3_object_version": "wrong"}}),
            (3, {"after": {"code": "/releases/test/digest"}}),
        ):
            unsafe = deepcopy(plan)
            unsafe["resource_changes"][index]["change"].update(update)
            with self.assertRaises(ReleaseRefused):
                provision.check_plan(unsafe, BACKEND, inputs, True, None, {})

    def test_update_code_and_denied_changes(self):
        inputs = dict.fromkeys(provision.RELEASE_FUNCTIONS.values(), ARTIFACT)
        code = {field: ARTIFACT[key] for field, key in provision.CODE_FIELDS.items()}
        changes = [change(a, code, "aws_lambda_function") for a in provision.RELEASE_FUNCTIONS]
        changes.append(change(provision.CONSOLE_SWITCH, {"code": "inactive"}, "aws_cloudfront_function"))
        for item in changes:
            item["change"].update(before=item["change"]["after"].copy(), actions=["no-op"])
        changes[0]["change"].update(actions=["update"], before=code | {"s3_object_version": "old"})
        plan = saved_plan(changes)

        def check(candidate):
            return provision.check_plan(candidate, BACKEND | {"state": {"serial": 2}}, inputs, False, None, {})

        signing_fixture(plan, True)
        self.assertEqual(check(plan), [ARTIFACT])
        resources = [dict(mode="managed", type=row["type"], name=row["address"].split(".")[1],
                          instances=[dict(attributes=row["change"]["after"], status="tainted", deposed="old")])
                     for row in changes[-2:]]
        inventory = check_issuer_state(dict(resources=resources), BACKEND["account"], provision.PlanError)
        # Even internally consistent refreshed views cannot silently lose or replace the key.
        for replacement in (False, True):
            unsafe = deepcopy(plan)
            if replacement:
                unsafe = json.loads(json.dumps(unsafe).replace("000000000001", "000000000002"))
            else:
                unsafe["prior_state"]["values"]["root_module"]["resources"].clear()
                for row in unsafe["resource_changes"][-2:]:
                    row["change"].update(before=None, actions=["create"])
                key, source = [r["change"] for r in unsafe["resource_changes"][-2:]]
                del key["after"]["arn"], key["after"]["key_id"], source["after"]["policy"]
                source["after_unknown"] = {"policy": True}
            with self.assertRaises(provision.PlanError):
                provision.check_plan(unsafe, BACKEND | {"state": {"issuer": inventory}}, inputs, False, None, {})
        for subset in ([], resources[:1], resources[1:]):
            self.assertEqual(len(check_issuer_state(dict(resources=subset), BACKEND["account"], provision.PlanError)),
                             len(subset))
        for subset in (resources*2, [resources[0] | {"instances": []}], [resources[1] | {"module": "module.other"}]):
            with self.assertRaises(provision.PlanError):
                check_issuer_state(dict(resources=subset), BACKEND["account"], provision.PlanError)
        for index, delta in [(-2,dict(actions=["create"],before=None)),(-1,dict(actions=["update"])),
                             (-2,dict(after_unknown={"policy":True}))]:
            unsafe = deepcopy(plan)
            unsafe["resource_changes"][index]["change"].update(delta)
            with self.assertRaises(provision.PlanError):
                check(unsafe)
        for index, old, new in [(-2,"ED25519_SHA_512","other"),(-2,"test-issuer","test-processor"),
                                (-1,"ArnNotEquals","ArnEquals"),(-1,"test-issuer","test-network")]:
            unsafe = deepcopy(plan)
            row = unsafe["resource_changes"][index]["change"]
            for values in (row["before"],row["after"],unsafe["prior_state"]["values"]["root_module"]["resources"][index]["values"]):
                values["policy"] = values["policy"].replace(old,new)
            with self.assertRaises(provision.PlanError):
                check(unsafe)
        changes[0]["change"]["before"] = code | {"timeout": 1}
        changes[0]["deposed"] = "old"
        self.assertEqual(check(plan), [])
        for actions in (["delete"], ["delete", "create"], ["forget"]):
            unsafe = deepcopy(plan)
            unsafe["resource_changes"][0]["change"]["actions"] = actions
            with self.assertRaises(ReleaseRefused):
                check(unsafe)
        unsafe = deepcopy(plan)
        unsafe["resource_changes"][0]["previous_address"] = "old"
        with self.assertRaises(ReleaseRefused):
            check(unsafe)
        with self.assertRaises(ReleaseRefused):
            check(plan | {"resource_drift": [{}]})
        changes[3]["change"].update(actions=["update"], after={"code": "/releases/test/new"})
        with self.assertRaises(ReleaseRefused):
            check(plan)

    def test_legacy_history_in_child_state_or_either_plan_side_stops(self):
        args = BACKEND["role"], ReleaseRefused, BACKEND["state_bucket"]
        for kind, values in [("aws_secretsmanager_secret", {}), ("aws_secretsmanager_secret_version", {}),
                             ("aws_iam_role_policy", {"name": "read-history-cursor"}),
                             ("aws_lambda_function", {"environment": [{"variables": {"HISTORY_CURSOR_KEY_ID": "x"}}]})]:
            resource = change(f"module.api.{kind}.renamed", values, kind)
            child = {"resources": [dict(resource, values=values)]}
            with self.assertRaises(ReleaseRefused):
                guard_plan({"prior_state": {"values": {"root_module": {"child_modules": [child]}}}}, *args)
            for actions in (["create"], ["no-op"], ["delete"], ["delete", "create"]):
                resource["change"].update(actions=actions, before=None if actions == ["create"] else values,
                                          after=None if actions == ["delete"] else values)
                with self.assertRaises(ReleaseRefused):
                    guard_plan(saved_plan([resource]), *args)

    def test_protected_backend_in_prior_state_and_both_change_sides(self):
        for kind in ("aws_s3_bucket", "aws_s3_bucket_policy", "aws_s3_bucket_versioning", "aws_s3_object"):
            values = {"bucket": BACKEND["state_bucket"]}
            resource = change(f"module.console.{kind}.console", values, kind)
            args = BACKEND["role"], ReleaseRefused, BACKEND["state_bucket"]
            with self.assertRaises(ReleaseRefused):
                guard_state({"resources": [dict(resource, instances=[{"attributes": values}])]}, *args)
            with self.assertRaises(ReleaseRefused):
                guard_plan(saved_plan([resource]), *args)
            resource["change"].update(before=values, after={})
            with self.assertRaises(ReleaseRefused):
                guard_plan(saved_plan([resource]), *args)
            with self.assertRaises(ReleaseRefused):
                guard_plan({"prior_state": {"values": {"root_module": {
                    "resources": [dict(resource, values=values)]}}}}, *args)
        guard_plan(saved_plan([change("module.api.aws_iam_role.console", {"name": "runtime"}, "aws_iam_role")]),
                   *args)

    @patch.object(provision.subprocess, "run")
    def test_only_explicit_bucket_absence_is_fresh(self, run):
        result = run.return_value
        result.returncode = 254
        result.stdout = b""
        result.stderr = BUCKET_ABSENT
        provision.verify_absent_bucket({}, ())
        result.stderr = b"\naws: [ERROR]: " + BUCKET_ABSENT + b"\n"
        provision.verify_absent_bucket({}, ())
        for status, message in ((0, b""), (254, b"AccessDenied"), (1, result.stderr)):
            result.returncode, result.stderr = status, message
            with self.assertRaises(ReleaseRefused):
                provision.verify_absent_bucket({}, ())

    @patch.object(provision, "verify_private_bucket")
    def test_fresh_requires_complete_history_and_no_current_lock(self, _private):
        key = BACKEND["state_key"]
        bucket = ("--bucket", BACKEND["state_bucket"])
        listing = {"Name": bucket[1], "Prefix": key, "IsTruncated": False}
        read = MagicMock(return_value=listing)
        self.assertIsNone(provision.observe_backend(read, {}, None, BACKEND, bucket))
        mixed = [dict(Key=key, VersionId="null", IsLatest=False),
                 dict(Key=key, VersionId="v2", IsLatest=True)]
        read.return_value = listing | {"Versions": mixed}
        self.assertEqual(provision.state_version(read, bucket, key), "v2")
        with self.assertRaises(ReleaseRefused):
            provision.history(read, bucket, key)
        lock = {"Key": key + ".tflock", "IsLatest": True, "VersionId": "new"}
        read.return_value = listing | {"Versions": [lock | {"IsLatest": False, "VersionId": "old"}],
                             "DeleteMarkers": [lock]}
        self.assertIsNone(provision.observe_backend(read, {}, None, BACKEND, bucket))
        for bad in ({"Versions": [lock]}, {"Versions": [lock | {"Key": key, "IsLatest": False}]},
                    {"Versions": [dict(lock, VersionId="null")]},
                    {"Versions": [dict(mixed[0], IsLatest=True), mixed[1]]},
                    {"DeleteMarkers": [lock | {"Key": key}]},
                    {"DeleteMarkers": [lock | {"Key": key + ".test-release"}]},
                    {"Versions": [lock | {"Key": key}, lock | {"Key": key, "IsLatest": False}]},
                    {"Versions": [lock | {"Key": key + ".test-release"}]},
                    {"Prefix": "wrong"}, {"Name": "wrong"}, {"NextToken": "unread"},
                    {"IsTruncated": True}, {"IsTruncated": None}):
            read.return_value = listing | bad
            with self.assertRaises(ReleaseRefused):
                provision.observe_backend(read, {}, None, BACKEND, bucket)
        read.side_effect = provision.PlanError("denied")
        with self.assertRaises(provision.PlanError):
            provision.observe_backend(read, {}, None, BACKEND, bucket)

    def test_identity_state_and_plan_refuse_existing_or_imported_ownership(self):
        role = BACKEND["role"]
        for kind in ("aws_iam_role", "aws_iam_policy", "aws_iam_role_policy_attachment",
                     "aws_iam_openid_connect_provider"):
            item = change(f"module.identity.{kind}.deploy", {}, kind)
            with self.assertRaises(ReleaseRefused):
                guard_plan(saved_plan([item]), role, ReleaseRefused)
            with self.assertRaises(ReleaseRefused):
                guard_state({"resources": [dict(item, module="module.identity", name="deploy",
                                                instances=[])]}, role, ReleaseRefused)
        item = change("module.api.aws_iam_role_policy_attachment.runtime",
                      {"role": "FixtureWriter"}, "aws_iam_role_policy_attachment")
        with self.assertRaises(ReleaseRefused):
            guard_plan(saved_plan([item]), role, ReleaseRefused)

    def test_versioned_dependencies_match_both_arns_and_code(self):
        inputs = workload_fixture()
        pins = {"acl": "b"*64, "processor": "c"*64}
        responses = []
        for name, pin in pins.items():
            responses.append({"FunctionArn": f"arn:aws:lambda:us-east-2:{BACKEND['account']}:function:test-{name}:3",
                              "CodeSha256": base64.b64encode(bytes.fromhex(pin)).decode(), "State": "Active"})
        inputs["aws_account_id"] = BACKEND["account"]
        builds = {name: dict(function_arn=r["FunctionArn"], code_sha256=pins[name],
                             scope=DEPENDENCIES[name], owner_ref="Fixture") for name, r in zip(pins, responses)}
        with self.assertRaises(ReleaseRefused):
            provision.dependencies(MagicMock(side_effect=responses), inputs)
        self.assertEqual(provision.dependencies(MagicMock(side_effect=responses), inputs, builds),
                         {name: response["CodeSha256"] for name, response in zip(pins, responses)})
        for index, delta in ((0, {"State": "Pending"}), (0, {"FunctionArn": "unversioned"}),
                             (1, {"CodeSha256": "A"*43 + "="}), (0, {"CodeSha256": "A"*43 + "="})):
            bad = deepcopy(responses)
            bad[index].update(delta)
            with self.assertRaises(ReleaseRefused):
                provision.dependencies(MagicMock(side_effect=bad), inputs, builds)

    @patch.object(provision, "verify_private_bucket")
    def test_first_object_requires_verified_zip_bytes_and_version(self, _private):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "lambda.zip"
            path.write_bytes(b"fixture")
            checksum = base64.b64encode(bytes.fromhex(provision.sha256(path))).decode()
            receipt = dict(ChecksumSHA256=checksum, ContentLength=7, ServerSideEncryption="AES256",
                           VersionId=ARTIFACT["version"])
            read = MagicMock(return_value=receipt)
            self.assertEqual(provision.verify_artifact(read, path, ARTIFACT, BACKEND["account"])["sha256_b64"],
                             checksum)
            for bad in ({"VersionId": "other"}, {"ContentLength": 8}, {"ChecksumSHA256": "changed"},
                        {"ServerSideEncryption": "aws:kms"}, {"DeleteMarker": True}):
                read.return_value = receipt | bad
                with self.assertRaises(ReleaseRefused):
                    provision.verify_artifact(read, path, ARTIFACT, BACKEND["account"])


BUCKET_ABSENT = (b"An error occurred (NoSuchBucket) when calling the GetBucketLocation operation: "
                 b"The specified bucket does not exist")


class CandidateFixture:
    def candidate_fixture(self):
        import package_candidate as ci
        import verify_test_release as verify
        from terraform_test_plan import release_bucket
        handlers = verify.TEST_BACKEND_HANDLERS
        self.bundle = self.work / "candidate"
        packages = {}
        provenance = dict(source_commit=self.env["GITHUB_SHA"], source_ref="refs/heads/main",
                          repository=provision.TEST_REPOSITORY, workflow_run_id="101", workflow_run_attempt="2",
                          workflow_ref=provision.TEST_REPOSITORY + "/.github/workflows/ci.yml@refs/heads/main")
        mapping = ci.handlers(ci.ROOT)
        classes = [h.split("::")[0].replace(".", "/") + ".class" for h in (mapping | handlers).values()]
        for kind, members in (("console", ci.CONSOLE_FILES), ("lambda", classes)):
            directory = self.bundle / kind
            directory.mkdir(parents=True)
            archive = directory / f"{kind}.zip"
            with ZipFile(archive, "w") as output:
                for member in members:
                    output.writestr(member, "synthetic")
            metadata = dict(sha256=verify.sha256(archive), size_bytes=archive.stat().st_size)
            checksum = base64.b64encode(bytes.fromhex(metadata["sha256"])).decode()
            extra = (dict(static_files=sorted(members)) if kind == "console" else
                     dict(test_backend_handlers=handlers, lambda_handlers_by_stack_artifact_input=mapping))
            nested = directory / "artifact-manifest.json"
            nested.write_text(json.dumps(dict(**provenance, **metadata, **extra, schema_version=1, kind=kind,
                                             product="acquiring-simulator", artifact=archive.name, sha256_b64=checksum)))
            packages[kind] = dict(**metadata, path=f"{kind}/{archive.name}", manifest_path=f"{kind}/{nested.name}",
                                  manifest_sha256=verify.sha256(nested))
        manifest = self.bundle / "release-manifest.json"
        manifest.write_text(json.dumps(dict(**provenance, schema_version=1, packages=packages)))
        digest = verify.sha256(manifest)
        self.env["CANDIDATE"] = "101:105:" + digest
        self.artifact = dict(bucket=release_bucket(BACKEND), version=self.version,
                             key=f"releases/test/{digest}/lambda.zip",
                             sha256_b64=base64.b64encode(bytes.fromhex(packages["lambda"]["sha256"])).decode())


class FoundationDispatch(unittest.TestCase):
    """Run the current Foundation entry, never the retired single-state launcher."""

    def setUp(self):
        self.base = Path(self.enterContext(TemporaryDirectory()))
        self.work = self.base / "direct-bundle"
        self.work.mkdir()
        root = WORKFLOWS.parents[1]
        scripts = self.base / "scripts"
        scripts.mkdir()
        self.stack = Path("infra/terraform-stack/envs/foundation")
        (self.base / self.stack).mkdir(parents=True)
        shutil.copy(root / self.stack / "ownership.json", self.base / self.stack)
        (self.base / "infra/terraform-stack/modules").mkdir()
        (self.base / "infra/terraform/test-diagnostic").mkdir(parents=True)
        (self.base / "infra/terraform/test-diagnostic/supply.json").write_text("{}")
        self.workflow = yaml.safe_load((WORKFLOWS / "deploy-foundation.yml").read_text())
        self.entry = next(s["run"] for s in self.workflow["jobs"]["foundation"]["steps"]
                          if s.get("name") == "Locked Foundation plan and single reviewed apply")
        self.assertEqual(self.entry, "bash scripts/foundation.sh")
        steps = self.workflow["jobs"]["foundation"]["steps"]
        index = next(i for i, step in enumerate(steps) if step.get("run") == self.entry)
        auth = next(i for i, step in enumerate(steps) if "aws-actions/configure-aws-credentials@" in step.get("uses", ""))
        report = steps[index-1]
        self.assertEqual(report["if"], "failure() && (steps.backend_init.outcome == 'failure' || steps.backend_validate.outcome == 'failure')")
        self.assertEqual(report["working-directory"], "infra/terraform-stack/modules/target")
        self.assertEqual(report["run"], "terraform plan -input=false -no-color")
        self.assertEqual([step["id"] for step in steps[index-3:index-1]], ["backend_init", "backend_validate"])
        self.assertTrue(all("continue-on-error" not in step for step in steps[auth:index+1]))
        checks = steps[auth+1:index-1]
        self.assertTrue(all("if" not in step for step in [steps[auth], *checks, steps[index]]))
        self.assertEqual(checks[-1]["run"].split()[:2], ["terraform", "validate"])
        for step in checks:
            cmd = step["run"]
            if cmd.startswith("terraform plan"):
                self.assertEqual(step["working-directory"], "infra/terraform-stack/modules/target")
            elif cmd.startswith("terraform "):
                self.assertEqual(step["working-directory"], str(self.stack))
                self.assertEqual(step["env"], {"TF_DATA_DIR": "${{ runner.temp }}/direct-bundle/data"})
            elif cmd.startswith("bash "):
                self.assertEqual(step["env"], {"GH_TOKEN": "${{ github.token }}"})
            else:
                self.assertTrue(cmd.startswith("aws "))
                self.assertNotIn("env", step)
        self.gate = FOUNDATION_GATE + "\n".join(step["run"] for step in checks)
        self.preflight = ["sts", "logging", "gateway", "authority", "zone", "location", "enc", "pab",
                          "own", "head", "versioning", "storage", "init", "validate"]
        shutil.copy(root / "scripts/foundation.sh", scripts)
        (scripts / "delivery-scope.sh").write_text('[[ $1 == digest ]] || exit 1; echo "$DIGEST"\n')
        (scripts / "stack-authority.sh").write_text(
            'echo authority >> "$TRACE"; [[ $FAULT != revoked ]] && [[ $FAULT != approval || ! -f "$RUNNER_TEMP/direct-bundle/seal" ]]\n')
        checks = (root / "scripts/stack-checks.sh").read_text()
        (scripts / "stack-checks.sh").write_text(checks + "\n" + FOUNDATION_DOUBLES)
        self.trace = self.base / "trace"
        self.summary = self.base / "summary"
        self.env = dict(PATH=os.defpath, HOME=str(self.base), GITHUB_WORKSPACE=str(self.base),
                        GITHUB_STEP_SUMMARY=str(self.summary), RUNNER_TEMP=str(self.base), TRACE=str(self.trace),
                        GH_TOKEN="PRIVATE", TARGET="test", DELIVERY_GROUP="foundation", OPERATION="FOUNDATION",
                        AWS_ACCOUNT_ID="650251690024", AWS_REGION="us-east-2", DIGEST="a"*64,
                        TF_STATE_REGION="us-east-1", TF_STATE_BUCKET="fixture", DNS_ZONE_ID="ZTEST",
                        TF_STATE_KEY="env/test/foundation/terraform.tfstate", PLAN_RC="2", FAULT="")
        self.address = "module.console.aws_s3_bucket.console"
        self.change = dict(mode="managed", address=self.address, change=dict(actions=["create"]))
        self.plan = dict(resource_changes=[self.change])
        self.before = dict(serial=2, lineage="fixture")
        self.after = self.before | dict(serial=3)
        self.objects = [dict(address=self.address)]
        self.prior = []
        self.counts = dict(operation="plan", add=1, change=0, remove=0)

    def install(self, expected, **changes):
        self.summary.write_text("")
        self.trace.write_text("")
        for name, value in {"plan": self.plan, "before": self.before, "after": self.after,
                            "prior": self.prior, "result": self.objects,
                            "counts": dict(type="change_summary", changes=self.counts)}.items():
            (self.work / (name + ".fixture")).write_text(json.dumps(value))
        # Invalid dispatch inputs must be refused even if the writer is invoked alone.
        command = self.entry if {"TARGET", "DELIVERY_GROUP", "OPERATION"} & changes.keys() else self.gate + "\n" + self.entry
        result = subprocess.run(["bash", "-euo", "pipefail", "-c", command], cwd=self.base,
                                env=self.env | changes, text=True, capture_output=True, timeout=10)
        self.calls = self.trace.read_text().splitlines()
        self.log = result.stdout + result.stderr + self.summary.read_text()
        self.assertNotIn("PRIVATE", self.log)
        self.assertEqual(result.returncode == 0, expected, (self.calls, self.log))
        self.assertEqual("Foundation infrastructure checked. Public OIDC checks pending." in self.log, expected)
        self.assertFalse((self.work / "bundle").exists())

    def reject(self, **changes):
        self.install(False, **changes)
        self.assertNotIn("apply", self.calls)

    def test_new_foundation_without_release(self):
        self.install(True)
        self.assertEqual(self.calls, self.preflight + ["before",
                                      "absence", "plan", "show", "authority", "current", "absence",
                                      "apply", "after", "ready"])
        self.assertIn("Application was not deployed", self.log)

    def test_existing_foundation_update(self):
        self.change["change"]["actions"] = ["update"]
        self.counts.update(add=0, change=1)
        self.prior = self.objects
        self.install(True)
        self.assertNotIn("absence", self.calls)

    def test_unchanged_foundation(self):
        self.change["change"]["actions"] = ["no-op"]
        self.counts.update(add=0)
        self.prior = self.objects
        self.after = self.before
        self.install(True, PLAN_RC="0")
        self.assertEqual(self.calls.count("apply"), 1)

    def test_manual_only_and_distinct_writer(self):
        self.assertEqual(self.workflow[True], {"workflow_dispatch": None})
        self.assertEqual(self.workflow["jobs"]["foundation"]["environment"], "test")
        self.assertEqual(self.workflow["jobs"]["foundation"]["needs"], "admission")
        for delta in (dict(TARGET="prod"), dict(DELIVERY_GROUP="application"), dict(OPERATION="INSTALL")):
            self.reject(**delta)
            self.assertFalse(self.calls)

    def test_approval_rechecked_after_seal(self):
        self.reject(FAULT="approval")
        self.assertEqual(self.calls.count("authority"), 2)
        self.assertNotIn("current", self.calls)

    def test_missing_identity_before_backend(self):
        self.reject(FAULT="gateway")
        self.assertNotIn("init", self.calls)

    def test_preflight_failure_stops_at_each_boundary(self):
        for index, call in enumerate(self.preflight):
            with self.subTest(step=call):
                self.reject(FAULT="revoked" if call == "authority" else call)
                self.assertEqual(self.calls, self.preflight[:index+1])

    def test_partial_install_guard_and_failed_plan(self):
        for fault in ("init", "validate", "absence", "plan", "show"):
            self.reject(FAULT=fault)
            self.assertIn(fault, self.calls)

    def test_drift_after_review_blocks_write(self):
        for fault in ("state", "metadata", "input", "tamper"):
            with self.subTest(fault=fault):
                self.reject(FAULT=fault)
                self.assertIn("current", self.calls)

    def test_forbid_replacement_removal_and_import(self):
        for actions in (["delete"], ["delete", "create"], ["create", "delete"], ["forget"]):
            self.change["change"]["actions"] = actions
            self.reject()
        self.change["change"] = dict(actions=["create"], importing=dict(id="PRIVATE"))
        self.reject()
        self.counts["remove"] = 1
        self.reject()
        self.assertNotIn("show", self.calls)

    def test_application_resource_blocks_foundation(self):
        self.change["address"] = 'aws_s3_object.console_asset["index.html"]'
        self.reject()
        self.assertIn("show", self.calls)

    def test_origin_secret_continuity(self):
        self.prior = [dict(address="random_password.origin_verify", values=dict(result="PRIVATE"))]
        self.objects = [dict(address="random_password.origin_verify", values=dict(result="changed"))]
        self.change.update(address="random_password.origin_verify", change=dict(actions=["update"]))
        self.counts.update(add=0, change=1)
        self.install(False)
        self.assertIn("after", self.calls)
        self.assertNotIn("ready", self.calls)

    def test_foreign_post_state(self):
        self.after.update(lineage="different")
        self.install(False)
        self.assertIn("after", self.calls)
        self.assertNotIn("ready", self.calls)

    def test_missing_post_resource(self):
        self.objects.clear()
        self.install(False)
        self.assertIn("after", self.calls)
        self.assertNotIn("ready", self.calls)

    def test_failed_apply_cannot_be_replayed(self):
        self.install(False, FAULT="apply")
        self.assertEqual(self.calls.count("apply"), 1)
        self.assertNotIn("after", self.calls)
        self.reject()

    def test_readiness_failure_blocks_success(self):
        self.install(False, FAULT="ready")
        self.assertEqual(self.calls[-3:], ["apply", "after", "ready"])


# Stubs stop at external calls, input snapshots and separately tested readiness.
# Keep the production lock flags, one-shot guard, seal and ownership checks.
FOUNDATION_GATE = r'''
aws() {
  case "$*" in
    "sts get-caller-identity --output json") call=sts ;;
    "apigateway get-account --region us-east-2 --query {cloudwatchRoleArn:cloudwatchRoleArn} --output json") call=logging ;;
    "route53 get-hosted-zone --id ZTEST --query HostedZone.{id:Id,name:Name,private:Config.PrivateZone} --output json") call=zone ;;
    "s3api "*)
      local args="--region us-east-1 --bucket fixture --expected-bucket-owner 650251690024"
      case "$2" in
        get-bucket-location) call=location ;;
        get-bucket-encryption) call=enc ;;
        get-public-access-block) call=pab ;;
        get-bucket-ownership-controls) call=own ;;
        get-bucket-versioning) call=versioning ;;
        head-object) call=head; args+=" --key env/test/foundation/terraform.tfstate" ;;
        *) return 92 ;;
      esac
      [[ "$*" == "s3api $2 $args --output json" ]] || return 93 ;;
    *) return 92 ;;
  esac
  echo "$call" >> "$TRACE"
  [[ $FAULT != "$call" ]] || return 1
  echo "PRIVATE-$call"
}
terraform() {
  local dir="$RUNNER_TEMP/direct-bundle" call receipt
  case "$*" in
    "plan -input=false -no-color -var=caller_file=$dir/caller.json -var=gateway_file=$dir/gateway.json")
      call=gateway
      [[ $(< "$dir/caller.json") == PRIVATE-sts && $(< "$dir/gateway.json") == PRIVATE-logging ]] || return 94 ;;
    "plan -input=false -no-color -var=caller_file=$dir/caller.json -var=backend_receipts=$dir")
      call=storage
      for receipt in zone location enc pab own head versioning; do
        [[ $(< "$dir/$receipt.json") == "PRIVATE-$receipt" ]] || return 95
      done ;;
    'init -input=false -lockfile=readonly -no-color -backend-config=bucket=fixture -backend-config=key=env/test/foundation/terraform.tfstate -backend-config=region=us-east-1 -backend-config=use_lockfile=true -backend-config=encrypt=true -backend-config=allowed_account_ids=["650251690024"]')
      call=init
      mkdir -p "$dir/data" ;;
    "validate -no-color") call=validate ;;
    *) return 96 ;;
  esac
  echo "$call" >> "$TRACE"
  [[ $FAULT != "$call" ]]
}
'''

FOUNDATION_DOUBLES = r'''
aws() { exit 90; }
gh() { exit 91; }
git() { [[ $3 == diff && $4 == --exit-code ]]; }
probe() { echo "$1" >> "$TRACE"; [[ $FAULT != "$1" ]]; }
verify_target() { exit 93; }
gateway_logging() { exit 92; }
console_absent() { probe absence; }
foundation_ready() { probe ready; }
snapshot() {
  probe "$1"
  local state=before objects=prior
  if [[ $1 == after ]]; then state=after; objects=result; fi
  cp "$work/$state.fixture" "$work/$1.raw"
  cp "$work/$objects.fixture" "$work/$1.objects"
  echo metadata > "$work/$1.meta"
  if [[ $1 == current ]]; then
    case $FAULT in
      state) echo changed >> "$work/current.raw" ;;
      metadata) echo changed >> "$work/current.meta" ;;
      input) echo changed >> "$TF_DATA_DIR/input" ;;
      tamper) chmod u+w "$work/review.tfplan"; echo PRIVATE >> "$work/review.tfplan" ;;
    esac
  fi
}
terraform() {
  probe "$1" || return 1
  case "$1" in
    plan)
      [[ "$*" == *"-lock=true -lock-timeout=60s -detailed-exitcode"* ]] || return 89
      cp "$work/plan.fixture" "$work/review.tfplan"
      cat "$work/counts.fixture"
      return "$PLAN_RC" ;;
    show) [[ $2 == -json && $3 == "$work/review.tfplan" ]] || return 88; cat "$3" ;;
    apply)
      [[ "$*" == "apply -json -input=false -lock=true -lock-timeout=60s $work/review.tfplan" &&
         -z ${GH_TOKEN+x} ]] || return 87 ;;
    *) return 86 ;;
  esac
}
'''
