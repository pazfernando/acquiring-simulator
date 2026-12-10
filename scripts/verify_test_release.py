#!/usr/bin/env python3
"""Verify reviewed test inputs and immutable release bytes without acquiring AWS credentials."""
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import sys
from zipfile import ZipFile

from package_candidate import CONSOLE_FILES, LAMBDA_INPUTS, PROVENANCE, ROOT, files, handlers

DEPENDENCIES = {
    "acl": "console.dispatch",
    "processor": "sim.iso87a.authorize",
}


def require(condition, label):
    if not condition:
        raise ValueError(label)


def unique_fields(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, "duplicate JSON field")
        result[key] = value
    return result


def parse(value):
    return json.loads(value, object_pairs_hook=unique_fields)


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def verify_bundle(directory, provenance):
    entries = files(directory)
    expected_files = {"release-manifest.json"}
    for kind in ("lambda", "console"):
        expected_files.update({f"{kind}/{kind}.zip", f"{kind}/artifact-manifest.json"})
    require(entries.keys() == expected_files, "incomplete or unexpected bundle entries")

    release_path = entries["release-manifest.json"]
    manifest = parse(release_path.read_bytes())
    require(manifest.keys() == {*PROVENANCE, "schema_version", "packages"}
            and type(manifest["schema_version"]) is int and manifest["schema_version"] == 1,
            "unknown release schema")
    require(all(provenance[k] and manifest[k] == provenance[k] for k in PROVENANCE),
            "release producer mismatch")
    require(manifest["packages"].keys() == {"console", "lambda"}, "unexpected package inventory")
    for kind, package in manifest["packages"].items():
        artifact_path = f"{kind}/{kind}.zip"
        nested_path = f"{kind}/artifact-manifest.json"
        require(package.keys() == {"path", "sha256", "size_bytes", "manifest_path", "manifest_sha256"}
                and package["path"] == artifact_path and package["manifest_path"] == nested_path,
                "unexpected artifact locator")
        require(type(package["size_bytes"]) is int
                and package["size_bytes"] == entries[artifact_path].stat().st_size
                and package["sha256"] == sha256(entries[artifact_path])
                and package["manifest_sha256"] == sha256(entries[nested_path]),
                "release artifact digest or size mismatch")
        nested = parse(entries[nested_path].read_bytes())
        require(all(nested[k] == provenance[k] for k in PROVENANCE)
                and nested["schema_version"] == 1 and nested["kind"] == kind
                and nested["product"] == "acquiring-simulator"
                and nested["artifact"] == f"{kind}.zip"
                and nested["sha256"] == package["sha256"]
                and nested["size_bytes"] == package["size_bytes"]
                and nested["sha256_b64"] == base64.b64encode(
                    bytes.fromhex(package["sha256"])).decode("ascii"),
                "nested artifact manifest mismatch")
        with ZipFile(entries[artifact_path]) as archive:
            names = archive.namelist()
            require(len(names) == len(set(names)) and archive.testzip() is None, "invalid ZIP contents")
            if kind == "console":
                require(set(names) == CONSOLE_FILES and nested["static_files"] == sorted(names),
                        "console inventory mismatch")
            else:
                mapping = handlers(ROOT)
                require(nested["lambda_handlers_by_stack_artifact_input"] == mapping
                        and mapping.keys() == LAMBDA_INPUTS.keys()
                        and all(f"{handler.split('::')[0].replace('.', '/')}.class" in names
                                for handler in mapping.values()), "Lambda inventory mismatch")
    return sha256(release_path)


def verify_target(inventory, digest, account):
    require(re.fullmatch(r"[0-9a-f]{64}", digest or ""), "missing approved inventory digest")
    require(sha256(inventory) == digest, "unapproved test inventory bytes")
    config = parse(inventory.read_bytes())
    require(config.keys() == {"schema_version", "environment", "region", "account_id",
                              "backend", "apply_role_arn", "dependencies", "stack_inputs_sha256"},
            "unknown inventory fields")
    require(type(config["schema_version"]) is int and config["schema_version"] == 1
            and config["environment"] == "test" and config["region"] == "us-east-2"
            and re.fullmatch(r"[0-9]{12}", account or "") and config["account_id"] == account,
            "unknown test account, region or environment")
    backend = config["backend"]
    require(backend.keys() == {"bucket", "key", "kms_key_arn", "lineage"}
            and re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", backend["bucket"])
            and re.fullmatch(r"(?:[A-Za-z0-9_-]+/)*test/(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_.-]+\.tfstate",
                             backend["key"])
            and re.fullmatch(
                rf"arn:aws:kms:us-east-2:{account}:key/[a-f0-9-]{{36}}", backend["kms_key_arn"])
            and re.fullmatch(r"[a-f0-9-]{36}", backend["lineage"]), "invalid test backend binding")
    require(re.fullmatch(rf"arn:aws:iam::{account}:role/[A-Za-z0-9_+=,.@/-]+",
                         config["apply_role_arn"])
            and re.fullmatch(r"[0-9a-f]{64}", config["stack_inputs_sha256"]),
            "missing test role or exact configuration binding")
    require(config["dependencies"].keys() == DEPENDENCIES.keys(), "incomplete synthetic dependency inventory")
    for name, scope in DEPENDENCIES.items():
        record = config["dependencies"][name]
        require(record.keys() == {"function_arn", "code_sha256", "scope", "owner_ref"}
                and re.fullmatch(
                    rf"arn:aws:lambda:us-east-2:{account}:function:[A-Za-z0-9_-]+:[1-9][0-9]*",
                    record["function_arn"])
                and re.fullmatch(r"[0-9a-f]{64}", record["code_sha256"])
                and record["scope"] == scope
                and isinstance(record["owner_ref"], str) and record["owner_ref"].strip(),
                "dependency must pin exact same-account numeric version, bytes and contract")
    require(len({r["function_arn"] for r in config["dependencies"].values()}) == len(DEPENDENCIES),
            "synthetic integrations must have distinct versions")


def check_saved_plan(plan, approved_addresses):
    """A test reconcile may update provisioned, explicitly reviewed resources only."""
    require(plan.get("format_version") == "1.2"
            and plan.get("errored") is False and plan.get("complete") is True
            and not plan.get("deferred_changes") and not plan.get("resource_drift"),
            "incomplete plan, unknown format, or detected drift")
    require(plan.get("resource_changes") is not None, "resource changes absent")
    for change in plan["resource_changes"]:
        address = change["address"]
        operation = change["change"]
        actions = operation["actions"]
        require(not change.get("previous_address") and not change.get("deposed")
                and not operation.get("importing"), "cannot move or import during automatic test delivery")
        if actions == ["no-op"] or (change["mode"] == "data" and actions == ["read"]):
            continue
        require(change["mode"] == "managed" and actions == ["update"]
                and address in approved_addresses, "unapproved resource change in saved test plan")


def main():
    if len(sys.argv) == 4 and sys.argv[1] == "check-plan":
        # Plan JSON can contain sensitive values. Only report the decision, never the document.
        plan = parse(Path(sys.argv[2]).read_bytes())
        addresses = parse(Path(sys.argv[3]).read_bytes())
        require(isinstance(addresses, list)
                and all(isinstance(address, str) and address for address in addresses),
                "invalid reviewed update-address list")
        check_saved_plan(plan, frozenset(addresses))
        print("Saved-plan change shape matches the supplied test update allowlist")
        return
    require(len(sys.argv) == 3, "expected bundle directory and approved test inventory path")
    provenance = {key: os.environ.get(key.upper()) for key in PROVENANCE}
    require(os.environ.get("GITHUB_EVENT_NAME") == "push"
            and os.environ.get("GITHUB_REF_PROTECTED") == "true"
            and provenance["source_ref"] == "refs/heads/main"
            and provenance["workflow_run_attempt"] == "1"
            and provenance["source_commit"] == os.environ.get("GITHUB_SHA")
            and re.fullmatch(r"[0-9a-f]{40}", provenance["source_commit"] or "")
            and provenance["repository"] == os.environ.get("GITHUB_REPOSITORY")
            and provenance["workflow_ref"] ==
            f"{provenance['repository']}/.github/workflows/ci.yml@refs/heads/main"
            and provenance["workflow_run_id"] == os.environ.get("GITHUB_RUN_ID"),
            "test delivery requires initial protected main CI execution")
    digest = verify_bundle(Path(sys.argv[1]), provenance)
    require(digest == os.environ.get("EXPECTED_MANIFEST_SHA256"),
            "release manifest differs from the trusted producer output")
    verify_target(Path(sys.argv[2]), os.environ.get("APPROVED_TEST_INVENTORY_SHA256"),
                  os.environ.get("TEST_AWS_ACCOUNT_ID"))
    print(f"Verified local release manifest SHA-256: {digest}; provider readback still required")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError) as exc:
        sys.exit(f"Test release preflight failed: {exc}")
