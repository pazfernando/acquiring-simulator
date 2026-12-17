# ADR — Keycloak configuration for TEST Operation A

**Accepted by Fernando Paz, 2026-12-17.** Scope: WI-ACQ-DELIVERY, TEST Operation A only.

## Context and decision

The WI-ACQ-DELIVERY v7 status addendum asked whether to automate a private comparison of the running Keycloak configuration using an independently controlled read-only identity and a task-bound channel. Fernando rejected that check and directed that it be removed from operational guidance.

Do not perform the comparison. No substitute check, job, identity, attestation or manual prerequisite applies. This closes and supersedes the v7 question, including identity availability. It supersedes the post-creation registration language in the [TEST access decision](adr-test-operation-a-access-20261217.md) and earlier TEST guidance **only** insofar as it calls for that comparison.

## Rationale and consequences

The single-presenter demo uses native `acq-test` realm import. A separate administrative path would add access and coordination solely to compare configuration. The installation therefore provides no independent confirmation that the live realm matches the template.

Keep real presenter and service identities, HTTPS, PKCE, separate `private_key_jwt` clients, runtime JWT validation, current mandates and context isolation. Retain least privilege, independent Lambda invocation IAM review, key and release integrity checks, technical smoke and separate same-candidate functional acceptance. The critical event reservation decision remains open. This decision does not authorize installation or change any other environment.

## Implementation gap in v7

Both `initialize` and `readback` in [private_test_install.py](../../../../scripts/private_test_install.py) call `register(admin(options["admin_token"]), document, False)` via the loopback Admin API. `register` compares configuration and returns the generated `svc-console` and `svc-acl` subject UUIDs. `bind_rows` needs those subjects for caller and grant records. Only then does the script write the expiring `/enrollment` record. Its `registration_sha256` hashes the expected document and evidence keys, not the observed realm.

[installation.py](../../../../scripts/installation.py) requires that record during release discovery. [verify_test_release.py](../../../../scripts/verify_test_release.py) uses its subjects for `CONSOLE_SUBJECT` and `ACL_SUBJECT`; [deploy_product.py](../../../../scripts/deploy_product.py) rereads the same version for `private_authority` and checks `invocation_review`.

Implementation must decouple actual subject binding, conditional row writes and release inputs from the administrative comparison and token. Preserve the real distinct subjects, revocation protections, record freshness and independent IAM evidence. Skipping the call alone loses the subjects; fabricated IDs or evidence cannot fill the gap. This is a code change outstanding, not an operator action.
