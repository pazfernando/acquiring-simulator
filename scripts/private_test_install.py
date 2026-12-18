"""Retired TEST operator model for offline contract tests only."""
import json
import sys
from render_aws_fixtures import render
from terraform_test_plan import IDENTITY
from test_realm import CONTEXT, HOPS, subjects
from verify_test_release import parse, require


def aws(service, operation, **body):
    raise RuntimeError("Retired TEST operator; no provider access")


def bind_rows(mandate, initial, account):
    roles = subjects(account)
    journal = "acq-sim-test-journal"
    registry = "acq-sim-test-registry"
    profile, caller = [entry["PutRequest"]["Item"] for entry in render(journal, roles["console"])[journal]]
    caller["pk"]["S"] = "CALLER#svc-console"
    caller["payload"]["S"] = json.dumps(parse(caller["payload"]["S"]) | CONTEXT)
    rows = [(journal, profile), (journal, caller)]
    for client, key in [("DEMO", IDENTITY["demo_subject"]), ("SERVICE#svc-console", "CLIENT"),
                        ("SERVICE#svc-acl", "CLIENT")]:
        values = dict(pk="ENV#test#" + client, sk=key, status="ACTIVE", mandateId=mandate, **CONTEXT)
        if client != "DEMO":
            name = client.split("-")[-1]
            values.update(subject=roles[name], clientId="svc-" + name, scope=HOPS[name])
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


if __name__ == "__main__":
    sys.exit("Retired TEST operator. Only protected deploy-product is active; fresh installation blocked.")
