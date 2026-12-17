"""Private TEST operator only. No deployment job imports this command."""
import base64
import json
import os
import subprocess
import sys
from time import time

from installation import check_invocation_review, digest, parameter, reference, registration_digest, scope, verify_task
from test_terraform_root import supply
from render_aws_fixtures import render
from terraform_test_plan import IDENTITY, REGION, UUID, backend_binding, matches
from test_preview import basic_inputs
from test_realm import CONTEXT, HOPS, SERVICE_SUBJECTS, public_registration
from verify_test_release import parse, require


def aws(service, operation, **body):
    # Keep key material out of argv/logs.
    result = subprocess.run(["aws", "--region", REGION, "--output", "json", "--no-cli-pager",
                             service, operation, "--cli-input-json", "file:///dev/stdin"],
                            input=json.dumps(body).encode(), capture_output=True, check=True, timeout=30)
    return parse(result.stdout or b"{}")


def metadata(service, operation, flag, value):
    if flag == "--key-id":
        return aws(service, operation, KeyId=value)
    require(flag == "--parameter-filters", "unexpected metadata request")
    return aws(service, operation, ParameterFilters=[
        dict(Key="Name", Option="Equals", Values=[value.split("Values=")[1]])])


def openssl(*args, data=b""):
    return subprocess.run(["openssl", *args], input=data, check=True, capture_output=True, timeout=30).stdout


def material(account, name, create_key=None):
    evidence = name in ("network", "issuer")
    require(evidence or name in HOPS, "unexpected TEST key owner")
    client = ("evidence-" if evidence else "svc-") + name
    path = "/test/acq/" + client
    if create_key:
        algorithm = ["ED25519"] if evidence else ["RSA", "-pkeyopt", "rsa_keygen_bits:3072"]
        pem = openssl("genpkey", "-algorithm", *algorithm)
        der = openssl("pkcs8", "-topk8", "-nocrypt", "-outform", "DER", data=pem)
        value = json.dumps(dict(assertionPkcs8B64=base64.b64encode(der).decode()))
        aws("ssm", "put-parameter", Name=path, Type="SecureString", KeyId=create_key,
            Value=value, Overwrite=False)
    ref = reference(metadata, account, client)
    require(not create_key or ref["kms_key_arn"] == create_key, "unexpected encryption key")
    item = aws("ssm", "get-parameter", Name=f"{path}:{ref['parameter_version']}", WithDecryption=True)["Parameter"]
    raw = parse(item["Value"])
    require(item["Name"] == path and item["Version"] == ref["parameter_version"]
            and item["Type"] == "SecureString" and raw.keys() == {"assertionPkcs8B64"}, "material mismatch")
    key = base64.b64decode(raw["assertionPkcs8B64"], validate=True)
    require(not create_key or key == der, "created assertion material changed")
    public = openssl("pkey", "-inform", "DER", "-pubout", "-outform", "DER", data=key)
    if evidence:
        require(len(public) == 44 and public.startswith(bytes.fromhex("302a300506032b6570032100")),
                "unexpected evidence key")
        return ref, None, base64.b64encode(public).decode()
    # RSA-3072 SubjectPublicKeyInfo, exponent 65537.
    require(len(public) == 422 and public.endswith(bytes.fromhex("0203010001"))
            and public[-385-5] == 0 and public[-384-5] >= 128, "unexpected assertion key")
    n = base64.urlsafe_b64encode(public[-389:-5]).decode()
    return ref, dict(kid=ref["assertion_key_id"], kty="RSA", alg="RS256", n=n, e="AQAB"), \
        base64.b64encode(public).decode()


def bind_rows(mandate, initial, evidence):
    subjects = SERVICE_SUBJECTS
    journal = "acq-sim-test-journal"
    registry = "acq-sim-test-registry"
    profile, caller = [entry["PutRequest"]["Item"] for entry in render(journal, subjects["console"])[journal]]
    caller["pk"]["S"] = "CALLER#svc-console"
    caller["payload"]["S"] = json.dumps(parse(caller["payload"]["S"]) | CONTEXT)
    rows = [(journal, profile), (journal, caller)]
    require(evidence.keys() == {"issuer", "network"} and len({p for _, p in evidence.values()}) == 2,
            "missing or shared evidence key")
    for name, (kid, public) in evidence.items():
        principal = name.upper() + "-SIM"
        values = dict(pk="ENV#test#EVIDENCE#" + principal, sk=kid, status="ACTIVE", principal=principal,
                      keyId=kid, publicKey=public, role=name.upper()+"_SIM", acquirerRef=CONTEXT["acquirerRef"])
        rows.append((registry, {k: {"S": v} for k, v in values.items()}))
    for client, key in [("DEMO", IDENTITY["demo_subject"]), ("SERVICE#svc-console", "CLIENT"),
                        ("SERVICE#svc-acl", "CLIENT")]:
        values = dict(pk="ENV#test#" + client, sk=key, status="ACTIVE", mandateId=mandate, **CONTEXT)
        if client != "DEMO":
            name = client.split("-")[-1]
            values.update(subject=subjects[name], clientId="svc-" + name, scope=HOPS[name][0])
        rows.append((registry, {k: {"S": v} for k, v in values.items()} | {"registryVersion": {"N": "1"}}))
    if initial:
        aws("dynamodb", "transact-write-items", TransactItems=[
            {"Put": dict(TableName=table, Item=row, ConditionExpression="attribute_not_exists(pk)")}
            for table, row in rows])
    for table, row in rows:
        result = aws("dynamodb", "get-item", TableName=table, ConsistentRead=True,
                     Key={k: row[k] for k in ("pk", "sk")})
        require(result.get("Item") == row, "missing, changed or revoked TEST enrollment")


def foundation_session(target):
    caller = aws("sts", "get-caller-identity")
    prefix = f"arn:aws:sts::{target['account']}:assumed-role/"
    require(caller["Account"] == target["account"] and caller["Arn"].startswith(prefix)
            and caller["Arn"].split("/")[-2] != target["role"].split("/")[-1],
            "private foundation session required")


def generate(account, kms=None):
    refs, keys, public, evidence = {}, {}, {}, {}
    for name in HOPS:
        refs[name], keys[name], public[name] = material(account, name, kms)
    for name in ("issuer", "network"):
        ref, _, value = material(account, name, kms)
        refs[name] = ref
        evidence[name] = (ref["assertion_key_id"], value)
    require(len({v for _, v in evidence.values()}) == 2, "shared TEST private evidence keys")
    return refs, keys, public, evidence


def read_private(service, operation, *args):
    if operation == "get-parameter":
        return aws(service, operation, Name=args[1], WithDecryption=False)
    if operation == "list-tasks":
        return aws(service, operation, cluster=args[1], serviceName=args[3])
    require(operation == "describe-tasks", "unexpected private read")
    return aws(service, operation, cluster=args[1], tasks=[args[3]])


def main(action, options):
    require(action in ("keys", "initialize", "readback"), "unknown operation")
    require(options.keys() == ({"kms"} if action == "keys" else
            {"critical_max", "critical_slots", "invocation_review"}), "unexpected TEST enrollment inputs")
    binding = backend_binding(os.environ)
    inputs = basic_inputs(os.environ, binding)
    target = scope(binding, inputs["base_domain"], inputs["dns_zone_id"])
    account = target["account"]
    foundation_session(target)
    kms = options["kms"] if action == "keys" else None
    if action == "keys":
        require(matches(f"arn:aws:kms:{REGION}:{account}:key/" + UUID, kms), "invalid encryption key")
        refs, _, public, evidence = generate(account, kms)
        public_registration(target["domain"], refs, public)
        aws("ssm", "put-parameter", Name="/test/acq/" + digest(target) + "/registration", Type="String",
            Value=json.dumps(dict(references=refs, public=public, evidence=evidence)), Overwrite=False)
        return
    # Initialization and renewal use only public registration and key metadata.
    registration, _ = parameter(read_private, account, "/test/acq/" + digest(target) + "/registration")
    refs = {n: reference(metadata, account, ("svc-" if n in HOPS else "evidence-")+n)
            for n in (*HOPS, "issuer", "network")}
    require(registration.keys() == {"references", "public", "evidence"}
            and refs == registration["references"], "key version drift")
    document = public_registration(target["domain"], refs, registration["public"])
    evidence = registration["evidence"]
    for name in ("issuer", "network"):
        kid, value = evidence[name]
        der = base64.b64decode(value, validate=True)
        require(kid == refs[name]["assertion_key_id"] and len(der) == 44
                and der.startswith(bytes.fromhex("302a300506032b6570032100")), "invalid TEST evidence registration")
    maximum, slots = options["critical_max"], options["critical_slots"]
    require(type(maximum) is int and type(slots) is int and 0 < maximum <= slots <= 2147483647,
            "missing authorized TEST settings")
    initial = action == "initialize"
    image = f"{account}.dkr.ecr.{REGION}.amazonaws.com/keycloak@" + supply()["keycloak"]["linux_amd64"]
    task = verify_task(read_private, account, image)
    review = options.get("invocation_review")
    check_invocation_review(review, target)
    bind_rows(digest([target, CONTEXT, IDENTITY["demo_subject"]]), initial, evidence)
    require(verify_task(read_private, account, image) == task, "issuer task changed")
    record = dict(target=target, subjects=SERVICE_SUBJECTS, references=refs, critical_max=maximum, critical_slots=slots,
                  task=task, registration_sha256=registration_digest(document, evidence),
                  invocation_review=review, expires=int(time()) + 3600)
    aws("ssm", "put-parameter", Name="/test/acq/" + digest(target) + "/enrollment", Type="String",
        Value=json.dumps(record), Overwrite=not initial)


if __name__ == "__main__":
    try:
        require(not sys.stdin.isatty() and len(sys.argv) == 2, "private input required")
        main(sys.argv[1], parse(sys.stdin.buffer.read()))
    except Exception:
        sys.exit("TEST enrollment stopped. Reconcile privately; do not retry creation.")
