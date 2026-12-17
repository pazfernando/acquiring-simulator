"""Read-only TEST discovery. No plaintext service material in the delivery role."""
import base64
import hashlib
import json
import subprocess
from contextlib import contextmanager
from functools import cache
from time import time

from terraform_test_plan import (IDENTITY, REGION, SESSION, PlanError, backend_args, live_trace_validators,
                                 matches, parameter_check, strict_json)
from test_terraform_root import supply
from verify_test_release import ReleaseRefused, require


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def registration_digest(document, evidence):
    # Bind the import inputs, not an observation of the running realm.
    return digest(["native-realm-import-v1", document, evidence])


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


def parameter(read, target, label):
    require(label in ("custody", "registration", "enrollment"), "unexpected TEST record")
    name = "/test/acq/" + digest(target) + "/" + label
    with parameter_check(label):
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


def reference(read, account, client):
    require(client in ("svc-console", "svc-acl", "evidence-issuer", "evidence-network"),
            "unexpected TEST key reference")
    name = "/test/acq/" + client
    with prerequisite(client + ": check SecureString metadata and DescribeParameters access with custody."):
        result = read("ssm", "describe-parameters", "--parameter-filters", "Key=Name,Option=Equals,Values=" + name)
        require(result != {"Parameters": []},
                client + ": no matching SecureString metadata; verify registration with the key custodian")
        item, = result["Parameters"]
        require(not result.get("NextToken") and item["Name"] == name and item["Type"] == "SecureString",
                client + ": unresolved TEST service material")
        ref = dict(parameter_name=name, parameter_version=item["Version"], kms_key_arn=item["KeyId"],
                   assertion_key_id=client + "-v" + str(item["Version"]), extension_arn=supply()["extension"])
        require(live_trace_validators(account)["test_acl_identity"](ref), client + ": foreign TEST signing key")
    with prerequisite(client + ": check the registered customer key and DescribeKey access."):
        key = read("kms", "describe-key", "--key-id", ref["kms_key_arn"])["KeyMetadata"]
        require(key["Arn"] == ref["kms_key_arn"] and key["KeyState"] == "Enabled"
                and key["KeyUsage"] == "ENCRYPT_DECRYPT" and key["KeyManager"] == "CUSTOMER",
                client + ": verify the enabled TEST customer encryption key")
    return ref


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
        arn = pins["extension"]
        with prerequisite("verify the pinned Ohio extension and layer read access."):
            layer = read("lambda", "get-layer-version-by-arn", "--arn", arn,
                         "--query", "{arn:LayerVersionArn,arch:CompatibleArchitectures,digest:Content.CodeSha256}")
        require(layer["arn"] == arn and layer["arch"] == ["arm64"]
                and matches("[A-Za-z0-9+/]{43}=", layer["digest"]), "unexpected Ohio extension")
        review, revision = parameter(read, target, "custody")
        with parameter_check("custody"):
            require(review.pop("target") == target and matches("[a-f0-9]{64}", review["evidence_sha256"])
                    and review.keys() <= {"evidence_sha256", "valid_until", "region", "history", "active_backend",
                                          "complete_history", "recovery_denied", "transport_enforced",
                                          "state_equivalent_access", "encrypted_runner_scratch", "unversioned",
                                          "isolated_plan_permissions", "exclusive_prefix", "no_removal_barriers"}
                    and type(review["valid_until"]) is int and review["valid_until"] > time() + 1200
                    and review.setdefault("region", location["backend_region"]) == location["backend_region"],
                    "wrong or stale TEST custody decision")
        refs = {name: reference(read, account, "svc-" + name) for name in ("console", "acl")}
        evidence = {name: reference(read, account, "evidence-" + name) for name in ("issuer", "network")}
        from test_realm import SERVICE_SUBJECTS, public_registration
        public, generation = parameter(read, target, "registration")
        with parameter_check("registration"):
            require(public.keys() == {"references", "public", "evidence"}
                    and digest(public["references"]) == digest(refs | evidence),
                    "wrong TEST public key generation")
            registration = public_registration(domain, refs, public["public"])
            keys = public["evidence"]
            require(keys.keys() == evidence.keys(), "unexpected evidence key inventory")
            for name, ref in evidence.items():
                kid, encoded = keys[name]
                der = base64.b64decode(encoded, validate=True)
                require(kid == ref["assertion_key_id"] and len(der) == 44
                        and der.startswith(bytes.fromhex("302a300506032b6570032100"))
                        and base64.b64encode(der).decode() == encoded, "invalid evidence key")
            require(keys["issuer"][1] != keys["network"][1], "shared evidence key")
        image = f"{account}.dkr.ecr.{REGION}.amazonaws.com/keycloak@" + pins["keycloak"]["linux_amd64"]
        identity = dict(account=account, region=REGION, issuer=f"https://auth.{domain}/realms/acq-test",
                        claims=IDENTITY.copy(), valid_until=review["valid_until"],
                        keycloak_image_digest=image, test_acl_identity=refs["console"])
        services = dict(evidence=evidence, processor_identity=refs["acl"], release_role=target["role"])
        review["dependencies"] = digest([revision, generation, registration, public, pins, layer])
        result = dict(identity=identity, registration=registration, services=services,
                      extension=dict(arn=arn, sha256_b64=layer["digest"]),
                      storage={"bindings": [target | {"review": review}]})
        if release:
            with prerequisite("verify one running pinned Keycloak task before independent enrollment."):
                task = verify_task(read, account, image)
            installed, revision = parameter(read, target, "enrollment")
            require(installed.keys() == {"target", "references", "subjects", "critical_max", "critical_slots",
                                         "expires", "registration_sha256", "task", "invocation_review"}
                    and installed["target"] == target and digest(installed["references"]) == digest(refs | evidence)
                    and installed["task"] == task
                    and installed["registration_sha256"] == registration_digest(registration, public["evidence"])
                    and type(installed["expires"]) is int and time() + 1200 < installed["expires"] <= time() + 3600
                    and installed["subjects"] == SERVICE_SUBJECTS,
                    "missing or stale private enrollment")
            check_invocation_review(installed["invocation_review"], target)
            result["enrollment"] = (installed, revision)
            result["subjects"] = installed["subjects"]
            services.update({k: installed[k] for k in ("critical_max", "critical_slots")})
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
