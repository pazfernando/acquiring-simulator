"""Explicit functional acceptance only; never called by the deployment gate."""
from base64 import b64encode
from contextlib import contextmanager
from dataclasses import asdict
from hashlib import sha256
import json
import re
import subprocess
import sys
from time import time_ns

from cutover_test_release import (
    RunnerSmokeRequest, ACCEPTANCE_CHECKS, SMOKE_WINDOW_SECONDS,
    check_staged_payloads, digest,
)
from verify_test_release import ReleaseRefused, parse, require


class Violation(ReleaseRefused):
    """An observed contradiction, distinct from unavailable evidence."""


FAILURES = (AssertionError, Violation)
UNAVAILABLE = (OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError)


def observed(ok, reason):
    if not ok:
        raise Violation(reason)

SECOND = 1_000_000_000
OUTCOMES = {"APPROVED", "ISSUER_DECLINED", "PROCESSOR_REJECTED", "NOT_CONFIRMED"}


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("ascii")


def fields(value, expected, message):
    require(isinstance(value, dict) and value.keys() == expected, message)


def load_smoke_config(raw, approved_sha256):
    require(sha256(raw).hexdigest() == approved_sha256, "unapproved staged smoke configuration")
    config = parse(raw)
    pins = {"browser_config_sha256", "context_sha256", "fixture_sha256", "evidence_source_sha256"}
    fields(config, pins | {"schema_version", "serving_origin", "expected_outcome",
                          "expected_claims", "expected_sends"}, "invalid staged smoke configuration fields")
    require(type(config["schema_version"]) is int and config["schema_version"] == 1
            and all(digest(config[key]) for key in pins), "invalid staged smoke configuration pins")
    for key in ("serving_origin",):
        require(isinstance(config[key], str)
                and re.fullmatch(r"https://[a-z0-9-]+(?:\.[a-z0-9-]+)+", config[key]),
                "invalid staged smoke origin")
    require(isinstance(config["expected_outcome"], str) and config["expected_outcome"] in OUTCOMES
            and all(type(config[key]) is int and config[key] in (0, 1)
                    for key in ("expected_claims", "expected_sends"))
            and config["expected_sends"] <= config["expected_claims"],
            "invalid staged smoke fixture expectations")
    return config


def check_serving(readback, request, config, staged):
    message = "served bytes or environment differ from the installed candidate"
    fields(readback, {"url", "candidate_sha256", "source_commit", "environment", "account", "region",
                      "assets", "config"}, message)
    expected_url = config["serving_origin"] + "/"
    require(readback["url"] == expected_url and readback["candidate_sha256"] == request.candidate_sha256
            and readback["source_commit"] == request.source_commit
            and readback["environment"] == "test" and readback["account"] == request.account
            and readback["region"] == request.region, message)
    require(isinstance(readback["config"], bytes)
            and sha256(readback["config"]).hexdigest() == config["browser_config_sha256"], message)
    runtime = parse(readback["config"])
    require(isinstance(runtime, dict) and runtime.get("mode") == "oidc" and runtime.get("pkce") is True
            and runtime.get("environment") == "test" and runtime.get("liveTraceImplemented") is True
            and runtime.get("history") == {"mode": "http-only", "serverReadImplemented": True}
            and runtime.get("redirectUri") == config["serving_origin"] + "/auth/callback",
            "missing serving OIDC PKCE, live trace or authorized HTTP history")
    assets = staged["staged_console"]
    fields(readback["assets"], assets.keys(), message)
    for name, body in readback["assets"].items():
        require(isinstance(body, bytes)
                and b64encode(sha256(body).digest()).decode("ascii") == assets[name]["sha256_b64"], message)


def check_counts(observation, config, attempt, tx, minimum_ns):
    message = "authoritative claim/send evidence missing, stale or mismatched"
    measures = ("claims", "sends")
    binding = {"source_sha256", "receipt_sha256", "attempt_sha256", "transaction_sha256",
               "context_sha256", "covered_through_ns"}
    require(isinstance(observation, dict) and binding <= observation.keys() <= binding.union(measures), message)
    require(observation["source_sha256"] == config["evidence_source_sha256"]
            and observation["attempt_sha256"] == attempt and observation["transaction_sha256"] == tx
            and observation["context_sha256"] == config["context_sha256"]
            and digest(observation["receipt_sha256"])
            and type(observation["covered_through_ns"]) is int
            and minimum_ns <= observation["covered_through_ns"] <= time_ns(), message)


def check_recovery(recovery, trace, tx, context):
    message = "same persisted HTTP history was not recovered throughout the outage"
    require(isinstance(recovery, dict) and recovery.keys() <= {"websocket_blocked_throughout", "initial", "next"},
            message)
    observed(recovery["websocket_blocked_throughout"] is True, message)
    first, second = recovery["initial"], recovery.get("next")
    following = [] if second is None else second if isinstance(second, list) else [second]
    pages = [first, *following]
    position = head = 0
    events = set()
    for page in pages:
        fields(page, {"source", "transaction_sha256", "context_sha256", "head", "after", "limit",
                      "coveredThrough", "events"}, message)
        observed(page["source"] == "authorized_persisted_http" and page["transaction_sha256"] == tx
                and page["context_sha256"] == context
                and all(type(page[k]) is int for k in ("head", "after", "limit", "coveredThrough"))
                and isinstance(page["events"], list) and 0 < len(page["events"]) <= page["limit"] <= 100
                and 0 <= page["after"] < page["coveredThrough"] <= page["head"] <= 999999999999
                and page["coveredThrough"] == page["after"] + len(page["events"]), message)
        observed(page["after"] == position and page["head"] >= head
                 and (position == 0 or position < head), message)
        for sequence, event in enumerate(page["events"], start=position + 1):
            fields(event, {"sequence", "event_sha256"}, message)
            value = event["event_sha256"]
            observed(type(event["sequence"]) is int and event["sequence"] == sequence
                     and digest(value) and value not in events
                     and (sequence != trace["sequence"] or value == trace["event_sha256"]), message)
            events.add(value)
        position, head = page["coveredThrough"], page["head"]
    require(position == head, "incomplete history coverage")
    observed(trace["sequence"] <= position, message)
    require(len(pages) > 1, "missing authorized next-page evidence")
    return pages


class FunctionalAcceptance:
    """Independent browser and authoritative observation ports, no writer identity."""

    def __init__(self, raw_config, approved_sha256, open_browser, read_counts, save_report):
        self.config = load_smoke_config(raw_config, approved_sha256)
        self.config_sha256 = approved_sha256
        self.open_browser = open_browser
        self.read_counts = read_counts
        self.save_report = save_report

    def __call__(self, request, stage_receipt):
        require(isinstance(request, RunnerSmokeRequest)
                and request.environment == "test" and request.region == "us-east-2"
                and isinstance(request.account, str) and re.fullmatch(r"\d{12}", request.account, re.ASCII)
                and digest(request.candidate_sha256) and digest(request.source_commit, 40)
                and type(request.started_at) is int, "invalid staged smoke request")
        deadline_ns = (request.started_at + SMOKE_WINDOW_SECONDS) * SECOND
        started_ns = time_ns()
        require(request.started_at * SECOND <= started_ns < deadline_ns, "staged smoke window expired")
        staged = parse(stage_receipt)
        check_staged_payloads(request, stage_receipt, staged)
        config = self.config
        context = config["context_sha256"]
        attempt = sha256(encoded(asdict(request))).hexdigest()
        serving_url = config["serving_origin"] + "/"
        expected = (config["expected_claims"], config["expected_sends"])

        failures, missing = [], []
        receipts = {}

        def read_counts(phase, tx, expected_counts):
            minimum_ns = time_ns()
            require(minimum_ns < deadline_ns, "staged smoke window expired")
            # The reader must wait for authoritative coverage through minimum_ns, without writing.
            snapshot = self.read_counts(request, attempt, tx, minimum_ns, deadline_ns)
            check_counts(snapshot, config, attempt, tx, minimum_ns)
            # A bound receipt remains comparable even when either measure is missing.
            for prior, (receipt, covered) in receipts.items():
                if snapshot["receipt_sha256"] == receipt:
                    failures.append(f"{phase} reused {prior} receipt")
                if snapshot["covered_through_ns"] < covered:
                    failures.append(f"{phase} precedes {prior}")
            receipts[phase] = snapshot["receipt_sha256"], snapshot["covered_through_ns"]
            for key, total in zip(("claims", "sends"), expected_counts):
                if type(snapshot.get(key)) is not int:
                    missing.append(f"{phase} {key}")
                elif snapshot[key] != total:
                    failures.append(f"{phase} {key}")
            return snapshot

        @contextmanager
        def collect(step):
            try:
                yield
            except FAILURES:
                failures.append(step)
            except UNAVAILABLE:
                missing.append(step)

        final_needed = False
        with collect("browser session"), self.open_browser(serving_url, deadline_ns) as browser, collect("journey"):
            check_serving(browser.read_serving(), request, config, staged)
            require(browser.login() == {"mode": "oidc_pkce", "context_sha256": context},
                    "staged browser did not authenticate the approved synthetic context")
            baseline = read_counts("baseline", None, (0, 0))
            observed(not failures, "nonzero baseline")
            require(not missing, "incomplete baseline")
            require(time_ns() < deadline_ns, "staged smoke window expired before purchase")
            # Only this step may submit a purchase. No replay, even on failure.
            purchase = browser.purchase_once(config["fixture_sha256"], attempt)
            fields(purchase, {"transaction_sha256", "attempt_sha256", "outcome", "context_sha256"},
                   "missing staged browser purchase observations")
            tx = purchase["transaction_sha256"]
            observed(digest(tx) and purchase["attempt_sha256"] == attempt
                    and purchase["outcome"] == config["expected_outcome"]
                    and purchase["context_sha256"] == context, "staged browser purchase differs from fixture")
            trace = browser.observe_live()
            message = "redacted live trace does not match the staged purchase"
            fields(trace, {"transaction_sha256", "context_sha256", "event_sha256", "sequence", "redacted"}, message)
            observed(trace["transaction_sha256"] == tx and trace["context_sha256"] == context
                    and trace["redacted"] is True and digest(trace["event_sha256"])
                    and type(trace["sequence"]) is int and trace["sequence"] > 0, message)
            final_needed = True
            with collect("before counts"):
                before = read_counts("before", tx, expected)
            if not failures and not missing:
                with collect("recovery"):
                    observed(browser.block_live() is True, "browser did not observe WebSocket unavailability")
                    pages = check_recovery(browser.recover(), trace, tx, context)
                check_serving(browser.read_serving(), request, config, staged)
        # Independent final proof follows browser cleanup even when recovery failed.
        if final_needed:
            with collect("final counts"):
                after = read_counts("final", tx, expected)
        if missing:
            print("Missing acceptance evidence:", ", ".join(missing), file=sys.stderr)
        if failures:
            print("Acceptance contradiction:", ", ".join(failures), file=sys.stderr)
        observed(not failures, "acceptance contradiction: " + ", ".join(failures))
        require(not missing, "missing acceptance evidence: " + ", ".join(missing))

        finished_ns = time_ns()
        require(started_ns <= finished_ns < deadline_ns, "staged smoke window expired")
        checks = dict.fromkeys(sorted(ACCEPTANCE_CHECKS), True)
        report = encoded({
            "schema_version": 1, "candidate_sha256": request.candidate_sha256, "source_commit": request.source_commit,
            "stage_receipt_sha256": request.stage_receipt_sha256, "request_sha256": attempt,
            "smoke_config_sha256": self.config_sha256, "context_sha256": context,
            "transaction_sha256": tx, "expected_outcome": config["expected_outcome"],
            "event_sha256": trace["event_sha256"], "evidence_source_sha256": config["evidence_source_sha256"],
            "pages": [{key: page[key] for key in ("after", "limit", "head", "coveredThrough")}
                      for page in pages],
            "counts": [{key: item[key] for key in ("receipt_sha256", "covered_through_ns", "claims", "sends")}
                       for item in (baseline, before, after)],
            "started_at": started_ns // SECOND, "finished_at": finished_ns // SECOND, "checks": checks,
        })
        report_sha256 = sha256(report).hexdigest()
        require(self.save_report(report_sha256, report) is True and time_ns() < deadline_ns,
                "staged smoke report not retained within the activation window")
        return {"status": "PASSED", "report_sha256": report_sha256, "checks": checks}


def acceptance_status(requested, runner, request, receipt):
    if not requested:
        return "NOT_RUN"
    if not isinstance(runner, FunctionalAcceptance):
        return "BLOCKED"
    try:
        return runner(request, receipt)["status"]
    except FAILURES:
        return "FAILED"
    except UNAVAILABLE:
        return "BLOCKED"
