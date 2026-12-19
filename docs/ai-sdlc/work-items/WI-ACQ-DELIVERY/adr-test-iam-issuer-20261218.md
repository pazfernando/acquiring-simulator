# TEST Operation A — IAM service calls and issuer-only proof

**Decision by Fernando Paz, 2026-12-18.** Demonstrate processing, authorization and traceability of one synthetic acquiring transaction. This records the owner's direction, not approval to provision, migrate or release. [FER-3](https://linear.app/pazfernando/document/wi-acq-obs-001-requirements-specification-565b3849d73a) at 2026-12-18T12:58:15.207Z (`979e2922169bf8ee81bf9d3010fa3da39d2d6349de10e5de07d619bee98eb990`) governs this delta. FER-2 and the selected functional guide v0.5.1 still govern payment behavior.

For hosted TEST only, this supersedes conflicting service identity, signing and installation clauses in [access](../WI-ACQ-OBS-001/adr-test-operation-a-access-20261217.md), [Keycloak](../WI-ACQ-OBS-001/adr-test-keycloak-20261217.md), [saved plans](../WI-ACQ-OBS-001/adr-test-demo-saved-plans-20261213.md) and [no custody](adr-no-custody-record-20261217.md). Other environments retain their contracts.

![Hosted synthetic purchase and evidence path](../../../architecture/operation-a-test.png)

[Editable diagram source](../../../architecture/operation-a-test.mmd)

## Authority

The presenter uses Keycloak `acq-test`, authorization code and S256 PKCE. HTTP `console.demo` and WSS `ws.observe` have separate audiences. Preserve HTTPS/WSS, origin verification and explicit access denials. [Session withdrawal alone](adr-test-presenter-expiry-20261219.md) need not invalidate issued tokens before their original expiry. WSS conveys observations only.

| Caller | Only permitted service hop | Independent check |
| --- | --- | --- |
| Console execution role | ACL `v1/POST/console/v1/authorizations` | Current C1 mandate, exact JSON and context |
| ACL execution role | Processor `v1/POST/internal/sim-iso87a/v1/authorizations` | Original binary 0100, profile and C2 binding |
| Processor execution role | `network:test` | Exact alias and processor function source |
| Network execution role | `issuer:test` | Exact alias and network function source |
| Release session | ACL `v1/GET/version` | No purchase permission |

Sign the final REST request with temporary credentials and SigV4. Require the expected Gateway context, role, route and account. Logical registry labels are not clients or credentials. A mandate reference locates current authority; it cannot confer it. Verify operation, request, generation and acquirer/merchant/terminal before acting. Review effective IAM including direct invocation, alternate integrations, URLs, delegation and role assumption. A forged event can resemble Gateway JSON.

## Evidence and consequences

Only the issuer signs canonical C4 bytes (1–4096 bytes, `RAW`, `ED25519_SHA_512`, 64-byte signature) with one Terraform-managed Ohio `ECC_NIST_EDWARDS25519` `SIGN_VERIFY` key. Use the immutable ARN and its UUID, never a carrier-selected key. The processor verifies locally with the checked public key. The restricted network forwards the original proof and 0110. There is no portable signature on delivery time. Keep issuer availability distinct from processor arrival and local delivery identity. This TEST transport does not relax generic DIRECT or RELAY.

Confirm only after exact instruction, response, P5/P6 and timing checks and atomic processor receipt, journal transition and critical event. Issuer truth and trace are not receipts. `PENDING` means in flight. After possible dispatch without valid confirmation, preserve the reference and `NOT_CONFIRMED`; never infer decline or resend. Admit valid internal late evidence once, keep prior uncertainty, quarantine contradictions and never regress confirmation.

## Installation and acceptance

Use seven settings, protected GitHub OIDC, a separate release session and independent approval of changed saved bytes. No service JWT clients, four-key registration, service extension, mTLS, administrative realm comparison, custody record or replacement manual setup. Stop on legacy ownership, key replacement, policy drift or missing evidence. Keep old verification material available for outstanding evidence; no automatic rotation or migration.

[Installation](../../../test-installation.md) follows the [first-install decision](adr-test-first-install-20261218.md) for direct presenter scope, IAM readback and separately reviewed ZIP storage. The [subsequent recording decision](../WI-ACQ-OBS-001/adr-test-event-recording-20261218.md) removes the event allocation prerequisite. Locked provider support and actual hosted behavior require separate verification. Technical smoke cannot purchase or accept. Use the [same-candidate browser contract](staged-smoke-contract.md).
