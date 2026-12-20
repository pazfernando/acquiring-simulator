"""Offline packaging tests; no AWS, actual application runtime, or deployment."""
import base64
import hashlib
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from subprocess import CompletedProcess
from zipfile import ZipFile

import package_candidate as candidate


class PackagingTest(unittest.TestCase):
    def test_cli_binds_actual_positive_attempt(self):
        repo = "pazfernando/acquiring-simulator"
        workflow = repo + "/.github/workflows/ci.yml@refs/heads/main"
        env = dict(REPOSITORY=repo, GITHUB_REPOSITORY=repo, SOURCE_COMMIT="a"*40, GITHUB_SHA="a"*40,
                   WORKFLOW_RUN_ID="101", GITHUB_RUN_ID="101", SOURCE_REF="refs/heads/main",
                   GITHUB_REF="refs/heads/main", GITHUB_EVENT_NAME="push", GITHUB_REF_PROTECTED="true",
                   WORKFLOW_REF=workflow, GITHUB_WORKFLOW_REF=workflow)
        for attempt, actual in (("1", "1"), ("17", "17"), ("1", "2"), ("0", "0"), ("02", "02"), ("", "")):
            with self.subTest(attempt=attempt, actual=actual), patch("sys.argv", ["package", "out"]), \
                    patch.dict(os.environ, env | dict(WORKFLOW_RUN_ATTEMPT=attempt, GITHUB_RUN_ATTEMPT=actual), clear=True), \
                    patch.object(candidate, "package_release") as package, patch("sys.stderr"):
                if attempt == actual and actual in ("1", "17"):
                    candidate.main()
                    self.assertEqual(package.call_args.args[1]["workflow_run_attempt"], actual)
                else:
                    with self.assertRaises(SystemExit):
                        candidate.main()
                    package.assert_not_called()

    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.work = Path(work.name)

    def test_real_console_bytes_are_reproducible_and_bound(self):
        provenance = {"source_commit": "a" * 40, "workflow_run_id": "123"}
        first = self.work / "a"
        second = self.work / "b"
        for output in (first, second):
            candidate.package("console", output, provenance)
        archive = first / "console.zip"
        self.assertEqual(archive.read_bytes(), (second / archive.name).read_bytes())
        history_member = "js/server-history.js"
        with ZipFile(archive) as zipped:
            self.assertEqual(zipped.namelist(), sorted(candidate.CONSOLE_FILES))
            # app.js imports this module unconditionally; inventory alone is not the contract.
            self.assertIn(history_member, zipped.namelist())
            self.assertEqual(
                hashlib.sha256(zipped.read(history_member)).hexdigest(),
                hashlib.sha256((candidate.ROOT / "console-ui" / history_member).read_bytes()).hexdigest(),
            )
            for name in zipped.namelist():
                self.assertEqual(zipped.read(name), (candidate.ROOT / "console-ui" / name).read_bytes())
        manifest = json.loads((first / "artifact-manifest.json").read_text())
        digest = hashlib.sha256(archive.read_bytes())
        self.assertIn(history_member, manifest["static_files"])
        self.assertEqual(manifest["sha256"], digest.hexdigest())
        self.assertEqual(manifest["sha256_b64"], base64.b64encode(digest.digest()).decode())
        self.assertEqual(manifest["source_commit"], provenance["source_commit"])
        self.assertEqual(manifest["workflow_run_id"], provenance["workflow_run_id"])
        with self.assertRaises(FileExistsError):
            candidate.package("console", first, provenance)

    def test_console_rejects_missing_or_unexpected_assets(self):
        root = self.work / "console-ui"
        root.mkdir()
        with self.assertRaisesRegex(ValueError, "missing="):
            candidate.package("console", self.work / "out", {}, self.work)
        for name in candidate.CONSOLE_FILES | {"runtime-config.json"}:
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("fixture")
        with self.assertRaisesRegex(ValueError, "unexpected=.*runtime-config"):
            candidate.package("console", self.work / "out", {}, self.work)
        self.assertFalse((self.work / "out").exists())
        (root / "runtime-config.json").unlink()
        for name in ("auth/callback.html", "js/server-history.js"):
            with self.subTest(missing=name):
                (root / name).unlink()
                with self.assertRaisesRegex(ValueError, rf"missing=.*{name}"):
                    candidate.package("console", self.work / "out", {}, self.work)
                self.assertFalse((self.work / "out").exists())
                (root / name).write_text("fixture")

    def test_configured_lambda_inputs_are_resolved(self):
        mapping = candidate.handlers(candidate.ROOT)
        self.assertEqual(set(mapping), {"console_api_artifact", "ws_authorizer_artifact",
                                       "ws_notifier_artifact", "mtls_authorizer_artifact"})
        self.assertTrue(mapping["console_api_artifact"].endswith(".ConsoleHandler::handleRequest"))

    def test_release_binds_both_packages_and_refuses_existing_output(self):
        repo = self.work / "repo"
        shutil.copytree(candidate.ROOT / "console-ui", repo / "console-ui")
        stage = repo / "target/lambda"
        stage.mkdir(parents=True)
        (stage / "runtime.txt").write_text("fixture")
        output = self.work / "bundle"
        provenance = {"source_commit": "a" * 40, "workflow_run_id": "123"}
        with patch.object(candidate, "handlers", return_value={}), \
             patch.object(candidate, "validate_lambda"):
            candidate.package_release(output, provenance, repo)
            with self.assertRaises(FileExistsError):
                candidate.package_release(output, provenance, repo)
        release = json.loads((output / "release-manifest.json").read_bytes())
        self.assertEqual(release["source_commit"], provenance["source_commit"])
        self.assertEqual(set(release["packages"]), {"console", "lambda"})
        for record in release["packages"].values():
            archive = (output / record["path"]).read_bytes()
            component_manifest = (output / record["manifest_path"]).read_bytes()
            self.assertEqual(record["sha256"], hashlib.sha256(archive).hexdigest())
            self.assertEqual(record["size_bytes"], len(archive))
            self.assertEqual(record["manifest_sha256"],
                             hashlib.sha256(component_manifest).hexdigest())

    def test_incomplete_release_leaves_no_publishable_directory(self):
        repo = self.work / "repo"
        stage = repo / "target/lambda"
        stage.mkdir(parents=True)
        (stage / "runtime.txt").write_text("fixture")
        output = self.work / "bundle"
        with patch.object(candidate, "handlers", return_value={}), \
             patch.object(candidate, "validate_lambda"):
            with self.assertRaisesRegex(ValueError, "payload directory"):
                candidate.package_release(output, {}, repo)
        self.assertFalse(output.exists())
        self.assertEqual(list(self.work.iterdir()), [repo])

    def test_lambda_rejects_boot_layout_and_missing_dependencies(self):
        with self.assertRaisesRegex(ValueError, "not a Boot JAR"):
            candidate.validate_lambda({"BOOT-INF/classes/a.class": self.work}, {})
        with self.assertRaisesRegex(ValueError, "missing Lambda runtime dependencies"):
            candidate.validate_lambda({}, {})

    def test_lambda_requires_actual_class_path_and_public_method(self):
        # Synthetic dependency and class; mock only the javap subprocess.
        jar = self.work / "aws-lambda-java-core-fixture.jar"
        with ZipFile(jar, "w") as zipped:
            zipped.writestr("fixture.txt", "fixture")
        entries = {"lib/" + jar.name: jar}
        mapping = {"fixture_artifact": "example.Handler::handleRequest"}
        with self.assertRaisesRegex(ValueError, "missing example.Handler"):
            candidate.validate_lambda(entries, mapping)
        handler = self.work / "Handler.class"
        entries["example/Handler.class"] = handler
        for methods, valid in [
            ("private void handleRequest();", False),
            ("public void unrelated();", False),
            ("public void handleRequest(java.io.InputStream);", False),
            ("public void handleRequest(java.io.InputStream, java.io.OutputStream, "
             "com.amazonaws.services.lambda.runtime.Context) throws java.io.IOException;", True),
        ]:
            with self.subTest(methods=methods), patch.object(
                candidate.subprocess, "run",
                return_value=CompletedProcess([], 0, "  public example.Handler();\n  " + methods, "")
            ) as inspect:
                if valid:
                    candidate.validate_lambda(entries, mapping)
                else:
                    with self.assertRaisesRegex(ValueError, "no public stream handler"):
                        candidate.validate_lambda(entries, mapping)
                self.assertEqual(inspect.call_args.args[0], ["javap", "-public", str(handler)])


if __name__ == "__main__":
    unittest.main()
