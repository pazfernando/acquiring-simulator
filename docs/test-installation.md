# Operation A · TEST installation

**Fresh installation is blocked.** Independent evidence supply, foundation creation authority, enrollment and the capacity decision below remain unresolved. Native service-account import and token issuance remain unverified on the pinned image.

## Foundation and first PLAN

Use only [Deploy Product](aws-operation-a.md#manual-test-terraform) on protected main. The workflow derives the target from the account, workflow role, backend bucket/key, Ohio, base domain and zone. The route captures fingerprints outside the Environment; the protected jobs compare them against effective settings before federation and execution. Fingerprints are internal, never operator inputs. Only Ohio may be shared. The legacy foundation commands are retired. No local AWS login, second role, private input, manual setup or additional setting applies.

The workflow checks supply pins, assumes the existing OIDC role, verifies the caller and discovers backend location and the Ohio ARM64 layer. It discovers all four current key versions and customer KMS references and checks the corresponding public registration. It derives the realm import without an administrative comparison. Before ZIP staging it checks backend controls and history, network and DNS inputs, pinned metadata and the [Linux amd64 mirror](../infra/terraform/test-diagnostic/supply.json). Publication requires verified private versioned SSE-S3 release storage separate from state, recovery and console buckets. PLAN may lock and conditionally stage a missing verified ZIP. It never creates foundation resources, mirrors images, generates or decrypts keys, seeds grants or issues evidence.

Neither TEST nor production uses an SSM custody record. The [owner decision and residual risks](ai-sdlc/work-items/WI-ACQ-DELIVERY/adr-no-custody-record-20261217.md) explain what discovery cannot prove. No known excluded bucket does not mean complete history. Keep [private saved-plan controls](aws-operation-a.md#private-review-and-apply) and independent enrollment.

### Reading a refusal

The five initial GetParameter labels in order are `registration` (public record), then `svc-console`, `svc-acl`, `evidence-issuer`, `evidence-network` (version-pinned SecureString metadata only). Discovery of current versions is a separate DescribeParameters check. `enrollment` is release-only. All reads are without decryption.

- **not found / version absent:** check the approved target, record generation and pinned references with the evidence owner. Never create a replacement on lookup failure.
- **access denied:** verify intended read scope with the owner. Do not expand grants or switch identities.
- **unknown:** the request failed without a reliable classification, timed out or returned competing signals. Do not infer absence.
- **malformed response:** the read returned success but the response could not be validated.

For registration, **Initial discovery** blocks staging and Terraform on failure. **Revalidation** can stop completion after a verified ZIP was staged; that version can remain. Stop and reconcile through the protected path. Do not post raw diagnostics or rerun to bypass the failure. A historical operation-only error does not identify the failed record or cause.

An empty exact-name metadata inventory identifies the affected key, not permission to create one. For unverified storage, layer, mirror, key or task reads, the workflow names the prerequisite to reconcile through protected discovery. Read failure does not establish absence. A console create requires one exact `GetBucketLocation` / `NoSuchBucket` service response, status 254 and empty stdout, including on saved-plan consumption. Denial, extra text or competing results block the operation.

## Protected installation

**Fresh installation requires a running Keycloak task before release.** Terraform orders service creation after the HTTPS forwarding rules, Aurora writer and execution role policies. That order does not establish task health or realm readiness. The private custodian needs the running task to initialize the conditional grants and record current enrollment before release discovery. The TEST workflow proceeds to release without producing this evidence. A fresh installation remains blocked until that sequence is supported; do not race the workflow with a manual initialization.

The isolated root reconstructs `acq-test` from the fixed template, derived hosts and validated public keys. The task writes the public realm to its import directory and starts with `--import-realm`. No login credential is present. Existing realm drift must not be repaired by import. Keep administration private and `bootstrap_admin_secret_arn` null. Presenter credential setup can follow technical deployment.

The pinned 26.8.3 template uses authorization code with S256 PKCE for the sole presenter and confidential client credentials with `private_key_jwt` for the two services. Device, CIBA, token exchange and service refresh grants must be absent or disabled. Client access-token lifetimes must inherit or match the realm's 300 seconds.

For a fresh realm, [the template](../scripts/test_realm.py) assigns distinct user IDs and links each user by `serviceAccountClientId` to `svc-console` or `svc-acl`. The same IDs bind the grants and runtime subjects. A client ID, username or client assertion subject cannot replace the access-token `sub`. Under the [TEST Keycloak decision](ai-sdlc/work-items/WI-ACQ-OBS-001/adr-test-keycloak-20261217.md), installation does not inspect the live realm. An existing realm is not migrated; mismatched tokens are denied.

Independent enrollment must cover the profile, caller, three grants and two scoped evidence keys. Initial creation must be conditional and atomic; renewal must verify exact rows with strong reads, never restore revoked grants. Release checks the running task ARN, expected import and evidence digest, exact subjects, target, expiry and all four key versions. No authorized producer is wired into this workflow.

The private custodian must obtain independent, current **effective invocation** evidence for this target, including same-account identity policies, role assumption and all unrelated principals. Retain the evidence privately. The private enrollment record must carry `invocation_review` in `/enrollment`, never as a workflow setting. Its exact fields are `target_sha256` (canonical target digest), `evidence_sha256` (independent report digest), `valid_until` (Unix seconds within one hour), `only_allowed` (map keyed by the full `network:test` and `issuer:test` function ARNs, values `role` and `source` containing respectively the exact caller role ARN and unqualified caller function ARN), and `denied` (ordered list `other_principals`, `missing_or_wrong_source`, `other_aliases`, `versions`, `unqualified`). Only processor → network and network → issuer qualify. Never generate the review from intended HCL. If effective access cannot be established, stop. No release invocation rights.

Release rereads the same enrollment version and checks private resource policies on function, TEST alias and selected numeric version before reuse, after installation and before recording success. Only a recognized absent-policy service response with target existence confirmed qualifies; any grant, denial or ambiguity stops the release. Immediately before each private code or alias write, including after version waits and receipt refresh, release rereads enrollment and checks its target, generation, contents, expiry and invocation review. A refusal can leave a published version or earlier installation effects; preserve attempt evidence for reconciliation. A resource-policy check cannot establish identity-policy isolation. Freeze effective permissions through installation and invalidate evidence on change. Private record custody, effective IAM and actual CLI absence encoding remain unverified.

## Critical event capacity

**Decision for Fernando via Coordinator:** O8's 5/8 examples for `CriticalCapacity` are unapproved.

Select explicit TEST `critical_max` and `critical_slots` or approve deriving them from a reviewed worst-case transition count and reservation rule. Require slots ≥ maximum and protect remaining outcome and late-evidence headroom before send. Count claim and possible send, then the mutually exclusive terminal paths, including prior uncertainty and subsequent valid late evidence; exclude inert replays and task notifications. Check repeated generations sharing a transaction partition before choosing bounds. `EventTableKeys.capacityPartition` scopes the counter to environment/acquirer/merchant/transaction; on-demand billing supplies no such count. Neither numeric validation nor local fixture values constitute authorization. Leave installation blocked until decided.

## Signed purchase and verification

The product writer publishes issuer, network, processor and ACL in that order from one verified ZIP. Only the REST pair receive API grants. Processor invokes `network:test`; network invokes `issuer:test`. The issuer schedules a new synthetic UTC tick, signs a correlated approval or deliberate decline and retains its own truth. Silence supplies no 0110. The network verifies issuer proof before countersigning delivery. Processor checks both signatures, original instruction and response using existing receipt gateways. Availability, relay delivery, processor arrival and the dispatch-based 30-second default are distinct. No automatic resend or public late route.

Technical smoke checks four aliases and the console, not a purchase. [Independent acceptance](ai-sdlc/work-items/WI-ACQ-DELIVERY/staged-smoke-contract.md) requires presenter login, actual synthetic purchase, redacted live trace, authorized HTTP recovery and independent no-resend evidence for that candidate.

For an ambiguous response, preserve the original reference. The ACL checks a stable journal row and the processor's durable `test / ISSUER-SIM / original authorization ID` receipt, including instruction digest, transaction, acquirer, state and committed version. The header pointer verifies transport only. A missing or inconsistent receipt cannot authorize disclosure of a confirmed result. Never infer a decline or resend from an outage. Browser history remains observational only.
