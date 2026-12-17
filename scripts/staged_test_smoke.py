"""Portable smoke adapter over trusted browser and read-only evidence ports."""
from base64 import b64encode
from dataclasses import asdict
from hashlib import sha256
import json
import re
from time import time_ns

from cutover_test_release import (
    RunnerSmokeEvidence, RunnerSmokeRequest, SMOKE_CHECKS, SMOKE_WINDOW_SECONDS,
    check_staged_payloads, digest,
)
from verify_test_release import parse, require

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
    fields(config, pins | {"schema_version", "preview_origin", "serving_origin", "expected_outcome",
                          "expected_claims", "expected_sends"}, "invalid staged smoke configuration fields")
    require(type(config["schema_version"]) is int and config["schema_version"] == 1
            and all(digest(config[key]) for key in pins), "invalid staged smoke configuration pins")
    for key in ("preview_origin", "serving_origin"):
        require(isinstance(config[key], str)
                and re.fullmatch(r"https://[a-z0-9-]+(?:\.[a-z0-9-]+)+", config[key]),
                "invalid staged smoke origin")
    require(config["preview_origin"] != config["serving_origin"], "preview uses serving origin")
    require(isinstance(config["expected_outcome"], str) and config["expected_outcome"] in OUTCOMES
            and all(type(config[key]) is int and config[key] in (0, 1)
                    for key in ("expected_claims", "expected_sends"))
            and config["expected_sends"] <= config["expected_claims"],
            "invalid staged smoke fixture expectations")
    return config


def check_preview(readback, request, config, staged):
    message = "preview bytes or environment differ from the staged candidate"
    fields(readback, {"url", "candidate_sha256", "environment", "account", "region", "assets", "config"}, message)
    expected_url = f'{config["preview_origin"]}/releases/test/{request.candidate_sha256}/'
    require(readback["url"] == expected_url and readback["candidate_sha256"] == request.candidate_sha256
            and readback["environment"] == "test" and readback["account"] == request.account
            and readback["region"] == request.region, message)
    require(isinstance(readback["config"], bytes)
            and sha256(readback["config"]).hexdigest() == config["browser_config_sha256"], message)
    runtime = parse(readback["config"])
    require(isinstance(runtime, dict) and runtime.get("mode") == "oidc" and runtime.get("pkce") is True
            and runtime.get("environment") == "test" and runtime.get("liveTraceImplemented") is True
            and runtime.get("history") == {"mode": "http-only", "serverReadImplemented": True}
            and runtime.get("redirectUri") == config["preview_origin"] + "/auth/callback",
            "preview lacks staged OIDC PKCE, live trace or authorized HTTP history")
    assets = staged["staged_console"]
    fields(readback["assets"], assets.keys(), message)
    for name, body in readback["assets"].items():
        require(isinstance(body, bytes)
                and b64encode(sha256(body).digest()).decode("ascii") == assets[name]["sha256_b64"], message)


def check_counts(observation, config, attempt, tx, minimum_ns, *, expected):
    message = "authoritative claim/send evidence missing, stale or mismatched"
    fields(observation, {"source_sha256", "receipt_sha256", "attempt_sha256", "transaction_sha256",
                         "context_sha256", "covered_through_ns", "claims", "sends"}, message)
    require(observation["source_sha256"] == config["evidence_source_sha256"]
            and observation["attempt_sha256"] == attempt and observation["transaction_sha256"] == tx
            and observation["context_sha256"] == config["context_sha256"]
            and digest(observation["receipt_sha256"])
            and type(observation["covered_through_ns"]) is int
            and minimum_ns <= observation["covered_through_ns"] <= time_ns()
            and all(type(observation[key]) is int for key in ("claims", "sends"))
            and (observation["claims"], observation["sends"]) == expected, message)


def check_recovery(recovery, trace, tx, context):
    message = "same persisted HTTP history was not recovered throughout the outage"
    fields(recovery, {"websocket_blocked_throughout", "initial", "next"}, message)
    require(recovery["websocket_blocked_throughout"] is True, message)
    first, second = recovery["initial"], recovery["next"]
    for page in (first, second):
        fields(page, {"source", "transaction_sha256", "context_sha256", "head", "after", "limit",
                      "coveredThrough", "events"}, message)
        require(page["source"] == "authorized_persisted_http" and page["transaction_sha256"] == tx
                and page["context_sha256"] == context
                and all(type(page[k]) is int for k in ("head", "after", "limit", "coveredThrough"))
                and isinstance(page["events"], list) and 0 < len(page["events"]) <= page["limit"] <= 100
                and 0 <= page["after"] < page["coveredThrough"] <= page["head"] <= 999999999999
                and page["coveredThrough"] == page["after"] + len(page["events"]), message)
    events = []
    for sequence, event in enumerate(first["events"] + second["events"], start=1):
        fields(event, {"sequence", "event_sha256"}, message)
        require(type(event["sequence"]) is int and event["sequence"] == sequence
                and digest(event["event_sha256"]), message)
        events.append(event["event_sha256"])
    require(first["after"] == 0 and first["coveredThrough"] < first["head"]
            and second["after"] == first["coveredThrough"] and second["head"] >= first["head"]
            and len(events) == len(set(events))
            and trace["sequence"] <= len(events) and events[trace["sequence"] - 1] == trace["event_sha256"], message)


class StagedSmokeRunner:
    """In-process RunnerSmokeRequest adapter; no hosted transport or credentials."""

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
        preview_url = f'{config["preview_origin"]}/releases/test/{request.candidate_sha256}/'
        expected = (config["expected_claims"], config["expected_sends"])

        def read_counts(tx, expected_counts):
            minimum_ns = time_ns()
            require(minimum_ns < deadline_ns, "staged smoke window expired")
            # The reader must wait for authoritative coverage through minimum_ns, without writing.
            snapshot = self.read_counts(request, attempt, tx, minimum_ns, deadline_ns)
            check_counts(snapshot, config, attempt, tx, minimum_ns, expected=expected_counts)
            return snapshot

        with self.open_browser(preview_url, deadline_ns) as browser:
            check_preview(browser.read_preview(), request, config, staged)
            require(browser.login() == {"mode": "oidc_pkce", "context_sha256": context},
                    "staged browser did not authenticate the approved synthetic context")
            baseline = read_counts(None, (0, 0))
            require(time_ns() < deadline_ns, "staged smoke window expired before purchase")
            # Only this step may submit a purchase. No replay, even on failure.
            purchase = browser.purchase_once(config["fixture_sha256"], attempt)
            fields(purchase, {"transaction_sha256", "attempt_sha256", "outcome", "context_sha256"},
                   "missing staged browser purchase observations")
            tx = purchase["transaction_sha256"]
            require(digest(tx) and purchase["attempt_sha256"] == attempt
                    and purchase["outcome"] == config["expected_outcome"]
                    and purchase["context_sha256"] == context, "staged browser purchase differs from fixture")
            trace = browser.observe_live()
            message = "redacted live trace does not match the staged purchase"
            fields(trace, {"transaction_sha256", "context_sha256", "event_sha256", "sequence", "redacted"}, message)
            require(trace["transaction_sha256"] == tx and trace["context_sha256"] == context
                    and trace["redacted"] is True and digest(trace["event_sha256"])
                    and type(trace["sequence"]) is int and trace["sequence"] > 0, message)
            before = read_counts(tx, expected)
            require(browser.block_live() is True, "browser did not observe WebSocket unavailability")
            recovery = browser.recover()
            check_recovery(recovery, trace, tx, context)
        after = read_counts(tx, expected)
        require(baseline["covered_through_ns"] <= before["covered_through_ns"] <= after["covered_through_ns"]
                and len({item["receipt_sha256"] for item in (baseline, before, after)}) == 3,
                "claim/send receipts were reused or out of sequence")

        finished_ns = time_ns()
        require(started_ns <= finished_ns < deadline_ns, "staged smoke window expired")
        checks = dict.fromkeys(sorted(SMOKE_CHECKS), True)
        report = encoded({
            "schema_version": 1, "candidate_sha256": request.candidate_sha256,
            "stage_receipt_sha256": request.stage_receipt_sha256, "request_sha256": attempt,
            "smoke_config_sha256": self.config_sha256, "context_sha256": context,
            "transaction_sha256": tx, "expected_outcome": config["expected_outcome"],
            "event_sha256": trace["event_sha256"], "evidence_source_sha256": config["evidence_source_sha256"],
            "pages": [{key: recovery[step][key] for key in ("after", "limit", "head", "coveredThrough")}
                      for step in ("initial", "next")],
            "counts": [{key: item[key] for key in ("receipt_sha256", "covered_through_ns", "claims", "sends")}
                       for item in (baseline, before, after)],
            "started_at": started_ns // SECOND, "finished_at": finished_ns // SECOND, "checks": checks,
        })
        report_sha256 = sha256(report).hexdigest()
        require(self.save_report(report_sha256, report) is True and time_ns() < deadline_ns,
                "staged smoke report not retained within the activation window")
        return RunnerSmokeEvidence(request, report_sha256, checks, started_ns // SECOND, finished_ns // SECOND)
