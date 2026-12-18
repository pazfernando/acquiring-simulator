# Operation A · TEST installation

**Fresh installation is blocked.** Foundation creation, independent access evidence, enrollment and presenter readiness remain unresolved. See the [owner decision](ai-sdlc/work-items/WI-ACQ-DELIVERY/adr-test-iam-issuer-20261218.md). The locked AWS provider 6.74.0 and Ohio KMS behavior have not been validated for this key. Stop on incompatibility; no fallback key or algorithm.

## Foundation and first PLAN

Use only [Deploy Product](aws-operation-a.md#manual-test-terraform) on protected main. The workflow derives the target from the account, workflow role, backend bucket/key, Ohio, base domain and zone. The route captures fingerprints outside the Environment; the protected jobs compare them against effective settings before federation and execution. Fingerprints are internal, never operator inputs. Only Ohio may be shared. The legacy foundation commands are retired. No local AWS login, second role, private input, manual setup or additional setting applies.

The workflow checks supply pins, assumes the existing OIDC role, verifies the caller and discovers backend location. It derives the presenter-only import from the protected revision and domain. Before ZIP staging it checks backend controls and history, network and DNS inputs, pinned metadata and the [Linux amd64 mirror](../infra/terraform/test-diagnostic/supply.json). Publication requires verified private versioned SSE-S3 release storage separate from state, recovery and console buckets. PLAN may lock and conditionally stage a missing verified ZIP. It never creates foundation resources, mirrors images, generates or decrypts keys, seeds grants or issues evidence.

Neither TEST nor production uses an SSM custody record. The [owner decision and residual risks](ai-sdlc/work-items/WI-ACQ-DELIVERY/adr-no-custody-record-20261217.md) explain what discovery cannot prove. No known excluded bucket does not mean complete history. Keep [private saved-plan controls](aws-operation-a.md#private-review-and-apply) and independent enrollment.

### Reading a refusal

First PLAN needs no signing parameters, registration, service extension or pre-existing signing key. The release session reads only the independent `/enrollment` record without decryption. Its diagnostic categories are:

- **not found / version absent:** check the approved target, record generation and pinned references with the evidence owner. Never create a replacement on lookup failure.
- **access denied:** verify intended read scope with the owner. Do not expand grants or switch identities.
- **unknown:** the request failed without a reliable classification, timed out or returned competing signals. Do not infer absence.
- **malformed response:** the read returned success but the response could not be validated.

Failed storage, mirror, task, key or enrollment validation stops delivery. A staged version may remain; preserve evidence and reconcile through the protected path. Do not publish raw diagnostics or retry an uncertain effect. A console create requires one exact `GetBucketLocation` / `NoSuchBucket` service response, status 254 and empty stdout, including on saved-plan consumption. Denial, extra text or competing results block the operation.

## Protected installation

**Fresh installation requires a running Keycloak task before release.** Terraform orders service creation after the HTTPS forwarding rules, Aurora writer and execution role policies. That order does not establish task health or realm readiness. The private custodian needs the running task to initialize the conditional grants and record current enrollment before release discovery. The TEST workflow proceeds to release without producing this evidence. A fresh installation remains blocked until that sequence is supported; do not race the workflow with a manual initialization.

The isolated root reconstructs `acq-test` from the fixed template and derived hosts. The task writes the public realm to its import directory and starts with `--import-realm`. No login credential is present. Existing realm drift must not be repaired by import. Keep administration private and `bootstrap_admin_secret_arn` null. Presenter credential setup can follow technical deployment.

The [26.8.3 template](../scripts/test_realm.py) enables only the presenter public client, authorization code with S256 PKCE and separate HTTP and WSS grants. The realm token lifetime is 300 seconds. No service accounts, client assertions or administrative comparison. Confirm presenter readiness separately.

Initial enrollment must create the profile, caller and three grants conditionally in one transaction. On reuse require strong, exact reads; never restore a revoked row. The service subjects are the console-api and ACL IAM role ARNs, not the logical row labels. No authorized evidence producer is wired into this workflow.

Bind enrollment to target, current task, realm digest, subjects, expiry, managed issuer ARN and DER public-key SHA-256. Terraform creates the sole protected key. State and output agree on the ARN digest. The workflow checks enabled AWS_KMS origin, region, account, spec, usage, algorithm and SPKI before handoff and during release. The private `access_review` in [installation.py](../scripts/installation.py) must independently establish exact API routes, roles, key, signer, verifier and denial of alternate ingress, source, delegation, administration and signing bypasses. Include console ingress and all role and key grants. Invalidate on drift.

The private custodian must obtain independent, current **effective invocation** evidence for this target, including same-account identity policies, role assumption and all unrelated principals. Retain the evidence privately. The private enrollment record must carry `invocation_review` in `/enrollment`, never as a workflow setting. Its exact fields are `target_sha256` (canonical target digest), `evidence_sha256` (independent report digest), `valid_until` (Unix seconds within one hour), `only_allowed` (map keyed by the full `network:test` and `issuer:test` function ARNs, values `role` and `source` containing respectively the exact caller role ARN and unqualified caller function ARN), and `denied` (ordered list `other_principals`, `missing_or_wrong_source`, `other_aliases`, `versions`, `unqualified`). Only processor → network and network → issuer qualify. Never generate the review from intended HCL. If effective access cannot be established, stop. No release invocation rights.

Release rereads the same enrollment version and checks private resource policies on function, TEST alias and selected numeric version before reuse, after installation and before recording success. Only a recognized absent-policy service response with target existence confirmed qualifies; any grant, denial or ambiguity stops the release. Immediately before each private code or alias write, including after version waits and receipt refresh, release rereads enrollment and checks its target, generation, contents, expiry and invocation review. A refusal can leave a published version or earlier installation effects; preserve attempt evidence for reconciliation. A resource-policy check cannot establish identity-policy isolation. Freeze effective permissions through installation and invalidate evidence on change. Private record custody, effective IAM and actual CLI absence encoding remain unverified.

### Write-time checks and key continuity

Before each protected write, recheck the running pinned task, enrollment generation and both independently expiring reviews. Replacement or expiry stops the next write even after a successful version wait. Readback also requires `kms:GetKeyPolicy`, `kms:ListGrants` and `iam:GetRolePolicy` on the respective target resources. Absence of this access blocks release; these checks do not grant it. Reject any grant or change to the signing principals, algorithm or issuer source Deny. A new key is only for a fresh stack. Existing state must already identify that same managed key and source policy. Preserve prior verification material and reconcile any mismatch separately; never recreate a missing key automatically.

## Critical event recording

[TEST event recording](ai-sdlc/work-items/WI-ACQ-OBS-001/adr-test-event-recording-20261218.md) needs no allocation input at plan, enrollment, release or startup. Enrollment accepts exactly `target`, `subjects`, `issuer_key_arn`, `expires`, `realm_sha256`, `task`, `invocation_review`, `public_sha256` and `access_review`. Reject obsolete or extra enrollment fields and stop on environment drift. Reconcile separately before release; do not reuse a prior plan or migrate existing data. Required journal and event writes commit together. Notification loss alone never blocks a payment or causes a resend.

## Signed purchase and verification

The product writer publishes issuer, network, processor and ACL in that order from one verified ZIP. Only the REST pair receive API grants. Processor invokes `network:test`; network invokes `issuer:test`. The issuer schedules a new synthetic UTC tick, signs a correlated approval or deliberate decline and retains its own truth. Silence supplies no 0110. The network forwards unchanged issuer proof and response. The processor checks the issuer signature, original instruction and response before atomic admission. Issuer availability, local receipt time and the dispatch-based 30-second default are distinct. No signed relay time exists. No automatic resend or public late route.

Technical smoke checks four aliases and the console, not a purchase. [Independent acceptance](ai-sdlc/work-items/WI-ACQ-DELIVERY/staged-smoke-contract.md) requires presenter login, actual synthetic purchase, redacted live trace, authorized HTTP recovery and independent no-resend evidence for that candidate.

For an ambiguous response, preserve the original reference. The ACL checks a stable journal row and the processor's durable `test / ISSUER-SIM / original authorization ID` receipt, including instruction digest, transaction, acquirer, state and committed version. The header pointer verifies transport only. A missing or inconsistent receipt cannot authorize disclosure of a confirmed result. Never infer a decline or resend from an outage. Browser history remains observational only.
