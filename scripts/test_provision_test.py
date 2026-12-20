"""Synthetic dispatch and saved-plan checks. No live providers."""
import base64
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from copy import deepcopy
import hashlib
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

import check_delivery_workflows as delivery
import deploy_product
import provision_test as provision
import stage_initial_zip
from test_lifecycle import PENDING, READY, read_mode
from test_terraform_test_plan import BACKEND, enrolled, workload_fixture
from test_terraform_root import guard_state, guard_plan, issuer_policies, ISSUER, SOURCE_DENY, check_issuer_state
from verify_test_release import DEPENDENCIES, ReleaseRefused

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
            value.update(arn="https", load_balancer_arn="lb", protocol="HTTPS", port=443,
                         default_action=[dict(type="fixed-response", fixed_response=[dict(status_code="403")],
                                              forward=[], target_group_arn=None)])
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
    keys = ("aws_account_id", "aws_region", "dns_zone_id", "base_domain",
            "existing_certificate", "viewer_certificate", "external_validation", "reused_challenge")
    plan["variables"].update({k: {"value": inputs[k]} for k in keys})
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
        if (external if dns else inputs["existing_certificate" if name == "test" else "viewer_certificate"]):
            resources.remove(view)
            plan["resource_changes"].remove(item)
            if group in checks:
                del checks[group]["instances"]
            continue
        config.append(dict(address=group, provider_config_key="aws.us_east_1" if name == "viewer" else "aws"))
        item["provider_name"] = view["provider_name"] = "registry.terraform.io/hashicorp/aws"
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
        body = source[source.index("  challenges ="):source.index("  validation_names")]
        conditions = re.findall(r"^      condition\s+= (.+)$", source, re.M)
        self.assertEqual(len(conditions), 3)
        option = dict(domain_name="*.test.example", resource_record_type="CNAME",
                      resource_record_name="_" + "a"*32 + ".test.example.",
                      resource_record_value="_" + "b"*32 + ".xyz.acm-validations.aws.")
        external = [option[k][:-1] for k in ("resource_record_name", "resource_record_value")]
        with TemporaryDirectory() as directory:
            def evaluate(options, evidence=None, reused=None):
                text = ('variable "base_domain" { default = "test.example" }\n'
                        'variable "external_validation" {\n  type = tuple([string,string])\n'
                        f'  default = {json.dumps(evidence)}\n}}\n'
                        'variable "reused_challenge" {\n  type = tuple([string,string,string])\n'
                        f'  default = {json.dumps(reused)}\n}}\n'
                        f'locals {{\n  options = {json.dumps(options)}\n{body}}}\n')
                (Path(directory) / "main.tf").write_text(text)
                response = subprocess.run(["terraform", "console"], cwd=directory, check=True,
                                          env=dict(HOME=directory, CHECKPOINT_DISABLE="1", PATH=os.environ["PATH"]),
                                          input="jsonencode([" + ",".join(conditions) + "])\n",
                                          text=True, capture_output=True)
                return json.loads(json.loads(response.stdout))

            self.assertEqual(evaluate([option, option]), [True, True, True])
            reused = [external[0], "CNAME", external[1]]
            self.assertEqual(evaluate([option], external, reused), [True, True, True])
            self.assertEqual(evaluate([option], reused=reused), [True, True, True])
            self.assertFalse(evaluate([option])[0])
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

        return provision.custody_reader(read, "fixture", "current")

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
    def test_storage_key_unknown_is_only_for_absent_create_values(self):
        storage = provision.release_storage
        rows, views = [], []
        for kind, values in storage_fixture().items():
            address = kind + ".release"
            rows.append(change(address, values, kind) | {"name": "release"})
            views.append(dict(address=address, mode="managed", type=kind, values=deepcopy(values)))
        plan = saved_plan(rows)
        plan["planned_values"] = dict(root_module=dict(resources=views))
        encryption, planned = computed_encryption(plan)
        field = "apply_server_side_encryption_by_default"
        after, view, mask = (values["rule"][0][field][0] for values in
                             (encryption["after"], planned, encryption["after_unknown"]))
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

    def test_lifecycle_exact_values(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "mode"
            with self.assertRaises(FileNotFoundError):
                read_mode(path)
            for accepted in (PENDING, READY):
                path.write_text(accepted + "\n")
                self.assertEqual(read_mode(path), accepted)
            for rejected in ("", "READY\n", "ready", "ready\npending-saved-plan\n"):
                path.write_text(rejected)
                with self.assertRaises(ValueError):
                    read_mode(path)
            path.write_text(READY + "\n")
            linked = path.with_name("symlink")
            linked.symlink_to(path)
            with self.assertRaises(ValueError):
                read_mode(linked)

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
                          instances=[dict(attributes=row["change"]["after"])]) for row in changes[-2:]]
        check_issuer_state(dict(resources=resources), BACKEND["account"], provision.PlanError)
        for subset in ([],resources[:1],resources[1:],resources*2):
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
        self.assertEqual(check(plan), [])
        for actions in (["delete"], ["delete", "create"], ["forget"]):
            unsafe = deepcopy(plan)
            unsafe["resource_changes"][0]["change"]["actions"] = actions
            with self.assertRaises(ReleaseRefused):
                check(unsafe)
        for field, value in (("previous_address", "old"), ("deposed", "old")):
            unsafe = deepcopy(plan)
            unsafe["resource_changes"][0][field] = value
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


class StackDispatch(unittest.TestCase):
    """Exercise bind and execute with synthetic tool responses and private storage."""

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        event = self.work / "event"
        self.actor = dict(type="User", id=819418, login="fixture-owner", node_id="owner-node",
                          site_admin=False, user_view_type="public")
        event.write_text(json.dumps({"sender": self.actor}))
        self.env = enrolled(dict.fromkeys(provision.RELEASE_FUNCTIONS.values(), ARTIFACT)) | dict(
            RUNNER_TEMP=temp.name, GITHUB_EVENT_PATH=str(event), GITHUB_OUTPUT=str(self.work / "output"),
            PATH="/offline", HOME=temp.name, GH_TOKEN="fixture", GITHUB_ACTIONS="true",
            GITHUB_REF_PROTECTED="true", GITHUB_EVENT_NAME="workflow_dispatch", GITHUB_RUN_ATTEMPT="1",
            GITHUB_REPOSITORY=provision.TEST_REPOSITORY, GITHUB_REF="refs/heads/main", GITHUB_SHA="a"*40,
            GITHUB_WORKFLOW_REF=provision.TEST_REPOSITORY + "/.github/workflows/deploy-product.yml@refs/heads/main",
            GITHUB_RUN_ID="202", GITHUB_ACTOR=self.actor["login"], GITHUB_ACTOR_ID=str(self.actor["id"]), OPERATION="PLAN",
            GITHUB_JOB="plan", GITHUB_STEP_SUMMARY=str(self.work / "summary"),
            TEST_BUDGET_START=str(int(provision.time.clock_gettime(provision.time.CLOCK_BOOTTIME))),
            AWS_ACCESS_KEY_ID="fixture", AWS_SECRET_ACCESS_KEY="fixture", AWS_SESSION_TOKEN="fixture",
            ACTIONS_ID_TOKEN_REQUEST_TOKEN="private", ACTIONS_ID_TOKEN_REQUEST_URL="private",
            TEST_STACK_INPUTS="private")
        self.objects, self.verbs, self.downloads, self.main_checks = {}, [], [], []
        for key in list(self.env):
            if key == "AVAILABILITY_ZONES" or key.endswith("_CERTIFICATE_ARN"):
                del self.env[key]
        builds = {name: dict(function_arn=workload_fixture()[name+"_backend_lambda_invoke_arn"].split("/")[3],
                             code_sha256="0"*64, scope=DEPENDENCIES[name], owner_ref="Fixture")
                  for name in provision.BACKENDS}
        # Exercise lower-level custody/recovery using historical package fixtures,
        # without accepting any of these operator inputs in a workflow.
        configure = provision.configure
        self.configure_product = configure

        def fixture_inputs(env, binding):
            if not env.get("LAMBDA_PACKAGE") and not env.get("KEYCLOAK_IMAGE_DIGEST"):
                return configure(env, binding)
            else:
                manual = env.get("LAMBDA_PACKAGE")
                inputs = provision.stack_inputs(env, binding, discover_package=not manual, discover_network=True)
                binding["builds"] = builds
                binding.update(discover_network=True, base_domain=inputs["base_domain"], dns_zone_id=inputs["dns_zone_id"])
                binding["custody"] = provision.custody_bucket(env, binding, inputs)
                if manual:
                    package = provision.strict_json(manual)
                    binding["candidate"] = [package.get("run"), package.get("artifact_id")]
                    provision.require(all(inputs[field]["bucket"] == inputs["release_artifact_bucket_name"]
                                for field in provision.RELEASE_FUNCTIONS.values()), "unexpected Lambda artifact bucket")
            return inputs

        self.legacy_fixtures = self.enterContext(ExitStack())
        self.legacy_fixtures.enter_context(patch.object(provision, "configure", fixture_inputs))
        self.legacy_fixtures.enter_context(patch.object(provision, "bind_plan", fixture_inputs))
        discover = provision.test_preview.discover
        self.legacy_fixtures.enter_context(patch.object(provision.test_preview, "discover", side_effect=lambda read, inputs, state:
            discover(read, inputs, state) if "environment" not in inputs else inputs | {
                "availability_zones": ["us-east-2a", "us-east-2b"], "existing_certificate": None,
                "viewer_certificate": None, "external_validation": None}))
        self.state = None
        self.unversioned = False
        self.state_size = 32
        self.plan_etag = '"plan"'
        self.code_update = False
        self.version = "v1"
        self.expiration = 'expiry-date="Fri, 01 Jan 2100 00:00:00 GMT", rule-id="fixture"'
        self.rule = {"Status": "Enabled", "Filter": {"Prefix": "plans/test/"},
                     "Expiration": {"Days": 1}, "NoncurrentVersionExpiration": {"NoncurrentDays": 1}}
        self.extra_rules = []
        self.dns = {"allow_overwrite": False}
        self.unknown = {}
        self.noop = False
        self.failure = None
        self.denied = set()
        self.local_process = subprocess.Popen
        self.enterContext(patch.object(provision.subprocess, "run", self.tool))
        self.enterContext(patch.object(provision, "checkpoint", self.checkpoint))
        self.enterContext(patch.object(sys, "stdin", MagicMock()))
        self.enterContext(patch.object(provision, "aws_json", self.aws))
        for name in ("verify_absent_bucket", "verify_private_bucket"):
            self.legacy_fixtures.enter_context(patch.object(provision, name))
        self.legacy_fixtures.enter_context(patch.object(provision, "verify_bundle", return_value="b"*64))
        self.legacy_fixtures.enter_context(patch.object(provision, "verify_artifact", return_value=ARTIFACT))
        self.addCleanup(os.umask, os.umask(0o077))

    def aws(self, env, stage, service, action, *args, **kwargs):
        if stage == "Test state recovery":
            self.assertEqual(kwargs["timeout"], 12)
        if service == "sts":
            return {"Account": BACKEND["account"], "Arn": "arn:aws:sts::" + BACKEND["account"]
                    + ":assumed-role/FixtureWriter/" + provision.SESSION}
        if action == "get-hosted-zone":
            return {"HostedZone": {"Id": "/hostedzone/ZFIXTURE", "Name": "test.example.",
                                   "Config": {"PrivateZone": False}}}
        if service == "route53":
            return {"ResourceRecordSets": [], "IsTruncated": False}
        if action == "describe-availability-zones":
            return {"AvailabilityZones": [dict(ZoneName=z, RegionName="us-east-2", ZoneType="availability-zone",
                                               State="available", OptInStatus="opt-in-not-required")
                                          for z in workload_fixture()["availability_zones"]]}
        if action == "list-certificates":
            return {"CertificateSummaryList": []}
        self.assertNotEqual(service, "ssm")
        if action == "get-layer-version-by-arn":
            return dict(arn=args[1], arch=["arm64"], digest="A"*43 + "=")
        self.assertNotEqual(service, "ecr")
        if service == "lambda":
            return {"FunctionArn": args[-1], "State": "Active", "CodeSha256": "A"*43 + "="}
        bucket = args[args.index("--bucket")+1]
        if action == "get-bucket-location":
            self.assertEqual(args[args.index("--expected-bucket-owner")+1], BACKEND["account"])
            if bucket == provision.release_bucket(BACKEND) and getattr(self, "missing_storage", False):
                raise provision.MissingBucket("absent")
            return {"LocationConstraint": None if bucket == BACKEND["state_bucket"] else "us-east-2"}
        if action == "get-bucket-versioning":
            if bucket == BACKEND["state_bucket"]:
                self.assertNotIn("NoncurrentVersionExpiration", self.rule)
                if self.unversioned:
                    return {}
            return {"Status": "Enabled"}
        if action == "get-bucket-encryption":
            return {"ServerSideEncryptionConfiguration": {"Rules": [
                {"ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}]}}
        if action == "get-public-access-block":
            return {"PublicAccessBlockConfiguration": dict.fromkeys(
                ("BlockPublicAcls", "IgnorePublicAcls", "BlockPublicPolicy", "RestrictPublicBuckets"), True)}
        if action == "get-bucket-policy-status":
            return {"PolicyStatus": {"IsPublic": False}}
        if action == "get-bucket-ownership-controls":
            return {"OwnershipControls": {"Rules": [{"ObjectOwnership": "BucketOwnerEnforced"}]}}
        if action == "get-bucket-policy":
            return {"Policy": json.dumps(provision.release_storage.policy(BACKEND))}
        if action == "get-bucket-lifecycle-configuration" and bucket == provision.release_bucket(BACKEND):
            return provision.release_storage.NO_LIFECYCLE
        if bucket == BACKEND["state_bucket"]:
            self.assertEqual(args[args.index("--region")+1], "us-east-1")
        if action == "get-bucket-lifecycle-configuration":
            return {"Rules": [self.rule, *self.extra_rules]}
        unversioned = self.unversioned and bucket == BACKEND["state_bucket"]
        modified = "2026-12-16T10:00:00+00:00"
        if action == "list-object-versions":
            prefix = args[args.index("--prefix")+1] if "--prefix" in args else ""
            listing = {"Name": bucket, "Prefix": prefix, "IsTruncated": False}
            if prefix == BACKEND["state_key"]:
                states = [] if not self.state else [
                    {"Key": BACKEND["state_key"], "IsLatest": True, "VersionId": self.state}]
                if self.state == "null":
                    states[0].update(ETag='"state"', Size=self.state_size)
                return listing | {"Versions": states}
            return listing | {"Versions": [
                dict(Key=key, VersionId="null" if unversioned else self.version, IsLatest=True,
                     ETag=self.plan_etag, Size=len(body), LastModified=modified)
                for (b, key), body in self.objects.items() if b == bucket and key.startswith(prefix)]}
        key = bucket, args[args.index("--key")+1]
        receipt = {"VersionId": self.version, "ServerSideEncryption": "AES256"}
        if unversioned:
            receipt = dict(ServerSideEncryption="AES256", ETag=self.plan_etag)
            if key in self.objects:
                receipt.update(ContentLength=len(self.objects[key]), LastModified=modified)
        if action == "head-object":
            if "/attempts/" in key[1]:
                return receipt | dict(ChecksumSHA256=base64.b64encode(hashlib.sha256(self.objects[key]).digest()).decode())
            if hasattr(self, "artifact") and bucket == self.artifact["bucket"]:
                data = self.objects[key]
                return receipt | dict(ContentLength=len(data),
                                      ChecksumSHA256=base64.b64encode(hashlib.sha256(data).digest()).decode())
            return receipt | {"Expiration": self.expiration}
        if action in ("delete-object", "get-object"):
            if unversioned:
                self.assertNotIn("--version-id", args)
                if args[args.index("--if-match")+1] != self.plan_etag:
                    raise provision.PlanError("conditional request failed")
            else:
                self.assertEqual(args[args.index("--version-id")+1], self.version)
            if not (action == "get-object" and "/attempts/" in key[1]):
                self.assertEqual(key, ("fixture-test-state", "plans/test/202.tfplan"))
        if action == "delete-object":
            del self.objects[key]
            return {} if unversioned else {"VersionId": self.version}
        if action == "get-object":
            Path(args[-1]).write_bytes(self.objects[key])
            return receipt | {"ChecksumSHA256": base64.b64encode(hashlib.sha256(self.objects[key]).digest()).decode()}
        self.assertEqual(action, "put-object")
        self.assertEqual(args[args.index("--if-none-match")+1], "*")
        self.assertEqual(args[args.index("--server-side-encryption")+1], "AES256")
        if bucket in self.denied and key[1].endswith("errored.tfstate"):
            raise provision.PlanError("private diagnostic")
        self.assertNotIn(key, self.objects)
        self.objects[key] = Path(args[args.index("--body")+1]).read_bytes()
        return receipt | {"ChecksumSHA256": args[-1]}

    def tool(self, args, *, env, **kwargs):
        def result(value):
            data = value if isinstance(value, bytes) else json.dumps(value).encode()
            return subprocess.CompletedProcess(args, 0, stdout=data)

        if args[0] == "aws":
            self.assertIn("get-bucket-location", args)
            return subprocess.CompletedProcess(args, 254, b"", BUCKET_ABSENT)
        if args[0] in ("git", "gh"):
            keys = {"PATH", "HOME", "GH_TOKEN"} if args[0] == "gh" else {"PATH", "HOME"}
            self.assertEqual(env, {k: self.env[k] for k in keys})
            if args[0] == "git":
                return result(self.env["GITHUB_SHA"].encode())
            if args[2].endswith("/branches/main"):
                self.main_checks.append(os.environ["GITHUB_RUN_ID"])
                return result({"protected": True, "commit": {"sha": self.env["GITHUB_SHA"]}})
            if any(part in args[2] for part in ("/runs/101", "/workflows/ci.yml/", "/actions/artifacts/")):
                from test_release_candidate import Provider
                if args[2].endswith("/zip"):
                    self.downloads.append("101")
                return result(Provider(self.env["GITHUB_SHA"], getattr(self, "bundle", None))(*args))
            run = int(args[2].split("/")[-1])
            repo = {"id": 1464183820}
            return result(dict(id=run, event="push" if run == 101 else "workflow_dispatch",
                               path=".github/workflows/" + ("ci.yml" if run == 101 else "deploy-product.yml"),
                               head_sha=self.env["GITHUB_SHA"], head_branch="main", run_attempt=1,
                               status="completed" if run == 101 else "in_progress",
                               conclusion="success" if run == 101 else None, repository=repo,
                               head_repository=repo, actor=self.actor))
        self.assertEqual(args[0], "terraform")
        self.assertTrue(args[1].endswith("/envs/stack"))
        self.verbs.append(args[2])
        if args[2] == "output":
            return result({k: dict(type="string", sensitive=False, value=v)
                           for k, v in self.deployed_outputs.items()})
        if args[2] == "show":
            artifact = getattr(self, "artifact", ARTIFACT)
            code = dict(s3_bucket=artifact["bucket"], s3_key=artifact["key"],
                        s3_object_version=artifact["version"], source_code_hash=artifact["sha256_b64"])
            changes = [change(a, code, "aws_lambda_function") for a in provision.RELEASE_FUNCTIONS]
            changes.append(change(provision.CONSOLE_SWITCH, {"code": "inactive"}, "aws_cloudfront_function"))
            changes.append(change("module.console.aws_s3_bucket.console",
                                  {"bucket": workload_fixture()["console_bucket_name"]}))
            changes.append(change("aws_route53_record.console_a",
                                  {"name": "console.test.example", "type": "A", "zone_id": "ZFIXTURE"} | self.dns,
                                  "aws_route53_record"))
            changes[-1]["change"]["after_unknown"] = self.unknown
            extra = {}
            if hasattr(self, "deployed_outputs"):
                for row in changes[:3]:
                    address = row["address"]
                    row["change"]["after"] = dict(function_name=provision.RELEASE_FUNCTION_NAMES[address],
                        handler=provision.handlers(provision.ROOT)[provision.RELEASE_FUNCTIONS[address]],
                        runtime="java25", architectures=["arm64"], filename="./inactive.zip",
                        source_code_hash=provision.INACTIVE_B64)
                root = Path(args[1].split("=", 1)[1])
                modules = root.parents[1] / "modules"
                seen = {item["address"] for item in changes}
                for component in ("stack", "network", "data", "identity", "api", "console", "keycloak",
                                  "mtls_acl", "mtls_processor", "ws", "observability"):
                    directory = root if component == "stack" else modules / component.split("_")[0]
                    prefix = "" if component == "stack" else "module." + component + "."
                    for path in directory.glob("*.tf"):
                        for kind, name, body in re.findall(r'^resource "(\w+)" "(\w+)" \{(.*?)^\}', path.read_text(), re.M | re.S):
                            address = prefix + kind + "." + name
                            if address in seen:
                                continue
                            seen.add(address)
                            suffixes = [""]
                            if component == "mtls_processor" and name == "version":
                                continue
                            if kind == "aws_dynamodb_table":
                                suffixes = [f'["{key}"]' for key in ("journal", "events", "issuer_truth", "registry",
                                                                      "connections", "assertion_replay")]
                            elif component == "ws" and (loop := re.search(
                                    r"^  (?:count|for_each)\s*= (.*)$", body, re.M)):
                                if not getattr(self, "live", False):
                                    continue
                                expr = loop[1]
                                if "local.idle_callers" in expr:
                                    keys = ["events", "states"]
                                elif "toset" in expr:
                                    keys = json.loads(expr.split("toset(")[-1][:-1])
                                elif "{}" in expr:
                                    keys = ["schedule-failed", "sweep-failed", "sweep-timed-out"]
                                else:
                                    keys = [0]
                                suffixes = [f'[{json.dumps(k)}]' for k in keys]
                            elif "local.nat_required" in body:
                                continue
                            elif "local.az_count" in body:
                                suffixes = ["[0]", "[1]"]
                            elif kind == "aws_lb_listener_rule":
                                suffixes = [f"[{i}]" for i in range(5)]
                            elif re.search(r"^  count\s*=", body, re.M):
                                if kind == "aws_route53_record":
                                    continue
                                suffixes = ["[0]"]
                            elif re.search(r"^  for_each\s*=", body, re.M):
                                keys = {
                                    "interface": "logs secretsmanager ssm ssmmessages kms",
                                    "api_5xx": "console ws", "api_429": "console ws",
                                    "lambda_errors": "console-api ws-notifier ws-authorizer",
                                    "dynamodb_throttles": "journal events issuer-truth registry connections assertion-replay",
                                }[name].split()
                                stem = "acq-sim-test-" if name in ("lambda_errors", "dynamodb_throttles") else ""
                                suffixes = [f'["{stem}{key}"]' for key in keys]
                            attrs = {"name": name}
                            if kind == "aws_kms_key":
                                attrs.update(customer_master_key_spec=ISSUER_CURVE, key_usage="SIGN_VERIFY",
                                             multi_region=False, enable_key_rotation=False, is_enabled=True)
                            if kind == "aws_api_gateway_method":
                                attrs.update(authorization="AWS_IAM", http_method="GET" if name == "version" else "POST")
                            if kind.startswith("aws_s3"):
                                attrs["bucket"] = workload_fixture()["console_bucket_name"]
                                if name == "release":
                                    attrs = storage_fixture()[kind]
                            if kind == "aws_route53_record":
                                attrs.update(name=name.split("_")[0]+".test.example", zone_id="ZFIXTURE",
                                             type=name.split("_")[1].upper(), allow_overwrite=False)
                            changes.extend(change(address + suffix, attrs.copy(), kind) for suffix in suffixes)
                challenge = change("aws_route53_record.validation[0]",
                                   dict(type="CNAME", zone_id="ZFIXTURE", allow_overwrite=False), "aws_route53_record")
                if self.state and self.state != "storage":
                    challenge["change"]["after"]["name"] = "_challenge.test.example"
                else:
                    challenge["change"]["after_unknown"] = {"name": True}
                changes.append(challenge)
                extra = full_render(changes, self.state if self.state != "storage" else None)
            if self.state == "storage":
                for item in changes:
                    if item["address"].endswith(".release"):
                        item["change"].update(before=item["change"]["after"].copy(), actions=["no-op"])
            elif self.state:
                for item in changes:
                    item["change"].update(before=item["change"]["after"].copy(), actions=["no-op"])
                if not self.noop:
                    changes[4]["change"].update(actions=["update"])
                    changes[4]["change"]["after"]["tags"] = {"test": "updated"}
                if self.code_update:
                    changes[0]["change"]["before"]["s3_object_version"] = "old"
                    changes[0]["change"]["actions"] = ["update"]
            plan = saved_plan(changes) | extra | {"applyable": not self.noop, "prior_state": {
                "values": {"root_module": {"resources": [{"mode": "managed", "type": "random_password",
                                                           "address": "random_password.origin_verify",
                                                           "values": {"result": "private diagnostic"}}]}}}}
            signing_fixture(plan, bool(self.state and self.state != "storage"))
            if getattr(self, "missing_storage", False):
                plan.pop("prior_state")
            if self.state == "storage" or self.state and hasattr(self, "missing_storage"):
                plan["prior_state"]["values"]["root_module"]["resources"] = [
                    dict(mode="managed", type=r["type"], address=r["address"], values=r["change"]["before"])
                    for r in changes if r["address"].endswith(".release") or
                    self.state != "storage" and r["address"] in ("aws_kms_key.issuer", "aws_iam_role_policy.issuer_source")]
            if getattr(self, "pending", False):
                pending_render(plan, self.planning_inputs)
                self.damage(plan, root)
            return result(plan)
        return result(b"")

    def checkpoint(self, phase):
        if phase.startswith("test-stack-"):
            self.scratch = self.work / phase
            return
        if phase == "complete":
            return
        root = self.scratch / "envs/stack"
        plan = self.scratch / "review.tfplan"
        sys.stdin.readline.return_value = "0\n"
        if phase not in ("plan", "apply"):
            if phase == "init":
                config = (self.scratch / "backend.tfbackend").read_text()
                self.assertIn('bucket = "' + BACKEND["state_bucket"] + '"', config)
                self.assertIn("use_lockfile = true", config)
                self.assertIn('region = "us-east-1"', config)
            result = subprocess.run(["terraform", f"-chdir={root}", phase], env={}, cwd=root)
            (self.scratch / f"{phase}.out").write_bytes(result.stdout)
            return
        self.verbs.append(phase)
        if phase == "plan":
            if getattr(self, "missing_storage", False):
                self.assertTrue({"release.tf", "iam.tf", "certificate.tf"} <= {f.name for f in root.glob("*.tf")})
            if hasattr(self, "artifact"):
                path = self.scratch / "inputs.tfvars.json"
                values = json.loads(path.read_text())
                self.assertEqual(values["environment"], "test")
                for field in provision.RELEASE_FUNCTIONS.values():
                    self.assertNotIn(field, values)
                for backend in provision.BACKENDS:
                    self.assertTrue(values[backend+"_backend_lambda_invoke_arn"].endswith(":test/invocations"))
                variables = {}
                for source in root.glob("*.tf"):
                    for name, body in re.findall(r'^variable "(\w+)" \{([^\n]*\}$|.*?^\})',
                                                 source.read_text(), re.M | re.S):
                        variables.setdefault(name, []).append(body)
                self.assertFalse(values.keys() - variables.keys())
                self.assertFalse({name for name, blocks in variables.items()
                                  if not any(re.search(r"^\s*default\s*=", block, re.M) for block in blocks)}
                                 - values.keys())
                self.planning_inputs = values
            plan.write_bytes(self.plan_bytes)
            sys.stdin.readline.return_value = "0\n" if self.noop else "2\n"
            return
        if getattr(self, "missing_storage", False):
            self.missing_storage = False
        self.assertNotIn(("fixture-test-state", "plans/test/202.tfplan"), self.objects)
        self.assertEqual(plan.read_bytes(), self.plan_bytes)
        self.assertTrue(self.objects["fixture-test-state", self.prefix+"attempts/202/start"].startswith(b"202:"))

        if self.failure:
            (root / "errored.tfstate").write_bytes(b"private emergency state")
            sys.stdin.readline.return_value = "1\n" if self.failure != "zero" else "0\n"
        elif hasattr(self, "deployed_outputs"):
            self.state = "null" if self.unversioned else "v2"

    prefix = "first-test/fixture-test-state/stack/"
    audit_prefix = "first-test/fixture-test-state/"
    plan_bytes = b"reviewed private diagnostic"

    def dispatch(self, mode, expected=0, **delta):
        out = io.StringIO()
        with (patch.dict(os.environ, self.env | delta, clear=True), patch.object(sys, "argv", ["script", "guard" if mode == "execute" else mode]),
              redirect_stdout(out), redirect_stderr(out)):
            status = provision.main()
        self.assertNotIn("private emergency state", out.getvalue())
        self.assertNotIn("private diagnostic", out.getvalue())
        self.assertEqual(status, expected, out.getvalue())
        return out.getvalue()

    def plan_workflow(self, config):
        caller, _ = delivery.load(delivery.DEFAULT_TERRAFORM.with_name("deploy-product.yml"))
        workflow, _ = delivery.load(delivery.DEFAULT_TERRAFORM)
        route, job = (workflow["jobs"][name] for name in ("route", "plan"))
        self.assertNotIn("environment", route)
        self.assertEqual(job["needs"], ["route", "static"])
        self.assertNotIn("if", job)
        steps = {s["id"]: s for s in job["steps"] if "id" in s}
        scope = next(s for s in route["steps"] if s.get("id") == "scope")

        def resolve(mapping, values):
            return {key: values[expression] for key, expression in mapping.items()}

        def variables(values):
            return {"${{ vars." + name + " }}": values[name] for name in config.TEST_VARIABLES}

        outside = dict.fromkeys(config.TEST_VARIABLES, "other") | {"AWS_REGION": "us-east-2", "BASE_DOMAIN": ""}
        proof = self.work / "outside"
        self.assertEqual(scope["run"], "python3 -B scripts/terraform_test_plan.py scope")
        with self.local_process([sys.executable, *scope["run"].split()[1:]], cwd=Path(__file__).resolve().parents[1],
                                env=resolve(scope["env"], variables(outside)) | {"GITHUB_OUTPUT": str(proof)}) as proc:
            self.assertEqual(proc.wait(), 0)
        outputs = {"${{ steps.scope.outputs." + key + " }}": value for key, value in
                   (line.split("=", 1) for line in proof.read_text().splitlines())}
        context = {"${{ needs.route.outputs." + key + " }}": value
                   for key, value in resolve(route["outputs"], outputs).items()}
        defaults = {"${{ inputs." + key + " }}": item["default"]
                    for key, item in delivery.dispatch_inputs(caller).items()}
        defaults["${{ needs.candidate.outputs.candidate }}"] = self.env["CANDIDATE"]
        inputs = resolve(caller["jobs"]["infrastructure"]["with"], defaults)
        context.update({"${{ inputs." + key + " }}": value for key, value in inputs.items()})
        self.assertEqual(context[job["environment"]], "test")
        context.update({"${{ github.token }}": "fixture", "${{ github.ref_protected }}": "true"})
        context.update(variables(self.env))
        self.assertEqual(steps["binding"]["run"], "python3 -B scripts/provision_test.py bind")
        self.assertIn("python3 -B scripts/provision_test.py guard", steps["stack"]["run"])
        self.assertEqual(steps["binding"]["env"], steps["stack"]["env"])
        self.env.update(resolve(steps["binding"]["env"], context))

    def federated_fixture(self):
        import terraform_test_plan as config
        from test_deploy_product import IDS, environment
        from test_terraform_root import supply
        from test_terraform_test_plan import KEY_ID
        self.deployed_outputs = IDS
        self.legacy_fixtures.close()
        self.env.update(environment())
        self.candidate_fixture()
        self.plan_workflow(config)
        self.live = True
        account = BACKEND["account"]
        target = provision.installation.scope(BACKEND, "test.example", "ZFIXTURE")
        prefix = "/test/acq/" + provision.installation.digest(target)
        kms = f"arn:aws:kms:us-east-2:{account}:key/{KEY_ID}"

        def lookup(env, stage, service, action, *args, **kwargs):
            self.assertNotIn(service, ("ssm", "kms"))
            self.assertNotEqual(action, "get-layer-version-by-arn")
            self.assertNotEqual(service, "ecr")
            return self.aws(env, stage, service, action, *args, **kwargs)

        return lookup

    def test_federated_first_plan_without_future_subjects(self):
        from test_terraform_root import supply
        with patch.object(provision, "aws_json", self.federated_fixture()):
            self.dispatch("bind")
            with patch.object(provision.installation, "keycloak_image", return_value="quay.io/keycloak/keycloak:26.8.3"):
                self.dispatch("execute", 1)
                self.assertFalse(self.objects or self.verbs)
            self.failure = None
            self.dispatch("execute")
        self.assertEqual(self.verbs, ["init", "validate", "plan", "show"])
        self.assertTrue(self.planning_inputs["enable_test_live_trace"])
        self.assertNotIn("test_service_subjects", self.planning_inputs)
        self.assertNotIn("test_acl_identity", self.planning_inputs)

    def test_console_absence_at_inspection_save_and_consumption(self):
        lookup = self.federated_fixture()
        self.enterContext(patch.object(provision, "aws_json", lookup))
        denied = BUCKET_ABSENT.replace(b"NoSuchBucket", b"AccessDenied")
        cases = [(254, b'{"LocationConstraint":null}', BUCKET_ABSENT), (254, None, BUCKET_ABSENT),
                 (254, b" ", BUCKET_ABSENT), (0, b"", BUCKET_ABSENT), (255, b"", BUCKET_ABSENT)]
        cases.extend((254, b"", detail) for detail in (
            denied, BUCKET_ABSENT + b"\n" + denied, BUCKET_ABSENT + denied,
            BUCKET_ABSENT + b" AccessDenied", BUCKET_ABSENT + b"x", BUCKET_ABSENT + b"\n\n",
            BUCKET_ABSENT + b"\x00", BUCKET_ABSENT + b" when calling the HeadBucket operation",
            BUCKET_ABSENT.replace(b"GetBucketLocation", b"GetBucketLocationV2"),
            BUCKET_ABSENT.replace(b"GetBucketLocation", b"HeadBucket"),
            BUCKET_ABSENT.split(b":")[0] + b": absent", b"CANARY", None))
        output = self.work / "output"

        def conflict(args, **kwargs):
            if args[0] != "aws":
                return self.tool(args, **kwargs)
            self.assertIn("get-bucket-location", args)
            self.assertIn(self.planning_inputs["console_bucket_name"], args)
            snapshots.append((self.objects.copy(), self.verbs.copy(), output.read_bytes()))
            return subprocess.CompletedProcess(args, *case)

        for phase in ("PLAN", "APPLY", "saved"):
            if phase == "saved":
                self.plan()
                output.unlink()
            else:
                self.env.update(OPERATION=phase)
            self.dispatch("bind")
            for i, case in enumerate(cases):
                with self.subTest(phase=phase, case=i), patch.object(subprocess, "run", conflict):
                    snapshots = []
                    self.assertEqual(self.dispatch("execute", 1),
                                     "::error::bucket exists or its absence could not be established\n")
                    self.assertEqual(snapshots, [(self.objects, self.verbs, output.read_bytes())])
                    self.assertNotRegex(output.read_text(), "outcome=|apply_ready=|review_digest=|release=")
                    self.assertNotIn("apply", self.verbs)
            if phase == "PLAN":
                self.dispatch("execute")
                self.assertIn("outcome=inspected", output.read_text())
                output.unlink()
        self.deployed_outputs = self.deployed_outputs | {"console_bucket_name": self.planning_inputs["console_bucket_name"]}
        with patch.object(provision, "read_state", return_value=dict(
                version="v2", lineage="fixture", serial=2, resources=self.deployed_outputs)):
            self.dispatch("execute")
        self.assertIn("outcome=applied", output.read_text())
        self.assertIn("release=", output.read_text())

    def test_prerequisite_failures_identify_the_protected_read(self):
        lookup = self.federated_fixture()
        self.dispatch("bind")
        for operation, hint in (("get-bucket-location", "external state bucket"),
                                ("get-bucket-versioning", "Ohio release storage")):
            def fault(env, stage, service, action, *args, **kwargs):
                if action == operation and not (action == "get-bucket-versioning" and BACKEND["state_bucket"] in args):
                    if action == "describe-parameters":
                        return {"Parameters": []}
                    raise provision.PlanError("CANARY")
                return lookup(env, stage, service, action, *args, **kwargs)
            with self.subTest(operation=operation), patch.object(provision, "aws_json", fault):
                text = self.dispatch("execute", 1)
                self.assertIn(hint, text)
                self.assertNotIn("CANARY", text)
                self.assertFalse(self.objects or self.verbs)

    def test_seven_input_full_plan_and_update(self):
        import terraform_test_plan as config
        from test_deploy_product import IDS, environment, profile_fixture
        self.deployed_outputs = IDS | {"console_bucket_name": workload_fixture()["console_bucket_name"]}
        self.legacy_fixtures.close()
        self.env.update(environment())
        self.candidate_fixture()
        self.plan_workflow(config)
        self.assertEqual(self.env["OPERATION"], "PLAN")
        self.dispatch("bind")
        with patch.object(provision.installation, "keycloak_image", return_value="foreign.invalid/keycloak:latest"):
            self.assertIn("Keycloak", self.dispatch("execute", 1))
        profile_fixture(self)
        self.dispatch("bind")
        self.assertIn("dispatch manifest", self.dispatch("execute", 1, CANDIDATE="101:105:" + "f"*64))
        self.assertFalse(self.objects or self.verbs)
        key = self.artifact["bucket"], self.artifact["key"]
        self.dispatch("execute")
        self.assertEqual(self.verbs, ["init", "validate", "plan", "show"])
        self.assertFalse(self.objects)
        self.objects[key] = (self.bundle / "lambda/lambda.zip").read_bytes()
        self.assertEqual((self.work / "output").read_text().splitlines()[-1], "outcome=inspected")
        self.verbs.clear()
        before = self.objects.copy()
        def lookup(env, stage, service, action, *args, **kwargs):
            self.assertNotIn(action, ("put-object", "delete-object"))
            if action == "get-bucket-lifecycle-configuration":
                self.assertIn(provision.release_bucket(BACKEND), args)
            self.assertNotIn(provision.PLAN_PREFIX, args)
            if action == "describe-availability-zones":
                return {"AvailabilityZones": [
                    dict(RegionName="us-east-2", ZoneName="us-east-2"+suffix, State="available",
                         ZoneType="availability-zone", OptInStatus="opted-in") for suffix in "cba"]}
            return self.aws(env, stage, service, action, *args, **kwargs)

        with patch.object(provision, "aws_json", lookup):
            self.check_backend_refusals(lookup)
            logs = self.dispatch("execute")
            self.assertIn("| data | aws_dynamodb_table | create | 6 |", logs)
            self.assertEqual(self.verbs, ["init", "validate", "plan", "show"])
            self.check_cursor_admission(config)
        summary = (self.work / "summary").read_text()
        for label in ("| api | aws_lambda_function | create | 1 |", "| stack | output | no-op |", "| update |"):
            self.assertIn(label, summary)
        self.assertIn('module.data.aws_dynamodb_table.this["journal"]', summary)
        for secret in ("private diagnostic", "Review SHA", self.artifact["key"], "fixture-test-state"):
            self.assertNotIn(secret, summary + logs)
        self.assertFalse(list(self.work.rglob("review.tfplan")))
        self.assertEqual(self.objects, before)
        self.assertEqual({line.split("=")[0] for line in (self.work / "output").read_text().splitlines()},
                         {"role", "account", "region", "outcome"})
        self.assert_no_dispatch()
        # Both operations have the same seven-input pre-federation checks.
        self.dispatch("bind", OPERATION="APPLY")
        for invalid in ({"OPERATION": "invalid"}, {"CANDIDATE": "unexpected"}, {"GITHUB_WORKFLOW_REF": "terraform.yml"},
                        {"DNS_ZONE_ID": ""}, {"BASE_DOMAIN": ""}, {"AWS_REGION": "us-east-1"}, {"AWS_REGION": ""},
                        {"GITHUB_REF_PROTECTED": "false"}, {"GITHUB_RUN_ATTEMPT": "2"}, {"GITHUB_JOB": "apply"}):
            self.dispatch("bind", expected=1, **invalid)

    def check_backend_refusals(self, lookup):
        key = BACKEND["state_key"]
        lock = dict(Key=key+".tflock", VersionId="lock", IsLatest=True, LastModified="2026-12-14T10:00:00Z")
        incident = dict(lock, Key=self.prefix+"incidents/9/errored.tfstate")

        for operation, delta in (
            ("get-caller-identity", {"Account": "999999999999"}),
            ("get-bucket-location", {"LocationConstraint": "invalid"}),
            ("get-bucket-encryption", {"ServerSideEncryptionConfiguration": {}}),
            ("get-bucket-policy-status", {"PolicyStatus": {"IsPublic": True}}),
            ("get-public-access-block", {"PublicAccessBlockConfiguration": {}}),
            ("list-object-versions", None),
            ("list-object-versions", {"IsTruncated": True}),
            ("list-object-versions", {"KeyMarker": key}),
            ("list-object-versions", {"DeleteMarkers": [dict(lock, Key=key)]}),
            ("list-object-versions", {"Versions": [lock]}),
            ("list-object-versions", {"Versions": [dict(lock, IsLatest=False)]}),
            ("list-object-versions", {"Versions": [dict(lock, IsLatest=False)], "DeleteMarkers": [lock]}),
            ("list-object-versions", {"Versions": [dict(lock, Key=key+".test-release", IsLatest=False)],
                                      "DeleteMarkers": [dict(lock, Key=key+".test-release", VersionId="retired")]}),
            ("list-object-versions", {"Versions": [dict(lock, Key=key+".test-release")]}),
            ("list-object-versions", {"Versions": [incident]}),
        ):
            def conflict(env, stage, service, action, *args, **kwargs):
                result = lookup(env, stage, service, action, *args, **kwargs)
                if action != operation:
                    return result
                if delta is None:
                    raise provision.PlanError("denied")
                if delta == {"Versions": [incident]} and key in args:
                    return result
                if operation == "list-object-versions" and key not in args and delta != {"Versions": [incident]}:
                    return result
                return result | delta

            with self.subTest(operation=operation, delta=delta), patch.object(provision, "aws_json", conflict):
                self.dispatch("execute", 1)
                self.assertFalse(self.verbs)

    def check_cursor_admission(self, config):
        account = BACKEND["account"]
        name = "/acq-sim/test/history-cursor"
        arn = f"arn:aws:secretsmanager:us-east-2:{account}:secret:{name}-ABC123"
        key = "terraform-" + "1"*26
        secret = dict(name=name, id=arn, arn=arn)
        version = dict(arn=arn, id=arn+"|"+key, secret_id=arn, version_id=key, version_stages=["AWSCURRENT"],
                       secret_string_wo_version=1, secret_string=None, secret_binary=None, secret_string_wo=None)

        def resource(kind, attrs, index=0, **extra):
            return dict(mode="managed", type=kind, name="history_cursor",
                        instances=[dict(index_key=index, attributes=attrs)]) | extra

        journal = resource("aws_dynamodb_table",
                           {"arn": f"arn:aws:dynamodb:us-east-2:{account}:table/acq-sim-test-journal"},
                           "journal", module="module.data", name="this")
        subnets = [resource("aws_subnet", {"availability_zone": "us-east-2"+suffix}, i,
                            module="module.network", name="public") for i, suffix in enumerate("ca")]
        meta = resource("aws_secretsmanager_secret", secret)
        current = resource("aws_secretsmanager_secret_version", version)
        signing = saved_plan([])
        signing_fixture(signing, True)
        signing_state = [dict(mode="managed", type=row["type"], name=row["address"].split(".")[1],
                              instances=[dict(attributes=row["change"]["after"])])
                         for row in signing["resource_changes"]]
        functions = []
        for address, name in provision.RELEASE_FUNCTION_NAMES.items():
            module, _, label = address.rpartition(".aws_lambda_function.")
            attrs = dict(id=name, function_name=name, arn=f"arn:aws:lambda:us-east-2:{account}:function:{name}",
                         role=f"arn:aws:iam::{account}:role/{name}", runtime="java25", architectures=["arm64"],
                         handler=provision.handlers(provision.ROOT)[provision.RELEASE_FUNCTIONS[address]],
                         filename="./inactive.zip", source_code_hash=provision.INACTIVE_B64,
                         memory_size=512, timeout=10, environment=[dict(variables={"ENVIRONMENT": "test"})])
            functions.append(dict(mode="managed", module=module, type="aws_lambda_function", name=label,
                                  instances=[dict(attributes=attrs)]))
        configs = config.stack_functions(dict(resources=functions), account)

        def attempt(pair, valid=False, *, drift=False):
            body = json.dumps(dict(version=4, serial=7, lineage="12345678-1234-1234-1234-123456789012",
                                   resources=[journal, *subnets, *signing_state, *functions, *pair])).encode()
            head = dict(ContentLength=len(body), VersionId=self.state, ServerSideEncryption="AES256")

            self.state_size = len(body)
            if self.state == "null":
                head.pop("VersionId")
                head["ETag"] = '"state"'

            def state_read(env, stage, service, action, *args, **kwargs):
                if service == "lambda":
                    if action == "list-aliases":
                        return {"Aliases": []}
                    self.assertEqual(action, "get-function-configuration")
                    return configs[args[-1].split(":")[-1]] | dict(State="Active", LastUpdateStatus="Successful",
                        CodeSha256=provision.INACTIVE_B64, RevisionId="fixture", Version="$LATEST")
                if action in ("get-bucket-location", "list-object-versions"):
                    return self.aws(env, stage, service, action, *args)
                for flag, field in (("--expected-bucket-owner", account), ("--region", "us-east-1"),
                                    ("--key", BACKEND["state_key"])):
                    self.assertEqual(args[args.index(flag)+1], field)
                if action == "head-object":
                    return head
                self.assertEqual(action, "get-object")
                if self.state == "null":
                    self.assertNotIn("--version-id", args)
                    self.assertEqual(args[args.index("--if-match")+1], head["ETag"])
                else:
                    self.assertEqual(args[args.index("--version-id")+1], self.state)
                with open(args[-1], "wb") as output:
                    output.write(body.replace(b"12345678-", b"12345679-") if drift and self.verbs else body)
                return head | {"ContentRange": f"bytes 0-{len(body)-1}/{len(body)}"}

            self.verbs.clear()
            with patch.object(config, "aws_json", state_read):
                result = self.dispatch("execute", expected=0 if valid and not drift else 1)
            self.assertEqual(self.verbs, ["init", "validate", "plan", "show"] if valid else [])
            success = "No changes." if self.noop else "Changes detected"
            self.assertIn("backend changed" if drift else success if valid else "cursor state", result)
            self.assertNotIn(arn, result)
            self.assertNotIn(key, result)

        def consumer(cursor_arn, cursor_key):
            variables = dict(HISTORY_CURSOR_SECRET_ARN=cursor_arn, HISTORY_CURSOR_KEY_ID=cursor_key)
            return resource("aws_lambda_function", dict(environment=[dict(variables=variables)]), name="console")

        self.state = "null"
        attempt([], True)
        self.state = "v1"
        attempt([], True)
        self.noop = True
        attempt([], True)
        self.noop = False
        attempt([], True, drift=True)
        attempt([meta, current, consumer(arn, key)])
        attempt([meta, current])
        attempt([resource("aws_iam_role_policy", dict(name="read-history-cursor"), name="cursor")])
        attempt([meta, current, consumer(arn, "2"*36)])
        attempt([meta, current, consumer(arn+"x", key)])
        attempt([consumer(arn, key)])
        attempt([resource("random_password", dict(result="private diagnostic"), name="cursor")])
        for pair in ([meta], [current], [meta, meta, current], [meta, current, current],
                     [meta | {"module": "module.other"}, current], [meta, current | {"instances": []}],
                     [resource(meta["type"], secret, False), current],
                     [resource(meta["type"], secret | {"name": "/other"}), current]):
            attempt(pair)
        for foreign in (arn.replace(name, "/other"), arn.replace(account, "999999999999"),
                        arn.replace("east-2", "east-1"), arn[:-1]):
            attempt([resource(meta["type"], secret | dict(id=foreign, arn=foreign)),
                     resource(current["type"], version | dict(arn=foreign, secret_id=foreign, id=foreign+"|"+key))])
        for delta in (dict(arn=arn+"x"), dict(secret_id=arn+"x"), dict(id=arn+"|other"),
                      dict(version_id="bad", id=arn+"|bad"), dict(version_stages=["AWSPREVIOUS"]),
                      dict(secret_string_wo_version=True), dict(secret_string_wo_version=2),
                      dict(secret_string_wo_version=None), dict(secret_string="private diagnostic"),
                      dict(secret_binary="private diagnostic"), dict(secret_string_wo="private diagnostic")):
            attempt([meta, resource(current["type"], version | delta)])

    def plan(self):
        self.env.update(OPERATION="APPLY")
        self.dispatch("bind")
        self.dispatch("execute")
        output = dict(line.split("=", 1) for line in (self.work / "output").read_text().splitlines())
        self.assertEqual(output["apply_ready"], "true")
        summary = (self.work / "summary").read_text()
        self.assertIn(output["review_digest"], summary)
        self.assertIn(hashlib.sha256(self.plan_bytes).hexdigest(), summary)
        self.assertNotIn("private diagnostic", summary)
        self.assertEqual(self.objects["fixture-test-state", "plans/test/202.tfplan"], self.plan_bytes)
        self.env.update(GITHUB_JOB="apply", REVIEW_DIGEST=output["review_digest"])

    def test_stack_exact_plan_same_run_and_provenance_environments(self):
        self.assertEqual(read_mode(), PENDING)
        self.plan()
        self.dispatch("bind")
        self.dispatch("execute")
        self.assertEqual(self.main_checks, ["202"]*10)
        self.assertEqual(self.downloads, ["101", "101"])
        self.assertIn("previous apply", self.dispatch("execute", 1))
        self.assertEqual(self.verbs, ["init", "validate", "plan", "show", "init", "validate", "show", "apply"])
        self.assertEqual(len(self.objects), 2)
        self.assertIn("missing state", self.dispatch("execute", 1, OPERATION="PLAN", GITHUB_JOB="plan", GITHUB_RUN_ID="404", REVIEW_DIGEST=""))

    def product_route(self, *, full=False):
        from test_deploy_product import IDS, environment, profile_fixture
        from terraform_test_plan import input_name, SUPPLIED, OPTIONAL, DERIVED
        for field in SUPPLIED | OPTIONAL | DERIVED:
            self.env.pop(input_name(field), None)
        self.env.update(environment())
        self.smoke = self.enterContext(patch.object(provision, "resolve_smoke_runner"))
        profile_fixture(self)
        self.deployed_outputs = IDS | {"console_bucket_name": workload_fixture()["console_bucket_name"]}

        def state(env, binding, work):
            if self.state == "storage":
                return dict(version=self.state, lineage="fixture", serial=1, storage_only=True, managed_storage=True)
            serial = 3 if self.unversioned and "apply" in self.verbs and not self.noop else 2
            version = {"sha256": str(serial)*64, "etag": '"state"', "size": self.state_size} if self.unversioned else self.state
            return dict(version=version, lineage=self.lineage, serial=serial,
                        zones=workload_fixture()["availability_zones"], certs=[]) | (
                {"resources": IDS, **getattr(self, "release_state", {})} if binding.get("release_outputs") else {}) | (
                dict(managed_storage=True, storage_only=False) if hasattr(self, "missing_storage") else {})

        self.enterContext(patch.object(provision, "read_state", state))
        if full:
            self.legacy_fixtures.close()
            return self.candidate_fixture()
        self.enterContext(patch.object(provision, "configure", self.configure_product))
        return self.enterContext(patch.object(stage_initial_zip, "stage",
            return_value=ARTIFACT | dict(run="101", artifact_id="105")))

    def test_foreign_plan_prefix_content_blocks_publication_without_cleanup(self):
        publication = self.product_route()
        key = (BACKEND["state_bucket"], "plans/test/unrelated")
        self.objects[key] = b"preserve"
        self.assertIn("unexpected temporary prefix", self.dispatch("execute", 1))
        publication.assert_not_called()
        self.assertEqual(self.objects, {key: b"preserve"})
        self.assertFalse(self.verbs)

    def test_saved_plan_barriers_block_review(self):
        self.product_route(full=True)
        saved = (BACKEND["state_bucket"], "plans/test/202.tfplan")
        for source, fields in (
            ("head-object", dict(ObjectLockLegalHoldStatus="ON")),
            ("head-object", dict(ObjectLockMode="COMPLIANCE", ObjectLockRetainUntilDate="2101-01-01T00:00:00Z")),
            ("head-object", dict(ObjectLockLegalHoldStatus=None)),
            ("head-object", dict(ObjectLockMode="GOVERNANCE")),
            ("head-object", dict(ObjectLockMode="GOVERNANCE", ObjectLockRetainUntilDate="2020-01-01")),
            ("put-object", dict(ObjectLockRetainUntilDate="invalid")),
            ("list-object-versions", dict(ObjectLockLegalHoldStatus="ON")),
        ):
            def blocked(env, stage, service, action, *args, **kwargs):
                result = self.aws(env, stage, service, action, *args, **kwargs)
                if action == source and saved[1] in args:
                    target = result["Versions"][0] if source == "list-object-versions" else result
                    target.update(fields)
                return result

            with self.subTest(source=source, fields=fields), patch.object(provision, "aws_json", blocked):
                self.assertIn("removal", self.dispatch("execute", 1))
                self.assert_no_dispatch()
                self.assertEqual(self.objects[saved], self.plan_bytes)
            self.objects.pop(saved, None)

    def test_saved_plan_barriers_block_reservation(self):
        self.current_only()
        self.plan()
        before = self.objects.copy()
        for action_name, fields in (
            ("get-object", dict(ObjectLockLegalHoldStatus="ON")),
            ("get-object", dict(ObjectLockMode="GOVERNANCE", ObjectLockRetainUntilDate="2101-01-01T00:00:00Z")),
            ("get-object", dict(Expiration='expiry-date="Fri, 01 Jan 2027 00:00:00 GMT", rule-id="other"')),
            ("head-object", dict(ObjectLockLegalHoldStatus="ON")),
            ("head-object", dict(ObjectLockMode="COMPLIANCE", ObjectLockRetainUntilDate="2101-01-01T00:00:00Z")),
        ):
            shows = self.verbs.count("show")

            def blocked(env, stage, service, action, *args, **kwargs):
                result = self.aws(env, stage, service, action, *args, **kwargs)
                if action == action_name and "plans/test/202.tfplan" in args and (
                        action == "get-object" or self.verbs.count("show") > shows):
                    result.update(fields)
                return result

            with self.subTest(action=action_name, fields=fields), patch.object(provision, "aws_json", blocked):
                self.assertIn("removal", self.dispatch("execute", 1))
                self.assertEqual(self.objects, before)
                self.assertNotIn("apply", self.verbs)

    def test_expired_retention_requires_consistent_reads(self):
        self.product_route(full=True)
        conflict = False

        def expired(env, stage, service, action, *args, **kwargs):
            result = self.aws(env, stage, service, action, *args, **kwargs)
            if "plans/test/202.tfplan" in args and action in ("head-object", "get-object"):
                result.update(ObjectLockLegalHoldStatus="OFF", ObjectLockMode="COMPLIANCE",
                              ObjectLockRetainUntilDate="2020-01-01T00:00:00+00:00")
                if conflict and action == "get-object":
                    result["ObjectLockMode"] = "GOVERNANCE"
            return result

        with patch.object(provision, "aws_json", expired):
            self.plan()
            before = self.objects.copy()
            conflict = True
            self.assertIn("removal", self.dispatch("execute", 1))
            self.assertEqual(self.objects, before)
            conflict = False
            self.dispatch("execute")
            self.assertEqual(self.verbs.count("apply"), 1)

    def prefix_race(self, phase):
        self.product_route(full=True)
        bucket = BACKEND["state_bucket"]
        foreign = bucket, "plans/test/unrelated"
        saved = bucket, "plans/test/202.tfplan"
        if phase not in ("planning", "upload"):
            self.plan()
            (self.work / "output").unlink()
            (self.work / "summary").unlink()

        def render(args, **kwargs):
            result = self.tool(args, **kwargs)
            if phase in ("planning", "approval") and args[0] == "terraform" and args[2] == "show":
                self.objects[foreign] = b"preserve"
            return result

        def drift(env, stage, service, action, *args, **kwargs):
            result = self.aws(env, stage, service, action, *args, **kwargs)
            if ((phase == "upload" and action == "put-object" and saved[1] in args)
                    or (phase == "reservation" and self.prefix+"attempts/202/start" in args)
                    or (phase == "deletion" and action == "delete-object")):
                self.objects[foreign] = b"preserve"
            return result

        with patch.object(provision.subprocess, "run", render), patch.object(provision, "aws_json", drift):
            message = self.dispatch("execute", 1)
        self.assert_no_dispatch()
        self.assertEqual(self.objects[foreign], b"preserve")
        self.assertEqual(saved in self.objects, phase not in ("planning", "deletion"))
        self.assertEqual((bucket, self.prefix+"attempts/202/start") in self.objects,
                         phase in ("reservation", "deletion"))
        self.assertNotIn("empty history verified", message)

    def test_prefix_drift_before_storage(self):
        self.prefix_race("planning")

    def test_prefix_drift_before_readiness(self):
        self.prefix_race("upload")

    def test_prefix_drift_before_reservation(self):
        self.prefix_race("approval")

    def test_prefix_drift_before_consumption(self):
        self.prefix_race("reservation")

    def test_prefix_drift_before_mutation(self):
        self.prefix_race("deletion")

    def test_conflicting_backend_region_stops_before_init(self):
        publication = self.product_route()
        def changed(env, stage, service, action, *args):
            if action == "get-bucket-location":
                return {"LocationConstraint": "us-west-2"}
            return self.aws(env, stage, service, action, *args)
        with patch.object(provision, "aws_json", changed):
            self.assertIn("conflicting backend location", self.dispatch("execute", 1))
        publication.assert_not_called()
        self.assertFalse(self.verbs or self.objects)

    def test_product_noop_requires_real_apply(self):
        self.product_route(full=True)
        self.state, self.noop = "v2", True
        self.dispatch("bind")
        (self.work / "output").unlink()
        self.plan()
        self.assertNotIn("release=", (self.work / "output").read_text())
        (self.work / "output").unlink()
        self.dispatch("execute")
        output = dict(line.split("=", 1) for line in (self.work / "output").read_text().splitlines())
        self.assertEqual(set(output), {"outcome", "release", "propagation"})
        self.assertEqual(json.loads(output["release"])["outcome"], "applied")
        self.check_terminal(output)
        self.assertEqual(self.verbs, ["init", "validate", "plan", "show", "init", "validate", "show", "apply", "output"])
        self.deployed_outputs.pop("acl_api_id")
        self.dispatch("execute", 1)

    def test_same_full_inputs_and_output_only_change_requires_approval(self):
        self.product_route(full=True)
        self.state = "v1"
        self.objects[self.artifact["bucket"], self.artifact["key"]] = (self.bundle / "lambda/lambda.zip").read_bytes()
        self.dispatch("execute", OPERATION="PLAN")
        inspection = self.planning_inputs
        (self.work / "output").unlink()
        def output_change(args, **kwargs):
            response = self.tool(args, **kwargs)
            if args[0] == "terraform" and args[2] == "show":
                plan = json.loads(response.stdout)
                for item in plan["resource_changes"]:
                    item["change"].update(actions=["no-op"], after=item["change"]["before"])
                root = plan["planned_values"]["root_module"]
                after = {item["address"]: item["change"]["after"] for item in plan["resource_changes"]}
                for module in [root, *root["child_modules"]]:
                    for item in module["resources"]:
                        if item["mode"] == "managed":
                            item["values"] = after[item["address"]]
                plan["output_changes"]["console_bucket_name"].update(actions=["update"], before="previous")
                response.stdout = json.dumps(plan).encode()
            return response
        with patch.object(provision.subprocess, "run", output_change):
            self.plan()
        self.assertEqual(self.planning_inputs, inspection)
        self.assertIn("| stack | output | update | 1 |", (self.work / "summary").read_text())
        self.assertNotIn("release=", (self.work / "output").read_text())
        self.assertNotIn("apply", self.verbs)

    def test_incomplete_inventory_or_uncertain_checks_never_report_success(self):
        self.product_route(full=True)
        self.objects[self.artifact["bucket"], self.artifact["key"]] = (self.bundle / "lambda/lambda.zip").read_bytes()
        for fault in ("inventory", "missing", "failed", "unknown", "move", "deferred", "foreign"):
            def damaged(args, **kwargs):
                response = self.tool(args, **kwargs)
                if args[0] == "terraform" and args[2] == "show":
                    plan = json.loads(response.stdout)
                    if fault == "inventory":
                        plan["resource_changes"] = [item for item in plan["resource_changes"]
                                                    if item["type"] != "aws_vpc"]
                    elif fault == "missing":
                        del plan["checks"]
                    elif fault == "move":
                        plan["resource_changes"][0]["previous_address"] = "private diagnostic"
                    elif fault == "foreign":
                        plan["resource_changes"][0]["type"] = "private diagnostic"
                    elif fault == "deferred":
                        plan["deferred_changes"] = [{}]
                    else:
                        plan["checks"][0]["instances"][0]["status"] = fault
                    response.stdout = json.dumps(plan).encode()
                return response
            with self.subTest(fault=fault), patch.object(provision.subprocess, "run", damaged):
                self.dispatch("execute", 1, OPERATION="PLAN")
                self.assertFalse((self.work / "summary").exists() or (self.work / "output").exists())
                self.assertFalse(list(self.work.rglob("review.tfplan")))

    def test_reduced_render_never_authorizes_inspection_handoff_or_saved_apply(self):
        self.product_route(full=True)
        self.objects[self.artifact["bucket"], self.artifact["key"]] = (self.bundle / "lambda/lambda.zip").read_bytes()
        console = "module.api.aws_lambda_function.console"
        faults = ("only-environment", "duplicate", "missing-console", "missing-instance", "duplicate-instance",
                  "wrong-index", "wrong-module", "output", "unknown", "foreign-check", "legacy-delete",
                  'module.network.aws_vpc_endpoint.interface["kms"]',
                  "module.keycloak.aws_wafv2_web_acl_association.keycloak[0]",
                  "module.keycloak.aws_lb_listener_rule.allowlisted_paths[4]",
                  "module.network.aws_route_table_association.private[1]", "public-db", "direct", "wrong-image",
                  "private-task", "shared-egress", "subnet-ip", "wrong-arch", "wrong-subnets",
                  "public4", "public6", "extra-group", "shared-id", "missing-ingress", "self", "prefix",
                  "default-forward", "admin", "wildcard", "host", "listener", "target", "extra-forward",
                  "missing-route", "foreign-igw", "waf", "planned-only", "masked-ingress", "regex",
                  "extra-route", "default-200", "http", "extra-action",
                  'module.observability.aws_cloudwatch_metric_alarm.lambda_errors["acq-sim-test-ws-authorizer"]',
                  'module.observability.aws_cloudwatch_metric_alarm.dynamodb_throttles["acq-sim-test-events"]')

        def damaged(args, **kwargs):
            response = self.tool(args, **kwargs)
            if args[0] != "terraform" or args[2] != "show":
                return response
            plan = json.loads(response.stdout)
            checks = plan["checks"]
            by_address = {row["address"]["to_display"]: row for row in checks}
            check = by_address[console]
            after = {r["address"]: r["change"]["after"] for r in plan["resource_changes"]}
            app = after["module.network.aws_security_group.app"]
            rule = after["module.keycloak.aws_lb_listener_rule.allowlisted_paths[0]"]
            table = after["module.network.aws_route_table.public"]
            if fault in ("public4", "public6"):
                extra = dict(cidr_blocks=["0.0.0.0/0"]) if fault == "public4" else dict(ipv6_cidr_blocks=["::/0"])
                app["ingress"].append(app["ingress"][0] | dict(security_groups=[]) | extra)
            elif fault == "planned-only":
                module = next(m for m in plan["planned_values"]["root_module"]["child_modules"]
                              if m["address"] == "module.network")
                next(r for r in module["resources"] if r["address"] == "module.network.aws_security_group.app")[
                    "values"] = app | dict(ingress=[])
            elif fault == "missing-ingress":
                del app["ingress"]
            elif fault == "masked-ingress":
                row = next(r for r in plan["resource_changes"] if r["address"] == "module.network.aws_security_group.app")
                row["change"]["after_unknown"] = {"ingress": [{"security_groups": True}]}
            elif fault == "extra-group":
                app["ingress"][0]["security_groups"].append("other")
            elif fault == "self":
                app["ingress"][0]["self"] = True
            elif fault == "prefix":
                app["ingress"][0]["prefix_list_ids"] = ["pl-test"]
            elif fault == "shared-id":
                app["id"] = "alb"
                after["module.keycloak.aws_ecs_service.keycloak"]["network_configuration"][0]["security_groups"] = ["alb"]
                for address, record in after.items():
                    if address.startswith("module.network.aws_vpc_security_group_"):
                        for key in ("security_group_id", "referenced_security_group_id"):
                            if record.get(key) == "app":
                                record[key] = "alb"
            elif fault == "default-forward":
                after["module.keycloak.aws_lb_listener.https"]["default_action"] = rule["action"]
            elif fault == "default-200":
                default, = after["module.keycloak.aws_lb_listener.https"]["default_action"]
                default["fixed_response"][0]["status_code"] = "200"
            elif fault == "http":
                after["module.keycloak.aws_lb_listener.https"]["protocol"] = "HTTP"
            elif fault == "extra-action":
                rule["action"].append(dict(type="forward", target_group_arn="other"))
            elif fault == "regex":
                rule["condition"][0]["path_pattern"][0]["regex_values"] = [".*"]
            elif fault in ("admin", "wildcard"):
                rule["condition"][0]["path_pattern"][0]["values"] = ["/admin/*" if fault == "admin" else "/*"]
            elif fault == "host":
                rule["condition"][1]["host_header"][0]["values"] = ["*.test.example"]
            elif fault == "listener":
                rule["listener_arn"] = "other"
            elif fault == "target":
                rule["action"][0]["target_group_arn"] = "other"
            elif fault == "extra-forward":
                rule["action"][0]["forward"] = [dict(target_group=[dict(arn="other")])]
            elif fault == "waf":
                after["module.keycloak.aws_wafv2_web_acl_association.keycloak[0]"]["resource_arn"] = "other"
            elif fault == "missing-route":
                table["route"] = []
            elif fault == "extra-route":
                table["route"].append(dict(cidr_block="0.0.0.0/1", nat_gateway_id="other"))
            elif fault == "foreign-igw":
                table["route"][0]["gateway_id"] = "other"
            elif fault == "direct":
                after["module.network.aws_vpc_security_group_ingress_rule.app_from_alb"]["cidr_ipv4"] = "0.0.0.0/0"
            elif fault == "shared-egress":
                after["module.network.aws_vpc_security_group_egress_rule.app_to_https"]["security_group_id"] = "db"
            elif fault == "public-db":
                after["module.keycloak.aws_rds_cluster_instance.keycloak"]["publicly_accessible"] = True
            elif fault == "subnet-ip":
                after["module.network.aws_subnet.public[1]"]["map_public_ip_on_launch"] = True
            elif fault in ("private-task", "wrong-subnets"):
                config = after["module.keycloak.aws_ecs_service.keycloak"]["network_configuration"][0]
                config.update({"assign_public_ip":False} if fault == "private-task" else {"subnets":["private0","private1"]})
            elif fault == "wrong-image":
                plan["variables"]["keycloak_image_digest"]["value"] = "quay.io/keycloak/keycloak:latest"
            elif fault == "wrong-arch":
                plan["variables"]["keycloak_task_cpu_architecture"]["value"] = "ARM64"
            elif fault == "legacy-delete":
                legacy = change("aws_secretsmanager_secret.history_cursor[0]", None, "aws_secretsmanager_secret")
                legacy["change"].update(before={"name": "private diagnostic"}, actions=["delete"])
                plan["resource_changes"].append(legacy)
            elif fault == "only-environment":
                plan["checks"] = [by_address["var.environment"]]
            elif fault == "duplicate":
                checks[0] = check
            elif fault == "missing-console":
                checks.remove(check)
            elif fault == "missing-instance":
                del check["instances"]
            elif fault == "duplicate-instance":
                check["instances"] *= 2
            elif fault == "wrong-index":
                by_address["aws_route53_record.validation"]["instances"][0]["address"]["instance_key"] = False
            elif fault == "wrong-module":
                check["instances"][0]["address"]["module"] = "module.console"
            elif fault == "output":
                del plan["output_changes"]["alarm_names"]
                del plan["planned_values"]["outputs"]["alarm_names"]
            elif fault == "unknown":
                check["status"] = check["instances"][0]["status"] = "unknown"
            elif fault == "foreign-check":
                checks[0] = passing_check("var.private_diagnostic")
            else:
                root = plan["planned_values"]["root_module"]
                for rows in (plan["resource_changes"], next(m["resources"] for m in root["child_modules"]
                                                           if m["address"] == fault.rsplit(".", 2)[0])):
                    rows.remove(next(r for r in rows if r["address"] == fault))
            response.stdout = json.dumps(plan).encode()
            return response

        for phase in ("PLAN", "APPLY", "unchanged", "saved"):
            self.noop = phase == "unchanged"
            self.state = "v2" if self.noop else None
            if phase == "saved":
                self.plan()
                (self.work / "output").unlink()
                (self.work / "summary").unlink()
            for fault in faults:
                with self.subTest(phase=phase, fault=fault), patch.object(provision.subprocess, "run", damaged):
                    logs = self.dispatch("execute", 1, OPERATION="PLAN" if phase == "PLAN" else "APPLY")
                    self.assertFalse((self.work / "output").exists())
                    self.assertNotIn("apply", self.verbs)
                    self.assertNotIn("output", self.verbs)
                    self.assertEqual(self.verbs[-1], "show")
                    summary = self.work / "summary"
                    if fault == "unknown":
                        text = summary.read_text()
                        self.assertIn("INCOMPLETE", text)
                        self.assertIn("ACL and audience", text)
                        self.assertNotIn("No changes.", text)
                        self.assertNotIn("kms", (text + logs).replace("aws_kms_key", ""))
                        summary.unlink()
                    else:
                        self.assertFalse(summary.exists())
                    if phase != "saved":
                        self.assertNotIn(("fixture-test-state", "plans/test/202.tfplan"), self.objects)

    def test_unversioned_existing_task_ingress_on_all_plan_routes(self):
        self.product_route(full=True)
        self.objects[self.artifact["bucket"], self.artifact["key"]] = (self.bundle / "lambda/lambda.zip").read_bytes()
        self.state, self.unversioned = "null", True
        del self.rule["NoncurrentVersionExpiration"]

        def extra_grant(args, **kwargs):
            response = self.tool(args, **kwargs)
            if args[0] == "terraform" and args[2] == "show":
                plan = json.loads(response.stdout)
                address = "module.network.aws_security_group.app"
                change = next(r["change"] for r in plan["resource_changes"] if r["address"] == address)
                self.assertEqual(change["actions"], ["no-op"])
                for side in ("before", "after"):
                    ingress = change[side]["ingress"]
                    ingress.append(ingress[0] | dict(security_groups=[], cidr_blocks=["0.0.0.0/0"]))
                modules = plan["planned_values"]["root_module"]["child_modules"]
                group = next(r for m in modules for r in m["resources"] if r["address"] == address)
                group["values"] = change["after"]
                plan["prior_state"]["values"]["root_module"]["child_modules"] = [
                    dict(address="module.network", resources=[group])]
                response.stdout = json.dumps(plan).encode()
            return response

        for phase in ("PLAN", "APPLY", "unchanged", "saved"):
            self.noop = phase == "unchanged"
            if phase == "saved":
                self.plan()
                (self.work / "output").unlink()
                (self.work / "summary").unlink()
            with self.subTest(phase=phase), patch.object(provision.subprocess, "run", extra_grant):
                logs = self.dispatch("execute", 1, OPERATION="PLAN" if phase == "PLAN" else "APPLY")
                self.assertIn("unsafe TEST Keycloak public boundary", logs)
                self.assertEqual(self.verbs[-1], "show")
                self.assertFalse({"apply", "output"} & set(self.verbs))
                self.assertFalse((self.work / "output").exists())

    def test_conditional_inventory_uses_resolved_inputs(self):
        with TemporaryDirectory() as directory:
            root = provision.materialize(Path(directory))
            inputs = dict(availability_zones=["a", "b"], existing_certificate="regional",
                          viewer_certificate=None, external_validation=["challenge", "target"])
            resources, checks, _ = provision.inventory(root, inputs)
            self.assertFalse(checks["aws_acm_certificate_validation.test"])
            self.assertFalse(checks["aws_route53_record.validation"])
            self.assertIn("aws_acm_certificate_validation.viewer[0]", resources)
            self.assertNotIn("module.network.aws_nat_gateway.this[0]", resources)
            live, _, _ = provision.inventory(root, inputs | {"enable_test_live_trace": True})
            extra = live.keys() - resources.keys()
            self.assertEqual(len(extra), 22)
            self.assertTrue(all(a.startswith("module.ws.") for a in extra))
            self.assertIn('module.ws.aws_lambda_permission.lifecycle["$connect"]', extra)
            self.assertIn('module.ws.aws_iam_role_policy_attachment.idle["states"]', extra)

    def test_external_certificates_have_passing_configuration_without_instances(self):
        self.product_route(full=True)
        self.state, self.noop = "v2", True
        self.objects[self.artifact["bucket"], self.artifact["key"]] = (self.bundle / "lambda/lambda.zip").read_bytes()
        discover = provision.test_preview.discover

        def external(*args):
            return discover(*args) | dict(existing_certificate="regional", viewer_certificate="viewer")

        def rendered(args, **kwargs):
            response = self.tool(args, **kwargs)
            if args[0] == "terraform" and args[2] == "show":
                plan = json.loads(response.stdout)
                for rows in (plan["resource_changes"], plan["planned_values"]["root_module"]["resources"]):
                    rows[:] = [r for r in rows if not r["address"].startswith(("aws_acm_", "aws_route53_record.validation"))]
                for check in plan["checks"]:
                    if check["address"]["to_display"].startswith(("aws_acm_", "aws_route53_record.validation")):
                        del check["instances"]
                response.stdout = json.dumps(plan).encode()
            return response

        with patch.object(provision.test_preview, "discover", external), patch.object(provision.subprocess, "run", rendered):
            logs = self.dispatch("execute", OPERATION="PLAN")
        self.assertIn("| stack | output | no-op | 22 |", logs)
        self.assertIn("| network | aws_vpc_endpoint | no-op | 6 |", logs)
        self.assertNotIn("aws_acm_", logs)

    def test_owner_full_route_rejects_wrong_effective_region_before_identity(self):
        self.legacy_fixtures.close()
        from test_deploy_product import environment
        self.env.update(environment())
        for job in ("plan", "apply"):
            for mode in ("bind", "execute"):
                self.assertIn("invalid test variable: AWS_REGION",
                              self.dispatch(mode, 1, GITHUB_JOB=job, AWS_REGION="us-east-1"))
        self.assertFalse(self.verbs or self.objects or (self.work / "output").exists())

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

    def check_terminal(self, fields):
        import deploy_product as product
        env = self.env | dict(STACK="success", OUTCOME=fields["outcome"], RELEASE=fields["release"],
                              REVIEW="", READY="", AWS_ACCESS_KEY_ID="", AWS_SECRET_ACCESS_KEY="", AWS_SESSION_TOKEN="")
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(product.terminal(env), json.loads(fields["release"]))
            product.main(env, "bind")
            self.assertIn("region=us-east-2", Path(env["GITHUB_OUTPUT"]).read_text())

    def test_apply_refuses_disappeared_zip_without_republishing(self):
        self.product_route(full=True)
        self.objects[self.artifact["bucket"], self.artifact["key"]] = (self.bundle / "lambda/lambda.zip").read_bytes()
        self.plan()
        del self.objects[self.artifact["bucket"], self.artifact["key"]]
        saved = self.objects.copy()
        self.assertIn("reviewed inputs changed", self.dispatch("execute", 1))
        self.assertEqual(self.objects, saved)
        self.assertNotIn("apply", self.verbs)

    def pending_route(self, reused=None, external=None):
        self.product_route(full=True)
        self.pending = True
        self.damage = lambda plan, root: None
        if reused:
            region = "us-east-2" if reused == "existing_certificate" else "us-east-1"
            arn = f"arn:aws:acm:{region}:{BACKEND['account']}:certificate/12345678-1234-1234-1234-123456789abc"
            self.challenge = external or ["_" + "a"*32 + ".test.example", "_" + "b"*32 + ".abc.acm-validations.aws"]

            def lookup(env, stage, service, action, *args, **kwargs):
                name, value = self.challenge
                wildcard = "*.test.example"
                cert = dict(CertificateArn=arn, DomainName=wildcard)
                if action == "list-certificates":
                    return dict(CertificateSummaryList=[cert] if args[1] == region else [])
                if action == "describe-certificate":
                    return dict(Certificate=cert | dict(
                        Status="ISSUED", SubjectAlternativeNames=[wildcard], Type="AMAZON_ISSUED",
                        NotBefore="2020-01-01T00:00:00Z", NotAfter="2099-01-01T00:00:00Z", KeyAlgorithm="RSA_2048",
                        DomainValidationOptions=[dict(DomainName=wildcard, ValidationStatus="SUCCESS",
                            ResourceRecord=dict(Name=name.upper()+".", Type="CNAME", Value=value+"."))]))
                if action == "list-resource-record-sets" and external:
                    return dict(ResourceRecordSets=[dict(Name=name, Type="CNAME", ResourceRecords=[dict(Value=value)])])
                return self.aws(env, stage, service, action, *args, **kwargs)

            self.enterContext(patch.object(provision, "aws_json", lookup))

    def check_external_mask(self, reused):
        self.pending_route(reused, ["_" + "a"*32 + ".test.example", "_" + "b"*32 + ".abc.acm-validations.aws"])

        def damage(plan, root):
            change = next(row["change"] for row in plan["resource_changes"]
                          if row["type"] == "aws_acm_certificate_validation")
            if mask == "wrong name":
                change["after"]["validation_record_fqdns"][0] = "_other.test.example"
            elif mask == "omitted":
                del change["after_unknown"]["validation_record_fqdns"]
            else:
                change["after_unknown"]["validation_record_fqdns"] = mask

        self.damage = damage
        for mask in ([True], [0], "wrong name"):
            self.assertIn("unproven pending ACM", self.dispatch("execute", 1, OPERATION="PLAN"))
        for mask in ("omitted", [False]):
            self.assertIn("PENDING ACM", self.dispatch("execute", OPERATION="PLAN"))
        self.plan()
        self.assertNotIn("aws_route53_record.validation[0]", (self.work / "summary").read_text())
        for mask in ([True], [0], [None], [], [False, False], None, False, {}, "wrong name"):
            with self.subTest(mask=mask):
                self.assertIn("unproven pending ACM", self.dispatch("execute", 1))
                self.assertNotIn("apply", self.verbs)
        self.damage = lambda plan, root: None
        self.dispatch("execute")
        self.assertEqual(self.verbs.count("apply"), 1)

    def test_external_known_mask_reusing_ohio(self):
        self.check_external_mask("existing_certificate")

    def test_external_known_mask_reusing_viewer(self):
        self.check_external_mask("viewer_certificate")

    def check_missing_record(self, reused):
        self.pending_route(reused)
        self.plan()
        self.assertIn("aws_route53_record.validation[0]", (self.work / "summary").read_text())
        name, value = self.challenge
        self.assertEqual(self.planning_inputs["reused_challenge"], [name, "CNAME", value])
        def substitute(plan, root):
            plan["variables"]["reused_challenge"]["value"] = None

        self.damage = substitute
        self.assertIn("unproven pending ACM", self.dispatch("execute", 1))
        self.damage = lambda plan, root: None
        for index in (0, 1):
            original = self.challenge[index]
            self.challenge[index] = "_c" + original[2:]
            self.assertIn("reviewed inputs changed", self.dispatch("execute", 1))
            self.assertNotIn("apply", self.verbs)
            self.assertNotIn("release=", (self.work / "output").read_text())
            self.challenge[index] = original
        self.dispatch("execute")
        self.assertEqual(self.verbs.count("apply"), 1)

    def test_missing_record_reusing_ohio(self):
        self.check_missing_record("existing_certificate")

    def test_missing_record_reusing_viewer(self):
        self.check_missing_record("viewer_certificate")

    def test_pending_both_regions_approval_readback_and_issuance(self):
        self.pending_route()
        def first_create(plan, root):
            rows = {item["address"]:item["change"] for item in plan["resource_changes"]}
            task = rows["module.keycloak.aws_ecs_task_definition.keycloak"]
            del task["after"]["container_definitions"]
            task["after_unknown"] = {"container_definitions":True}
            service = rows["module.keycloak.aws_ecs_service.keycloak"]
            del service["after"]["network_configuration"][0]["subnets"]
            service["after_unknown"] = {"network_configuration":[{"subnets":[True, True]}]}
            for index in range(2):
                subnet = rows[f"module.network.aws_subnet.public[{index}]"]
                del subnet["after"]["id"]
                subnet["after_unknown"] = {"id":True}
                association = rows[f"module.network.aws_route_table_association.public[{index}]"]
                del association["after"]["subnet_id"]
                association["after_unknown"] = {"subnet_id":True}
        self.damage = first_create
        self.plan()
        text = (self.work / "summary").read_text()
        self.assertIn("PENDING ACM — checked during APPLY", text)
        self.assertIn("aws_route53_record.validation[0]", text)
        self.assertNotIn("release=", (self.work / "output").read_text())
        self.dispatch("execute")
        self.assertEqual(self.verbs, ["init", "validate", "plan", "show", "init", "validate", "show", "apply", "output"])

    def test_public_boundary_computed_create_ids_on_both_reads(self):
        self.pending_route()

        def first_create(plan, root):
            rows = {item["address"]: item["change"] for item in plan["resource_changes"]}

            def defer(address, key):
                change = rows[address]
                del change["after"][key]
                change.setdefault("after_unknown", {})[key] = True

            network, issuer = "module.network.", "module.keycloak."
            for group in ("app", "alb"):
                defer(network + "aws_security_group." + group, "id")
            defer(network + "aws_security_group.app", "ingress")
            defer(network + "aws_internet_gateway.this", "id")
            table = network + "aws_route_table.public"
            if "apply" in self.verbs or self.verbs.count("show") > 1:
                defer(table, "route")
            else:
                del rows[table]["after"]["route"][0]["gateway_id"]
                rows[table]["after_unknown"] = {"route": [{"gateway_id": True}]}
            for name, keys in (("ingress_rule.alb_https", ["security_group_id"]),
                               ("ingress_rule.app_from_alb", ["security_group_id", "referenced_security_group_id"]),
                               ("ingress_rule.db_from_app", ["referenced_security_group_id"]),
                               ("egress_rule.alb_to_tasks", ["security_group_id", "referenced_security_group_id"]),
                               ("egress_rule.app_to_https", ["security_group_id"])):
                for key in keys:
                    defer(network + "aws_vpc_security_group_" + name, key)
            service = rows[issuer + "aws_ecs_service.keycloak"]
            del service["after"]["network_configuration"][0]["security_groups"]
            service["after_unknown"] = {"network_configuration": [{"security_groups": [True]}]}
            defer(issuer + "aws_lb.keycloak", "security_groups")
            for resource in ("aws_lb.keycloak", "aws_lb_listener.https", "aws_lb_target_group.keycloak",
                             "aws_wafv2_web_acl.keycloak[0]"):
                defer(issuer + resource, "arn")
            defer(issuer + "aws_lb_listener.https", "load_balancer_arn")
            rows[issuer + "aws_lb_listener.https"]["after_unknown"]["default_action"] = [{"order": True}]
            for key in ("resource_arn", "web_acl_arn"):
                defer(issuer + "aws_wafv2_web_acl_association.keycloak[0]", key)
            for i in range(5):
                address = issuer + f"aws_lb_listener_rule.allowlisted_paths[{i}]"
                defer(address, "listener_arn")
                del rows[address]["after"]["action"][0]["target_group_arn"]
                rows[address]["after_unknown"]["action"] = [{"target_group_arn": True}]

        self.damage = first_create
        self.plan()
        self.dispatch("execute")
        self.assertEqual(self.verbs, ["init", "validate", "plan", "show", "init", "validate", "show", "apply", "output"])

    def test_pending_external_read_only_standalone(self):
        external = ["_" + "a"*32 + ".test.example", "_" + "b"*32 + ".abc.acm-validations.aws"]
        self.pending_route("existing_certificate", external)
        logs = self.dispatch("execute", OPERATION="PLAN")
        self.assertIn("PENDING ACM — checked during APPLY", logs)
        self.assertIn("aws_acm_certificate_validation.viewer[0]", logs)
        self.assertNotIn(external[0], logs)
        self.assertNotIn(external[1], logs)
        self.assertEqual((self.work / "output").read_text().strip(), "outcome=inspected")
        self.assertFalse(any(key.startswith("plans/") for _, key in self.objects))
        external[1] = "_wrong.invalid"
        self.dispatch("execute", 1, OPERATION="PLAN")

    def test_pending_single_region_timeout_retains_attempt_and_blocks_release(self):
        self.pending_route("viewer_certificate")
        self.plan()
        self.failure = subprocess.TimeoutExpired("terraform", 600)
        self.dispatch("execute", 1)
        self.assertNotIn("release=", (self.work / "output").read_text())
        self.assertNotIn("output", self.verbs)
        self.assertIn((BACKEND["state_bucket"], self.prefix+"attempts/202/start"), self.objects)
        self.assertNotIn((BACKEND["state_bucket"], self.prefix+"attempts/202/success"), self.objects)

    def test_pending_record_create_collision_stops_without_retry(self):
        self.pending_route()
        self.plan()
        # Native non-overwriting CREATE lost a race after approval.
        self.failure = True
        self.dispatch("execute", 1)
        self.dispatch("execute", 1)
        self.assertEqual(self.verbs.count("apply"), 1)
        self.assertNotIn("output", self.verbs)
        self.assertNotIn("release=", (self.work / "output").read_text())

    def test_pending_boolean_masks_on_plan_and_saved_readback(self):
        self.pending_route("existing_certificate")

        def damage(plan, root):
            masks = {row["address"]: row["change"]["after_unknown"] for row in plan["resource_changes"]
                     if "after_unknown" in row["change"]}
            target = masks[address]
            if field == "resource_record_value":
                target = target["domain_validation_options"][0]
            target[field] = value

        record = "aws_route53_record.validation[0]"
        cert = "aws_acm_certificate.viewer[0]"
        validation = "aws_acm_certificate_validation.viewer[0]"
        invalid = [(record, "records", mask) for mask in (1, [1], [], [True, True], [False], None)]
        invalid.extend([(record, "allow_overwrite", 0), (cert, "resource_record_value", 1),
                        (cert, "domain_name", 0), (validation, "region", 0),
                        (validation, "validation_record_fqdns", [1])])
        self.damage = damage
        for address, field, value in invalid:
            with self.subTest(stage="plan", field=field, value=value):
                self.assertIn("unproven pending ACM", self.dispatch("execute", 1, OPERATION="PLAN"))
        address, field, value = record, "records", True
        self.assertIn("PENDING ACM", self.dispatch("execute", OPERATION="PLAN"))
        self.plan()
        for address, field, value in invalid:
            with self.subTest(stage="readback", field=field, value=value):
                self.assertIn("unproven pending ACM", self.dispatch("execute", 1))
                self.assertNotIn("apply", self.verbs)
                self.assertNotIn("release=", (self.work / "output").read_text())
        address, field, value = record, "records", True
        self.dispatch("execute")
        self.assertEqual(self.verbs.count("apply"), 1)

    def test_pending_readback_requires_exact_challenge_proof(self):
        self.pending_route()
        self.plan()
        def damage(plan, root):
            items = {r["address"]: r for r in plan["resource_changes"]}
            cert = items["aws_acm_certificate.test[0]"]
            dns = items["aws_route53_record.validation[0]"]["change"]
            checks = {r["address"]["to_display"]: r for r in plan["checks"]}
            check = checks["aws_route53_record.validation"]
            if fault in checks:
                row = checks[fault]
                row["status"] = row["instances"][0]["status"] = "unknown"
            elif fault == "network-source":
                source = root.parents[1] / "modules/network/main.tf"
                source.write_text(source.read_text().replace("aws_internet_gateway.this.id", "aws_nat_gateway.this.id"))
            elif fault == "extra":
                source = root / "certificate.tf"
                source.write_text(source.read_text().replace("    precondition {",
                    '    precondition {\n      condition = local.unrelated\n      error_message = "other"\n    }\n'
                    '    precondition {', 1))
            elif fault == "reference":
                row = next(r for r in plan["configuration"]["root_module"]["resources"]
                           if r["address"] == "aws_acm_certificate_validation.viewer")
                row["expressions"]["certificate_arn"]["references"] = ["aws_acm_certificate.test[0].arn"]
            elif fault == "prior":
                plan["prior_state"]["values"]["root_module"]["resources"].append(
                    dict(address=cert["address"], mode="managed", type=cert["type"], values={}))
            elif fault == "provider":
                plan["configuration"]["root_module"]["resources"][0]["provider_config_key"] = "foreign"
            elif fault == "duplicate":
                check["instances"] *= 2
            elif fault == "missing":
                del check["instances"]
            elif fault == "computed":
                cert["change"]["after_unknown"]["domain_validation_options"][0]["resource_record_value"] = False
            elif fault == "known":
                cert["change"]["after"]["domain_validation_options"][0]["resource_record_type"] = "TXT"
            elif fault == "update":
                cert["change"].update(actions=["update"], before={})
            elif fault == "account":
                plan["variables"]["aws_account_id"]["value"] = "999999999999"
            else:
                dns["after"][fault] = {"zone_id": "ZOTHER", "type": "TXT", "allow_overwrite": True}[fault]

        self.damage = damage
        for fault in ("network-source", "extra", "reference", "prior", "provider", "duplicate", "missing", "computed", "known", "update",
                      "account", "zone_id", "type", "allow_overwrite", "module.api.var.edge_origin_verify",
                      "module.console.var.origin_verify_secret", "module.api.aws_lambda_function.console"):
            with self.subTest(fault=fault):
                self.dispatch("execute", 1)
                self.assertNotIn("apply", self.verbs)
                self.assertNotIn("release=", (self.work / "output").read_text())

    def test_storage_state_requires_all_six_owned_resources(self):
        storage = provision.release_storage
        bucket = provision.release_bucket(BACKEND)
        resources = [dict(type=kind, name="release", mode="managed",
                          provider='provider["registry.terraform.io/hashicorp/aws"]',
                          instances=[dict(attributes=attrs | dict(id=bucket, arn="arn:aws:s3:::" + bucket))])
                     for kind, attrs in storage_fixture().items()]
        self.assertEqual(storage.state(dict(resources=resources), BACKEND),
                         dict(storage_only=True, managed_storage=True))
        encryption = next(r for r in resources if r["type"].endswith("_encryption_configuration"))
        rule = encryption["instances"][0]["attributes"]["rule"][0]
        default = rule["apply_server_side_encryption_by_default"][0]
        for key in ("explicit-key", False, 0, [], {}):
            with (self.subTest(key=key), patch.dict(default, kms_master_key_id=key),
                  self.assertRaisesRegex(provision.PlanError, "state encryption key")):
                storage.state(dict(resources=resources), BACKEND)
        for kind, field, value in (("aws_s3_bucket", "force_destroy", True),
                                   ("aws_s3_bucket", "region", "us-east-1"),
                                   ("aws_s3_bucket_policy", "policy", '{"Statement":[]}'),
                                   ("aws_s3_bucket_versioning", "versioning_configuration", [{"status":"Suspended"}]),
                                   ("aws_s3_bucket_ownership_controls", "bucket", BACKEND["state_bucket"])):
            row = next(r for r in resources if r["type"] == kind)
            with patch.dict(row["instances"][0]["attributes"], {field:value}), self.assertRaises(provision.PlanError):
                storage.state(dict(resources=resources), BACKEND)
        for changes in (resources[:-1], resources + resources[:1], [resources[0] | {"name":"other"}, *resources[1:]]):
            with self.assertRaises(provision.PlanError):
                storage.state(dict(resources=changes), BACKEND)

    def test_rehydrated_creation_material_and_full_pins(self):
        from test_terraform_root import INACTIVE_HASH
        for index in range(2):
            root = provision.materialize(self.work / f"runner-{index}")
            archive = root / "inactive.zip"
            self.assertEqual(hashlib.sha256(archive.read_bytes()).hexdigest(), INACTIVE_HASH)
            self.assertEqual(archive.stat().st_mode, 0o100600)
            with ZipFile(archive) as opened:
                self.assertEqual(opened.namelist(), ["INACTIVE.txt"])
                self.assertEqual(opened.read("INACTIVE.txt"), b"INACTIVE\n")
            self.assertEqual(provision.root_identity(root), provision.ACM_ROOT)
            provision.release_storage.render(root)
            self.assertEqual(provision.root_identity(root), provision.MANAGED_ROOT)
            for path in (root / "release.tf", root / ".terraform.lock.hcl",
                         root.parents[1] / "modules/api/main.tf", root.parents[1] / "modules/ws/main.tf"):
                original = path.read_bytes()
                path.write_bytes(original + b"\n")
                self.assertNotEqual(provision.root_identity(root), provision.MANAGED_ROOT)
                path.write_bytes(original)
                self.assertEqual(provision.root_identity(root), provision.MANAGED_ROOT)
            archive.write_bytes(b"x"*131)
            with self.assertRaises(ValueError):
                provision.root_identity(root)
            archive.unlink()
            archive.symlink_to(root / "main.tf")
            with self.assertRaises(ValueError):
                provision.root_identity(root)

    def test_tamper_after_saved_plan_removal_blocks_apply(self):
        self.product_route(full=True)
        self.plan()
        remove = provision.remove_plan
        def tamper(*args):
            remove(*args)
            archive, = self.work.glob("test-stack-*/envs/stack/inactive.zip")
            archive.write_bytes(b"x"*131)
        with patch.object(provision, "remove_plan", tamper):
            self.dispatch("execute", 1)
        self.assertNotIn("apply", self.verbs)
        self.assertEqual(set(self.objects), {(BACKEND["state_bucket"], self.prefix+"attempts/202/start")})

    def test_first_storage_and_stack_one_review(self):
        self.product_route(full=True)
        self.missing_storage = True
        output = self.work / "output"

        def run(job, review=""):
            output.unlink(missing_ok=True)
            self.env.update(GITHUB_JOB=job, REVIEW_DIGEST=review)
            self.dispatch("bind")
            self.dispatch("execute")
            return dict(line.split("=", 1) for line in output.read_text().splitlines())

        self.env["OPERATION"] = "PLAN"
        self.assertEqual(run("plan")["outcome"], "inspected")
        summary = (self.work / "summary").read_text()
        for address in [*provision.RELEASE_FUNCTIONS, "module.network.aws_vpc.this",
                        *(kind+".release" for kind in storage_fixture())]:
            self.assertIn(f"`{address}` | create", summary)
        self.assertFalse(self.objects)
        self.env["OPERATION"] = "APPLY"
        first = run("plan")
        self.assertEqual(first["outcome"], "review")
        self.assertNotIn("release", first)
        self.assertEqual(list(self.objects), [(BACKEND["state_bucket"], "plans/test/202.tfplan")])
        self.dispatch("execute", 1, GITHUB_JOB="apply", REVIEW_DIGEST="0"*64)
        self.dispatch("execute", 1, GITHUB_JOB="storage_apply", REVIEW_DIGEST="0"*64)
        self.assertNotIn("apply", self.verbs)
        fields = run("apply", first["review_digest"])
        self.assertEqual(fields["outcome"], "applied")
        self.assertEqual(fields["propagation"], "true")
        import deploy_product
        issued = json.loads(fields["release"])["issued"]
        with patch.object(deploy_product, "time", return_value=issued+904), self.assertRaises(ReleaseRefused):
            deploy_product.validate(self.env, fields["release"])
        with patch.object(deploy_product, "time", return_value=issued+905):
            self.check_terminal(fields)
        self.assertFalse(any(bucket == self.artifact["bucket"] for bucket, _ in self.objects))
        self.dispatch("execute", 1)
        self.assertEqual(self.verbs.count("apply"), 1)
        resume = dict(GITHUB_JOB="plan", GITHUB_RUN_ID="404", OPERATION="PLAN", REVIEW_DIGEST="")
        success = (BACKEND["state_bucket"], self.audit_prefix + "stack/attempts/202/success")
        with patch.dict(self.objects, {success: b"wrong state"}):
            self.dispatch("execute", 1, **resume)
        with patch.dict(self.objects):
            del self.objects[success]
            self.assertIn("previous apply incident", self.dispatch("execute", 1, **resume))
        with patch.object(self, "missing_storage", True):
            self.assertIn("missing existing release storage", self.dispatch("execute", 1, **resume))
        with patch.object(self, "state", None):
            self.assertIn("missing state", self.dispatch("execute", 1, **resume))
        self.assertFalse(any(bucket == self.artifact["bucket"] for bucket, _ in self.objects))
        self.dispatch("execute", **resume)
        self.assertIn("outcome=inspected", output.read_text())
        self.assertEqual(self.verbs.count("apply"), 1)
        self.dispatch("execute", 1, GITHUB_JOB="continued_plan", REVIEW_DIGEST="")
        self.assertFalse(any(b == self.artifact["bucket"] for b, _ in self.objects))

    def test_contradictions_at_both_reads(self):
        self.product_route(full=True)
        self.state, self.noop = "v2", True

        def damaged(args, **kwargs):
            response = self.tool(args, **kwargs)
            if args[0] != "terraform" or args[2] != "show":
                return response
            plan = json.loads(response.stdout)
            row = next(r["change"] for r in plan["resource_changes"] if r["type"] == "aws_dynamodb_table")
            output = plan["output_changes"]["acl_api_id"]
            view = plan["planned_values"]["outputs"]["acl_api_id"]
            if fault == "before":
                row["before"]["name"] = "other"
            elif fault == "mask":
                row["after_unknown"] = {"name": True}
            elif fault == "type":
                row["before"]["flag"], row["after"]["flag"] = 1, True
                for module in plan["planned_values"]["root_module"]["child_modules"]:
                    for item in module["resources"]:
                        if item["type"] == "aws_dynamodb_table":
                            item["values"]["flag"] = True
                            break
            elif fault == "output":
                view["value"] = "other"
            elif fault == "sensitive":
                view["sensitive"] = True
            elif fault == "output-type":
                view["type"] = "bool"
            elif fault == "output-before":
                output["before"] = "other"
            else:
                output["after_unknown"] = True
            response.stdout = json.dumps(plan).encode()
            return response

        for saved in (False, True):
            if saved:
                self.plan()
                (self.work / "output").unlink()
            for fault in ("before", "mask", "type", "output", "sensitive", "output-type", "output-before", "unknown"):
                with self.subTest(saved=saved, fault=fault), patch.object(provision.subprocess, "run", damaged):
                    self.dispatch("execute", 1, OPERATION="APPLY")
                    self.assertFalse((self.work / "output").exists())
                    self.assertNotIn("apply", self.verbs)
                    self.assertFalse(any("/attempts/" in k for _, k in self.objects))

    lineage = "12345678-1234-1234-1234-123456789012"

    def prior_stack(self, combined=False):
        self.product_route(full=True)
        self.state, self.noop = "v2", True
        bucket = BACKEND["state_bucket"]
        prefix = self.audit_prefix + "stack/attempts/303/"
        start = b"303:" + b"a"*64
        self.objects[bucket, prefix+"start"] = start
        self.objects[bucket, prefix+"success"] = (provision.combined_marker(
            "303", "a"*64, bucket, {"lineage": self.lineage}) if combined else start)

    def test_lost_managed_entries(self):
        self.prior_stack(combined=True)
        key = BACKEND["state_bucket"], self.prefix+"attempts/303/success"
        for body in (self.objects[key], self.objects[key][:-1]+b"3", b"x"*68):
            with patch.dict(self.objects, {key:body}):
                for operation in ("PLAN", "APPLY"):
                    self.dispatch("execute", 1, OPERATION=operation)
                    self.assertNotIn("plan", self.verbs)
        self.missing_storage = False
        self.plan()
        (self.work / "output").unlink()
        del self.missing_storage
        self.dispatch("execute", 1)
        self.assertNotIn("apply", self.verbs)
        self.missing_storage = False
        self.dispatch("execute")
        self.assertEqual(self.verbs.count("apply"), 1)

    def test_computed_storage_and_output_masks(self):
        self.product_route(full=True)
        self.missing_storage = True

        def render(args, **kwargs):
            response = self.tool(args, **kwargs)
            if args[0] != "terraform" or args[2] != "show":
                return response
            plan = json.loads(response.stdout)
            encryption, planned = computed_encryption(plan)
            if self.env["GITHUB_JOB"] == "apply":
                field = "apply_server_side_encryption_by_default"
                del encryption["after"]["rule"][0][field][0]["kms_master_key_id"]
                planned["rule"][0][field][0]["kms_master_key_id"] = None
            rows = {r["address"]: r["change"] for r in plan["resource_changes"]}
            bucket = rows["aws_s3_bucket.release"]
            bucket["after"]["arn"] = None
            bucket["after_unknown"] = {"arn": True}
            if unsafe:
                rows["aws_s3_bucket_versioning.release"]["after_unknown"] = {
                    "versioning_configuration": [{"status": True}]}
            output = plan["output_changes"]["acl_api_id"]
            del output["after"]
            output["after_unknown"] = True
            plan["planned_values"]["outputs"]["acl_api_id"] = {"sensitive": False}
            alarms = plan["output_changes"]["alarm_names"]
            alarms.update(after=["known", None], after_unknown=[False, True])
            plan["planned_values"]["outputs"]["alarm_names"] = {"sensitive": False}
            response.stdout = json.dumps(plan).encode()
            return response

        with patch.object(provision.subprocess, "run", render):
            unsafe = True
            self.dispatch("execute", 1, OPERATION="APPLY")
            self.assert_no_dispatch()
            unsafe = False
            self.plan()
            unsafe = True
            self.dispatch("execute", 1)
            self.assertNotIn("apply", self.verbs)
            unsafe = False
            self.dispatch("execute")
            self.assertEqual(self.verbs.count("apply"), 1)

    def test_storage_refusals_are_specific_and_private(self):
        self.product_route(full=True)
        self.missing_storage = True
        canary = "PRIVATE-CANARY\n::warning::not-public"

        def damaged(args, **kwargs):
            response = self.tool(args, **kwargs)
            if args[0] != "terraform" or args[2] != "show":
                return response
            plan = json.loads(response.stdout)
            encryption, planned = computed_encryption(plan)
            rows = {r["type"]: r["change"]["after"] for r in plan["resource_changes"]
                    if r["address"].endswith(".release")}
            field = "apply_server_side_encryption_by_default"
            if reason == "encryption key":
                encryption["after"]["rule"][0][field][0]["kms_master_key_id"] = canary
            elif reason == "mask projection":
                planned["rule"][0][field][0]["kms_master_key_id"] = canary
            elif reason == "template":
                (self.scratch / "envs/stack/release.tf").write_text(canary)
            else:
                rows["aws_s3_bucket" + suffix][key] = canary
            response.stdout = json.dumps(plan).encode()
            return response

        for saved in (False, True):
            if saved:
                self.plan()
                (self.work / "output").unlink()
            before = self.objects.copy()
            for reason, suffix, key in (
                ("bucket identity", "", "bucket"), ("policy", "_policy", "policy"),
                ("versioning shape", "_versioning", "versioning_configuration"),
                ("ownership", "_ownership_controls", "rule"),
                ("public access", "_public_access_block", "block_public_acls"),
                ("encryption key", "", ""), ("mask projection", "", ""), ("template", "", ""),
            ):
                with self.subTest(saved=saved, reason=reason), patch.object(provision.subprocess, "run", damaged):
                    text = self.dispatch("execute", 1, OPERATION="APPLY")
                    expected = ("changed TEST root" if reason == "template" else
                                f"TEST release storage: plan create {reason}; reconcile privately")
                    self.assertEqual(text, f"::error::{expected}\n")
                    self.assertFalse((self.work / "output").exists())
                    self.assertNotIn("apply", self.verbs)
                    self.assertEqual(self.objects, before)

    def test_release_encryption_readback_before_use(self):
        self.product_route(full=True)
        bucket = provision.release_bucket(BACKEND)

        def wrong_default(env, stage, service, action, *args, **kwargs):
            result = self.aws(env, stage, service, action, *args, **kwargs)
            if action == "get-bucket-encryption" and bucket in args:
                result["ServerSideEncryptionConfiguration"]["Rules"][0][
                    "ApplyServerSideEncryptionByDefault"]["KMSMasterKeyID"] = "PRIVATE-CANARY"
            return result

        with patch.object(provision, "aws_json", wrong_default):
            # External storage must pass the effective check even before planning.
            self.assertNotIn("PRIVATE-CANARY", self.dispatch("execute", 1))
            self.assertFalse(self.verbs or self.objects)
            self.missing_storage = True
            self.plan()
            (self.work / "output").unlink()
            logs = self.dispatch("execute", 1)
            self.assertIn("apply", self.verbs)
            self.assertIn("single valid SSE-S3", logs)
            self.assertNotIn("PRIVATE-CANARY", logs)
            self.assertFalse((self.work / "output").exists())
            self.assertFalse(any(b == bucket or key.endswith("/success") for b, key in self.objects))

    def test_legacy_storage_proof_and_full_stack(self):
        self.prior_stack()
        bucket = BACKEND["state_bucket"]
        prefix = self.audit_prefix + "storage/attempts/101/"
        self.objects[bucket, prefix+"start"] = b"101:"+b"c"*64
        self.objects[bucket, prefix+"success"] = b"s"*32
        self.dispatch("execute", 1, OPERATION="PLAN")
        self.missing_storage = False
        with patch.dict(self.objects, {(bucket, prefix+"start"): b"111:"+b"c"*64}):
            self.dispatch("execute", 1, OPERATION="PLAN")
        with patch.dict(self.objects, {(bucket, self.prefix+"attempts/303/success"):
                                      provision.combined_marker("303", "a"*64, bucket, {"lineage": self.lineage})}):
            self.dispatch("execute", 1, OPERATION="PLAN")
        self.assertNotIn("plan", self.verbs)
        self.plan()
        self.dispatch("execute")
        self.assertEqual(self.verbs.count("apply"), 1)

    def test_review_loses_prior_pair(self):
        self.prior_stack()
        self.plan()
        with patch.dict(self.objects):
            for suffix in ("start", "success"):
                self.objects[BACKEND["state_bucket"], self.prefix+"attempts/404/"+suffix] = b"404:"+b"a"*64
            self.dispatch("execute", 1)
            self.assertNotIn("apply", self.verbs)
        with patch.dict(self.objects):
            for suffix in ("start", "success"):
                self.objects[BACKEND["state_bucket"], self.prefix+"attempts/303/"+suffix] = b"303:"+b"b"*64
            self.dispatch("execute", 1)
            self.assertNotIn("apply", self.verbs)
        for key in list(self.objects):
            if "/303/" in key[1]:
                del self.objects[key]
        self.dispatch("execute", 1)
        self.assertNotIn("apply", self.verbs)

    def test_stack_reservation_changed_after_consumption(self):
        self.prior_stack()
        self.plan()
        remove = provision.remove_plan
        def tamper(*args):
            remove(*args)
            self.objects[BACKEND["state_bucket"], self.prefix+"attempts/202/start"] = b"202:"+b"a"*64
        with patch.object(provision, "remove_plan", tamper):
            self.dispatch("execute", 1)
        self.assertNotIn("apply", self.verbs)
        self.assertNotIn((BACKEND["state_bucket"], self.prefix+"attempts/202/success"), self.objects)

    def test_product_loses_stack_success(self):
        with self.assertRaises(ReleaseRefused):
            self.full_install(False, lose_stack=True)
        self.assertFalse(any(b == self.artifact["bucket"] or k.endswith("product/attempts/202/success")
                             for b, k in self.objects))

    def test_product_reservation_altered_before_activation(self):
        with self.assertRaises(ReleaseRefused):
            self.full_install(False, corrupt="published")
        self.assertIn((self.artifact["bucket"], self.artifact["key"]), self.objects)
        self.assertNotIn((BACKEND["state_bucket"], self.audit_prefix+"product/attempts/202/success"), self.objects)

    def test_product_reservation_altered_before_success(self):
        with self.assertRaises(ReleaseRefused):
            self.full_install(False, corrupt="smoke")
        self.assertNotIn((BACKEND["state_bucket"], self.audit_prefix+"product/attempts/202/success"), self.objects)

    def test_interrupted_first_install_keeps_entry_closed(self):
        self.full_install(interrupt=True)

    def test_first_full_apply_to_terminal_seven_functions(self):
        self.full_install(interrupt=False)

    def test_current_only_full_install(self):
        self.unversioned = True
        del self.rule["NoncurrentVersionExpiration"]
        self.full_install(interrupt=False)

    def full_install(self, interrupt, *, lose_stack=False, corrupt=None):
        """Run the actual release entry point; transports and read-only infrastructure are synthetic."""
        import stage_test_release
        import deploy_test_release
        from cutover_test_release import RunnerSmokeEvidence, SMOKE_CHECKS
        from test_deploy_product import IDS, KEY
        from terraform_test_plan import console_bucket
        self.product_route(full=True)
        self.missing_storage = True
        configs = {name: dict(FunctionName=name, FunctionArn=f"arn:aws:lambda:us-east-2:{BACKEND['account']}:function:{name}",
                              Runtime="java25", Handler=provision.handlers(provision.ROOT)[provision.RELEASE_FUNCTIONS[address]])
                   for address, name in provision.RELEASE_FUNCTION_NAMES.items()}
        self.release_state = dict(issuer_key_arn=KEY, issuer_public_sha256="b"*64, functions=configs)
        live = {cfg["FunctionArn"]: cfg | dict(CodeSha256=provision.INACTIVE_B64, State="Active",
                LastUpdateStatus="Successful", RevisionId="before", Version="$LATEST") for cfg in configs.values()}
        self.plan()
        path = self.work / "output"
        path.unlink()
        self.dispatch("execute")
        fields = dict(line.split("=", 1) for line in path.read_text().splitlines())
        env = self.env | dict(STACK="success", OUTCOME="applied", RELEASE=fields["release"], REVIEW="", READY="")
        issued = json.loads(env["RELEASE"])["issued"]
        self.enterContext(patch.object(deploy_product, "time", return_value=issued+905))
        self.check_terminal(fields)
        self.assertNotIn((self.artifact["bucket"], self.artifact["key"]), self.objects)
        config = provision.bootstrap_evidence("identity")
        evidence = dict(identity=config, task="task", services=dict(release_role=BACKEND["role"], issuer_key_arn=KEY),
                        issuer_public_sha256="b"*64)
        self.enterContext(patch.object(provision, "bootstrap_evidence", side_effect=evidence.__getitem__))
        self.enterContext(patch.object(provision, "federated", return_value=lambda: evidence))
        self.enterContext(patch.object(provision.installation, "verify_task", return_value="task"))
        self.enterContext(patch.object(provision.installation, "verify_issuer_key", return_value="b"*64))
        grants, console, writes = {}, {}, []
        product_start = BACKEND["state_bucket"], self.audit_prefix+"product/attempts/202/start"

        def transport(service, action, *args):
            def arg(flag):
                return args[args.index(flag)+1]
            if service == "sts":
                return json.dumps(dict(Account=BACKEND["account"],
                    Arn=f"arn:aws:sts::{BACKEND['account']}:assumed-role/FixtureWriter/test-release"))
            if service == "cloudfront":
                return json.dumps(dict(Distribution=dict(Id=IDS["console_distribution_id"], Status="Deployed",
                    DistributionConfig=dict(Aliases=dict(Items=["console.test.example"])))))
            if service == "lambda":
                if corrupt == "published":
                    self.assertNotIn(action, ("create-function", "update-function-code"))
                arn = arg("--function-name")
                if action == "list-aliases":
                    return '{"Aliases":[]}'
                if action == "get-function-configuration":
                    return json.dumps(live[arn])
                if action == "update-function-code":
                    if interrupt and arn.endswith("-ws-authorizer"):
                        raise ReleaseRefused("interrupted install")
                    self.assertEqual(arg("--s3-object-version"), "v1")
                    self.assertEqual(arg("--revision-id"), live[arn]["RevisionId"])
                    writes.append(arn)
                    live[arn].update(CodeSha256=self.artifact["sha256_b64"], RevisionId="after")
                    return json.dumps(live[arn])
                if action == "create-function":
                    self.assertEqual(json.loads(arg("--code"))["S3ObjectVersion"], "v1")
                    writes.append(arn)
                    live[arn] = json.loads(arg("--cli-input-json")) | dict(FunctionArn=arn+":1", State="Active",
                        CodeSha256=self.artifact["sha256_b64"])
                    return '{"Version":"1"}'
                if action == "add-permission":
                    grants.setdefault(arn, []).append(dict(Sid=arg("--statement-id"), Effect="Allow",
                        Principal={"Service":"apigateway.amazonaws.com"}, Action="lambda:InvokeFunction",
                        Resource=arn+":test", Condition={"ArnLike":{"AWS:SourceArn":arg("--source-arn")}}))
                elif action == "get-policy":
                    if arn not in grants:
                        raise subprocess.CalledProcessError(254, [], output=b"", stderr=(
                            b"An error occurred (ResourceNotFoundException) when calling the GetPolicy operation: "
                            b"The resource you requested does not exist."))
                    return json.dumps(dict(Policy=json.dumps(dict(Statement=grants[arn]))))
                elif action in ("create-alias", "get-alias"):
                    return json.dumps(dict(AliasArn=arn+":test", FunctionVersion="1", RevisionId="alias"))
                else:
                    self.assertEqual(action, "wait")
                return "{}"
            if arg("--bucket") == console_bucket(BACKEND) and action in ("put-object", "head-object", "list-object-versions"):
                if action == "list-object-versions":
                    return json.dumps(dict(Name=arg("--bucket"), Prefix=arg("--prefix"), IsTruncated=False,
                        Versions=[dict(Key=k, VersionId="v1", IsLatest=True) for k in console if k.startswith(arg("--prefix"))]))
                key = arg("--key")
                if action == "put-object":
                    if not key.startswith("releases/"):
                        self.assertEqual(len(writes), 7)
                    console[key] = dict(VersionId="v1", ServerSideEncryption="AES256", ContentType=arg("--content-type"),
                        ChecksumSHA256=arg("--checksum-sha256"), ContentLength=Path(arg("--body")).stat().st_size)
                return json.dumps(console[key])
            if action == "put-object" and arg("--bucket") == self.artifact["bucket"]:
                self.assertIn((BACKEND["state_bucket"], self.audit_prefix+"product/attempts/202/start"), self.objects)
            response = self.aws({}, "release", service, action, *args)
            if lose_stack and action == "put-object" and arg("--key").endswith("product/attempts/202/start"):
                del self.objects[BACKEND["state_bucket"], self.audit_prefix+"stack/attempts/202/success"]
            if corrupt == "published" and action == "put-object" and arg("--bucket") == self.artifact["bucket"]:
                self.objects[product_start] = b"x"*64
            return response if response is provision.release_storage.NO_LIFECYCLE else json.dumps(response)

        for module in (deploy_product, stage_test_release, deploy_test_release):
            self.enterContext(patch.object(module, "aws", transport))
        def smoke(request, raw):
            self.assertEqual(len(writes), 7)
            if corrupt == "smoke":
                self.objects[product_start] = b"x"*64
            return RunnerSmokeEvidence(request, "a"*64, dict.fromkeys(SMOKE_CHECKS, True), issued+905, issued+905)
        self.enterContext(patch.object(deploy_product, "resolve_smoke_runner", return_value=smoke))
        if interrupt:
            with patch.dict(os.environ, env, clear=True), self.assertRaisesRegex(ReleaseRefused, "interrupted install"):
                deploy_product.main(env, "deploy")
            self.assertFalse(any(arn.endswith("-console-api") for arn in writes))
            self.assertTrue(all(key.startswith("releases/") for key in console))
            self.assertIn((BACKEND["state_bucket"], self.audit_prefix+"product/attempts/202/start"), self.objects)
            self.assertNotIn((BACKEND["state_bucket"], self.audit_prefix+"product/attempts/202/success"), self.objects)
            return
        with patch.dict(os.environ, env, clear=True):
            deploy_product.main(env, "deploy")
        self.assertEqual(len(set(writes)), 7)
        self.assertTrue(writes[-1].endswith("-console-api"))
        self.assertIn((BACKEND["state_bucket"], self.audit_prefix+"product/attempts/202/success"), self.objects)
        proof = json.loads(self.objects[BACKEND["state_bucket"], self.audit_prefix+"product/attempts/202/success"])
        self.assertEqual(proof["package"], self.artifact)
        self.assertEqual(proof["review"], self.env["REVIEW_DIGEST"])
        def read(*args):
            return json.loads(transport(*args))
        private = provision.backend_args(read, BACKEND.copy())
        current = deploy_product.live_functions(read, self.release_state)
        def prior():
            return deploy_product.previous_release(read, private, self.audit_prefix+"product", BACKEND["account"],
                                                   current, self.lineage)
        self.assertEqual(prior(), proof)
        with patch.dict(self.objects, {(self.artifact["bucket"], self.artifact["key"]): b"substituted"}):
            with self.assertRaises(ReleaseRefused):
                prior()
        with patch.dict(os.environ, env, clear=True), self.assertRaises(ReleaseRefused):
            deploy_product.main(env, "deploy")
        self.assertEqual(len(writes), 7)

    def test_product_changed_requires_apply_then_post_state(self):
        import verify_test_release as verify
        self.product_route(full=True)
        self.plan()
        output = self.work / "output"
        self.assertNotIn("release=", output.read_text())
        with patch.dict(verify.TEST_BACKEND_HANDLERS, clear=True):
            self.assertIn("Lambda inventory mismatch", self.dispatch("bind", 1))
        self.smoke.return_value = None
        self.assertIn("smoke transport", self.dispatch("bind", 1))
        self.assertNotIn("apply", self.verbs)
        self.smoke.return_value = MagicMock()
        output.unlink()
        self.dispatch("bind")
        self.dispatch("execute")
        fields = dict(line.split("=", 1) for line in output.read_text().splitlines())
        self.assertEqual(json.loads(fields["release"])["review"], self.env["REVIEW_DIGEST"])
        self.check_terminal(fields)
        self.assertEqual(self.verbs, ["init", "validate", "plan", "show", "init", "validate", "show", "apply", "output"])
        self.assertNotIn((self.artifact["bucket"], self.artifact["key"]), self.objects)

    def test_unversioned_creation_and_handoff(self):
        self.unversioned = True
        self.product_route(full=True)
        del self.rule["NoncurrentVersionExpiration"]
        self.plan()
        self.assertIn("empty history verified", self.dispatch("execute"))
        self.assertEqual(self.state, "null")
        self.assertIn("release=", (self.work / "output").read_text())
        self.assertIn((BACKEND["state_bucket"], self.prefix+"attempts/202/success"), self.objects)
        self.assertEqual(self.artifact["version"], "v1")
        bucket = ("--bucket", BACKEND["state_bucket"], "--region", "us-east-1")
        def read(*args):
            return self.aws({}, "fixture", *args)

        provision.check_attempts(read, bucket, bucket[1], self.state, "202", product_writer=True)
        for suffix in ("start", "success"):
            self.objects[bucket[1], self.audit_prefix+"product/attempts/202/"+suffix] = b"marker"
            with self.assertRaises(ReleaseRefused):
                provision.check_attempts(read, bucket, bucket[1], self.state, "202", product_writer=True)

    def current_only(self):
        self.unversioned = True
        self.product_route(full=True)
        del self.rule["NoncurrentVersionExpiration"]

    def assert_no_dispatch(self):
        self.assertNotIn("apply", self.verbs)
        for name in ("output", "summary"):
            path = self.work / name
            if path.exists():
                for token in ("apply_ready", "review_digest", "Review SHA-256", "release="):
                    self.assertNotIn(token, path.read_text())

    def test_current_only_rejects_versioned_fresh_update_and_noop_before_writes(self):
        self.current_only()
        self.unversioned = False
        for self.state, self.noop in ((None, False), ("v1", False), ("v1", True)):
            self.assertIn("verified custody", self.dispatch("execute", 1))
            self.assertFalse(self.objects)
            self.assert_no_dispatch()

    def test_current_only_rejects_suspension_and_mixed_history(self):
        self.current_only()
        self.state = "null"
        for conflict in ("Suspended", "history", "lock", "attempts"):
            def changed(env, stage, service, action, *args, **kwargs):
                result = self.aws(env, stage, service, action, *args, **kwargs)
                if BACKEND["state_bucket"] not in args:
                    return result
                if action == "get-bucket-versioning" and conflict == "Suspended":
                    return {"Status": "Suspended"}
                if action == "list-object-versions":
                    key = BACKEND["state_key"]
                    if result["Prefix"] == key and conflict == "history":
                        result["Versions"].append(dict(Key=key, IsLatest=False, VersionId="old"))
                    if result["Prefix"] == key and conflict == "lock":
                        result["DeleteMarkers"] = [dict(Key=key+".tflock", IsLatest=True, VersionId="old")]
                    if result["Prefix"] == self.audit_prefix and conflict == "attempts":
                        result["Versions"] = [dict(Key=self.prefix+"attempts/101/"+suffix, IsLatest=True,
                                                  VersionId="old") for suffix in ("start", "success")]
                return result
            with self.subTest(conflict=conflict), patch.object(provision, "aws_json", changed):
                self.dispatch("execute", 1)
                self.assertFalse(self.objects)
                self.assertFalse(self.verbs)
                self.assert_no_dispatch()

    def test_current_only_requires_successful_unambiguous_read_on_first_use(self):
        self.current_only()
        def changed(env, stage, service, action, *args, **kwargs):
            if action == "get-bucket-versioning" and BACKEND["state_bucket"] in args:
                if response is None:
                    raise provision.PlanError("denied")
                return response
            return self.aws(env, stage, service, action, *args, **kwargs)

        for response in (None, {"Status": None}, {"Status": ""}, {"MFADelete": "Disabled"}, []):
            with patch.object(provision, "aws_json", changed):
                self.assertIn("verified custody", self.dispatch("execute", 1))
                self.assertFalse(self.objects or self.verbs)
                self.assert_no_dispatch()

        with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, b"", b"denied")):
            with self.assertRaises(ReleaseRefused):
                deploy_product.aws("s3api", "get-bucket-versioning")

    def test_current_only_put_race_removes_exact_version(self):
        self.current_only()
        def changed(env, stage, service, action, *args, **kwargs):
            if action == "put-object" and BACKEND["state_bucket"] in args:
                self.unversioned = False
            if action == "delete-object" and denied:
                raise provision.PlanError("private diagnostic")
            return self.aws(env, stage, service, action, *args, **kwargs)

        for denied in (False, True):
            self.unversioned = True
            with patch.object(provision, "aws_json", changed):
                message = self.dispatch("execute", 1)
            self.assertIn("reconcile privately" if denied else "version removed", message)
            self.assertEqual((BACKEND["state_bucket"], "plans/test/202.tfplan") in self.objects, denied)
            self.assert_no_dispatch()

    def test_current_only_head_conflict_preserves_uncertain_copy(self):
        self.current_only()
        def changed(env, stage, service, action, *args, **kwargs):
            result = self.aws(env, stage, service, action, *args, **kwargs)
            if action == "head-object" and BACKEND["state_bucket"] in args:
                result["VersionId"] = "foreign"
            return result
        with patch.object(provision, "aws_json", changed):
            self.assertIn("reconcile privately", self.dispatch("execute", 1))
        self.assertIn((BACKEND["state_bucket"], "plans/test/202.tfplan"), self.objects)
        self.assert_no_dispatch()

    def test_current_only_late_get_or_reservation_conflict_blocks_apply(self):
        self.current_only()
        self.plan()
        (self.work / "output").unlink()
        (self.work / "summary").unlink()
        for conflict in ("get-object", "put-object"):
            def changed(env, stage, service, action, *args, **kwargs):
                result = self.aws(env, stage, service, action, *args, **kwargs)
                if action == conflict and BACKEND["state_bucket"] in args:
                    result["VersionId"] = "unexpected"
                return result
            with patch.object(provision, "aws_json", changed):
                self.assertIn("reconcile privately", self.dispatch("execute", 1))
            self.assert_no_dispatch()

    def test_current_only_noop(self):
        self.current_only()
        self.state, self.noop = "null", True
        self.dispatch("execute")
        self.assertIn("outcome=review", (self.work / "output").read_text())
        self.assertNotIn("apply", self.verbs)
        approval = dict(line.split("=", 1) for line in (self.work / "output").read_text().splitlines())
        self.dispatch("execute", GITHUB_JOB="apply", REVIEW_DIGEST=approval["review_digest"])
        self.assertEqual(self.verbs.count("apply"), 1)

    def test_current_only_status_change_after_upload_blocks_ready(self):
        self.current_only()
        key = (BACKEND["state_bucket"], "plans/test/202.tfplan")

        def changed(env, stage, service, action, *args, **kwargs):
            if action == "get-bucket-versioning" and key[0] in args and key in self.objects:
                return {"Status": "Enabled"}
            return self.aws(env, stage, service, action, *args, **kwargs)

        with patch.object(provision, "aws_json", changed):
            self.assertIn("retention changed after upload", self.dispatch("execute", 1))
        self.assertIn(key, self.objects)
        self.assert_no_dispatch()

    def test_approval_binds_retention_mode_even_on_null_storage(self):
        self.current_only()
        self.state = "null"
        self.plan()
        self.rule["NoncurrentVersionExpiration"] = {"NoncurrentDays": 1}
        self.assertIn("reviewed inputs changed", self.dispatch("execute", 1))
        self.assertNotIn("apply", self.verbs)
        self.assertIn((BACKEND["state_bucket"], "plans/test/202.tfplan"), self.objects)

    def test_first_apply_binds_discovery_and_exclusions(self):
        self.product_route(full=True)
        self.plan()
        observed, = provision.storage_observations()
        before = self.objects.copy()
        for delta in (dict(dependencies="d"*64), dict(history=["previous-bucket"])):
            with patch.dict(observed, delta):
                self.assertIn("reviewed inputs changed", self.dispatch("execute", 1))
                self.assertEqual(self.objects, before)
                self.assertNotIn("apply", self.verbs)
                self.assertEqual(self.verbs.count("plan"), 1)

    def test_unversioned_update_and_handoff(self):
        self.unversioned, self.state = True, "null"
        self.product_route(full=True)
        self.plan()
        self.assertIn("empty history verified", self.dispatch("execute"))
        self.assertEqual(self.verbs[-2:], ["apply", "output"])

    def test_unversioned_plan_replacement_and_conditional_delete_race(self):
        self.unversioned = True
        self.plan()
        self.plan_etag = '"replacement"'
        self.assertIn("reviewed inputs changed", self.dispatch("execute", 1))
        self.plan_etag = '"plan"'

        def race(env, stage, service, action, *args):
            if action == "delete-object":
                self.plan_etag = '"replacement"'
            return self.aws(env, stage, service, action, *args)

        with patch.object(provision, "aws_json", race):
            self.assertIn("conditional request failed", self.dispatch("execute", 1))
        self.assertIn((BACKEND["state_bucket"], "plans/test/202.tfplan"), self.objects)
        self.assertNotIn("apply", self.verbs)

    def test_unversioned_expired_plan_removed_without_apply(self):
        self.unversioned = True
        self.plan()
        with patch.object(provision.time, "time", return_value=4102444800):
            self.assertIn("expired", self.dispatch("execute", 1))
        self.assertFalse(self.objects)
        self.assertNotIn("apply", self.verbs)

    def test_full_plan_rejects_cancelled_or_foreign_run(self):
        self.product_route(full=True)
        self.env["OPERATION"] = "PLAN"
        github = provision.github
        for delta in ({"status": "completed", "conclusion": "cancelled"}, {"path": "other.yml"},
                      {"head_branch": "foreign"}, {"head_sha": "b"*40}):
            def read(path):
                return github(path) | delta

            with self.subTest(delta=delta), patch.object(provision, "github", read):
                for mode in ("bind", "execute"):
                    self.assertIn("invalid current run", self.dispatch(mode, 1))
        self.assertFalse(self.verbs or self.objects)

    def test_apply_rejects_retry_or_unavailable_run(self):
        self.plan()
        self.dispatch("bind", 1, GITHUB_RUN_ATTEMPT="2")
        with patch.object(provision, "github", side_effect=subprocess.TimeoutExpired("gh", 90)):
            self.dispatch("bind", 1)
        with patch.object(provision, "github", side_effect=PermissionError):
            self.dispatch("bind", 1)

    def test_digest_cannot_transfer_between_runs_or_attempts(self):
        self.plan()
        github = provision.github
        for delta in ({"id": 201}, {"event": "push"}, {"head_sha": "b"*40}, {"run_attempt": 2},
                      {"path": ".github/workflows/terraform.yml"},
                      {"status": "completed"}, {"head_repository": {"id": 123}},
                      {"id": 202.0}, {"repository": {"id": 1464183820.0}},
                      {"head_repository": {"id": 1464183820.0}},
                      {"head_branch": "foreign"}):
            def read(path):
                record = github(path)
                return record | delta if path == "actions/runs/202" else record

            with self.subTest(delta=delta), patch.object(provision, "github", read):
                self.assertIn("invalid current run", self.dispatch("bind", 1))

    def test_run_cancelled_before_reservation(self):
        self.plan()
        github = provision.github
        statuses = iter(["in_progress", "completed"])

        def read(path):
            record = github(path)
            return record | {"status": next(statuses)} if path == "actions/runs/202" else record

        with patch.object(provision, "github", read):
            self.assertIn("invalid current run", self.dispatch("execute", 1))
        self.assertEqual(len(self.objects), 1)
        self.assertNotIn("apply", self.verbs)

    def test_fresh_install_without_provenance_cannot_save(self):
        self.assertIn("independent CI", self.dispatch("execute", 1, LAMBDA_PACKAGE=json.dumps(ARTIFACT)))
        self.assertFalse(self.objects or self.downloads)

    def test_failed_inspection_never_saves_or_publishes(self):
        def fail(phase):
            self.checkpoint(phase)
            if phase == "plan":
                sys.stdin.readline.return_value = "1\n"

        with patch.object(provision, "checkpoint", fail):
            logs = self.dispatch("execute", 1, OPERATION="PLAN")
        self.assertIn("Terraform plan: source unavailable", logs)
        self.assertEqual(self.verbs, ["init", "validate", "plan"])
        self.assertFalse(self.objects or list(self.work.rglob("review.tfplan")))
        for name in ("output", "summary"):
            self.assertFalse((self.work / name).exists())

    def test_zero_exit_emergency_blocks_success(self):
        self.plan()
        self.failure = "zero"
        self.assertIn("emergency state", self.dispatch("execute", 1))
        self.assertNotIn("output", self.verbs)
        self.assertNotIn((BACKEND["state_bucket"], self.prefix+"attempts/202/success"), self.objects)

    def test_cleanup_only_accepts_exact_temporary_plan_versions(self):
        read = MagicMock()
        for key in (BACKEND["state_key"], BACKEND["state_key"] + ".tflock", self.prefix + "attempts/202/start",
                    self.prefix + "incidents/202/errored.tfstate", "plans/test/../202.tfplan", "plans/test/202.tfplan.bak"):
            with self.assertRaises(ReleaseRefused):
                provision.remove_plan(read, (), key, "v1")
        read.assert_not_called()

    def test_unconfirmed_removal_blocks_apply(self):
        self.plan()

        def ambiguous(env, stage, service, action, *args):
            if action == "delete-object":
                return {"DeleteMarker": True, "VersionId": "v1"}
            return self.aws(env, stage, service, action, *args)

        with patch.object(provision, "aws_json", ambiguous):
            logs = self.dispatch("execute", 1)
            self.assertIn("cleanup unconfirmed", logs)
            self.assertIn("last confirmed custody: reservation verified; plan removal unconfirmed", logs)
            self.assertNotIn("empty history verified", logs)
        self.assertNotIn("apply", self.verbs)
        self.assertIn("previous apply incident", self.dispatch("execute", 1))

    def test_interrupt_during_removal_reports_reservation_without_claiming_deletion(self):
        self.plan()
        logs = io.StringIO()
        with (patch.dict(os.environ, self.env, clear=True), patch.object(sys, "argv", ["script", "guard"]),
              patch.object(provision, "remove_plan", side_effect=KeyboardInterrupt),
              redirect_stdout(logs), redirect_stderr(logs), self.assertRaises(KeyboardInterrupt)):
            provision.main()
        self.assertIn("APPLY incident; last confirmed custody: reservation verified; plan removal unconfirmed",
                      logs.getvalue())
        self.assertNotIn("empty history verified", logs.getvalue())
        self.assertNotIn("apply", self.verbs)
        self.assertFalse(list(self.work.rglob("review.tfplan")))

    def test_expiry_removes_version_without_apply(self):
        self.plan()
        with patch.object(provision.time, "time", return_value=4102444800):
            output = self.dispatch("execute", 1)
        self.assertIn("expired", output)
        self.assertIn("empty history verified", output)
        self.assertNotIn("apply", self.verbs)
        self.assertFalse(self.objects)

    def test_expired_replacement_is_never_deleted(self):
        publication = self.product_route()
        self.expiration = 'expiry-date="Fri, 01 Jan 2027 00:00:00 GMT", rule-id="fixture"'
        with patch.object(provision.time, "time", return_value=1797290100):
            self.plan()
        key = ("fixture-test-state", "plans/test/202.tfplan")
        for at_read in (1, 2, 3):
            for content in (self.plan_bytes, b"other"):
                with self.subTest(at_read=at_read, identical=content == self.plan_bytes):
                    self.version, self.objects[key] = "v1", self.plan_bytes
                    publication.return_value = ARTIFACT | dict(run="101", artifact_id="105")
                    reads = 0

                    def replace(env, stage, service, action, *args):
                        nonlocal reads
                        reserved = (key[0], self.prefix+"attempts/202/start") in self.objects
                        if action == "list-object-versions" and (
                                key[1] in args or reserved and provision.PLAN_PREFIX in args):
                            reads += 1
                            if reads == at_read:
                                self.version, self.objects[key] = "v2", content
                        return self.aws(env, stage, service, action, *args)

                    with (patch.object(provision, "aws_json", replace), patch.object(provision, "verified_runtime"),
                          patch.object(provision.time, "time", side_effect=lambda: 1798761600 if reads >= at_read else 1797290100)):
                        output = self.dispatch("execute", 1)
                    self.assertEqual(self.objects[key], content)
                    self.assertEqual(len(self.objects), 2 if at_read == 3 else 1)
                    self.assertEqual(reads, at_read)
                    self.assertNotIn("removed", output)
                    self.assertNotIn("apply", self.verbs)
                    if at_read == 3:
                        self.assertIn((key[0], self.prefix+"attempts/202/start"), self.objects)
                        self.objects.clear()

    def test_conflicting_upload_readback_requires_reconciliation(self):
        self.env["OPERATION"] = "APPLY"
        def conflict(env, stage, service, action, *args):
            result = self.aws(env, stage, service, action, *args)
            if action == "head-object" and "plans/test/202.tfplan" in args:
                return result | {"VersionId": "unexpected"}
            return result

        with patch.object(provision, "aws_json", conflict):
            output = self.dispatch("execute", 1)
        self.assertIn("reconcile privately", output)
        self.assertEqual(self.objects, {(BACKEND["state_bucket"], "plans/test/202.tfplan"): self.plan_bytes})
        self.assertFalse((self.work / "summary").exists())

    def test_missing_object_expiry_removes_upload_without_reference(self):
        self.env["OPERATION"] = "APPLY"
        self.expiration = ""
        output = self.dispatch("execute", 1)
        self.assertIn("empty history verified", output)
        self.assertNotIn("review reference", output)
        self.assertFalse(self.objects or list(self.work.rglob("review.tfplan")))

    def test_extra_plan_version_blocks_approval(self):
        self.plan()

        def conflict(env, stage, service, action, *args):
            result = self.aws(env, stage, service, action, *args)
            if action == "list-object-versions" and result["Prefix"].endswith(".tfplan"):
                result["Versions"].append({"Key": result["Prefix"], "VersionId": "old", "IsLatest": False})
            return result

        with patch.object(provision, "aws_json", conflict):
            self.assertIn("ambiguous saved plan", self.dispatch("execute", 1))
        self.assertNotIn("apply", self.verbs)
        self.assertEqual(len(self.objects), 1)

    @patch.object(provision, "read_state")
    def test_state_changes_during_approval_preflight(self, state):
        self.state = "v2"
        current = {"version": "v2", "serial": 2, "lineage": "first"}
        state.return_value = current
        self.plan()
        state.side_effect = [current, current | {"version": "v3", "serial": 3}]
        self.assertIn("backend changed", self.dispatch("execute", 1))
        self.assertEqual(len(self.objects), 1)
        self.assertNotIn("apply", self.verbs)

    @patch.object(provision, "read_state", return_value={"version": "v2", "serial": 1, "lineage": "fixture"})
    def test_code_update_requires_ci_before_reservation(self, state):
        self.state = "v2"
        self.code_update = True
        self.plan()
        self.assertIn("reviewed inputs changed", self.dispatch("execute", 1, LAMBDA_PACKAGE=json.dumps(ARTIFACT)))
        self.assertEqual(len(self.objects), 1)
        self.dispatch("execute")
        self.assertEqual(self.downloads, ["101", "101"])

    def test_unverified_retention_blocks_apply(self):
        rule = self.rule
        for delta in ({"Status": "Disabled"}, {"Filter": {"Prefix": ""}}, {"Expiration": {}},
                      {"NoncurrentVersionExpiration": {"NoncurrentDays": 1, "NewerNoncurrentVersions": 1}}):
            self.rule = rule | delta
            self.assertIn("verified custody", self.dispatch("execute", 1, OPERATION="APPLY"))
        self.assertFalse(self.objects)
        self.rule = rule
        self.plan()
        self.rule = {}
        self.assertIn("APPLY unavailable", self.dispatch("execute", 1))

    def test_overlapping_expiry_prevents_custody(self):
        for scope in ({"Prefix": "plans/"}, {"Prefix": "plans/test/"}, {"Prefix": "plans/test/sub/"},
                      {"Prefix": BACKEND["state_key"]}, {"Prefix": BACKEND["state_key"] + ".tflock"},
                      {"Prefix": "first-test/fixture-test-state/product/attempts/"},
                      {"Filter": {"Prefix": self.prefix}}, {"Prefix": ""},
                      {"Prefix": self.prefix + "attempt"},
                      {"Filter": {"Prefix": self.prefix + "attempts/202/start"}},
                      {"Filter": {"And": {"Prefix": self.prefix + "incidents/202/",
                                          "ObjectSizeGreaterThan": 0}}},
                      {"Filter": {"Prefix": self.prefix, "And": {"Prefix": "other/"}}},
                      {"Filter": {"Tag": {"Key": "scope", "Value": "fixture"}}},
                      {"Filter": {}}, {}):
            with self.subTest(scope=scope):
                self.extra_rules = [{"Status": "Enabled", "Expiration": {"Days": 1}, **scope}]
                self.assertIn("verified custody", self.dispatch("execute", 1, OPERATION="APPLY"))
                self.assertFalse(self.objects)

    def test_new_noncurrent_expiry_blocks_apply_before_reservation(self):
        self.plan()
        before = self.objects.copy()
        self.extra_rules = [{"Status": "Enabled", "Prefix": self.prefix + "incidents/",
                             "NoncurrentVersionExpiration": {"NoncurrentDays": 1}}]
        self.assertIn("APPLY unavailable", self.dispatch("execute", 1))
        self.assertEqual(self.objects, before)
        self.assertEqual(self.verbs, ["init", "validate", "plan", "show"])

    def test_safe_extra_rules_allow_exact_plan_and_apply(self):
        self.extra_rules = [
            self.rule | {"Status": "Disabled", "Filter": {}},
            self.rule | {"Filter": {"Prefix": "unrelated/"}},
            {"Status": "Enabled", "Filter": {}, "AbortIncompleteMultipartUpload": {"DaysAfterInitiation": 1}},
        ]
        self.plan()
        self.dispatch("execute")
        self.assertEqual(self.verbs[-1], "apply")

    def test_absent_or_denied_state_bucket_never_reaches_init(self):
        for reason in ("NoSuchBucket", "AccessDenied"):
            provision.verify_private_bucket.side_effect = provision.PlanError(reason)
            self.dispatch("execute", 1, PRIVATE_BUCKET="")
        self.assertFalse(self.verbs or self.objects)

    def test_unexpected_role_stops_before_backend_access(self):
        self.dispatch("execute", 1, AWS_ROLE_ARN=BACKEND["role"].replace("FixtureWriter", "Other"))
        provision.verify_private_bucket.assert_not_called()
        self.assertFalse(self.verbs)

    def test_dns_collision_blocks_creation(self):
        original = self.aws

        def occupied(env, stage, service, action, *args):
            if service == "route53":
                return {"ResourceRecordSets": [{"Name": "Console.test.example.", "Type": kind}]}
            return original(env, stage, service, action, *args)

        with patch.object(provision, "aws_json", occupied):
            for kind in ("A", "CNAME"):
                self.assertIn("DNS collision", self.dispatch("execute", 1))
        self.assertFalse(self.objects)

    def test_dns_requires_known_false(self):
        for self.dns, self.unknown in (({}, {}), ({"allow_overwrite": True}, {}),
                                       ({"allow_overwrite": False}, {"allow_overwrite": True}),
                                       ({"allow_overwrite": False}, {"name": True})):
            self.assertIn("DNS overwrite", self.dispatch("execute", 1))
        self.assertFalse(self.objects)

    @patch.object(provision, "read_state")
    def test_existing_update_and_noop(self, state):
        self.env["LAMBDA_PACKAGE"] = json.dumps(ARTIFACT)
        self.state = "v2"
        state.return_value = {"version": "v2", "serial": 2, "lineage": "fixture"}
        with patch.object(provision, "plan_retention", return_value=False):
            self.assertIn("Changes detected", self.dispatch("execute"))
            (self.work / "output").unlink()
        self.noop = True
        self.assertIn("No changes", self.dispatch("execute", OPERATION="APPLY"))
        self.assertFalse((self.work / "output").exists())
        self.assertFalse(self.objects)
        self.noop = False
        self.plan()
        self.assertIn("empty history verified", self.dispatch("execute"))
        self.assertEqual(self.verbs[-4:], ["init", "validate", "show", "apply"])
        self.assertFalse(self.downloads)
        provision.verify_absent_bucket.assert_not_called()
        self.assertFalse(list(self.work.rglob("review.tfplan")))

    @patch.object(provision, "read_state")
    def test_state_and_private_version_bound_before_rendering(self, state):
        self.state = "v2"
        original = {"version": "v2", "lineage": "first", "serial": 2}
        state.return_value = original
        self.plan()
        for delta in ({"version": "v3"}, {"lineage": "other"}, {"serial": 3}):
            state.return_value = original | delta
            self.assertIn("saved plan", self.dispatch("execute", 1))
        state.return_value = original
        self.version = "different"
        self.assertIn("saved plan", self.dispatch("execute", 1))
        self.assertEqual(self.verbs.count("show"), 1)
        self.assertEqual(len(self.objects), 1)

    @patch.object(provision, "observe_backend", side_effect=[None, {"version": "new"}])
    def test_concurrent_change_after_unlock_discards_plan(self, observe):
        self.assertIn("backend changed", self.dispatch("execute", 1))
        self.assertFalse(self.objects)

    def test_conflicting_discovery_blocks_both_modes(self):
        self.product_route(full=True)
        observed, = provision.storage_observations()
        for delta in (dict(history=None), dict(history=[BACKEND["state_bucket"]]),
                      dict(backend_region="us-west-1"), dict(dependencies="")):
            with patch.dict(observed, delta):
                for operation in ("PLAN", "APPLY"):
                    self.dispatch("execute", 1, OPERATION=operation)
        self.assertFalse(self.verbs or self.objects)

    def test_slow_preflight_and_slow_reservation(self):
        self.plan()
        start = int(self.env["TEST_BUDGET_START"])
        for clock in ([start+121], [start, start+211]):
            with patch.object(provision.time, "clock_gettime", side_effect=[start]*3 + clock):
                self.assertIn("budget", self.dispatch("execute", 1))
            self.assertEqual(len(self.objects), 1)
            self.assertNotIn("apply", self.verbs)

    def test_full_prefix_readback_preserves_preflight_budget(self):
        self.product_route(full=True)
        self.plan()
        start = int(self.env["TEST_BUDGET_START"])
        with patch.object(provision.time, "clock_gettime", return_value=start+60):
            self.dispatch("execute")
        self.assertEqual(self.verbs.count("apply"), 1)

    def test_full_apply_reports_last_confirmed_custody_at_deadlines(self):
        self.product_route(full=True)
        self.plan()
        start = int(self.env["TEST_BUDGET_START"])
        saved = BACKEND["state_bucket"], "plans/test/202.tfplan"
        reserved = BACKEND["state_bucket"], self.prefix+"attempts/202/start"
        with patch.object(provision.time, "clock_gettime", return_value=start+60.001):
            logs = self.dispatch("execute", 1)
        self.assertIn("elapsed 60.001s", logs)
        self.assertNotIn("APPLY incident", logs)
        self.assertIn(saved, self.objects)
        self.assertNotIn(reserved, self.objects)
        with patch.object(provision.time, "clock_gettime",
                          side_effect=lambda _: start + (210.001 if reserved in self.objects else 60)):
            logs = self.dispatch("execute", 1)
        self.assertIn("before apply: elapsed 210.001s", logs)
        self.assertIn("APPLY incident; last confirmed custody: reservation verified; private plan removed "
                      "and empty history verified", logs)
        self.assertNotIn(saved, self.objects)
        self.assertIn(reserved, self.objects)
        self.assertNotIn("apply", self.verbs)
        self.assertNotIn("release=", (self.work / "output").read_text())

    def test_digest_tampering_fails_before_reservation(self):
        self.plan()
        self.dispatch("bind", 1, REVIEW_DIGEST="")
        for delta in (dict(LAMBDA_PACKAGE=json.dumps(ARTIFACT)), dict(BASE_DOMAIN="different.example"),
                      dict(TF_STATE_KEY="test/other.tfstate"), dict(GITHUB_SHA="c"*40),
                      dict(REVIEW_DIGEST="0"*64)):
            self.dispatch("execute", 1, **delta)
        self.objects["fixture-test-state", "plans/test/202.tfplan"] = b"altered"
        self.assertIn("saved plan", self.dispatch("execute", 1))
        self.assertEqual(len(self.objects), 1)
        self.assertNotIn("apply", self.verbs)

    def test_custody_exclusions_before_credentials_or_writes(self):
        for phase in ("PLAN", "APPLY"):
            for mode in ("bind", "execute"):
                for field, value in (("LEGACY_STATE_BUCKET_NAMES", '["fixture-test-state"]'),
                                     ("LEGACY_STATE_BUCKET_NAMES", "null"), ("LEGACY_STATE_BUCKET_NAMES", "{}"),
                                     ("ACL_TRUSTSTORE_URI", "s3://fixture-test-state/acl.pem"),
                                     ("PROCESSOR_TRUSTSTORE_URI", "s3://fixture-test-state/processor.pem"),
                                     ("LAMBDA_PACKAGE", json.dumps(ARTIFACT | {"bucket": "fixture-test-state"}))):
                    self.dispatch(mode, 1, OPERATION=phase, **{field: value})
        self.assertFalse((self.work / "output").exists())
        self.assertFalse(self.objects or self.verbs)
        self.dispatch("bind", LEGACY_STATE_BUCKET_NAMES="[]")

    def test_emergency_state_private_and_attempt_retained(self):
        self.unversioned = True
        self.plan()
        self.failure = provision.ReleaseRefused("private diagnostic")
        self.assertIn("incident 202", self.dispatch("execute", 1))
        self.assertIn("previous apply incident", self.dispatch(
            "execute", 1, GITHUB_RUN_ID="404", OPERATION="PLAN", GITHUB_JOB="plan", REVIEW_DIGEST=""))
        self.assertEqual(self.objects["fixture-test-state", self.prefix+"incidents/202/errored.tfstate"],
                         b"private emergency state")
        self.assertIn("previous apply", self.dispatch("execute", 1))
        self.assertEqual(self.verbs.count("apply"), 1)

    def test_never_writes_recovery_to_unverified_backend(self):
        self.plan()
        self.failure = True
        provision.verify_private_bucket.side_effect = [None, None, provision.PlanError("denied")]
        self.assertIn("runner only", self.dispatch("execute", 1))
        self.assertEqual(len(self.objects), 1)
        state, = self.work.rglob("errored.tfstate")
        self.assertEqual(state.read_bytes(), b"private emergency state")

    def test_timeout_falls_back_to_verified_state_bucket(self):
        self.plan()
        self.failure = subprocess.TimeoutExpired("terraform", 600)
        self.assertIn("test state bucket", self.dispatch("execute", 1))
        self.assertEqual(self.objects[BACKEND["state_bucket"], self.prefix+"incidents/202/errored.tfstate"],
                         b"private emergency state")

    def test_interruption_with_recovery_denied_preserves_local_copy(self):
        self.plan()
        self.failure = KeyboardInterrupt()
        self.denied.add(BACKEND["state_bucket"])
        self.assertIn("runner only", self.dispatch("execute", 1))
        state, = self.work.rglob("errored.tfstate")
        self.assertEqual(state.read_bytes(), b"private emergency state")
        self.assertEqual(state.stat().st_mode & 0o777, 0o600)
        self.assertEqual(state.parent.stat().st_mode & 0o777, 0o700)
        self.assertFalse(list(self.work.rglob("review.tfplan")))
        self.assertIn("previous apply", self.dispatch("execute", 1))
