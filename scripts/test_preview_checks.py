import json
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import test_preview as preview
from test_terraform_test_plan import BACKEND, KEY_ID, enrolled
from test_terraform_root import guard_resource
from terraform_test_plan import DOMAINS, stack_inputs

ISSUER_CURVE = "ECC_NIST_EDWARDS25519"


class PreviewChecks(unittest.TestCase):
    def test_full_release_bucket_is_reserved_before_identity(self):
        env = {key: value for key, value in enrolled().items() if key in {"BASE_DOMAIN", "DNS_ZONE_ID"}}
        env.update(OPERATION="PLAN", GITHUB_JOB="plan")
        bucket = "acq-sim-test-releases-123456789012-us-east-2"
        retired = {"PRIVATE_BUCKET": bucket, "LEGACY_STATE_BUCKET_NAMES": json.dumps([bucket]),
                   "ACL_FQDN": "acl.production.example.org", "HISTORY_CURSOR": "ignored"}
        self.assertEqual(preview.basic_inputs(env | retired, BACKEND), preview.basic_inputs(env, BACKEND))
        with self.assertRaises(preview.PlanError):
            preview.basic_inputs(env | retired, BACKEND | {"state_bucket": bucket})

    def test_manual_cursor_alias_and_mixed_certificates_are_refused(self):
        env = enrolled()
        for delta in ({"BOOTSTRAP_ADMIN_SECRET_ARN":
                       "arn:aws:secretsmanager:us-east-2:123456789012:secret:/acq-sim/test/history-cursor-ABCDEF"},
                      {"ACL_CERTIFICATE_ARN": env["API_CERTIFICATE_ARN"][:-1] + "f"}):
            with self.assertRaises(preview.PlanError):
                stack_inputs(env | delta, BACKEND)

    def test_full_discovery_root_uses_two_certificates_and_no_secret_input(self):
        env = enrolled()
        for key in ["AVAILABILITY_ZONES", "LAMBDA_PACKAGE", *(d.upper()+"_CERTIFICATE_ARN" for d in DOMAINS)]:
            del env[key]
        inputs = stack_inputs(env, BACKEND, discover_network=True, discover_package=True)
        self.assertEqual(inputs["release_artifact_bucket_name"], "acq-sim-test-releases-123456789012-us-east-2")
        self.assertFalse(any(k.endswith("_certificate_arn") for k in inputs))
        envs = Path(__file__).resolve().parents[1] / "infra/terraform-stack/envs"
        root, foundation = envs / "stack", envs / "foundation"
        app = (root / "main.tf").read_text()
        shared = (foundation / "main.tf").read_text()
        self.assertEqual(app.count("local.test_certificate_arn"), 4)
        self.assertEqual(shared.count("local.test_certificate_arn"), 1)
        self.assertEqual(shared.count("local.viewer_certificate_arn"), 1)
        self.assertNotIn("local.viewer_certificate_arn", app)
        self.assertIn("data.aws_ssm_parameter.origin.value", app)
        self.assertNotIn('resource "aws_acm_certificate"', (root / "certificate.tf").read_text())
        api = root.parents[1] / "modules/api"
        graph = "\n".join(f.read_text() for folder in (root, foundation, api) for f in folder.glob("*.tf"))
        for retired in ("history_cursor", "HISTORY_CURSOR", "READPASS#", "TestHistoryReadPasses",
                        '"cursor"', '"aws_secretsmanager_secret"', '"aws_secretsmanager_secret_version"'):
            self.assertNotIn(retired, graph)
        for required in ("WS_API_AUDIENCE", "TEST_ACL_FQDN", "EDGE_ORIGIN_VERIFY", "origin_verify"):
            self.assertIn(required, graph)
        self.assertNotIn("test_history_cursor", (root / "variables_inputs.tf").read_text())
        self.assertIn("allow_overwrite = false", (foundation / "certificate.tf").read_text())
        service = root.parents[1] / "modules/mtls"
        self.assertIn('var.environment == "test" && var.state_key == "env/test/terraform.tfstate-application"',
                      (root / "variables.tf").read_text())
        effective = (graph + "".join(p.read_text() for p in service.glob("*.tf"))).replace("${var.environment}", "test")
        for marker in ("mutual_tls_authentication", "truststore_", "ENV#test#TLS#", "MTLS_DOMAIN", "TEST_ACL_IDENTITY_PARAMETER", "AWS-Parameters-and-Secrets", "CUSTOM"):
            self.assertNotIn(marker, effective)
        for obsolete in ("ENV#test#SERVICE#", "ENV#test#DEMO", "CONFIG#ACTIVE", "CALLER#svc-console"):
            self.assertNotIn(obsolete, effective + (root.parents[1] / "modules/ws/main.tf").read_text())
        for marker in ('authorization = "AWS_IAM"', 'security_policy          = "TLS_1_2"',
                       "disable_execute_api_endpoint = true", "ENV#test#MANDATE#*",
                       "kms:Sign", "ECC_NIST_EDWARDS25519", "execute-api:Invoke"):
            self.assertIn(marker, effective)
        with self.assertRaisesRegex(preview.PlanError, "legacy cursor"):
            guard_resource({"type": "aws_lambda_function"},
                           {"environment": [{"variables": {"HISTORY_CURSOR_KEY_B64": "never-print"}}]},
                           BACKEND["role"], BACKEND["state_bucket"], preview.PlanError)

    def test_deny_retired_or_wrong_test_resources(self):
        key = dict(key_usage="SIGN_VERIFY", customer_master_key_spec=ISSUER_CURVE,
                   multi_region=False, is_enabled=True)
        for kind, values in [
            ("aws_lambda_function", {"layers": ["legacy"]}),
            ("aws_api_gateway_authorizer", {}),
            ("aws_api_gateway_method", dict(authorization="AWS_IAM", http_method="ANY")),
            ("aws_api_gateway_method", dict(authorization="CUSTOM", http_method="POST")),
            ("aws_kms_grant", {}),
            ("aws_kms_key", key | dict(customer_master_key_spec="ECC_NIST_P256")),
            ("aws_kms_key", key | dict(enable_key_rotation=True)),
            ("aws_kms_key", key | dict(bypass_policy_lockout_safety_check=True)),
        ]:
            with self.subTest(kind=kind), self.assertRaises(preview.PlanError):
                guard_resource({"type":kind}, values, BACKEND["role"], BACKEND["state_bucket"], preview.PlanError)

    def test_certificate_reuse_ownership_and_collision(self):
        arn = f"arn:aws:acm:us-east-2:{BACKEND['account']}:certificate/{KEY_ID}"
        cert = dict(CertificateArn=arn, DomainName="*.test.example", Status="ISSUED",
                    Type="AMAZON_ISSUED", SubjectAlternativeNames=["*.test.example"], KeyAlgorithm="RSA_2048",
                    NotBefore="2020-01-01T00:00:00Z", NotAfter="2099-01-01T00:00:00Z")
        hosted = dict(Id="ZTEST", Name="test.example.", Config={"PrivateZone": False})
        records = dict(IsTruncated=False, ResourceRecordSets=[])
        zones = [dict(ZoneName="us-east-2"+s, RegionName="us-east-2", ZoneType="availability-zone",
                      State="available", OptInStatus="opted-in") for s in "ab"]
        inputs = dict(base_domain="test.example", dns_zone_id="ZTEST", aws_account_id=BACKEND["account"])

        def select(state=None, replies=None):
            read = MagicMock(side_effect=[{"HostedZone": hosted}, records, {"AvailabilityZones": zones},
                                          *(replies or [{"CertificateSummaryList": [cert]}, {"Certificate": cert}]),
                                          {"CertificateSummaryList": []}])
            selected = preview.discover(read, inputs, state)["existing_certificate"]
            self.assertNotIn("--no-paginate", read.call_args_list[1].args)
            if replies and replies[0].get("NextToken"):
                self.assertEqual(read.call_args_list[4].args[-2:], ("--starting-token", replies[0]["NextToken"]))
            return selected

        self.assertEqual(select(), arn)
        for bad, reason in ((dict(SubjectAlternativeNames=["other.example"]), "SAN"),
                            (dict(Type="IMPORTED"), "type"),
                            (dict(CertificateArn="private"), "identity"),
                            (dict(DomainValidationOptions=None), "challenge")):
            with self.assertRaisesRegex(preview.PlanError, "regional certificate: .*" + reason) as error:
                select(replies=[{"CertificateSummaryList": [cert]}, {"Certificate": cert | bad}])
            self.assertNotIn(arn, str(error.exception))
        for replies in ([preview.PlanError("read denied")], [{"CertificateSummaryList": [cert]}, {}],
                        [{"CertificateSummaryList": []}]):
            with self.assertRaisesRegex(preview.PlanError, "regional certificate:"):
                select({"zones": ["us-east-2a", "us-east-2b"], "certs": [arn]}, replies)
        cert["DomainValidationOptions"] = [dict(DomainName="*.test.example", ValidationStatus="SUCCESS",
            ResourceRecord=dict(Name="_proof.test.example.", Type="CNAME", Value="_value.example."))]
        apex = cert | dict(DomainName="test.example", SubjectAlternativeNames=["test.example", "*.test.example"])
        summary = dict(DomainName="test.example", CertificateArn=arn,
                       SubjectAlternativeNameSummaries=apex["SubjectAlternativeNames"],
                       HasAdditionalSubjectAlternativeNames=False)
        self.assertEqual(select(replies=[{"CertificateSummaryList": [summary]}, {"Certificate": apex}]), arn)
        partial = summary | dict(SubjectAlternativeNameSummaries=["test.example"],
                                 HasAdditionalSubjectAlternativeNames=True)
        page = {"CertificateSummaryList": [], "NextToken": "continuation"}
        self.assertEqual(select(replies=[page, {"CertificateSummaryList": [partial]}, {"Certificate": apex}]), arn)
        self.assertIsNone(select(replies=[{"CertificateSummaryList": [partial]},
                                         {"Certificate": apex | dict(SubjectAlternativeNames=["test.example"])}]))
        with self.assertRaisesRegex(preview.PlanError, "incomplete"):
            select(replies=[page, page])
        other = cert | dict(CertificateArn=arn[:-1] + ("1" if arn[-1] != "1" else "2"))
        with self.assertRaisesRegex(preview.PlanError, "ambiguous"):
            select(replies=[page | {"CertificateSummaryList": [summary]}, {"Certificate": apex},
                            {"CertificateSummaryList": [other]}, {"Certificate": other}])
        with self.assertRaisesRegex(preview.PlanError, "ownership"):
            select({"zones": ["us-east-2a", "us-east-2b"], "certs": [arn]},
                   [{"CertificateSummaryList": [other]}, {"Certificate": other}])
        self.assertEqual(select(), arn)
        records.pop("IsTruncated")
        self.assertEqual(select(), arn)
        for key in ("IsTruncated", "NextToken", "NextRecordName"):
            records[key] = True
            with self.assertRaisesRegex(preview.PlanError, "incomplete DNS"):
                select()
            del records[key]
        self.assertIsNone(select({"zones": ["us-east-2a", "us-east-2b"], "certs": [arn]},
                          [{"CertificateSummaryList": [cert]}, {"Certificate": cert | dict(DomainValidationOptions=[])}]))
        with self.assertRaisesRegex(preview.PlanError, "managed wildcard"):
            select({"zones": ["us-east-2a", "us-east-2b"], "certs": [arn]},
                   [{"CertificateSummaryList": [summary]}, {"Certificate": apex}])
        state = {"zones": ["us-east-2a", "us-east-2b"], "certs": [arn],
                 "challenges": [["_proof.test.example", "_value.example"]]}
        records["ResourceRecordSets"].append(dict(Name="_proof.test.example.", Type="CNAME",
                                                  ResourceRecords=[dict(Value="_value.example.")]))
        self.assertIsNone(select(state))
        records["ResourceRecordSets"][0]["ResourceRecords"][0]["Value"] = "unrelated.example."
        with self.assertRaisesRegex(preview.PlanError, "collision"):
            select(state)
        records["ResourceRecordSets"].clear()
        cert["NotAfter"] = "2021-01-01T00:00:00Z"
        self.assertEqual(select(), arn)
        records["ResourceRecordSets"].append({"Name": "api.test.example.", "Type": "CNAME"})
        with self.assertRaisesRegex(preview.PlanError, "collision"):
            select()

    def test_regional_selection_and_shared_validation(self):
        inputs = dict(base_domain="test.example", dns_zone_id="ZTEST", aws_account_id=BACKEND["account"])
        zones = [dict(ZoneName="us-east-2"+s, RegionName="us-east-2", ZoneType="availability-zone",
                      State="available", OptInStatus="opted-in") for s in "ab"]
        challenge = dict(Name="_proof.test.example.", Type="CNAME", Value="_expected.example.")
        wildcard = "*.test.example"

        def certificate(region):
            return dict(CertificateArn=f"arn:aws:acm:{region}:{BACKEND['account']}:certificate/{KEY_ID}",
                        DomainName=wildcard, SubjectAlternativeNames=[wildcard], Status="ISSUED",
                        Type="AMAZON_ISSUED", KeyAlgorithm="RSA_2048", NotBefore="2020-01-01T00:00:00Z",
                        NotAfter="2099-01-01T00:00:00Z", DomainValidationOptions=[dict(
                            DomainName=wildcard, ValidationStatus="SUCCESS", ResourceRecord=challenge.copy())])

        ohio, viewer = map(certificate, ("us-east-2", "us-east-1"))
        record = dict(Name=challenge["Name"], Type="CNAME", ResourceRecords=[dict(Value=challenge["Value"])])

        def run(regional, edge, state=None, missing=False):
            replies = [{"HostedZone": dict(Id="ZTEST", Name="test.example.", Config={"PrivateZone": False})},
                       dict(IsTruncated=False, ResourceRecordSets=[] if missing else [record]), {"AvailabilityZones": zones}]
            def respond(service, action, *args):
                if service != "acm":
                    return replies.pop(0)
                group = regional if args[1] == "us-east-2" else edge
                if action == "list-certificates":
                    keys = args[args.index("--includes")+1].removeprefix("keyTypes=").split(",")
                    self.assertEqual(set(keys), {"RSA_1024", "RSA_2048", "RSA_3072", "RSA_4096",
                                                "EC_prime256v1", "EC_secp384r1", "EC_secp521r1"})
                    return {"CertificateSummaryList": [{k: c[k] for k in ("CertificateArn", "DomainName")}
                                                       for c in group]}
                return {"Certificate": next(c for c in group if c["CertificateArn"] == args[-1])}

            read = MagicMock(side_effect=respond)
            result = preview.discover(read, inputs, state)
            self.assertEqual([call.args[3] for call in read.call_args_list if call.args[1] == "list-certificates"],
                             ["us-east-2", "us-east-1"])
            return result

        for key in ("RSA-2048", "RSA_2048", "EC_prime256v1"):
            pair = [cert | dict(KeyAlgorithm=key) for cert in (ohio, viewer)]
            selected = run(pair[:1], pair[1:])
            self.assertEqual(selected["existing_certificate"], ohio["CertificateArn"])
            self.assertEqual(selected["viewer_certificate"], viewer["CertificateArn"])
            preview.ready_certificates(MagicMock(side_effect=[{"Certificate": c} for c in pair]), selected)

        for cert, role in ((ohio, "regional"), (viewer, "viewer")):
            def inventory(group):
                return run(group, []) if role == "regional" else run([], group)

            for key in ("RSA_1024", "RSA_3072", "RSA_4096", "EC_secp384r1", "EC_secp521r1",
                        "RSA-4096", "rsa-2048", "RSA-2048 ", "unknown", None, [], "omitted", "status"):
                bad = cert | dict(KeyAlgorithm=key, CertificateArn=cert["CertificateArn"][:-1] + "0")
                if key == "omitted":
                    del bad["KeyAlgorithm"]
                if key == "status":
                    bad.update(KeyAlgorithm="RSA_2048", Status=None)
                arn = bad["CertificateArn"]
                selected = inventory([bad])
                self.assertIn(arn, selected.values())
                owned = dict(zones=["us-east-2a", "us-east-2b"], certs=[arn])
                managed = run([bad], [], owned) if role == "regional" else run([], [bad], owned)
                self.assertNotIn(arn, managed.values())
                for choice in (selected, managed):
                    with self.assertRaisesRegex(preview.PlanError, role + " .*" + ("status" if key == "status" else "algorithm")):
                        preview.ready_certificates(MagicMock(return_value={"Certificate": bad}), choice, owned=[arn])
                with self.assertRaisesRegex(preview.PlanError, role + " certificate: ambiguous"):
                    inventory([cert, bad])
                with self.assertRaisesRegex(preview.PlanError, role + " certificate: unsupported"):
                    inventory([bad | dict(Type="IMPORTED")])
                unrelated = bad | dict(DomainName="other.example", SubjectAlternativeNames=["other.example"])
                selected = inventory([unrelated, cert])
                self.assertIn(cert["CertificateArn"], selected.values())
        for regional, edge in (([ohio], [viewer]), ([ohio], []), ([], [viewer])):
            selected = run(regional, edge)
            self.assertEqual(selected["existing_certificate"], ohio["CertificateArn"] if regional else None)
            self.assertEqual(selected["viewer_certificate"], viewer["CertificateArn"] if edge else None)
            self.assertEqual(selected["external_validation"], None if regional and edge else
                             ["_proof.test.example", "_expected.example"])
        for regional, edge in (([ohio], []), ([], [viewer])):
            selected = run(regional, edge, missing=True)
            self.assertIsNone(selected["external_validation"])
            self.assertEqual(selected["reused_challenge"], ["_proof.test.example", "CNAME", "_expected.example"])
        option = ohio["DomainValidationOptions"][0]
        for options in ([option, option],
                        [option | dict(ResourceRecord=challenge | dict(Type="TXT"))]):
            with self.assertRaisesRegex(preview.PlanError, "challenge"):
                run([ohio | dict(DomainValidationOptions=options)], [], missing=True)
        state = dict(zones=[z["ZoneName"] for z in zones], certs=[ohio["CertificateArn"], viewer["CertificateArn"]],
                     challenges=[["_proof.test.example", "_expected.example"]])
        self.assertIsNone(run([ohio], [viewer], state)["external_validation"])
        pending = [cert | dict(Status="PENDING_VALIDATION", DomainValidationOptions=[
            dict(DomainName=wildcard, ValidationStatus="PENDING_VALIDATION", ResourceRecord=challenge)])
            for cert in (ohio, viewer)]
        binding = BACKEND | inputs
        resources = [dict(type="aws_acm_certificate", mode="managed", name=name,
                          instances=[dict(index_key=0, attributes=dict(domain_name=wildcard, arn=cert["CertificateArn"]))])
                     for name, cert in zip(("test", "viewer"), pending)]
        resources.append(dict(type="aws_subnet", module="module.network", mode="managed", name="public",
                              instances=[dict(index_key=1, attributes=dict(availability_zone="us-east-2a"))]))
        partial = preview.existing(dict(resources=resources), binding)
        result = run(pending[:1], pending[1:], partial, missing=True)
        self.assertEqual(result["availability_zones"], ["us-east-2b", "us-east-2a"])
        self.assertIsNone(result["existing_certificate"])
        self.assertIsNone(result["viewer_certificate"])
        self.assertIsNone(result["external_validation"])
        self.assertIsNone(run(pending[:1], pending[1:], state, missing=True)["external_validation"])
        self.assertEqual(run(pending[:1], pending[1:], partial)["external_validation"], state["challenges"][0])
        outputs = {key: {"value": cert["CertificateArn"]} for key, cert in
                   zip(("test_certificate_arn", "viewer_certificate_arn"), pending)}
        for pair in (pending, [ohio, pending[1]]):
            with self.assertRaisesRegex(preview.PlanError, "not ready"):
                preview.ready_certificates(MagicMock(side_effect=[{"Certificate": c} for c in pair]),
                                           result, outputs, partial["certs"])
        preview.ready_certificates(MagicMock(side_effect=[{"Certificate": ohio}, {"Certificate": viewer}]),
                                   result, outputs, partial["certs"])
        for options in ([], [option | dict(ValidationStatus="PENDING_VALIDATION")]):
            external = viewer | dict(DomainValidationOptions=options)
            mixed = run([pending[0]], [external], partial | dict(certs=[ohio["CertificateArn"]]), missing=True)
            self.assertIsNone(mixed["existing_certificate"])
            self.assertEqual(mixed["viewer_certificate"], viewer["CertificateArn"])
            self.assertEqual(mixed["reused_challenge"] is None, not options)
            with self.assertRaisesRegex(preview.PlanError, "viewer .*challenge"):
                preview.ready_certificates(MagicMock(return_value={"Certificate": external}), mixed)
        for i, role in enumerate(("regional", "viewer")):
            for fields, reason in ((dict(Status="PENDING_VALIDATION"), "not issued"),
                                   (dict(Status="EXPIRED"), "expired"),
                                   (dict(NotAfter="2024-01-01T00:00:00Z"), "expired"),
                                   (dict(NotBefore="2024-01-01T00:00:01Z"), "not yet valid"),
                                   (dict(NotAfter="invalid"), "malformed"),
                                   (dict(SubjectAlternativeNames=[wildcard.upper()],
                                         NotAfter="2024-01-01T00:00:01Z"), None)):
                pair = [ohio, viewer]
                pair[i] = pair[i] | fields
                with self.subTest(role=role, fields=fields), patch.object(preview.time, "time", return_value=1704067200):
                    for ownership in (state, None):
                        selected = run(pair[:1], pair[1:], ownership)
                        for args in ([(outputs, partial["certs"])] if ownership else [(), (outputs, [])]):
                            read = MagicMock(side_effect=[{"Certificate": c} for c in pair])
                            if reason:
                                with self.assertRaisesRegex(preview.PlanError, role + " .*" + reason):
                                    preview.ready_certificates(read, selected, *args)
                            else:
                                preview.ready_certificates(read, selected, *args)
        for regional, edge in (([viewer], []), ([], [ohio]), ([], [viewer, viewer])):
            with self.assertRaises(preview.PlanError):
                run(regional, edge)
        viewer["DomainValidationOptions"][0]["ResourceRecord"]["Value"] = "_foreign.example."
        with self.assertRaises(preview.PlanError):
            run([ohio], [viewer], state)
        with self.assertRaises(preview.PlanError):
            run([], [viewer])
