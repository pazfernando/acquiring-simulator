"""TEST ZIP storage: one set of addresses from first creation through stack refresh."""
import hashlib
import json
from pathlib import Path

from terraform_test_plan import PlanError, REGION, release_bucket, strict_json, reconcile, same_value

FRAGMENT = "5cfaea22a412d0de7357dff7eb7799b71a8ec40984bd62ed1658734d0eb1c943"
KINDS = {"aws_s3_bucket" + suffix for suffix in (
    "", "_ownership_controls", "_public_access_block", "_server_side_encryption_configuration",
    "_versioning", "_policy")}
BLOCKS = ("block_public_acls", "ignore_public_acls", "block_public_policy", "restrict_public_buckets")


def check(ok):
    if not ok:
        raise PlanError("unverified TEST release storage; reconcile privately")


def policy(binding):
    bucket = "arn:aws:s3:::" + release_bucket(binding)
    objects = bucket + "/*"
    key = "releases/test/" + "?"*64 + "/lambda.zip"
    package = bucket + "/" + key

    def deny(action, resource, **condition):
        row = dict(Effect="Deny", Principal="*", Action=action, Resource=resource)
        if condition:
            row["Condition"] = condition
        return row

    # No grants. The existing role must independently have the scoped actions.
    return dict(Version="2012-10-17", Statement=[
        deny("s3:*", [bucket, objects], Bool={"aws:SecureTransport": "false"}),
        deny("s3:*", [bucket, objects], ArnNotEquals={"aws:PrincipalArn": binding["role"]}),
        deny(["s3:DeleteBucket", "s3:PutLifecycleConfiguration", "s3:PutReplicationConfiguration"], bucket),
        deny(["s3:DeleteObject*", "s3:Replicate*", "s3:PutObjectAcl"], objects),
        deny("s3:ListBucketVersions", bucket, StringNotLike={"s3:prefix": key}),
        dict(Effect="Deny", Principal="*", Action=["s3:GetObject*", "s3:PutObject"], NotResource=package),
        deny("s3:PutObject", objects, StringNotEquals={"s3:if-none-match": "*"}),
        deny("s3:PutObject", objects, StringNotEquals={"s3:x-amz-server-side-encryption": "AES256"}),
    ])


def verify(read, binding):
    args = ("--bucket", release_bucket(binding), "--expected-bucket-owner", binding["account"])
    ownership = read("s3api", "get-bucket-ownership-controls", *args)
    check(ownership == {"OwnershipControls": {"Rules": [{"ObjectOwnership": "BucketOwnerEnforced"}]}})
    check(strict_json(read("s3api", "get-bucket-policy", *args)["Policy"]) == policy(binding))
    check(read("s3api", "get-bucket-lifecycle-configuration", *args) is NO_LIFECYCLE)


NO_LIFECYCLE = object()


def render(root):
    fragment = Path(__file__).resolve().parents[1] / "infra/terraform/test-diagnostic/release.tftpl"
    raw = fragment.read_bytes()
    check(hashlib.sha256(raw).hexdigest() == FRAGMENT)
    with (root / "release.tf").open("xb") as stream:
        stream.write(raw)


def attributes(kind, values, binding):
    check(kind in KINDS and values["bucket"] == release_bucket(binding)
          and values.get("region", REGION) == REGION)
    if kind == "aws_s3_bucket":
        check(values["force_destroy"] is False and not values.get("lifecycle_rule"))
    elif kind.endswith("_policy"):
        check(strict_json(values["policy"]) == policy(binding))
    elif kind.endswith("_ownership_controls"):
        check(values["rule"] == [{"object_ownership": "BucketOwnerEnforced"}])
    elif kind.endswith("_public_access_block"):
        check(all(values[field] is True for field in BLOCKS))
    elif kind.endswith("_versioning"):
        config, = values["versioning_configuration"]
        check(config["status"] == "Enabled")
    else:
        rule, = values["rule"]
        default, = rule["apply_server_side_encryption_by_default"]
        check(default["sse_algorithm"] == "AES256" and not default.get("kms_master_key_id"))


def state(snapshot, binding):
    resources = snapshot["resources"]
    storage = [r for r in resources if not r.get("module") and r["type"].startswith("aws_s3")]
    if not storage:
        return {}
    check(len(storage) == len(KINDS) and {r["type"] for r in storage} == KINDS)
    for row in storage:
        instance, = row["instances"]
        check(row["mode"] == "managed" and row["name"] == "release"
              and row["provider"] == 'provider["registry.terraform.io/hashicorp/aws"]'
              and not {"status", "deposed", "index_key"} & instance.keys()
              and instance["attributes"]["id"] == release_bucket(binding))
        if row["type"] == "aws_s3_bucket":
            check(instance["attributes"]["arn"] == "arn:aws:s3:::" + release_bucket(binding))
        attributes(row["type"], instance["attributes"], binding)
    only = len(resources) == len(storage)
    check(not only or not snapshot.get("outputs"))
    return dict(managed_storage=True, storage_only=only)


def changes(plan, binding, create):
    selected = [r for r in plan["resource_changes"] if not r.get("module_address")
                and r["type"].startswith("aws_s3")]
    check(len(selected) == len(KINDS) and {r["type"] for r in selected} == KINDS)
    for row in selected:
        change = row["change"]
        check(row["address"] == row["type"]+".release" and row["name"] == "release"
              and row["mode"] == "managed" and not row.get("previous_address") and not row.get("deposed")
              and row.get("index") is None and change.get("importing") is None
              and change["actions"] == (["create"] if create else ["no-op"])
              and (change["before"] is None if create else same_value(change["before"], change["after"])))
        attributes(row["type"], change["after"], binding)
    planned = [r for r in plan["planned_values"]["root_module"]["resources"] if r["type"].startswith("aws_s3")]
    check(len(planned) == len(selected) and all(r["mode"] == "managed" for r in planned)
          and {r["address"] for r in planned} == {r["address"] for r in selected})
    for row in selected:
        change = row["change"]
        view = next(r for r in planned if r["address"] == row["address"])
        mask = change.get("after_unknown", {})
        pending = reconcile(change["after"], view["values"], mask)
        check(create or not pending)
        # Optional absence is also a control, not a computed affirmative.
        check(mask.get("region") is not True)
        if row["type"].endswith("_encryption_configuration"):
            for rule in mask.get("rule", []):
                for default in rule.get("apply_server_side_encryption_by_default", []):
                    check(default.get("kms_master_key_id") is not True)
    if not create:
        prior = plan["prior_state"]["values"]["root_module"]["resources"]
        previous = [r for r in prior if r["type"].startswith("aws_s3")]
        check(len(previous) == len(selected) and all(r["mode"] == "managed" for r in previous)
              and same_value({r["address"]: r["values"] for r in previous},
                             {r["address"]: r["change"]["before"] for r in selected}))
    else:
        check(not (plan.get("prior_state") or {}).get("values", {}).get("root_module", {}).get("resources"))
