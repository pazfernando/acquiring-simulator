# ADR — Temporary saved Terraform plans for the test demo

> **Historical TEST setup clauses superseded, 18 December 2026.** For hosted Operation A use the [first-install decision](../WI-ACQ-DELIVERY/adr-test-first-install-20261218.md) for access, storage and approval sequencing. Earlier conflicting prerequisites are not installation steps.

**Accepted by Fernando Paz, 2026-12-13.** WI-ACQ-OBS-001 / WI-ACQ-DELIVERY,
Linear P-FER-1, FER-3 [specification](https://linear.app/pazfernando/document/wi-acq-obs-001-requirements-specification-565b3849d73a)
and [architecture decision](https://linear.app/pazfernando/document/wi-acq-obs-001-adr-operation-a-access-and-environment-319bdb81f571).
Approved snapshot SHA-256 `12a8786324936531ff0ebc991a0e4fab14b13d6a78b02308f9492dfff7ac1410`;
prior snapshot `caa150132b97b7cf76c01260fc9a29785c4bf3508a330427aabcdcc6bb90dffb`.

## Decision and rationale

Terraform can serialize prior-state origin verification material even for
unrelated changes. Prohibiting that copy prevents operators from applying
the exact update they reviewed. For the `test` demo only, supersede the
plan-file exclusion in [N-02 §8.3](design/contract-deltas/n02-origin-verification-20261123/contract-delta.md).
Accept the additional temporary copy under the same private, encrypted,
least-privilege protection as state. All other exclusions, fail-closed
origin-header validation, redaction, R25 and synthetic payment boundaries stand.

Use the same manual PLAN and independently approved APPLY for initial
creation and updates. Bind approval to the exact unexpired plan, candidate,
revision, inputs, dependencies, observed state and test target. Never
regenerate on APPLY. Replacements require fresh review and approval.
Without verified custody, at most an unsaved diagnostic is available.

## Consequences

Keep sensitive bytes out of Git, GitHub artifacts, logs and outputs, including
during private review. Remove temporary copies and stored versions after
use or expiry. Keep sanitized cleanup evidence, audit records and state.
Abandoned copies require verified lifecycle cleanup; a delete marker alone
does not establish removal. See the [operating procedure](../../../aws-operation-a.md#manual-test-terraform).

No new infrastructure, production exception, credential access, execution,
deployment or release is authorized. Independent QA, Security and delivery
verification remain required.
