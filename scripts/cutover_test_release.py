"""Offline test-release predicates. No provider reader, trusted receipt issuer or writer."""
from dataclasses import dataclass, replace
from hashlib import sha256
import re

from package_candidate import CONSOLE_FILES, LAMBDA_INPUTS
from verify_test_release import parse, require


@dataclass(frozen=True)
class ReleaseBinding:
    account: str
    region: str
    environment: str
    backend: str
    lineage: str
    serial: int
    generation: int
    source_commit: str
    candidate_sha256: str
    inventory_sha256: str
    stage_policy_sha256: str
    config_sha256: str
    stage_receipt_sha256: str


@dataclass(frozen=True)
class ApplyRequest:
    binding: ReleaseBinding
    writer: str
    plan_sha256: str
    summary_sha256: str
    plan_version: str
    expires_at: int


@dataclass(frozen=True)
class Approval:
    request: ApplyRequest
    reviewer: str
    approved: bool
    approved_at: int


@dataclass(frozen=True)
class SmokeEvidence:
    request: ApplyRequest
    report_sha256: str
    checks: dict


@dataclass(frozen=True)
class RunnerSmokeRequest:
    repository: str
    run_id: str
    reservation: str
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


def check_apply(request, approval, *, reviewers, writer, now, observed, protected_main,
                plan_bytes, plan_version, summary_bytes, lock_owner, drift_free, prior_attempt):
    """Compare trusted readbacks under the lock, after the existing saved-plan shape guard."""
    require(isinstance(request, ApplyRequest) and isinstance(approval, Approval), "missing request or approval")
    binding = request.binding
    require(isinstance(binding, ReleaseBinding) and binding.environment == "test"
            and binding.region == "us-east-2" and re.fullmatch(r"[0-9]{12}", binding.account)
            and binding.backend and binding.lineage and type(binding.serial) is int and binding.serial >= 0
            and type(binding.generation) is int and binding.generation >= 0,
            "invalid test target binding")
    require(digest(binding.source_commit, 40) and all(digest(value) for value in (
        binding.candidate_sha256, binding.inventory_sha256, binding.stage_policy_sha256,
        binding.config_sha256, binding.stage_receipt_sha256
    )), "missing immutable release identity")
    require(writer and lock_owner == writer == request.writer and prior_attempt is False and drift_free is True,
            "lock, drift or attempt status does not permit apply")
    require(binding == observed and binding.source_commit == protected_main, "stale test release or target")
    require(approval.request == request and approval.approved is True
            and approval.reviewer in reviewers and approval.reviewer != writer
            and type(now) is int and type(approval.approved_at) is int and type(request.expires_at) is int
            and 0 <= approval.approved_at <= now < request.expires_at,
            "missing, stale or mismatched independent approval")
    require(plan_version and plan_version != "null" and plan_version == request.plan_version
            and isinstance(plan_bytes, bytes) and plan_bytes
            and sha256(plan_bytes).hexdigest() == request.plan_sha256
            and isinstance(summary_bytes, bytes) and summary_bytes
            and sha256(summary_bytes).hexdigest() == request.summary_sha256,
            "saved plan, custody version or reviewed summary changed")


def check_cutover(request, *, writer, lock_owner, applied_request, apply_succeeded,
                  protected_main, observed, stage_receipt, observed_payloads, smoke):
    """Accept observed completion only; a partial or failed apply requires separate reconciliation."""
    require(isinstance(request, ApplyRequest) and request == applied_request and apply_succeeded is True
            and writer and writer == lock_owner == request.writer and request.binding.source_commit == protected_main,
            "apply did not complete for the current locked request")
    binding = request.binding
    require(isinstance(observed, ReleaseBinding) and type(observed.serial) is int
            and observed.serial >= binding.serial and type(observed.generation) is int
            and observed.generation == binding.generation,
            "target state or reconcile generation changed")
    # The lock covers the same generation until readback and smoke finish. Advance it on sealing.
    require(replace(observed, serial=binding.serial) == binding,
            "observed deployment differs from the authorized binding")
    check_staged_payloads(binding, stage_receipt, observed_payloads)
    check_smoke(request, smoke, SmokeEvidence)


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
