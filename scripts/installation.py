"""Read-only TEST discovery. No plaintext service material in the delivery role."""
import base64
import hashlib
import json
import subprocess
from contextlib import contextmanager
from functools import cache
from time import time

from terraform_test_plan import (IDENTITY, REGION, SESSION, PlanError, backend_args, UUID,
                                 matches, parameter_check, strict_json)
from test_terraform_root import supply, issuer_policies, policy_matches
from verify_test_release import ReleaseRefused, require


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def verify_issuer_key(read, account, arn):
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
    key, deny = issuer_policies(account, arn)
    policy = read("kms", "get-key-policy", "--key-id", arn, "--policy-name", "default")
    grants = read("kms", "list-grants", "--key-id", arn)
    role = read("iam", "get-role-policy", "--role-name", "acq-sim-test-issuer",
                "--policy-name", "test-issuer-source")
    require(policy_matches(policy.get("Policy"), key) and grants.get("Grants") == []
            and not grants.get("NextToken") and not grants.get("Truncated")
            and role.get("RoleName") == "acq-sim-test-issuer" and role.get("PolicyName") == "test-issuer-source"
            and policy_matches(json.dumps(role.get("PolicyDocument")), deny),
            "unverified TEST key policy, grants or issuer role restriction")
    return hashlib.sha256(der).hexdigest()


def check_access_review(installed, apis):
    """Match independently observed effective access to this deployment."""
    target = installed["target"]
    account = target["account"]
    review = installed["access_review"]
    root = f"arn:aws:execute-api:{REGION}:{account}:"
    role = f"arn:aws:iam::{account}:role/acq-sim-test-"
    require(isinstance(review, dict) and review.keys() == {
                "target_sha256", "evidence_sha256", "valid_until", "routes", "key", "denied"}
            and review["target_sha256"] == digest(target)
            and matches("[a-f0-9]{64}", review["evidence_sha256"])
            and type(review["valid_until"]) is int and time() < review["valid_until"] <= time()+3600
            and review["routes"] == {
                root + apis["acl_api_id"] + "/v1/POST/console/v1/authorizations": role+"console-api",
                root + apis["processor_api_id"] + "/v1/POST/internal/sim-iso87a/v1/authorizations": role+"acl",
                root + apis["acl_api_id"] + "/v1/GET/version": target["role"]}
            and review["key"] == dict(arn=installed["issuer_key_arn"], public_sha256=installed["public_sha256"],
                                      signer=role+"issuer", verifier=role+"processor", algorithm="ED25519_SHA_512")
            and review["denied"] == ["other_routes_or_callers", "missing_or_wrong_source", "direct_ingress",
                                     "function_urls", "alternate_integrations", "role_bypass", "other_signers",
                                     "runtime_key_administration", "grant_bypass"],
            "missing effective TEST ingress or signing evidence")


def check_invocation_review(review, target):
    """Independent effective-access evidence, not derived from the desired role policies."""
    account = target["account"]
    prefix = f"arn:aws:lambda:{REGION}:{account}:function:acq-sim-test-"
    expected = {prefix + receiver + ":test": {
        "role": f"arn:aws:iam::{account}:role/acq-sim-test-{caller}", "source": prefix + caller}
        for caller, receiver in (("processor", "network"), ("network", "issuer"))}
    require(isinstance(review, dict) and review.keys() == {
                "only_allowed", "denied", "target_sha256", "evidence_sha256", "valid_until"}
            and review["target_sha256"] == digest(target) and review["only_allowed"] == expected
            and review["denied"] == ["other_principals", "missing_or_wrong_source", "other_aliases",
                                     "versions", "unqualified"]
            and matches("[a-f0-9]{64}", review["evidence_sha256"])
            and type(review["valid_until"]) is int and time() < review["valid_until"] <= time()+3600,
            "missing effective private invocation evidence")


def scope(binding, domain, zone):
    return {k: binding[k] for k in ("account", "role", "state_bucket", "state_key")} | dict(
        region=REGION, domain=domain, zone=zone)


def parameter(read, target, label, *, recheck=None):
    require(label == "enrollment", "unexpected TEST record")
    name = "/test/acq/" + digest(target) + "/" + label
    with parameter_check(label, recheck=recheck):
        result = read("ssm", "get-parameter", "--name", name, "--no-with-decryption")
        item = result["Parameter"]
        require(result.keys() == {"Parameter"}
                and item.keys() <= {"ARN", "Name", "Type", "Version", "Value", "LastModifiedDate", "DataType"}
                and item["Name"] == name and item.get("DataType", "text") == "text"
                and item["ARN"] == f"arn:aws:ssm:{REGION}:{target['account']}:parameter{name}"
                and item["Type"] == "String" and type(item["Version"]) is int and item["Version"] > 0
                and isinstance(item["Value"], str), "unexpected TEST record")
        value = strict_json(item["Value"])
        require(isinstance(value, dict), "invalid TEST record")
        return value, item["Version"]


@contextmanager
def prerequisite(hint):
    """Use only caller-owned labels. An unreadable prerequisite is not proof of absence."""
    try:
        yield
    except ReleaseRefused:
        raise
    except (PlanError, OSError, subprocess.SubprocessError, KeyError, ValueError, TypeError,
            AttributeError, IndexError):
        raise PlanError("TEST prerequisite unverified: " + hint) from None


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
        image = f"{account}.dkr.ecr.{REGION}.amazonaws.com/keycloak@" + pins["keycloak"]["linux_amd64"]
        identity = dict(account=account, region=REGION, issuer=f"https://auth.{domain}/realms/acq-test",
                        claims=IDENTITY.copy(),
                        keycloak_image_digest=image)
        services = dict(release_role=target["role"])
        dependencies = digest([target, location["backend_region"], realm, pins, subjects(account),
                               "IAM-POST-v1", "ECC_NIST_EDWARDS25519:ED25519_SHA_512:RAW"])
        result = dict(identity=identity, realm=realm, services=services,
                      storage=[target | dict(backend_region=location["backend_region"], dependencies=dependencies)])
        if release:
            with prerequisite("verify one running pinned Keycloak task before independent enrollment."):
                task = verify_task(read, account, image)
            installed, revision = parameter(read, target, "enrollment")
            require(installed.keys() == {"target", "subjects", "issuer_key_arn",
                                         "expires", "realm_sha256", "task", "invocation_review", "public_sha256",
                                         "access_review"}
                    and installed["target"] == target and installed["task"] == task
                    and installed["realm_sha256"] == digest(realm)
                    and type(installed["expires"]) is int and time() + 1200 < installed["expires"] <= time() + 3600
                    and installed["subjects"] == subjects(account), "missing or stale private enrollment")
            arn = installed["issuer_key_arn"]
            require(installed["public_sha256"] == verify_issuer_key(read, account, arn), "issuer key changed")
            services["issuer_key_arn"] = arn
            check_invocation_review(installed["invocation_review"], target)
            result["enrollment"] = (installed, revision)
            result["subjects"] = installed["subjects"]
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
            and container["image"] == image and container["imageDigest"] == image.split("@")[1],
            "running TEST issuer differs from the pinned mirror")
    return arn
