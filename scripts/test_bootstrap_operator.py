"""Retired foundation model for offline contract tests only."""
import json
import sys
from time import time

from installation import digest, parameter
from private_test_install import aws, foundation_session, read_private
from terraform_test_plan import BUCKET, REGION, matches, release_bucket
from test_preview import check_exclusions
from verify_test_release import require


def check_custody(target, decision):
    history = decision.get("history")
    require(decision.get("target") == target and isinstance(history, list)
            and all(matches(BUCKET, bucket) for bucket in history)
            and matches("[a-f0-9]{64}", decision.get("evidence_sha256"))
            and type(decision.get("valid_until")) is int and decision["valid_until"] > time()+1200,
            "invalid independent evidence")
    check_exclusions(target, history)
    required = {"active_backend", "complete_history", "recovery_denied", "transport_enforced",
                "state_equivalent_access", "encrypted_runner_scratch"}
    extra = {"isolated_plan_permissions", "exclusive_prefix", "no_removal_barriers", "unversioned"}
    flags = set(decision) - {"target", "history", "evidence_sha256", "valid_until"}
    require(required <= flags <= required | extra and all(decision[k] is True for k in flags),
            "incomplete independent review")


def create_release_storage(binding):
    record, _ = parameter(read_private, binding, "custody")
    check_custody(binding, record)
    bucket = release_bucket(binding)
    args = dict(Bucket=bucket, ExpectedBucketOwner=binding["account"])
    # Create only in Ohio. A collision or uncertain write stops the operation.
    aws("s3api", "create-bucket", Bucket=bucket, ObjectOwnership="BucketOwnerEnforced",
        CreateBucketConfiguration={"LocationConstraint": REGION})
    aws("s3api", "put-public-access-block", **args, PublicAccessBlockConfiguration=dict(
        BlockPublicAcls=True, IgnorePublicAcls=True, BlockPublicPolicy=True, RestrictPublicBuckets=True))
    aws("s3api", "put-bucket-encryption", **args, ServerSideEncryptionConfiguration={
        "Rules": [{"ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}]})
    aws("s3api", "put-bucket-versioning", **args, VersioningConfiguration={"Status": "Enabled"})
    arn = "arn:aws:s3:::" + bucket
    policy = dict(Version="2012-10-17", Statement=[
        dict(Effect="Deny", Principal="*", Action="s3:*", Resource=[arn, arn+"/*"],
             Condition={"Bool": {"aws:SecureTransport": "false"}}),
        dict(Effect="Deny", Principal="*", Action="s3:*", Resource=[arn, arn+"/*"],
             Condition={"StringNotEquals": {"aws:PrincipalAccount": binding["account"]}})])
    aws("s3api", "put-bucket-policy", **args, Policy=json.dumps(policy))
    require(aws("s3api", "get-bucket-versioning", **args)["Status"] == "Enabled"
            and aws("s3api", "get-bucket-policy-status", **args)["PolicyStatus"]["IsPublic"] is False,
            "release storage not verified")


def produce(action, target, decision):
    require(action in {"custody", "releases"} and decision["target"] == target,
            "unexpected TEST foundation scope")
    foundation_session(target)
    if action == "releases":
        require(decision.keys() == {"target"}, "unexpected publication target")
        return create_release_storage(target)
    check_custody(target, decision)
    name = "/test/acq/" + digest(target) + "/" + action
    aws("ssm", "put-parameter", Name=name, Type="String", Value=json.dumps(decision), Overwrite=False)


if __name__ == "__main__":
    sys.exit("Retired TEST operator. Only protected deploy-product is active; fresh installation blocked.")
