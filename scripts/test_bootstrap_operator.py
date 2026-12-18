"""Retired foundation model for offline contract tests only."""
import json
import sys

from private_test_install import aws, foundation_session
from terraform_test_plan import REGION, release_bucket
from test_preview import check_exclusions
from verify_test_release import require


def create_release_storage(binding):
    check_exclusions(binding)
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
    require(action == "releases" and decision == {"target": target},
            "unexpected TEST foundation scope")
    foundation_session(target)
    return create_release_storage(target)


if __name__ == "__main__":
    sys.exit("Retired TEST operator. Only protected deploy-product is active; fresh installation blocked.")
