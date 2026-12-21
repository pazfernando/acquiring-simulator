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


def topology_identity(modules):
    files = {str(p.relative_to(modules)): hashlib.sha256(p.read_bytes()).hexdigest()
             for name in ("network", "keycloak") for p in (modules / name).iterdir()
             if p.name.endswith((".tf", ".tf.json"))}
    return hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()


def materialize(destination):
    from verify_test_release import bootstrap_evidence, bootstrap_scope
    source = SOURCE.with_name("terraform-test")
    for path in [*(source / "envs/stack").glob("*.tf"), source / "envs/stack/.terraform.lock.hcl",
                 *(source / "modules").glob("*/*.tf")]:
        target = destination / path.relative_to(source)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, target)
    root = destination / "envs/stack"
    verify_iam_template(root / "iam.tf")
    if topology_identity(destination / "modules") != "7dc8db3cdbed15cc52eab6c06db86b9ec05a8df9bf0a8983583ce41904be18a3":
        raise ValueError("unreviewed TEST network or Keycloak module")
    realm = bootstrap_evidence("realm") if bootstrap_scope.get() is not None else {}
    data = json.dumps(realm, separators=(",", ":"), sort_keys=True)
    if any(value in data for value in ("${", "%{", "credentials", "privateKey", "password")):
        raise ValueError("unsafe TEST realm")
    (destination / "realm.json").write_text(data)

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


def guard_state(state, role, error, bucket=None, *, partial=False):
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
    if partial and not journal:
        return False
    if journal != [f"arn:aws:dynamodb:us-east-2:{account}:table/acq-sim-test-journal"]:
        raise error("missing or ambiguous test journal identity")
    return True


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
