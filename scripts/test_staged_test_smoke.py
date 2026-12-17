from base64 import b64encode
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from hashlib import sha256
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from time import time_ns
import unittest

from cutover_test_release import RunnerSmokeRequest, SMOKE_CHECKS, SMOKE_WINDOW_SECONDS, check_runner_cutover
from package_candidate import CONSOLE_FILES, LAMBDA_INPUTS
from staged_test_smoke import SECOND, StagedSmokeRunner, encoded
from verify_test_release import ReleaseRefused, parse


def pin(value):
    return sha256(value.encode()).hexdigest()


@contextmanager
def service(respond):
    """A fake service available only over a direct numeric loopback connection."""
    class Handler(BaseHTTPRequestHandler):
        def dispatch(self):
            size = int(self.headers.get("Content-Length", 0))
            data = parse(self.rfile.read(size)) if size else None
            response = encoded(respond(self.command, self.path, data))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(response)

        do_GET = do_POST = dispatch

        def log_message(self, *_):
            pass

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()

        def request(method, path, data=None):
            connection = HTTPConnection("127.0.0.1", server.server_port, timeout=2)
            try:
                connection.request(method, path, encoded(data) if data is not None else None)
                response = connection.getresponse()
                if response.status != 200:
                    raise ReleaseRefused("fake service unavailable")
                return parse(response.read())
            finally:
                connection.close()

        try:
            yield request
        finally:
            server.shutdown()
            thread.join()


class FakeBrowser:
    def __init__(self, request):
        self.request = request

    def read_preview(self):
        value = self.request("GET", "/preview")
        value["assets"] = {key: body.encode() for key, body in value["assets"].items()}
        value["config"] = value["config"].encode()
        return value

    def login(self):
        return self.request("POST", "/login")

    def purchase_once(self, fixture, attempt):
        return self.request("POST", "/purchase", {"fixture": fixture, "attempt": attempt})

    def observe_live(self):
        return self.request("GET", "/trace")

    def block_live(self):
        return self.request("POST", "/block-live")

    def recover(self):
        return {"initial": self.request("GET", "/history?after=0&limit=1"),
                "next": self.request("GET", "/history?after=1&limit=2"),
                "websocket_blocked_throughout": self.request("GET", "/outage")}


class StagedSmokeTest(unittest.TestCase):
    def run_smoke(self, fault=None):
        candidate = pin("candidate")
        transaction = pin("synthetic purchase")
        context = pin("synthetic issuer subject and current mandate")
        assets = {name: f"staged {name}" for name in CONSOLE_FILES}
        runtime_config = encoded({
            "mode": "dev_stub" if fault == "pinned stub" else "oidc",
            "environment": "test", "pkce": True, "liveTraceImplemented": True,
            "history": {"mode": "http-only", "serverReadImplemented": True},
            "redirectUri": "https://preview.invalid/auth/callback",
        }).decode()
        config = {
            "schema_version": 1, "preview_origin": "https://preview.invalid",
            "serving_origin": "https://serving.invalid", "expected_outcome": "APPROVED",
            "expected_claims": 1, "expected_sends": 1, "browser_config_sha256": pin(runtime_config),
            "context_sha256": context, "fixture_sha256": pin("approved synthetic POS fixture"),
            "evidence_source_sha256": pin("independent admission and dispatch readers"),
        }
        prefix = f"releases/test/{candidate}/"

        def location(name, body):
            return {"bucket": "fixture-bucket", "key": prefix + name, "version": "fixture-version",
                    "sha256_b64": b64encode(sha256(body.encode()).digest()).decode()}

        staged = {"release_sha256": candidate,
                  "lambda_inputs": dict.fromkeys(LAMBDA_INPUTS, location("lambda.zip", "fixture Lambda")),
                  "staged_console": {name: location(name, body) for name, body in assets.items()}}
        receipt = encoded(staged)
        request = RunnerSmokeRequest("example/acquiring", "42", "reservation", "123456789012", "us-east-2",
                                     "test", "state/test.tfstate", "lineage", 7, "a" * 40, candidate,
                                     sha256(receipt).hexdigest(), time_ns() // SECOND)
        if fault == "expired":
            request = replace(request, started_at=request.started_at - SMOKE_WINDOW_SECONDS)
        if fault == "wrong receipt":
            receipt += b" "

        calls = []
        evidence_reads = []
        reports = []
        events = [pin("claimed"), pin("possible send"), pin("approved")]
        common = {"transaction_sha256": transaction, "context_sha256": context}
        page = {**common, "source": "authorized_persisted_http", "head": 3}
        account = request.account
        url = config["preview_origin"] + "/" + prefix
        preview = {"url": url, "candidate_sha256": candidate, "environment": "test",
                   "account": account, "region": request.region, "assets": assets, "config": runtime_config}
        if fault == "old origin":
            preview["url"] = config["serving_origin"] + "/" + prefix
        if fault == "wrong asset":
            preview["assets"] = {**assets, "index.html": "old bytes"}
        if fault == "wrong config":
            preview["config"] = '{"mode":"dev_stub"}'

        def browser_service(method, path, data):
            calls.append((method, path))
            if path == "/purchase":
                return {**common, "attempt_sha256": data["attempt"],
                        "outcome": "ISSUER_DECLINED" if fault == "outcome" else "APPROVED"}
            replies = {
                "/preview": preview,
                "/login": {"mode": "oidc_pkce", "context_sha256": pin("foreign") if fault == "login" else context},
                "/trace": {**common, "event_sha256": events[-1], "sequence": 3,
                           "redacted": fault != "unredacted"},
                "/block-live": True,
                "/outage": fault != "reconnect",
                "/history?after=0&limit=1": {**page, "after": 0, "limit": 1, "coveredThrough": 1,
                             "events": [{"sequence": 1, "event_sha256": events[0]}]},
                "/history?after=1&limit=2": {**page, "after": 1, "limit": 2, "head": 4, "coveredThrough": 3,
                                  "events": [{"sequence": 2, "event_sha256": events[1]},
                                             {"sequence": 4 if fault == "gap" else 3,
                                              "event_sha256": events[2]}]},
            }
            invalid = {"position": {"after": 2}, "boolean": {"after": True}, "size": {"limit": 1},
                       "limit": {"limit": 101}, "retired": {"cursor_in": None}, "empty": {"events": []},
                       "wrong context": {"context_sha256": pin("other")}, "coverage": {"coveredThrough": 4}}
            replies["/history?after=1&limit=2"].update(invalid.get(fault, {}))
            if fault == "duplicate":
                replies["/history?after=1&limit=2"]["events"][0]["sequence"] = 1
            if fault == "cached history":
                replies["/history?after=0&limit=1"]["source"] = "browser_cache"
            return replies[path]

        def evidence_service(method, path, data):
            self.assertEqual((method, path), ("GET", "/counts"))
            evidence_reads.append(len(calls))
            sent = int(("POST", "/purchase") in calls)
            after = len(evidence_reads) == 3
            return {
                "attempt_sha256": data["attempt"], "context_sha256": context,
                "transaction_sha256": transaction if sent else None,
                "source_sha256": pin("untrusted") if fault == "wrong source" else config["evidence_source_sha256"],
                "receipt_sha256": pin(str(1 if fault == "reused receipt" else len(evidence_reads))),
                "covered_through_ns": data["minimum_ns"] - 1 if fault == "stale" else time_ns(),
                "claims": sent + int(after and fault == "extra claim"),
                "sends": sent + int(after and fault == "extra send"),
            }

        with ExitStack() as stack:
            browser_request = stack.enter_context(service(browser_service))
            evidence_request = stack.enter_context(service(evidence_service))

            @contextmanager
            def open_browser(preview_url, deadline_ns):
                self.assertEqual(preview_url, url)
                self.assertGreater(deadline_ns, time_ns())
                try:
                    yield FakeBrowser(browser_request)
                finally:
                    calls.append(("CLOSE", "/browser"))

            def read_counts(bound_request, attempt, tx, minimum_ns, deadline_ns):
                self.assertEqual(bound_request, request)
                self.assertLess(minimum_ns, deadline_ns)
                return evidence_request("GET", "/counts", {"attempt": attempt, "minimum_ns": minimum_ns})

            def save_report(digest, report):
                self.assertEqual(digest, sha256(report).hexdigest())
                reports.append(report)
                return fault != "report unavailable"

            raw = encoded(config)
            approved = pin("other config") if fault == "unapproved config" else sha256(raw).hexdigest()
            if fault is not None:
                with self.assertRaises(ReleaseRefused):
                    StagedSmokeRunner(raw, approved, open_browser, read_counts, save_report)(request, receipt)
                self.assertLessEqual(calls.count(("POST", "/purchase")), 1)
                if fault in {"expired", "wrong receipt", "old origin", "wrong asset", "wrong config", "pinned stub",
                             "unapproved config", "login", "stale", "wrong source"}:
                    self.assertNotIn(("POST", "/purchase"), calls)
                if fault != "report unavailable":
                    self.assertFalse(reports)
                return
            smoke = StagedSmokeRunner(raw, approved, open_browser, read_counts, save_report)(request, receipt)

        check_runner_cutover(request, stage_receipt=receipt, observed_payloads=staged,
                             smoke=smoke, now=time_ns() // SECOND)
        self.assertEqual(smoke.checks, dict.fromkeys(SMOKE_CHECKS, True))
        self.assertEqual(smoke.report_sha256, sha256(reports[0]).hexdigest())
        self.assertEqual(calls, [
            ("GET", "/preview"), ("POST", "/login"), ("POST", "/purchase"), ("GET", "/trace"),
            ("POST", "/block-live"), ("GET", "/history?after=0&limit=1"), ("GET", "/history?after=1&limit=2"),
            ("GET", "/outage"), ("CLOSE", "/browser"),
        ])
        self.assertEqual(evidence_reads, [2, 4, 9])
        report = parse(reports[0])
        self.assertEqual([page["head"] for page in report["pages"]], [3, 4])
        self.assertEqual(report["transaction_sha256"], transaction)
        self.assertEqual([(row["claims"], row["sends"]) for row in report["counts"]], [(0, 0), (1, 1), (1, 1)])
        for private in (b"synthetic purchase", b"fixture-version", b"reservation", b"preview.invalid",
                        b"123456789012", runtime_config.encode()):
            self.assertNotIn(private, reports[0])

    def test_joined_smoke_supplies_existing_cutover_gate(self):
        self.run_smoke()

    def test_invalid_observations_cannot_produce_cutover_evidence(self):
        for fault in ("expired", "wrong receipt", "old origin", "wrong asset", "wrong config", "pinned stub", "unapproved config",
                      "login", "outcome", "unredacted", "reconnect", "position", "boolean", "size", "limit", "retired",
                      "empty", "wrong context", "coverage", "duplicate", "gap", "cached history",
                      "stale", "wrong source", "extra claim", "extra send", "reused receipt", "report unavailable"):
            with self.subTest(fault=fault):
                self.run_smoke(fault)
