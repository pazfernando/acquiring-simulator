"""Synthetic contract tests for the tracked report privacy gate."""

from pathlib import Path
import subprocess
import sys
import unittest


SCRIPT = Path(__file__).with_name("check_tracked_test_reports.py")
ROOT = b"docs/ai-sdlc/work-items/WI-SYNTHETIC/evidence/"


class TrackedReportPolicyTests(unittest.TestCase):
    def run_policy(self, payload):
        return subprocess.run(
            [sys.executable, str(SCRIPT)], input=payload, capture_output=True, check=False
        )

    def test_rejects_each_report_form_without_logging_the_path(self):
        for prefix in (b"", b"module/", b"target/", b"module/target/", ROOT):
            for relative in (
                b"TEST-example.xml",
                b"nested/TEST-example\n\xff.xml",
                b"nested/surefire-report.xml",
                b"nested/example-surefire-report.txt",
                b"surefire-report.txt",
                b"nested/surefire-reports/example.txt",
                b"nested/reports/example.bin",
                b"reports/example.bin",
                b"surefire-reports/nested/example.bin",
            ):
                with self.subTest(prefix=prefix, relative=relative):
                    self.assert_rejected(prefix + relative)

    def assert_rejected(self, path):
        result = self.run_policy(ROOT + b"RESULTS.md\0" + path + b"\0")
        self.assertEqual(result.returncode, 1)
        self.assertIn(b"Generated test reports must not be tracked", result.stdout)
        self.assertNotIn(path, result.stdout + result.stderr)
        self.assertEqual(result.stderr, b"")

    def test_retains_authored_evidence_and_respects_scope(self):
        result = self.run_policy(
            ROOT + b"nested/RESULTS.md\0"
            + ROOT + b"reports-summary.md\0"
            + ROOT + b"notes\n\xff.md\0"
            + b"reports/README.md\0"
            + b"surefire-reports/nested/README.md\0"
            + b"module/reports/nested/README.md\0"
            + b"module/surefire-reports/README.md\0"
            + ROOT + b"reports/README.md\0"
            + b"reports-summary/fixtures.xml\0"
            + b"src/test/resources/synthetic.xml\0"
        )
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, b"", b""))

    def test_empty_inventory(self):
        self.assertEqual(self.run_policy(b"").returncode, 0)

    def test_fails_closed_on_bad_framing_or_path(self):
        for payload in (b"synthetic", b"synthetic\0unterminated", b"\0",
                        b"/synthetic\0", b"synthetic/../entry\0"):
            with self.subTest(payload=payload):
                result = self.run_policy(payload)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stdout, b"::error::Malformed tracked-path inventory.\n")
                self.assertEqual(result.stderr, b"")
