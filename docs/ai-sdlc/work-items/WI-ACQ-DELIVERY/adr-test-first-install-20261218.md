# Hosted TEST Operation A — first installation and request scope

**Decision, 18 December 2026 · AC-01–08.** This supersedes conflicting hosted TEST setup, access and storage prerequisites in the [IAM and issuer decision](adr-test-iam-issuer-20261218.md), [Keycloak decision](../WI-ACQ-OBS-001/adr-test-keycloak-20261217.md), [saved plans](../WI-ACQ-OBS-001/adr-test-demo-saved-plans-20261213.md), [custody decision](adr-no-custody-record-20261217.md) and [event recording decision](../WI-ACQ-OBS-001/adr-test-event-recording-20261218.md). Those revisions are historical wherever they differ. Keep issuer-only evidence, mandatory atomic recording without event allocation, the external backend and the pinned Quay image.

![TEST request, authority and evidence flow](../../../architecture/operation-a-test.png)

[Editable diagram](../../../architecture/operation-a-test.mmd)

The authenticated presenter can use only the server's synthetic `test / A / ACQ-SIM-001 / MERCH-SIM-001 / TERM-SIM-001` context. Start with empty tables. Authenticate HTTP and observation tokens separately. On every request, page, lease and delivery check the applicable identity, scope, expiry and transaction ownership. `test-pos-a` generation 1 denotes that exact owner, not a credential. Do not reuse the owner for another identity or relabel existing history.

IAM identifies the permitted service hop. The console binds the exact purchase to a short-lived C1 assertion. Require the original binding at writes and dispatch, the original instruction for C2 and admitted issuer proof for confirmation. Keep duplicate handling, durable intent, one send, uncertainty and late recovery. A successful access check never establishes an issuer result.

One protected dispatch uses the existing seven settings. Verify conforming storage without adopting it. On confirmed fresh absence preview only the dedicated ZIP bucket and its controls. In APPLY, independently review those saved bytes, consume once, verify state and live storage, wait for versioning and automatically continue to full planning. Require a distinct review of changed full bytes. Only the terminal full job may release. No provisioning from standalone PLAN. Stop on drift, lost state, collision or uncertain effects.

[Installation](../../../test-installation.md) · [Review and recovery](../../../aws-operation-a.md#private-review-and-apply). The workflow cannot establish independent reviewer enforcement, effective account-wide access or hosted acceptance by itself.
