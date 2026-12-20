"""Offline test-release predicates. No provider reader, trusted receipt issuer or writer."""
from dataclasses import dataclass
from hashlib import sha256
import re

from package_candidate import CONSOLE_FILES, LAMBDA_INPUTS
from verify_test_release import parse, require


@dataclass(frozen=True)
class RunnerSmokeRequest:
    repository: str
    run_id: str
    account: str
    region: str
    environment: str
    backend: str
    lineage: str
    serial: int
    source_commit: str
    candidate_sha256: str
    stage_receipt_sha256: str
    started_at: int


@dataclass(frozen=True)
class RunnerSmokeEvidence:
    request: RunnerSmokeRequest
    report_sha256: str
    checks: dict
    started_at: int
    finished_at: int


ACCEPTANCE_CHECKS = frozenset({
    "login", "purchase_outcome", "redacted_live_trace", "http_recovery_during_outage",
    "continuation", "same_authorized_context", "zero_additional_claims_and_sends",
})
SMOKE_CHECKS = frozenset({"served_assets", "configuration", "issuer", "authorized_read",
                          "anonymous_denied", "installed_digest"})
SMOKE_WINDOW_SECONDS = 600


def digest(value, length=64):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]+", value) and len(value) == length


def check_runner_cutover(request, *, stage_receipt, observed_payloads, smoke, now):
    """Verify staged bytes and smoke before success; product assets are already serving."""
    check_staged_payloads(request, stage_receipt, observed_payloads)
    check_smoke(request, smoke, RunnerSmokeEvidence)
    require(type(smoke.started_at) is int and type(smoke.finished_at) is int
            and request.started_at <= smoke.started_at <= smoke.finished_at <= now
            < request.started_at + SMOKE_WINDOW_SECONDS, "test smoke evidence stale or out of sequence")


def check_staged_payloads(binding, stage_receipt, observed_payloads):
    require(isinstance(stage_receipt, bytes)
            and sha256(stage_receipt).hexdigest() == binding.stage_receipt_sha256,
            "staging receipt differs from the authorized binding")
    expected = parse(stage_receipt)
    require(isinstance(expected, dict) and expected.keys() == {"release_sha256", "lambda_inputs", "staged_console"}
            and expected["release_sha256"] == binding.candidate_sha256
            and isinstance(expected["lambda_inputs"], dict) and expected["lambda_inputs"].keys() == LAMBDA_INPUTS.keys()
            and isinstance(expected["staged_console"], dict) and expected["staged_console"].keys() == CONSOLE_FILES
            and expected == observed_payloads,
            "incomplete or mismatched deployed payload readback")
    prefix = f"releases/test/{binding.candidate_sha256}/"
    for suffix, location in [
        *(("lambda.zip", value) for value in expected["lambda_inputs"].values()),
        *expected["staged_console"].items(),
    ]:
        require(isinstance(location, dict) and location.keys() == {"bucket", "key", "version", "sha256_b64"}
                and all(isinstance(value, str) for value in location.values())
                and location["bucket"] and location["version"] not in ("", "null")
                and location["key"] == prefix + suffix
                and re.fullmatch(r"[A-Za-z0-9+/]{42}[AEIMQUYcgkosw048]=", location["sha256_b64"]),
                "payload readback lacks an immutable staged location")


def check_smoke(request, smoke, evidence_type):
    require(isinstance(smoke, evidence_type) and smoke.request == request and digest(smoke.report_sha256)
            and isinstance(smoke.checks, dict) and smoke.checks.keys() == SMOKE_CHECKS
            and all(value is True for value in smoke.checks.values()), "test smoke evidence incomplete")
