#!/usr/bin/env python3
"""Build offline candidate payloads; never deploy or generate test evidence."""
import argparse
import base64
import hashlib
import json
import os
import re
import subprocess
from tempfile import TemporaryDirectory
from pathlib import Path
from zipfile import BadZipFile, ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parent.parent
CONSOLE_FILES = {
    "index.html", "styles.css", "js/app.js", "js/form.js",
    "js/render.js", "js/session-history.js", "js/server-history.js", "js/live-trace.js",
    "js/token/dev-stub-provider.js", "js/token/oidc-pkce-client.js",
    "auth/callback.html", "js/token/callback-page.js", "js/token/oidc-browser-flow.js",
    "js/token/oidc-callback.js", "js/token/oidc-issuer.js",
}
# Stack artifact input -> module, handler variable. Both mTLS instances use
# the same artifact input. External backend ARNs are not built by this stack.
LAMBDA_INPUTS = {
    "console_api_artifact": ("api", "handler"),
    "ws_authorizer_artifact": ("ws", "authorizer_handler"),
    "ws_notifier_artifact": ("ws", "notifier_handler"),
    "mtls_authorizer_artifact": ("mtls", "authorizer_handler"),
}
PROVENANCE = ("source_commit", "source_ref", "repository", "workflow_ref",
              "workflow_run_id", "workflow_run_attempt")
# Only reviewed REST service adapters belong here. Neither the HTTP v2
# processor nor a stack authorizer implements these service contracts.
PRIVATE_HANDLERS = {
    "issuer": "com.acquiring.simulator.adapter.aws.TestIssuerHandler::handleRequest",
    "network": "com.acquiring.simulator.adapter.aws.TestNetworkHandler::handleRequest",
}
TEST_BACKEND_HANDLERS = {
    **PRIVATE_HANDLERS,
    "acl": "com.acquiring.simulator.adapter.aws.TestAclHandler::handleRequest",
    "processor": "com.acquiring.simulator.adapter.aws.TestProcessorHandler::handleRequest",
}


def files(root):
    if not root.is_dir() or root.is_symlink():
        raise ValueError(f"missing or invalid payload directory: {root}")
    entries = {}
    for path in sorted(root.rglob("*")):
        if path.is_symlink() or not (path.is_file() or path.is_dir()):
            raise ValueError(f"unsupported payload entry: {path}")
        if path.is_file():
            if not path.stat().st_size:
                raise ValueError(f"empty payload entry: {path}")
            entries[path.relative_to(root).as_posix()] = path
    return entries


def console_files(root):
    entries = files(root)
    if entries.keys() != CONSOLE_FILES:
        raise ValueError(f"console inventory changed: missing={sorted(CONSOLE_FILES - entries.keys())}; "
                         f"unexpected={sorted(entries.keys() - CONSOLE_FILES)}")
    return entries


def handlers(repo):
    result = {}
    for key, (module, variable) in LAMBDA_INPUTS.items():
        path = repo / f"infra/terraform/modules/{module}/variables.tf"
        block = re.search(rf'^variable "{variable}" \{{\s*\n(.*?)^\}}',
                          path.read_text(), re.M | re.S)
        defaults = re.findall(r'^\s*default\s*=\s*"([\w.]+::\w+)"\s*$',
                              block[1], re.M) if block else []
        if len(defaults) != 1:
            raise ValueError(f"cannot resolve Lambda input {key}: {module}.{variable}")
        result[key] = defaults[0]
    return result


def validate_lambda(entries, mapping):
    if any(name.startswith(("BOOT-INF/", "lambda/")) for name in entries):
        raise ValueError("expected Lambda ZIP root, not a Boot JAR or enclosing staging directory")
    libraries = [path for name, path in entries.items()
                 if re.fullmatch(r"lib/[^/]+\.jar", name)]
    if not libraries or not any(p.name.startswith("aws-lambda-java-core-") for p in libraries):
        raise ValueError("missing Lambda runtime dependencies in lib/")
    for path in libraries:
        with ZipFile(path) as jar:
            if jar.testzip() is not None:
                raise ValueError(f"corrupt dependency JAR: {path.name}")
    errors = []
    for key, handler in mapping.items():
        cls, method = handler.split("::")
        path = entries.get(cls.replace(".", "/") + ".class")
        if path is None:
            errors.append(f"{key}: missing {handler}")
            continue
        # Inspect the exact top-level class file; do not load or run app code.
        inspection = subprocess.run(["javap", "-public", str(path)], check=False,
                                    capture_output=True, text=True, timeout=20)
        declaration = (rf"^\s*public void {re.escape(method)}\(java\.io\.InputStream, "
                       r"java\.io\.OutputStream, com\.amazonaws\.services\.lambda\.runtime\.Context\)"
                       r"(?: throws java\.io\.IOException)?;\s*$")
        if (inspection.returncode or not re.search(declaration, inspection.stdout, re.M)
                or not re.search(rf"^\s*public {re.escape(cls)}\(\);\s*$", inspection.stdout, re.M)):
            errors.append(f"{key}: no public stream handler and zero-argument constructor for {handler}")
    if errors:
        raise ValueError("Lambda payload blocked:\n" + "\n".join(errors))


def package(kind, output, provenance, repo=ROOT):
    if kind == "console":
        entries, mapping = console_files(repo / "console-ui"), {}
    else:
        entries = files(repo / "target/lambda")
        mapping = handlers(repo)
        validate_lambda(entries, mapping | TEST_BACKEND_HANDLERS)

    # New directory only: never reuse a manifest or fall back to stale bytes.
    output.mkdir(parents=True)
    archive = output / f"{kind}.zip"
    with ZipFile(archive, "x", compression=ZIP_DEFLATED) as zipped:
        for name, path in sorted(entries.items()):
            info = ZipInfo(name)  # fixed timestamp, stable order and permissions
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            zipped.writestr(info, path.read_bytes(), compress_type=ZIP_DEFLATED)
    with archive.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256")
    manifest = {
        **provenance, "schema_version": 1, "product": "acquiring-simulator",
        "kind": kind, "artifact": archive.name, "sha256": digest.hexdigest(),
        "sha256_b64": base64.b64encode(digest.digest()).decode("ascii"),
        "size_bytes": archive.stat().st_size,
    }
    if mapping:
        manifest["lambda_handlers_by_stack_artifact_input"] = mapping
        if TEST_BACKEND_HANDLERS:
            manifest["test_backend_handlers"] = TEST_BACKEND_HANDLERS
    else:
        manifest["static_files"] = sorted(entries)
    (output / "artifact-manifest.json").write_text(
        json.dumps(manifest, sort_keys=True, indent=2) + "\n", encoding="utf-8"
    )
    print(f"{kind}: SHA-256 {digest.hexdigest()}")


def package_release(output, provenance, repo=ROOT):
    """Publish a local output directory only after both packages are complete."""
    if output.exists() or output.is_symlink():
        raise FileExistsError(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent) as staging:
        candidate = Path(staging) / "release"
        packages = {}
        for kind in ("lambda", "console"):
            package(kind, candidate / kind, provenance, repo)
            manifest_path = candidate / kind / "artifact-manifest.json"
            manifest_bytes = manifest_path.read_bytes()
            manifest = json.loads(manifest_bytes)
            packages[kind] = {
                "path": f"{kind}/{manifest['artifact']}",
                "sha256": manifest["sha256"],
                "size_bytes": manifest["size_bytes"],
                "manifest_path": f"{kind}/{manifest_path.name}",
                "manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
            }
        (candidate / "release-manifest.json").write_text(
            json.dumps({**provenance, "schema_version": 1, "packages": packages},
                       sort_keys=True, indent=2) + "\n", encoding="utf-8"
        )
        candidate.rename(output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    try:
        provenance = {key: os.environ.get(key.upper(), "") for key in PROVENANCE}
        if (not all(provenance.values())
                or not re.fullmatch(r"[0-9a-f]{40}", provenance["source_commit"])
                or provenance["source_ref"] != "refs/heads/main"
                or not re.fullmatch(r"[1-9][0-9]*", provenance["workflow_run_attempt"])
                or not re.fullmatch(r"[1-9][0-9]*", provenance["workflow_run_id"])
                or any(provenance[key] != os.environ.get(variable) for key, variable in (
                    ("workflow_run_attempt", "GITHUB_RUN_ATTEMPT"), ("workflow_run_id", "GITHUB_RUN_ID"),
                    ("source_commit", "GITHUB_SHA"), ("source_ref", "GITHUB_REF"),
                    ("repository", "GITHUB_REPOSITORY"), ("workflow_ref", "GITHUB_WORKFLOW_REF")))
                or provenance["repository"] != "pazfernando/acquiring-simulator"
                or os.environ.get("GITHUB_EVENT_NAME") != "push" or os.environ.get("GITHUB_REF_PROTECTED") != "true"
                or provenance["workflow_ref"] !=
                f"{provenance['repository']}/.github/workflows/ci.yml@refs/heads/main"):
            raise ValueError("protected main CI provenance is required")
        package_release(args.output, provenance)
    except (OSError, ValueError, subprocess.SubprocessError, BadZipFile) as exc:
        parser.exit(1, f"Candidate packaging failed: {exc}\n")


if __name__ == "__main__":
    main()
