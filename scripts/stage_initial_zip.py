"""Immutable publication inside the protected full PLAN; APPLY can only read."""
from installation import prerequisite
from provision_test import (
    candidate_zip, history, put_once, require, require_current_main, verify_artifact, verify_private_bucket,
)
from package_candidate import TEST_BACKEND_HANDLERS, PRIVATE_HANDLERS
from terraform_test_plan import BACKENDS, release_bucket
import release_storage


def stage(read, work, account, commit, coordinates, *, role, publish=True):
    bucket, run, artifact, digest = coordinates
    binding = dict(account=account, role=role)
    require(bucket == release_bucket(binding), "unexpected ZIP storage")
    path, artifact_id, manifest = candidate_zip(work, commit, run, artifact, digest)
    require(TEST_BACKEND_HANDLERS.keys() == set(BACKENDS) | PRIVATE_HANDLERS.keys()
            and len(set(TEST_BACKEND_HANDLERS.values())) == len(TEST_BACKEND_HANDLERS),
            "incomplete TEST REST backend package; refusing publication")
    args = ("--bucket", bucket, "--expected-bucket-owner", account)
    key = f"releases/test/{manifest}/lambda.zip"
    with prerequisite("verify existing private versioned Ohio release storage and read access before ZIP staging."):
        verify_private_bucket(read, args)
        release_storage.verify(read, binding)
    versions, deletes = history(read, args, key)
    require(not deletes and len(versions) <= 1, "ambiguous ZIP history; reconcile before retry")
    require_current_main()
    if versions:
        result, = versions
    else:
        require(publish, "missing reviewed publication: immutable CI Lambda ZIP version absent; read-only phase cannot stage it")
        result = put_once(read, args, key, path)
        versions, deletes = history(read, args, key)
    require(not deletes and len(versions) == 1 and versions[0]["Key"] == key and versions[0]["IsLatest"]
            and versions[0]["VersionId"] == result["VersionId"], "unconfirmed ZIP publication; reconcile")
    release_storage.verify(read, binding)
    package = verify_artifact(read, path, {"bucket": bucket, "key": key, "version": result["VersionId"]}, account)
    return package | {"run": run, "artifact_id": artifact_id}
