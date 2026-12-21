"""Observe immutable delivery intent. Only the authorized release writer may publish."""
import base64
import hashlib
from installation import prerequisite
from provision_test import (
    candidate_zip, history, put_once, require, require_current_main, verify_artifact, verify_private_bucket,
)
from package_candidate import TEST_BACKEND_HANDLERS, PRIVATE_HANDLERS
from terraform_test_plan import BACKENDS, PlanError, release_bucket
from verify_test_release import ReleaseRefused
import release_storage


def stage(read, work, account, commit, coordinates, *, role, absent=False, incomplete=False, authorized=None,
          inspection=None, managed=False):
    bucket, run, artifact, digest = coordinates
    binding = dict(account=account, role=role)
    require(bucket == release_bucket(binding), "unexpected ZIP storage")
    path, artifact_id, manifest = candidate_zip(work, commit, run, artifact, digest)
    require(TEST_BACKEND_HANDLERS.keys() == set(BACKENDS) | PRIVATE_HANDLERS.keys()
            and len(set(TEST_BACKEND_HANDLERS.values())) == len(TEST_BACKEND_HANDLERS),
            "incomplete TEST REST backend package; refusing publication")
    args = ("--bucket", bucket, "--expected-bucket-owner", account)
    key = f"releases/test/{manifest}/lambda.zip"
    intent = dict(bucket=bucket, key=key, version=None, run=run, artifact_id=artifact_id,
                  size=path.stat().st_size, sha256_b64=base64.b64encode(hashlib.sha256(path.read_bytes()).digest()).decode())
    if absent or incomplete:
        require(authorized is None, "cannot publish to absent or incomplete storage")
        return intent
    try:
        with prerequisite("verify existing private versioned Ohio release storage and read access before ZIP staging."):
            verify_private_bucket(read, args, located=inspection is not None)
            release_storage.verify(read, binding)
    except (PlanError, ReleaseRefused):
        if inspection is None or not managed:
            raise
        inspection.append("managed release storage protections unverified")
    if inspection is not None:
        require(authorized is None, "inspection cannot publish a ZIP")
        return intent
    versions, deletes = history(read, args, key)
    require(not deletes and len(versions) <= 1, "ambiguous ZIP history; reconcile before retry")
    require_current_main()
    if versions:
        result, = versions
        intent["version"] = result["VersionId"]
        require(authorized is None or intent == authorized, "reviewed ZIP changed")
    else:
        if authorized is None:
            return intent
        require(intent == authorized, "reviewed ZIP disappeared or changed")
        result = put_once(read, args, key, path)
        versions, deletes = history(read, args, key)
    require(not deletes and len(versions) == 1 and versions[0]["Key"] == key and versions[0]["IsLatest"]
            and versions[0]["VersionId"] == result["VersionId"], "unconfirmed ZIP publication; reconcile")
    release_storage.verify(read, binding)
    package = verify_artifact(read, path, {"bucket": bucket, "key": key, "version": result["VersionId"]}, account)
    require(package["sha256_b64"] == intent["sha256_b64"], "changed CI ZIP")
    return intent | package
