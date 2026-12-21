"""TEST ZIP storage: one set of addresses from first creation through stack refresh."""
import hashlib
from pathlib import Path

from terraform_test_plan import PlanError, REGION, release_bucket, strict_json, same_value

FRAGMENT = "5cfaea22a412d0de7357dff7eb7799b71a8ec40984bd62ed1658734d0eb1c943"
KINDS = {"aws_s3_bucket" + suffix for suffix in (
    "", "_ownership_controls", "_public_access_block", "_server_side_encryption_configuration",
    "_versioning", "_policy")}
BLOCKS = ("block_public_acls", "ignore_public_acls", "block_public_policy", "restrict_public_buckets")


def check(ok, reason):
    if not ok:
        # Printed by the workflow. Reasons are internal labels, never input values.
        raise PlanError(f"TEST release storage: {reason}; reconcile privately")


def single(items, reason):
    check(isinstance(items, list) and len(items) == 1 and isinstance(items[0], dict), reason)
    return items[0]


def check_policy(raw, binding, phase):
    try:
        document = strict_json(raw)
    except (TypeError, ValueError, RecursionError):
        document = None
    check(document == policy(binding), phase + " policy")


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
    check(ownership == {"OwnershipControls": {"Rules": [{"ObjectOwnership": "BucketOwnerEnforced"}]}},
          "live ownership")
    check_policy(read("s3api", "get-bucket-policy", *args).get("Policy"), binding, "live")
    check(read("s3api", "get-bucket-lifecycle-configuration", *args) is NO_LIFECYCLE, "live lifecycle")


NO_LIFECYCLE = object()


def render(root):
    fragment = Path(__file__).resolve().parents[1] / "infra/terraform/test-diagnostic/release.tftpl"
    raw = fragment.read_bytes()
    check(hashlib.sha256(raw).hexdigest() == FRAGMENT, "template integrity")
    with (root / "release.tf").open("xb") as stream:
        stream.write(raw)


def identity(kind, values, binding, phase):
    check(kind in KINDS and isinstance(values, dict) and values.get("bucket") == release_bucket(binding),
          phase + " bucket identity")
    check(values.get("region", REGION) == REGION, phase + " region")


def protections(kind, values, binding, phase):
    if kind == "aws_s3_bucket":
        check(values.get("force_destroy") is False and not values.get("lifecycle_rule"), phase + " bucket controls")
    elif kind.endswith("_policy"):
        check_policy(values.get("policy"), binding, phase)
    elif kind.endswith("_ownership_controls"):
        check(values.get("rule") == [{"object_ownership": "BucketOwnerEnforced"}], phase + " ownership")
    elif kind.endswith("_public_access_block"):
        check(all(values.get(field) is True for field in BLOCKS), phase + " public access")
    elif kind.endswith("_versioning"):
        config = single(values.get("versioning_configuration"), phase + " versioning shape")
        check(config.get("status") == "Enabled", phase + " versioning")
    else:
        rule = single(values.get("rule"), phase + " encryption rule")
        default = single(rule.get("apply_server_side_encryption_by_default"), phase + " encryption default")
        check(default.get("sse_algorithm") == "AES256", phase + " encryption algorithm")
        check(default.get("kms_master_key_id") in (None, ""), phase + " encryption key")


def state(snapshot, binding, *, partial=False):
    resources = snapshot["resources"]
    storage = [r for r in resources if not r.get("module") and r["type"].startswith("aws_s3")]
    if not storage:
        return {}
    kinds = {r["type"] for r in storage}
    check(len(storage) == len(kinds) and kinds <= KINDS, "state inventory")
    incomplete = kinds != KINDS or len(resources) == len(storage)
    for row in storage:
        instance = single(row.get("instances"), "state instance shape")
        values = instance.get("attributes")
        check(row.get("mode") == "managed" and row.get("name") == "release"
              and row.get("provider") == 'provider["registry.terraform.io/hashicorp/aws"]'
              and "index_key" not in instance
              and isinstance(values, dict) and values.get("id") == release_bucket(binding), "state identity")
        if row["type"] == "aws_s3_bucket":
            check(values.get("arn") == "arn:aws:s3:::" + release_bucket(binding), "state bucket ARN")
        identity(row["type"], values, binding, "state")
        try:
            protections(row["type"], values, binding, "state")
        except PlanError:
            if not partial:
                raise
            incomplete = True
    if partial and incomplete:
        return dict(managed_storage=True, incomplete_storage=True)
    check(kinds == KINDS and len(resources) > len(storage), "incomplete stack state")
    return dict(managed_storage=True)


def pending(mask):
    if isinstance(mask, dict):
        return any(map(pending, mask.values()))
    if isinstance(mask, list):
        return any(map(pending, mask))
    return mask is not False


def changes(plan, binding, create):
    phase = "plan create" if create else "plan no-op"
    selected = [r for r in plan["resource_changes"] if not r.get("module_address")
                and r["type"].startswith("aws_s3")]
    check(len(selected) == len(KINDS) and {r["type"] for r in selected} == KINDS, phase + " inventory")
    for row in selected:
        change = row.get("change")
        check(isinstance(change, dict) and {"before", "after", "actions"} <= change.keys(), phase + " change shape")
        check(row.get("address") == row["type"]+".release" and row.get("name") == "release"
              and row.get("mode") == "managed" and not row.get("previous_address")
              and row.get("index") is None and change.get("importing") is None, phase + " resource identity")
        check(change["actions"] == (["create"] if create else ["no-op"])
              and (change["before"] is None if create else same_value(change["before"], change["after"])),
              phase + " transition")
        identity(row["type"], change["after"], binding, phase)
        protections(row["type"], change["after"], binding, phase)
        mask = change.get("after_unknown", {})
        check(mask.get("region", False) is False and mask.get("bucket", False) is False, phase + " region mask")
        protected = {"aws_s3_bucket": ("force_destroy",), "aws_s3_bucket_policy": ("policy",),
                     "aws_s3_bucket_public_access_block": BLOCKS}
        for key in protected.get(row["type"], ()):
            check(not pending(mask.get(key, False)), phase + " pending " + key)
        if row["type"] == "aws_s3_bucket_versioning" and "versioning_configuration" in mask:
            config = single(mask["versioning_configuration"], phase + " versioning mask")
            check(config.get("status", False) is False, phase + " pending versioning")
        if row["type"].endswith("_ownership_controls"):
            check(not pending(mask.get("rule", False)), phase + " pending ownership")
        if row["type"].endswith("_encryption_configuration") and "rule" in mask:
            # The omitted KMS key may be computed on an AES256 create only.
            rule = single(mask["rule"], phase + " encryption rule mask")
            field = "apply_server_side_encryption_by_default"
            if field in rule:
                default = single(rule[field], phase + " encryption default mask")
                check(default.get("sse_algorithm", False) is False, phase + " encryption algorithm mask")
                key = default.get("kms_master_key_id", False)
                check(key is False or (create and key is True and
                      change["after"]["rule"][0][field][0].get("kms_master_key_id") is None),
                      phase + " encryption key mask")
                if key is True:
                    resources = plan["planned_values"]["root_module"]["resources"]
                    projected = single([r["values"] for r in resources if r["address"] == row["address"]],
                                       phase + " encryption projection")
                    check(projected["rule"][0][field][0].get("kms_master_key_id") is None, phase + " mask projection")
        check(create or not pending(mask), phase + " pending value")
    if not create:
        prior = plan["prior_state"]["values"]["root_module"]["resources"]
        previous = [r for r in prior if r["type"].startswith("aws_s3")]
        check(len(previous) == len(selected) and all(r["mode"] == "managed" for r in previous)
              and same_value({r["address"]: r["values"] for r in previous},
                             {r["address"]: r["change"]["before"] for r in selected}), phase + " prior state")
    else:
        check(not (plan.get("prior_state") or {}).get("values", {}).get("root_module", {}).get("resources"),
              phase + " prior state")
