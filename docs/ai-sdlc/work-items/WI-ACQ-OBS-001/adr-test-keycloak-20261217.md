# ADR — Keycloak configuration for TEST Operation A

> **Historical TEST setup clauses superseded, 18 December 2026.** For hosted Operation A use the [first-install decision](../WI-ACQ-DELIVERY/adr-test-first-install-20261218.md) for access, storage and approval sequencing. Earlier conflicting prerequisites are not installation steps.

**Accepted by Fernando Paz, 2026-12-17.** Scope: WI-ACQ-DELIVERY, TEST Operation A only.

## Context and decision

The WI-ACQ-DELIVERY v7 status addendum asked whether to automate a private comparison of the running Keycloak configuration using an independently controlled read-only identity and a task-bound channel. Fernando rejected that check and directed that it be removed from operational guidance.

Do not perform the comparison. No substitute check, job, identity, attestation or manual prerequisite applies. This closes and supersedes the v7 question, including identity availability. It supersedes the post-creation registration language in the [TEST access decision](adr-test-operation-a-access-20261217.md) and earlier TEST guidance **only** insofar as it calls for that comparison.

## Rationale and consequences

The single-presenter demo uses native `acq-test` realm import. A separate administrative path would add access and coordination solely to compare configuration. The installation therefore provides no independent confirmation that the live realm matches the template.

Keep real presenter login, HTTPS, PKCE, separate HTTP and observation JWTs and exact server-side context isolation. The [IAM and issuer decision](../WI-ACQ-DELIVERY/adr-test-iam-issuer-20261218.md) identifies service callers by role. Verify the pinned running task again before release writes. Keep technical smoke and same-candidate functional acceptance separate. This decision does not authorize installation or change any other environment.
