"""Read-only TEST discovery. No plaintext service material in the delivery role."""
import base64
import hashlib
import json
import subprocess
from contextlib import contextmanager
from functools import cache

from terraform_test_plan import (IDENTITY, REGION, SESSION, PlanError, backend_args, UUID, READBACK_LABELS,
                                 matches, MissingIssuerSource, ISSUER_SOURCE_READ)
from test_terraform_root import supply, keycloak_image, issuer_policies, policy_matches
from verify_test_release import ReleaseRefused, require


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def verify_signing_key(read, account, arn):
    require(matches(f"arn:aws:kms:{REGION}:{account}:key/{UUID}", arn), "foreign TEST issuer key")
    meta = read("kms", "describe-key", "--key-id", arn)["KeyMetadata"]
    public = read("kms", "get-public-key", "--key-id", arn)
    require(meta["Arn"] == public["KeyId"] == arn and meta["KeyState"] == "Enabled"
            and meta["KeyManager"] == "CUSTOMER" and meta["Origin"] == "AWS_KMS"
            and meta["MultiRegion"] is False and all(
                item["KeyUsage"] == "SIGN_VERIFY" and item["KeySpec"] == "ECC_NIST_EDWARDS25519"
                and "ED25519_SHA_512" in item["SigningAlgorithms"] for item in (meta, public)),
            "unexpected TEST signing key")
    der = base64.b64decode(public["PublicKey"], validate=True)
    require(len(der) == 44 and der.startswith(bytes.fromhex("302a300506032b6570032100")),
            "invalid issuer public key")
    key, _ = issuer_policies(account, arn)
    policy = read("kms", "get-key-policy", "--key-id", arn, "--policy-name", "default")
    grants = read("kms", "list-grants", "--key-id", arn)
    require(policy_matches(policy.get("Policy"), key) and grants.get("Grants") == []
            and not grants.get("NextToken") and not grants.get("Truncated"),
            "unverified TEST key policy or grants")
    return hashlib.sha256(der).hexdigest()


def verify_prior_issuer(read, account, arn):
    """The plan creates the restriction. Keep the live drift check before mutation."""
    public = verify_signing_key(read, account, arn) if arn is not None else None
    try:
        read(*ISSUER_SOURCE_READ)
    except MissingIssuerSource:
        return public
    raise PlanError("unowned TEST issuer policy")


def verify_issuer_key(read, account, arn):
    public = verify_signing_key(read, account, arn)
    _, deny = issuer_policies(account, arn)
    role = read(*ISSUER_SOURCE_READ)
    require(role.get("RoleName") == "acq-sim-test-issuer" and role.get("PolicyName") == "test-issuer-source"
            and policy_matches(json.dumps(role.get("PolicyDocument")), deny),
            "unverified TEST key policy, grants or issuer role restriction")
    return public


def scope(binding, domain, zone):
    return {k: binding[k] for k in ("account", "role", "state_bucket", "state_key")} | dict(
        region=REGION, domain=domain, zone=zone)


@contextmanager
def prerequisite(hint):
    """Use only caller-owned labels. An unreadable prerequisite is not proof of absence."""
    try:
        yield
    except ReleaseRefused:
        raise
    except (PlanError, OSError, subprocess.SubprocessError, KeyError, ValueError, TypeError,
            AttributeError, IndexError) as error:
        operation = getattr(error, "operation", None)
        label = f" ({operation})" if operation in READBACK_LABELS.values() else ""
        raise PlanError(f"TEST prerequisite unverified{label}: {hint}") from None


def discovery(read, target, release=False):

    @cache
    def load():
        account, domain = target["account"], target["domain"]
        session = "test-release" if release else SESSION
        caller = read("sts", "get-caller-identity")
        require(caller["Account"] == account and caller["Arn"] ==
                f"arn:aws:sts::{account}:assumed-role/{target['role'].split('/')[-1]}/{session}",
                "unexpected TEST discovery session")
        # Independently observable even on first use; neither proves custody.
        location = target.copy()
        with prerequisite("verify the external state bucket owner, location and read access."):
            backend_args(read, location)
        pins = supply()
        from test_realm import realm_document, subjects
        realm = realm_document(domain)
        image = keycloak_image()
        identity = dict(account=account, region=REGION, issuer=f"https://auth.{domain}/realms/acq-test",
                        claims=IDENTITY.copy(),
                        keycloak_image_digest=image)
        services = dict(release_role=target["role"])
        dependencies = digest([target, location["backend_region"], realm, pins, subjects(account),
                               "IAM-POST-v1", "ECC_NIST_EDWARDS25519:ED25519_SHA_512:RAW"])
        result = dict(identity=identity, realm=realm, services=services,
                      storage=[target | dict(backend_region=location["backend_region"], dependencies=dependencies)])
        if release:
            with prerequisite("verify one running pinned Keycloak task before release."):
                result["task"] = verify_task(read, account, image)
        return result
    return load


def verify_task(read, account, image):
    name = "acq-sim-test-keycloak"
    cluster = f"arn:aws:ecs:{REGION}:{account}:cluster/{name}"
    tasks = read("ecs", "list-tasks", "--cluster", cluster, "--service-name", name)
    arn, = tasks["taskArns"]
    require(not tasks.get("nextToken") and arn.startswith(f"arn:aws:ecs:{REGION}:{account}:task/{name}/"),
            "ambiguous TEST issuer task")
    result = read("ecs", "describe-tasks", "--cluster", cluster, "--tasks", arn)
    task, = result["tasks"]
    container, = task["containers"]
    require(not result.get("failures") and task["taskArn"] == arn and task["clusterArn"] == cluster
            and task["lastStatus"] == task["desiredStatus"] == container["lastStatus"] == "RUNNING"
            and task["group"] == "service:" + name and container["name"] == "keycloak"
            and task["launchType"] == "FARGATE" and task["platformFamily"] == "Linux"
            and container["image"] == image == keycloak_image() and container["imageDigest"] == image.split("@")[1],
            "running TEST issuer differs from the approved Linux amd64 image")
    return arn
