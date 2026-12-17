# Operation A: AWS implementation and local verification

This is a synthetic CP authorization slice, not an AWS deployment or a certified network integration. See [PROJECT.md](ai-sdlc/PROJECT.md), [PRODUCT_CONTEXT.md](ai-sdlc/PRODUCT_CONTEXT.md) and the [architecture update](ai-sdlc/work-items/WI-ACQ-AUTH-001/aws-architecture-update.md) for execution facts, source routing and the approved scope.

## Build and test

```sh
export JAVA_HOME="$HOME/.local/opt/jdk-25"
"$HOME/.local/opt/maven/bin/mvn" test package
```

`target/lambda/` contains top-level compiled classes/resources and dependencies in `lib/`, suitable for the SAM template's CodeUri. The Spring Boot executable jar remains a separate local harness; do not upload its nested layout as the Lambda artifact. Unit tests mock Lambda transport; integration tests use disposable DynamoDB Local and PostgreSQL containers plus local SQLite. No AWS account is contacted by those tests.

## Infrastructure (not applied)

`infra/template.yaml` defines HTTP API JWT validation, three Java 25 ARM64 Lambdas, two on-demand DynamoDB tables, scoped IAM, API throttling and seven-day log retention. JWT issuer/audience have no permissive defaults. Processor can invoke only Mastercard and cannot read issuer truth; Mastercard can invoke only Issuer. The account's operators must restrict direct function invocation because event requestContext is trusted only at the API Gateway/IAM boundary. Independent Security review remains required. The manual workflow below uses the separate [Terraform design](../infra/terraform/README.md).

<a id="first-test-provisioning"></a>

## Manual test Terraform

**Hosted release blocked.** `deploy-product.yml` is the only manual TEST entry. Select `target: test` and `operation: PLAN` (both defaults) for full inspection or `operation: APPLY` for the release route. Other selections fail before entering an Environment. `terraform.yml` is reusable only. Standalone PLAN permits [conditional staging of the verified Lambda ZIP](#first-zip-from-protected-ci) and native locking. The plan stays on the runner, is discarded and cannot be promoted. The [test demo ADR](ai-sdlc/work-items/WI-ACQ-OBS-001/adr-test-demo-saved-plans-20261213.md) covers private plan custody.

Both operations verify the unique first-attempt successful push CI run, artifact ID, manifest and bundle for current protected `main`. Both use the same isolated Test stack and planning inputs. The outer release and inner test writer use distinct concurrency groups. The planning and apply jobs each hold the `test` writer lock through any product steps.

Standalone PLAN ends at `inspected` for either validated exit. The following table applies only to `operation: APPLY`, which starts its own full plan:

| Full PLAN | APPLY | Product handoff |
| --- | --- | --- |
| Verified exit 0, complete, no changes | Skipped, no review or APPLY outputs | Current deployed resources only |
| Verified exit 2, allowed changes | Separate native approval, successful exact saved plan, matching review digest | Post-apply resources only |
| Anything else, including cancellation or missing evidence | Never retry or replan in APPLY | Blocked |

### Before dispatch

Dispatch `deploy-product` on protected, current `main`, first run attempt. GitHub Required reviewers on `test` alone governs human approval, including who may review a run they initiated. The scripts verify the caller, revision and active run, not the identities of the initiator or reviewers. With separate authorization, confirm actual required checks/review for `main` and the `test` Environment’s deployment restrictions. Confirm the existing role's scoped permissions and trust for the repository-issued immutable subject (`repo:pazfernando@819418/acquiring-simulator@1464183820:environment:test`, audience `sts.amazonaws.com`). Confirm cross-environment and out-of-band writer isolation. These are provider controls and readbacks; the YAML alone does not verify them.

Both operations use the exact `test` Environment's `AWS_ROLE_ARN` and `AWS_ACCOUNT_ID`. A role may have a custom path. The job compares each value with a fingerprint taken outside any Environment; an equal value, missing proof, invalid role or cross-account ARN stops the route. A repository-level production value can coexist when the bound test value is provably different. No `OIDC_SUBJECT` variable is consumed. Terraform leaves the existing deployment identity and GitHub OIDC provider outside test state.

### PLAN

Set `AWS_REGION=us-east-2` (Ohio) for workloads, the existing `TF_STATE_BUCKET` and a dedicated test `TF_STATE_KEY`. The workflow never provisions, imports or configures the backend bucket. Versioning is optional for this external TEST backend only. The workflow checks owner, region, SSE-S3, public access controls and available history. Only complete listings without state or contrary deployment evidence permit a new stack. Without versioning, lost state may be undetectable and unrecoverable. Stop and reconcile privately if loss is suspected.

#### Exact `test` Environment settings

These are the seven ordinary TEST settings. Both operations include networking, data, runtime IAM, DNS, certificates, API, console, WebSocket, Keycloak, both mTLS integrations and observability. No `us-east-2` extension version or Keycloak image digest has been verified offline. Do not reuse a regional layer ARN by changing its region.

Use a lowercase `BASE_DOMAIN` without a wildcard or trailing dot. The test workflow adds `api`, `console`, `auth`, `ws`, `acl` and `processor` as single labels. It derives `acq-sim-test-console-<account>-us-east-2` and uses `expiresAt` for connections. Existing state must identify the test journal in the bound account and region. The workflow discovers the external bucket location independently with the expected owner, then binds and rechecks that region for backend initialization, state, custody and terminal reads. An explicit null location means `us-east-1`; missing evidence blocks execution. Keep state keys outside `plans/test/` and `first-test/`. Never migrate state or change the external bucket.

| Required variables | Names |
| --- | --- |
| Identity and state (5) | `AWS_ACCOUNT_ID`, `AWS_ROLE_ARN`, `AWS_REGION`, `TF_STATE_BUCKET`, `TF_STATE_KEY` |
| Hosts and zone (2) | `BASE_DOMAIN`, `DNS_ZONE_ID` |

Discovery checks the exact public zone, host collisions and both existing Ohio subnet placements. One name, `*.BASE_DOMAIN`, needs two regional ACM identities: `us-east-1` for CloudFront and `us-east-2` for the five regional hosts. Each search follows listing pages and checks full certificate details, including missing or truncated SAN summaries. One suitable Amazon-issued wildcard SAN per region can be reused even with a different primary name. A managed certificate must retain its ARN, wildcard primary name and validation proof. Ambiguity or incomplete evidence stops the run.

Only absence permits requesting a certificate in that region. When reusing one certificate, discovery binds its successful wildcard challenge (name, type and target) to the review even if DNS is missing. Missing, ambiguous or changed evidence stops the run. During approved APPLY, Terraform checks the wildcard, CNAME type, exact zone, ACM target and regional name/value agreement before creating one missing validation record with overwrite disabled. An external CNAME already verified against ACM stays read-only and must match the new challenge exactly. Both regional attachments wait for their respective certificates to be issued.

Both plans and the saved-plan readback reject drift, deletion, replacement, imports, moves, incomplete inventory, deferred actions and inconsistent detailed exits. The runner compares both resource views with the isolated Test declarations and expected instances, including seven interface endpoints plus S3, the issuer WAF association, both mTLS modules and the alarms. It checks all 18 root outputs and 44 check groups. Each group and enabled instance must appear exactly once and pass except for the narrow timing case below. Empty groups must pass. Data sources already resolved at plan time need no pending read.

The job log and Step Summary group counts by component, type and action, including unchanged resources, pending reads and outputs. A null output can count as a no-op even on creation. Output-only changes require review. **PENDING ACM — checked during APPLY** lists the validation record or external-match instances waiting solely for a new regional certificate’s computed challenge in the reviewed root. This is neither verification nor a release result. Standalone PLAN provides no handoff. APPLY requires native approval of the exact private plan after its summary and repeats classification on readback without replanning. Other unknowns, including origin and ACL checks, block the run (**INCOMPLETE** counts are provisional). If challenges disagree, a record races creation, issuance fails or APPLY is interrupted or partial, stop without release. Reconcile ACM, DNS, state and private attempt evidence before fresh review. Never blindly retry, clean up, overwrite or import.

**Full stack blocked.** Manual certificate and AZ overrides are refused. Both writers use the same regional discovery rules. The validated auth host determines `https://auth.<BASE_DOMAIN>/realms/acq-test`. The stack and enrollment check share four audiences (`acq-test-console`, `acq-test-observation`, `acq-test-acl`, `acq-test-simulator`) and the demo subject `acq-test-console-demo`. These expected values prove neither registration nor a mandate. LIVE defaults off; service authentication is still required. Each history GET checks the ordinary HTTP login and current mandate before and after reading.

Resolve missing evidence in the protected revision, not through additional workflow inputs. Verify issuer and claim registration for the bound account and region, distinct service subjects, validity beyond the 20-minute window, the adopted Keycloak image digest and the exact Ohio Arm64 extension publisher and version. Confirm the ACL assertion key, pinned SecureString version and KMS binding, plus both mTLS truststore locations, versions, checksums and renewal arrangements. Existing metadata checks compare the parameter ARN, type and version without decryption and the current truststore versions and checksums. They cannot select a trusted key, image, layer or trust generation, or attest backend access and history.

Read `/console/v1/transactions/{id}/events?after=0&limit=50` through the console API. Only `after` (default 0, 1–12 digits) and `limit` (default 50, 1–100) are supported. Each GET observes its own head. Advance to `coveredThrough` only on contiguous progress with more to read. Stop on gaps or stalls. A page does not establish earlier coverage or a payment result. WebSocket connectivity is independent.

No pagination key or read-pass grant is provisioned. Both Test operations stop before ZIP staging and initialization on legacy cursor state. Prior state and both plan sides are checked again during plan review and saved readback. Leave resources and rows intact for separately authorized private reconciliation. Never print state or bypass the controlled path.

Standalone PLAN, full PLAN, APPLY and the product handoff require the effective `AWS_REGION` to be `us-east-2` (Ohio). The same value may be set outside the `test` Environment. The other six settings must differ from nonempty outside values. The workflow checks these bindings before OIDC and again at execution. Retired settings, including host overrides and cursor secrets, are neither read nor fingerprinted. Freeze settings through review and execution; independently verify actual Environment enrollment, permissions and external dependencies. No settings discovery permission is assumed.

Use `TF_STATE_KEY` matching `(?:[A-Za-z0-9_-]+/)*test/(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_.-]+\.tfstate` in full (maximum 1024 bytes including `.test-release`).

Choose the existing `test` Environment in `target`. The route rejects every other value before either Environment job. Both operations validate inputs before requesting AWS identity. Missing historical exclusions or conflicting bindings stop the run. Terraform takes its native lock in every mode. Standalone PLAN and verified unchanged plans skip the apply job and its second review.

#### First ZIP from protected CI

CI builds the bundle without AWS access. Under the shared writer lock, the protected `test` planning job for either operation verifies the dispatch, backend, trust metadata and current protected-main CI candidate before Terraform initialization. It reuses an identical ZIP or, only with empty history, attempts one conditional create. A conflict, failed write or inconsistent readback stops planning. The ZIP can remain even if planning later fails. Standalone PLAN never saves a remote plan, installs code, applies changes or hands off a release. The approved apply job and product consumer only read the ZIP; a missing version stops them.

The dedicated `acq-sim-test-releases-<account>-us-east-2` bucket must already be private, versioned, SSE-S3 and separate from the state, recovery, console and truststore buckets. An unversioned or suspended release bucket is incompatible even when the external state bucket is unversioned. Missing storage or historical exclusions stop publication. Only `releases/test/<manifest SHA-256>/lambda.zip` is conditionally created. Reuse requires one current version, no deletion history and exact size and checksum readback. Reconcile uncertain writes before retry. This bundle supplies the console, WebSocket and mTLS authorizer functions, **not** the two synthetic services.

### Private review and APPLY

**APPLY is blocked.** Both jobs use the same `test` Environment. GitHub must gate PLAN first and, for changes, request a separate APPLY decision in the same run after the exact plan summary is available. The dependency orders the jobs; it cannot prove that GitHub requests both decisions. Without Required reviewers, or if the gate is bypassed, the scripts cannot supply a missing decision. Do not release under those conditions.

If GitHub rejects or skips PLAN, APPLY cannot start. A rejected or skipped required APPLY cannot run product steps. Cancellation stops the release path; reconcile any work already started. For full runs the result check accepts only a successful product step on the correct terminal job. Standalone PLAN never runs product steps.

The existing external state bucket is the only possible plan store. There is no manual custody, certificate or historical inventory setting. Do not change bucket configuration or grants. Never put plan contents, state or private inputs in Git, logs, outputs, tickets or GitHub artifacts.

**Both operations:** even a no-op plan can contain prior state. Require reviewed encrypted private runner scratch, effective state access, transport, recovery isolation and complete historical exclusions before planning. Standalone inspection needs no remote plan permissions or lifecycle. Before initialization and after the locked plan, verify the caller-bound backend's location, SSE-S3 and all four public access blocks. Only after all four are true, accept either `PolicyStatus.IsPublic: false` or an explicit `NoSuchBucketPolicy` from `GetBucketPolicyStatus` for the external Test state bucket. Denied or uncertain reads stop the run. Release and console buckets still require affirmative non-public status.

Inspect complete listings for the exact state key and companions and metadata under `first-test/<TF_STATE_BUCKET>/`. Terraform takes its native lock; a released lock need not leave an archive. Known state deletion, release history without state, unresolved attempts, incidents, active writers, denied reads and ambiguous or partial listings stop the run. Never delete state or force-unlock. Read bounded, encrypted state by real version ID when available. A listed `null` version is a current object: match its size and ETag, read conditionally and bind its SHA-256, lineage and serial. Check journal, network, DNS, certificate and legacy resource identities and recheck state after planning.

**Full execution remains blocked.** The internal custody review is empty. Direct checks cannot rule out previously purged history, certify effective IAM or establish that no historical buckets exist. If prior loss or migration is suspected, stop and reconcile privately. Full execution requires current, authoritative historical and recovery exclusions, including affirmative evidence for an empty inventory. Reject overlap with state, console, release or truststores.

Private plans use only `plans/test/<plan-run-id>.tfplan`. Require exclusive use without overwrites, SSE-S3, public access blocked, no holds or removal barriers, and unconditional current expiration at exactly `plans/test/`. Require noncurrent expiration too unless the existing custody review confirms never-versioned storage (`unversioned: true`) and the current checks below agree. Retained-version exceptions, conflicting rules and expiry covering state, lock companions, reservations, audit or recovery block custody. Keep the existing `first-test/<TF_STATE_BUCKET>/stack/` and `product/` records outside plan expiry. Reconcile unexpected prefix history before another attempt.

All modes need scoped `s3:ListBucketVersions` for complete history, even without versioning. Only the current-only expiry exception needs `s3:GetBucketVersioning` on the backend. A successful blank response or `{}` means no configured status; failed requests, Enabled, Suspended and ambiguous responses cannot qualify. A `null` object alone proves nothing about suspension. Any observed real backend version or delete marker contradicts the exception. The review digest binds expiry coverage. If a verified conditional upload unexpectedly returns a real version, PLAN attempts removal of only that version, checks for empty history and stops. Privately reconcile uncertain writes, changed observations or denied cleanup. A blank PUT cannot prove encryption and checksum; a blank successful conditional DELETE still needs empty history. Keep custody and lifecycle stable through abandonment and cleanup; point-in-time checks cannot prevent later configuration changes.

Plan access must be separate from state and lock access: prefix-limited listing, conditional writes and exact reads for authorized plans only. Cleanup targets the specific version or uses `If-Match` for unversioned plans. The latter requires conditional object deletion; version deletion rights alone do not establish it. Never grant general deletion, state deletion or bucket management. Native locks keep their separate permissions. Bucket metadata cannot prove effective grants or historical isolation. No permissions are added by this flow.

Confirm all writers respect locking. Fresh stacks allow only managed creates. Existing stacks also allow unchanged resources and reviewed in-place updates. DNS and console bucket absence checks apply to creates; DNS overwrite stays disabled. Imports, moves, drift, replacements, deletes and manual console release activation are refused. The candidate is verified even for a no-change result.

1. Dispatch `deploy-product` once with `operation: APPLY`. Review PLAN in `test`. For changes, PLAN writes `plans/test/<plan-run-id>.tfplan` and publishes a sanitized summary. A previous standalone `PLAN` cannot be promoted.
2. Check the commit, run, target, change counts, expiry and hashes in the summary. Review the sole saved plan privately with pinned Terraform. Compare its SHA-256 and expiry, and inspect every change, dependency, identity and backend. The review digest binds the plan hash, object identity (version ID or ETag, size and modification time) and expiry, run, commit, account, role, backend identity/lineage/serial, custody, parsed inputs and immutable candidate identity. Remove private review copies immediately after review.
3. Only after reviewing the exact plan, approve APPLY via **Review deployments** for `test` in that run. Reject any discrepancy. APPLY checks the current run before requesting OIDC and again before reservation. Never rerun a job to reuse a plan.
4. For Lambda installs the writer revalidates CI provenance at that commit and compares the reviewed SSE-S3 object version, size and checksum with the verified CI bundle before reservation. Missing or expired CI evidence blocks installation.
5. APPLY reads the exact saved plan, checks the digest before rendering and rechecks the backend and expiry. After reserving `attempts/<plan-run-id>/start`, it removes the reviewed object and verifies empty history **before** applying the private runner copy. It never replans. A confirmed `success` beside `start` permits a new plan, never reuse. Legacy reservations, deleted records or incomplete attempts block further custodial runs pending separate reconciliation.
6. Check the sanitized removal confirmation. Expired plans are unusable. Expiry alone never authorizes deletion. APPLY must verify the object identity, checksum, expiry and review digest and recheck identity before removal. Preserve detected replacements for private reconciliation. Without versions, identical replacements can be indistinguishable and ETag conditions cannot detect every concurrent rewrite. Exclusive custody is essential. PLAN can clean up its own verified conditional upload. For expiry, abandonment, cancellation or uncertain cleanup, verify lifecycle removal of all versions privately; expiration can leave noncurrent bytes pending asynchronous removal. Record only run ID, time and cleanup outcome. A delete marker is not proof of removal.

#### Failed APPLY and emergency state

The 24-minute job starts a conservative 1,200-second clock before checkout and OIDC. Allow at most 60 seconds to reach reservation, 150 for reservation and verified deletion (five 30-second calls), 720 for APPLY (including lock wait), 60 for interrupt cleanup, 180 for recovery (12 seconds per check/write), and 30 margin. The helper checks remaining time before reservation and again before APPLY. This is a ceiling, not evidence that Aurora and CloudFront will finish. If timings do not fit, stop for an owner decision on the operating window. A failure after reservation is an incident even if APPLY never started.

Stop all writers. Keep attempt records, locks and every state version. Confirm plan cleanup separately. If Terraform leaves `errored.tfstate`, the run fails even if Terraform exits zero. Look up `first-test/<TF_STATE_BUCKET>/stack/incidents/<apply-run-id>/errored.tfstate` in the external state bucket. The writer rechecks privacy and uses an encrypted conditional write with checksum confirmation and a version ID when available. The incident key is never the live state or a temporary plan.

If that write is not confirmed, the job reports runner-only recovery. The restricted copy is under `$RUNNER_TEMP/first-recovery-*/errored.tfstate` (original private Terraform root if relocation failed). Hosted runner cleanup can destroy it. Check the incident key for ambiguous writes. Never print, attach, commit or publish state. Under separate recovery authority, secure any remaining copy privately, compare checksums, lineage, serial, lock ownership and actual resource identities against backend versions, then review a reconciliation plan. If state is missing or ambiguous, escalate for reconstruction. Do not force-unlock, push state, remove the reservation or redispatch as fresh.

## Product consumption and remaining blockers

For `deploy-product` only, Fernando's 2026-12-14 decision authorizes product steps under the native PLAN approval on verified full no-change. For changes, only the independent native APPLY approval covers product execution after successful application of the exact reviewed plan. There is no PRODUCT review. Product runs before that protected job finalizes, only after Terraform checks, private workspace cleanup and clearing the Terraform session. Recheck the run and stack receipt and obtain a distinct `test-release` session with the same role. Both phases share the 24-minute job limit.

The terminal job consumes its own stack step's allowlisted `release`: two REST API IDs, distribution ID, result, issue time and digests binding the reviewed change, CI candidate, run, target, publication and state. It checks non-sensitive string outputs against actual managed instances, including the proxy resource, ANY/CUSTOM method, request authorizer and POST integration. The console bucket contains the masked account ID, so the writer re-derives and verifies it locally. No raw state, plan, role, credentials or transfer file crosses the workflow boundary. A missing, masked, mismatched or 20-minute-old handoff stops the writer. A new run must start with PLAN.

Full PLAN consumes the protected revision's issuer, image, service identity and trust pins independently of backend installation. The regional extension pin and TEST profile are absent here, so binding stops before OIDC. With verified pins, the writer must also confirm the SecureString version without decryption and the current truststore versions and checksums before ZIP publication. APPLY and the consumer separately require reviewed service handlers, execution settings and ownership evidence matching the verified CI package. The existing four stack handlers cannot substitute for these services.

Before reserving a product attempt, verify that the console digest prefix is empty or has exactly one current version of every expected asset. Reject partial histories, extra keys, deletion markers, version ambiguity and mismatched bytes or metadata. Reuse a complete match without writing; recheck the published inventory and run smoke even on reuse. Each product write and smoke initiation checks the original receipt lifetime. An interruption after reservation requires reconciliation; never automatically retry a potentially completed write.

Under the same writer lock, recheck protected main, the current run and stack receipt, identity, state, artifact version, distribution and integration targets. The product writer publishes immutable processor and ACL versions and verifies their TEST aliases and invoke grants. It stages the exact console assets under the manifest digest, checks readback, then requires isolated synthetic smoke including no additional claims or sends. An incomplete `first-test/<TF_STATE_BUCKET>/product/attempts/<run>/` pair blocks subsequent releases; reconcile privately before retrying. There is no automatic resend or rollback.

**Unavailable:** verified backend access, historical isolation and custody, confirmation of separate native decisions, verified runtime pins, issuer and service identity, mTLS lifecycle, authenticated backend builds/configuration, isolated preview transport and authoritative smoke evidence. The existing CI package does not prove the two backend contracts. Console staging is not public activation; this route does not replan or take over Terraform's serving function. No release inventory, manual ARN, private stack JSON, lifecycle flip or second dispatch unlocks this path. Independent QA, Security and human acceptance remain pending.

Product failure fails the protected job and caller. A status-only job checks completion on the correct branch, including refusal of skipped required APPLY or missing product success. It has no deployment permissions.

## Registry provisioning

Generate a reviewable fixture document offline:

```sh
python3 scripts/render_aws_fixtures.py REVIEWED_JOURNAL_TABLE TEST_SUBJECT > fixtures.json
```

This reads the existing allowlisted synthetic fixture profile from application.properties and renders two DynamoDB items: `CONFIG#ACTIVE/PROFILE` and `CALLER#<subject>/PROFILE`. It does not write to AWS. The default caller is scoped to MERCH-SIM-001 in ACQ-SIM-001; review scope before any separately approved table write. Never use a JWT token as the subject argument. Seeding and JWT provider configuration are intentionally not performed by the application.

## HTTP request

`POST /authorizations` accepts the existing PurchaseRequest fields only. Use a valid JWT issued for the configured audience; its `sub` must have a registry mapping. Acquirer/caller identity and permissions do not come from headers or body supplied by the test client. Unknown JSON fields, including network fault overrides, are rejected. API responses contain only outcome/reference, not journal contents or issuer truth.

Example body:

```json
{"merchantRef":"MERCH-SIM-001","terminalRef":"TERM-SIM-001","channelPaymentReference":"ORDER-001","amount":10.00,"currency":"USD","credentialRef":"SIM-APP-001","entryMode":"SIMULATED_CONTACT","cvmIndicator":"SIMULATED_VERIFIED","cryptogramPresent":true,"riskIndicator":"PASS","priorReference":null}
```

HTTP 200 carries a business result, including processor rejection and uncertainty. Unknown/unregistered identity is 403, malformed payload 400, unsupported path 404, infrastructure failure 503. After 503 or timeout, retry the SAME business reference; never invent a new purchase reference to resolve uncertainty.

## Fault exercises

`NETWORK_FAULT` is a Mastercard Lambda operator setting: NONE, REJECT_BEFORE_ISSUER, UNAVAILABLE, DROP_RESPONSE, MALFORMED_RESPONSE, MISMATCHED_RESPONSE, LATE_RESPONSE. It cannot be selected by an HTTP caller. `DROP_RESPONSE` invokes and journals the issuer decision before suppressing delivery. `SIM-DEC-*` exercises issuer decline; `SIM-TMO-*` exercises issuer no response. Logical delays do not sleep or claim real AWS scheduling fidelity. Failure configurations are deterministic fixtures, not scheme rules.

![Operation A AWS implementation](architecture/operation-a-aws.png)

[PNG: Operation A AWS implementation](architecture/operation-a-aws.png)

Editable diagram source: [`architecture/operation-a-aws.mmd`](architecture/operation-a-aws.mmd).

The editable scoped diagram is `architecture/operation-a-aws.mmd`, with matching `operation-a-aws.png` export; the imported upstream C1/C2 and PNG links remain proposals for the broader A/B/C system. Do not label them as the deployed topology.
