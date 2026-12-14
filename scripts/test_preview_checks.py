import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

import test_preview as preview
from test_terraform_test_plan import BACKEND, KEY_ID, enrolled
from test_terraform_root import materialize, guard_resource
from terraform_test_plan import DOMAINS, stack_inputs


class PreviewChecks(unittest.TestCase):
    def test_diagnostic_release_bucket_is_reserved_before_identity(self):
        env = {key: value for key, value in enrolled().items() if key in {"BASE_DOMAIN", "DNS_ZONE_ID"}}
        env.update(OPERATION="PLAN", GITHUB_JOB="plan")
        bucket = "acq-sim-test-releases-123456789012-us-east-1"
        for delta, binding in (({}, BACKEND | {"state_bucket": bucket}),
                               ({"PRIVATE_BUCKET": bucket}, BACKEND),
                               ({"LEGACY_STATE_BUCKET_NAMES": json.dumps([bucket])}, BACKEND)):
            with self.assertRaises(preview.PlanError):
                preview.bind(env | delta, binding)

    def test_manual_cursor_alias_and_mixed_certificates_are_refused(self):
        env = enrolled()
        for delta in ({"BOOTSTRAP_ADMIN_SECRET_ARN":
                       "arn:aws:secretsmanager:us-east-1:123456789012:secret:/acq-sim/test/history-cursor-ABCDEF"},
                      {"ACL_CERTIFICATE_ARN": env["API_CERTIFICATE_ARN"][:-1] + "f"}):
            with self.assertRaises(preview.PlanError):
                stack_inputs(env | delta, BACKEND)

    def test_full_discovery_root_uses_one_certificate_and_no_secret_input(self):
        env = enrolled()
        for key in ["AVAILABILITY_ZONES", "LAMBDA_PACKAGE", *(d.upper()+"_CERTIFICATE_ARN" for d in DOMAINS)]:
            del env[key]
        inputs = stack_inputs(env, BACKEND, discover_network=True, discover_package=True)
        self.assertEqual(inputs["release_artifact_bucket_name"], "acq-sim-test-releases-123456789012-us-east-1")
        self.assertFalse(any(k.endswith("_certificate_arn") for k in inputs))
        with tempfile.TemporaryDirectory() as directory:
            root = materialize(Path(directory))
            self.assertEqual((root / "main.tf").read_text().count("local.test_certificate_arn"), 6)
            self.assertNotIn("test_history_cursor", (root / "variables_inputs.tf").read_text())
            self.assertIn("allow_overwrite = false", (root / "certificate.tf").read_text())
        with self.assertRaisesRegex(preview.PlanError, "legacy cursor"):
            guard_resource({"type": "aws_lambda_function"},
                           {"environment": [{"variables": {"HISTORY_CURSOR_KEY_B64": "never-print"}}]},
                           BACKEND["role"], BACKEND["state_bucket"], preview.PlanError)

    def test_certificate_reuse_ownership_and_collision(self):
        arn = f"arn:aws:acm:us-east-1:{BACKEND['account']}:certificate/{KEY_ID}"
        cert = dict(CertificateArn=arn, DomainName="*.test.example", Status="ISSUED",
                    Type="AMAZON_ISSUED", SubjectAlternativeNames=["*.test.example"], KeyAlgorithm="RSA_2048",
                    NotBefore="2020-01-01T00:00:00Z", NotAfter="2099-01-01T00:00:00Z")
        hosted = dict(Id="ZTEST", Name="test.example.", Config={"PrivateZone": False})
        records = dict(IsTruncated=False, ResourceRecordSets=[])
        zones = [dict(ZoneName="us-east-1"+s, RegionName="us-east-1", ZoneType="availability-zone",
                      State="available", OptInStatus="opted-in") for s in "ab"]
        inputs = dict(base_domain="test.example", dns_zone_id="ZTEST", aws_account_id=BACKEND["account"])

        def select(state=None):
            read = MagicMock(side_effect=[{"HostedZone": hosted}, records, {"AvailabilityZones": zones},
                                          {"CertificateSummaryList": [cert]}, {"Certificate": cert}])
            return preview.discover(read, inputs, state)["existing_certificate"]

        self.assertEqual(select(), arn)
        self.assertIsNone(select({"zones": ["us-east-1a", "us-east-1b"], "certs": [arn]}))
        state = {"zones": ["us-east-1a", "us-east-1b"], "certs": [arn],
                 "challenges": [["_proof.test.example", "_value.example"]]}
        cert["DomainValidationOptions"] = [dict(DomainName="*.test.example", ValidationStatus="SUCCESS",
            ResourceRecord=dict(Name="_proof.test.example.", Type="CNAME", Value="_value.example."))]
        records["ResourceRecordSets"].append(dict(Name="_proof.test.example.", Type="CNAME",
                                                  ResourceRecords=[dict(Value="_value.example.")]))
        self.assertIsNone(select(state))
        records["ResourceRecordSets"][0]["ResourceRecords"][0]["Value"] = "unrelated.example."
        with self.assertRaisesRegex(preview.PlanError, "collision"):
            select(state)
        records["ResourceRecordSets"].clear()
        cert["NotAfter"] = "2021-01-01T00:00:00Z"
        with self.assertRaisesRegex(preview.PlanError, "wildcard"):
            select()
        records["ResourceRecordSets"].append({"Name": "api.test.example.", "Type": "CNAME"})
        with self.assertRaisesRegex(preview.PlanError, "collision"):
            select()

    def test_diagnostic_rejects_unsafe_changes_and_incomplete_streams(self):
        for event in [{"type": "resource_drift"}, {"type": "planned_change", "change": {"action": "replace"}},
                      {"type": "planned_change", "change": {"action": "delete"}},
                      {"type": "planned_change", "change": {"action": "create"}}]:
            with self.assertRaises(preview.PlanError):
                preview.validate_events(json.dumps(event), False, 2)
