# ADR — Remove the SSM custody record from delivery

> **Historical TEST setup clauses superseded, 18 December 2026.** For hosted Operation A use the [first-install decision](../WI-ACQ-DELIVERY/adr-test-first-install-20261218.md) for access, storage and approval sequencing. Earlier conflicting prerequisites are not installation steps.

**Owner decision, 2026-12-17 · Fernando Paz · WI-ACQ-DELIVERY AC-01/04/05/08.**
The owner agreed to remove the record dependency in both TEST and production.
This supersedes only the record requirement in the [TEST access decision](../WI-ACQ-OBS-001/adr-test-operation-a-access-20261217.md)
and [saved-plan decision](../WI-ACQ-OBS-001/adr-test-demo-saved-plans-20261213.md).
It grants no execution or promotion authority.

## Decision

Neither route reads or writes a custody parameter. No replacement assertion,
setting, role or manual step is required. TEST keeps seven settings. Bind the
actual caller and target, backend location, supply pins, layer digest, key and
KMS references and protected realm inputs. Rediscover
after planning and compare across approval and the separate release session.
Check deployed invocation policies and the release receipt independently.

Reject known bucket collisions and conflicting observations. In isolated TEST,
`legacy_state_bucket_names` carries known exclusions only. An empty set means
none known, even on first use. It cannot certify an empty history. This narrow
interpretation supersedes older inventory wording for that route only.
Keep the shared Terraform identity preconditions and production restrictions.

## Saved bytes and operating limits

Follow the [private review procedure](../../../aws-operation-a.md#private-review-and-apply).
Standalone PLAN remains inspection-only with native locking and conditional
ZIP staging. Keep private scratch, owner, location, encryption, public-access,
release versioning, complete scoped listings, state identity, lock, attempt and
incident checks. Failed or ambiguous reads are not absence. For stored TEST
plans, enforce exclusive prefix observations and lifecycle coverage. Current-only
expiry requires a successful unconfigured versioning read and no contradictory
versions or markers. A null version alone is insufficient.

Changed APPLY consumes only the independently approved, unexpired bytes bound
to run, revision, candidate, inputs, dependencies, target, state, object identity
and digest. Never regenerate. Preserve conditional writes, replay prevention,
exact removal, empty-history verification before apply, and recovery evidence.
Production has no record consumer. Its immutable candidate, TEST prerequisites,
human approval and unconfigured deployment stops remain; no TEST exception transfers.

## Residual risk

These reads cannot establish purged history, unique active-backend authority,
effective IAM or transport enforcement, recovery denial, scratch encryption,
exclusive permissions or absence of unseen removal barriers. State loss,
disclosure and retention of sensitive plans remain possible. Keep known adverse
evidence and stop on conflicts. [Fresh installation](../../../test-installation.md)
requires hosted validation of storage, effective IAM and presenter readiness.
