# WI-ACQ-DELIVERY — Terraform state encryption decision

Owner: Fernando Paz, 2026-12-12 (America/Bogota). Decision: "si, mantengamos todo simple" in direct response to standardizing Terraform state on SSE-S3. Scope: local code, infrastructure and operating contract. Not authorization to apply, change hosted settings, migrate data, retire keys, publish, or deploy.

This technical delta supersedes **only** the dedicated KMS key requirement for Terraform state in [N-02 §8.2](../WI-ACQ-OBS-001/design/contract-deltas/n02-origin-verification-20261123/contract-delta.md) (SHA-256 159599755766d54942c5ae7a95bef35a7d611b7dff4e2a66b9dc83ef9fa0f3ad) and the corresponding access design. The historical review is not approval of the successor. No change to application behavior, payment requirements or unrelated encryption. See [delivery record](delivery-status.md). WI-ACQ-OBS-001 (engineering:WorkItem) — engineering:hasSpecification → FER-3 (engineering:Specification), Linear P-FER-1 document 14ddd98f-feed-4fa1-bc68-e62d6d0b8b69 revision 2026-12-10T21:08:14.914Z, trace only.

## Acceptance and safety

- Use one mode: S3-managed AES256 for state and associated lock and release marker writes; no state key ARN input, selector, new KMS key or KMS dependency for normal new backend access. Retain explicit encryption, TLS, private access, approved principals, versioning, native locking, approved account/backend checks, state identity and secret handling. Enforce encryption on writes. Do not use a KMS fallback or expose state or plan content.
- Keep the design tradeoff explicit: S3 authorization now controls reads without a separate customer-managed key permission. Keep all other N-02 safeguards. Preserve reviewed test-only routing and release approvals.
- Do not assume the deployed mode. Before rollout verify actual bucket configuration, current state and historical versions, locks and writers, access policies and recovery. Stop on mismatches. Never implicitly destroy, schedule deletion of, or remove required access to existing keys; preserve recovery of historical versions. Any migration or change to live access requires a separate reviewed plan and owner authorization.
- Require offline positive and negative tests for encryption and regression of both pipelines, and independent QA and Security on the exact candidate. No hosted readiness or acceptance is implied.

