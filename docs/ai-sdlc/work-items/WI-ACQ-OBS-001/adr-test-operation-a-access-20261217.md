# TEST Operation A access and delivery — 2026-12-17

> **Historical TEST setup clauses superseded, 18 December 2026.** For hosted Operation A use the [first-install decision](../WI-ACQ-DELIVERY/adr-test-first-install-20261218.md) for access, storage and approval sequencing. Earlier conflicting prerequisites are not installation steps.

Fernando Paz selected this direction in WI-ACQ-DELIVERY. This succeeds [access and environment §1](adr-operation-a-access-and-environment.md) **only for TEST**. Preserve other environments, historical reviews and [rev4](design/access-realization/design-rev4.md) scenarios except for certificate-based client identity and its prerequisites. Not a release, risk acceptance or migration approval.

## Identity at each boundary

Use server-authenticated HTTPS (WSS for notifications) and validate the exact issuer `https://auth.<BASE_DOMAIN>/realms/acq-test`. Never accept a client certificate, origin header or caller-supplied context as service authority. No TEST client certificates, truststores, rotations, extra trust switches or dependency even with live disabled. Future optional certificate authentication is separate backlog only.

| Caller → receiver | Authority, audience and limit |
|---|---|
| Presenter → Keycloak → CloudFront / console HTTP API | Existing authorization code + PKCE public login; one presenter. JWT for acq-test-console, console.demo, current fixed synthetic mandate. Preserve API origin verification and no direct bypass. |
| Presenter → API Gateway WebSocket | Separate observation token acq-test-observation, ws.observe, exact Origin, bounded lease. Recheck current authority and original expiry before delivery. No send or payment authority. |
| Console service / ACL → Keycloak token endpoint | Distinct svc-console / svc-acl private_key_jwt confidential clients. Validate registered signing key, client issuer and subject, token endpoint audience, signature, time and replay. Never send the assertion to a resource API. Keep keys private and distinct from evidence signing. |
| Console service → ACL REST custom domain | svc-console access token for acq-test-acl, console.dispatch; verified client and service subject plus current mandate for the exact request. |
| ACL → processor REST custom domain | svc-acl access token for acq-test-simulator, sim.iso87a.authorize. Only authorized bound ISO C2 request and context. |
| Processor → simulated network → simulated issuer; producers → private evidence admission | Unchanged restricted Lambda invocation per function, no public ingress or OAuth audience. Retain evidence signatures, idempotency and late-evidence limits. |
| Notifier → connections / event store | Unchanged IAM, one stage and authorized records only. |
| Protected GitHub TEST jobs → AWS | Scoped OIDC for STS, distinct release session. No payment mandate. |

Retain custom-domain routing, server certificates, disabled bypass endpoints and uncached authorization. At service boundaries verify access-token class, issuer, signature, allowed algorithms, time, audience, scope, client and subject independently of the request; bind that identity to current authority before any disclosure, admission or dispatch. Deny unavailable, ambiguous or revoked authority. [Keycloak session withdrawal alone](../WI-ACQ-DELIVERY/adr-test-presenter-expiry-20261219.md) does not require immediate invalidation of issued TEST credentials. No browser token forwarding as service identity. Removing the second credential increases exposure to bearer-token theft; retain short lifetimes, redaction, least privilege and independent Security review.

## Delivery and evidence

Preserve [saved-plan custody](adr-test-demo-saved-plans-20261213.md) and the [protected writer split](../../../aws-operation-a.md). Validate inputs before federation, actual bootstrap resources after federation, and new registration and permissions after creation before use. Technical smoke must authenticate a non-financial read with least privilege and prove anonymous denial and the served candidate. Never give automation the presenter's password or a purchasing role. An unsuccessful smoke fails deployment. Only separate same-candidate presenter acceptance demonstrates a purchase. Follow [ordinary pagination](adr-conventional-history-pagination-20261216.md); loss of live transport is not a new authorization attempt. Missing correlated admission/dispatch evidence blocks acceptance.

Stop on existing resources requiring replacement; assess migration separately. No renaming deployed resources, removal or import by this decision. Independent review, remote validation, external record adoption and human acceptance remain separate.
