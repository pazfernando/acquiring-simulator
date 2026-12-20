"""No network or Maven installation required."""
import io
import os
from pathlib import Path
import sys
import time
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import call, patch

import maven_transfer as mvn


TRANSFER = (b"[ERROR] [ERROR] Some problems were encountered while processing the POMs:\n"
            b"[FATAL] Non-resolvable parent POM: Could not transfer artifact example:parent:pom:1 "
            b"from/to central (https://repo.maven.apache.org/maven2): status code: 429, reason phrase: Too Many Requests\n"
            b"[ERROR] The build could not read 1 project -> [Help 1]\n")


class MavenTests(unittest.TestCase):
    def test_multiline_dependency_and_plugin_failures(self):
        dependency = "org.xerial:sqlite-jdbc:jar:3.54.1.0"
        plugin = "org.apache.maven.plugins:maven-clean-plugin:pom:3.4.1"
        contexts = (
            ("[ERROR] Failed to execute goal on project acquiring-simulator: Could not resolve dependencies "
             "for project com.acquiring.simulator:acquiring-simulator:jar:0.0.1-SNAPSHOT\n"
             f"[ERROR] dependency: {dependency} (compile)\n[ERROR]     ", dependency),
            ("[ERROR] Plugin org.apache.maven.plugins:maven-clean-plugin:3.4.1 or one of its dependencies "
             "could not be resolved:\n"
             f"[ERROR]     The following artifacts could not be resolved: {plugin} (absent): ", plugin),
        )
        for heading, artifact in contexts:
            for goal in ("verify", "package"):
                for style in ("status code", "HTTP Status"):
                    for status in (429, 503, 404):
                        block = (f"[ERROR] BUILD FAILURE\n{heading}Could not transfer artifact {artifact} "
                                 f"from/to central (https://repo.maven.apache.org/maven2): {style}: {status}"
                                 "\n[ERROR] -> [Help 1]\n").encode()
                        with self.subTest(artifact=artifact, goal=goal, style=style, status=status), \
                                patch.object(mvn, "invoke", side_effect=[(1, block), (0, b"")]) as run, \
                                patch.object(mvn.time, "sleep") as sleep:
                            self.assertEqual(mvn.build(goal), int(status == 404))
                            if status == 404:
                                run.assert_called_once()
                                sleep.assert_not_called()
                            else:
                                sleep.assert_called_once_with(10)
                                self.assertEqual(run.call_count, 2)
                                self.assertIn("-U", run.call_args.args[0])
                                self.assertIn("-Daether.transport.http.retryHandler.count=0", run.call_args.args[0])
                        self.assertIsNone(mvn.retry_delay(heading.encode(), 10))
                        self.assertIsNone(mvn.retry_delay(block + b"[ERROR] unexpected failure", 10))

    def test_resolver_2_0_25_diagnostic_and_skipped_tests(self):
        # Exact Resolver 2.0.25 ArtifactTransferException text from DevOps offline evidence.
        cause = (b"[FATAL] Non-resolvable parent POM: Could not transfer artifact example:parent:pom:1 "
                 b"from/to central (https://repo.maven.apache.org/maven2): HTTP Status: 429")
        for code in (429, 502, 503, 504, 403):
            self.assertEqual(mvn.retry_delay(cause.replace(b"429", str(code).encode()), 10),
                             None if code == 403 else 10)
        self.assertEqual(mvn.retry_delay(cause + b"\nRetry-After header with seconds value 70", 10), 70)
        self.assertIsNone(mvn.retry_delay(cause + b"\nHTTP Status: 401", 10))
        self.assertIsNone(mvn.retry_delay(cause.replace(b"Non-resolvable parent POM", b"Unknown goal failed"), 10))
        banner = b"[INFO] --- surefire:3.5.4:test (default-test) @ fixture ---\n"
        skipped = banner + b"[INFO] Tests are skipped.\n"
        self.assertEqual(mvn.retry_delay(skipped + cause, 10, "package"), 10)
        self.assertIsNone(mvn.retry_delay(skipped + cause, 10, "verify"))
        self.assertIsNone(mvn.retry_delay(banner + cause, 10, "package"))
        self.assertIsNone(mvn.retry_delay(skipped + b"[INFO] Tests run: 1\n" + cause, 10, "package"))

    def test_real_process_recovers_without_exposing_output_or_token(self):
        with TemporaryDirectory() as tmp, patch.dict(os.environ, {"PATH": tmp, "GH_TOKEN": "fixture"}, clear=True), \
                patch.object(mvn, "time", monotonic=time.monotonic) as clock, \
                patch("sys.stdout", new_callable=io.StringIO) as out:
            tool = Path(tmp) / "mvn"
            tool.write_text(f"""#!{sys.executable}
import os, sys
assert 'GH_TOKEN' not in os.environ
assert sys.argv[1:3] == ['-B','-ntp']
assert sys.argv[-2:] == ['-Dtest=!ConsoleHistoryRouteDynamoIntegrationTest,!ConsolePurchaseBrowserIT,!WsNotifierHandlerIT','verify']
sys.stderr.buffer.write({TRANSFER!r})
sys.exit(0 if '-U' in sys.argv else 1)
""")
            tool.chmod(0o700)
            self.assertEqual(mvn.build("verify"), 0)
            clock.sleep.assert_called_once_with(10)
            self.assertNotIn("repo.maven", out.getvalue())
            self.assertNotIn("example", out.getvalue())

    def test_progressive_exhaustion_and_visible_hints(self):
        with patch.object(mvn, "invoke", return_value=(1, TRANSFER)) as run, patch.object(mvn.time, "sleep") as wait:
            self.assertEqual(mvn.build("package"), 1)
            self.assertEqual(run.call_count, 3)
            self.assertEqual(run.call_args.args[0][-3:], ["-DskipTests", "clean", "package"])
            self.assertEqual(wait.call_args_list, [call(10), call(30)])
        with patch.object(mvn.time, "time", return_value=0):
            for hint, expected in ((b"70", 70), (b"0", 10), (b"Thu, 01 Jan 1970 00:01:00 GMT", 60),
                                   (b"unknown", None), (b"-1", None)):
                self.assertEqual(mvn.retry_delay(TRANSFER + b"Retry-After: " + hint, 10), expected)

    def test_no_retry_on_uncertain_permanent_or_excessive_wait(self):
        for code, data in [(1, b"[ERROR] unrelated 429"), (130, TRANSFER), (-9, TRANSFER),
                           (1, TRANSFER + b"Retry-After: 901"), (1, TRANSFER + b"x"*mvn.LIMIT),
                           (1, TRANSFER.replace(b"429", b"404"))] + [
                (1, TRANSFER + b"[ERROR] " + reason) for reason in (
                    b"checksum", b"COMPILATION FAILURE", b"Tests run: 1", b"unknown", b"status code: 401",
                    b"Non-parseable POM", b"Failed to execute goal example", b"cached in the local repository")]:
            with patch.object(mvn, "invoke", return_value=(code, data)) as run, patch.object(mvn.time, "sleep") as wait:
                self.assertNotEqual(mvn.build("verify"), 0)
                run.assert_called_once()
                wait.assert_not_called()
