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

**Hosted release blocked.** `deploy-product.yml` is the only manual TEST entry. Select `target: test` and `operation: PLAN` (both defaults) for inspection or `operation: APPLY` for the full release route. Other selections fail before entering an Environment. `terraform.yml` is reusable only. Diagnostic PLAN skips candidate resolution and needs no build or bundle. It writes no remote objects except native locking and cannot be promoted. The [test demo ADR](ai-sdlc/work-items/WI-ACQ-OBS-001/adr-test-demo-saved-plans-20261213.md) covers private plan custody.

With separate authorization, APPLY on current protected `main` verifies the unique first-attempt successful push CI run, artifact ID, manifest and bundle for that SHA. It passes the candidate and selected inputs to the local `terraform.yml` at the same revision. This always requires a **full** PLAN. Missing runtime or custody evidence fails preflight rather than selecting the foundation root. The outer release and inner test writer use distinct concurrency groups. PLAN and APPLY each hold the `test` writer lock through any product steps.

| Full PLAN | APPLY | Product handoff |
| --- | --- | --- |
| Verified exit 0, complete, no changes | Skipped, no review or APPLY outputs | Current deployed resources only |
| Verified exit 2, allowed changes | Separate native approval, successful exact saved plan, matching review digest | Post-apply resources only |
| Anything else, including diagnostics, cancellation or missing evidence | Never retry or replan in APPLY | Blocked |

### Before dispatch

Both operations require a verified human dispatch of `deploy-product` on protected, current `main`, first run attempt. Fernando may start a standalone diagnostic. GitHub enforces the `test` Environment protections as configured, including any required reviews. APPLY requires a different maintainer to dispatch and Fernando to review the full PLAN. With separate authorization, confirm actual required checks/review for `main` and the `test` Environment's main-only deployment policy. Confirm the existing role's scoped permissions and trust for the repository-issued immutable subject (`repo:pazfernando@819418/acquiring-simulator@1464183820:environment:test`, audience `sts.amazonaws.com`). Confirm cross-environment and out-of-band writer isolation. These are provider controls and readbacks; the YAML alone does not verify them.

Both operations use the exact `test` Environment's `AWS_ROLE_ARN` and `AWS_ACCOUNT_ID`. A role may have a custom path. The job compares each value with a fingerprint taken outside any Environment; an equal value, missing proof, invalid role or cross-account ARN stops the route. A repository-level production value can coexist when the bound test value is provably different. No `OIDC_SUBJECT` variable is consumed. Terraform leaves the existing deployment identity and GitHub OIDC provider outside test state.

### PLAN

Set `AWS_REGION=us-east-2` (Ohio) for workloads, the existing `TF_STATE_BUCKET` and a dedicated test `TF_STATE_KEY`. The workflow never provisions, imports or configures the backend bucket. It checks owner, region, versioning, SSE-S3, public access controls and version history. Only a complete listing with no state history allows a new stack. Existing state requires a bounded, encrypted read of the current version with valid lineage and serial. Deleted state, an active writer, ambiguous or truncated history, denied reads and changed versions stop the run.

#### Exact `test` Environment settings

These are the seven ordinary TEST settings. The default operation selects an **unsaved foundation PLAN**. It covers the network, data tables, cursor secret and regional wildcard certificates. It cannot activate a release. No `us-east-2` extension publisher or Keycloak image digest has been verified offline. Do not reuse a regional layer ARN by changing its region.

Use a lowercase `BASE_DOMAIN` without a wildcard or trailing dot. The test workflow adds `api`, `console`, `auth`, `ws`, `acl` and `processor` as single labels. It derives `acq-sim-test-console-<account>-us-east-2` and uses `expiresAt` for connections. Existing state must identify the test journal in the bound account and region. The workflow discovers the external bucket location independently with the expected owner, then binds and rechecks that region for backend initialization, state, custody and terminal reads. An explicit null location means `us-east-1`; missing evidence blocks execution. Keep state keys outside `plans/test/` and `first-test/`. Never migrate state or change the external bucket.

| Required variables | Names |
| --- | --- |
| Identity and state (5) | `AWS_ACCOUNT_ID`, `AWS_ROLE_ARN`, `AWS_REGION`, `TF_STATE_BUCKET`, `TF_STATE_KEY` |
| Hosts and zone (2) | `BASE_DOMAIN`, `DNS_ZONE_ID` |

Discovery checks the exact public zone, host collisions and both existing Ohio subnet placements. One name, `*.BASE_DOMAIN`, needs two regional ACM identities: `us-east-1` for CloudFront and `us-east-2` for the five regional hosts. Each search follows listing pages and checks full certificate details, including missing or truncated SAN summaries. One suitable Amazon-issued wildcard SAN per region can be reused even with a different primary name. A managed certificate must retain its ARN, wildcard primary name and validation proof. Ambiguity or incomplete evidence stops the run.

Only absence permits requesting a certificate in that region. The two requests share a single DNS validation CNAME only when the challenges agree. A matching external CNAME verified against ACM can be used without taking ownership. Otherwise use non-overwriting creation only. Never replace an existing record or import a certificate to resolve a conflict.

The preview rejects drift, deletion, replacement, imports and address moves, including moves combined with in-place updates. A state containing additional hosted resources is **not** compatible with a foundation-only preview. Never truncate state to make it fit.

**Full stack blocked.** Manual certificate and AZ overrides are refused. Both writers use the same regional discovery rules. No operator-supplied image, backend version, layer, bootstrap credential or truststore can unlock delivery. The product expects `acq-test-console`, `acq-test-observation`, `acq-test-acl` and `acq-test-simulator` as separate audiences, and `acq-test-console-demo` as the single subject. These values grant no mandate. Issuer enrollment, verified regional extension and image pins, product builds for the two authenticated service contracts, and mTLS issuance and renewal remain outstanding. LIVE defaults off; service authentication is still required. Each test history request checks the pinned cursor version, including on warm invocations.

No GitHub cursor secret is accepted. The test stack defines an ephemeral value and a write-only Secrets Manager argument. Only the console role receives read access to that ARN. Before Terraform initialization the diagnostic accepts either no cursor resources or one matching test secret and current version with write-only generation 1. It checks stored references, not live secret contents. The runtime requires the pinned version to be current. For mismatches or persisted payloads, stop and reconcile privately before retrying. Do not print state or regenerate the key to bypass the check.

Before OIDC and again at execution, standalone PLAN requires the effective `AWS_REGION` to be `us-east-2` but does not compare it with the outside value. The other six settings must differ from nonempty outside values. APPLY, including its full PLAN and product handoff, requires distinct values for all seven. Retired settings, including host overrides and cursor secrets, are neither read nor fingerprinted. Freeze settings through review and execution; independently verify actual Environment enrollment, permissions and external dependencies. No settings discovery permission is assumed.

Use `TF_STATE_KEY` matching `(?:[A-Za-z0-9_-]+/)*test/(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_.-]+\.tfstate` in full (maximum 1024 bytes including `.test-release`).

Choose the existing `test` Environment in `target`. The route rejects every other value before either Environment job. PLAN validates inputs before requesting AWS identity. Standalone PLAN always runs an unsaved diagnostic; a failed product run cannot fall back to it. Missing historical exclusions block full PLAN and `APPLY`. Invalid or conflicting bindings stop the run. Terraform takes its native lock in every mode. Diagnostic and unchanged plans skip APPLY and its second review.

#### First ZIP from protected CI

After trusted inputs and storage are verified, the full PLAN writer can publish the CI ZIP before planning the five infrastructure functions. It needs no product backend or console bucket to exist. The existing `test` Environment requires independent owner review, with self-review and bypass prohibited. The writer verifies the unique run, artifact identity, manifests and ZIP bytes under the shared writer lock. APPLY and product execution can only read the verified version. Standalone PLAN does not publish.

The dedicated `acq-sim-test-releases-<account>-us-east-2` bucket must already be private, versioned, SSE-S3 and separate from the state, recovery, console and truststore buckets. Missing storage or historical exclusions stop publication. Only `releases/test/<manifest SHA-256>/lambda.zip` is conditionally created. Reuse requires one current version, no deletion history and exact size and checksum readback. Reconcile uncertain writes before retry. This bundle supplies the console, WebSocket and mTLS authorizer functions, **not** the two synthetic services.

### Private review and APPLY

**APPLY is blocked.** The procedure below describes the required controls, not an executable release. Standalone PLAN verifies the caller, human sender and current run before OIDC and again before execution without imposing a separate reviewer policy. For APPLY, including its full PLAN, the `test` Environment must require Fernando (`pazfernando`, user ID `819418`) as independent reviewer, self-review prevented, administrator bypass disabled and access restricted to protected `main`. Freeze settings through execution.

Before activation, independently verify that GitHub gates APPLY separately after PLAN publishes its summary and records one additional decision in [run review history](https://docs.github.com/en/rest/actions/workflow-runs#get-the-review-history-for-a-workflow-run). A count increase cannot distinguish a duplicated row from a new decision or prove job attribution. Comments may be identical or absent; profile changes never establish timing. Keep APPLY disabled if separate job attribution, complete history, or bypass prevention cannot be verified. There is no manual fallback.

The workflow must be able to read `environments/test` with its existing permissions. Missing proof (including an omitted `can_admins_bypass: false`), an unsafe policy or a changed protection rule ID blocks the saved-plan APPLY path. Do not grant additional permissions as a workaround.

The existing external state bucket is the only possible plan store. There is no manual custody, certificate or historical inventory setting. Do not change bucket configuration or grants. Never put plan contents, state or private inputs in Git, logs, outputs, tickets or GitHub artifacts.

**Standalone diagnostic:** no positive custody registration is required. Known conflicts still block inspection. Before initialization and after the locked plan, verify the caller-bound backend's location, versioning, SSE-S3, public access blocks and non-public policy. Read the existing bucket policy with the expected owner. The diagnostic recognizes explicit denies for insecure transport (bucket and objects) and for reading current and versioned incident objects (everyone or the bound role). Missing, unreadable or unrecognized controls stop inspection. Do not change grants or bucket settings to make a diagnostic pass.

Inspect complete version listings for the exact state key and companions and metadata under `first-test/<TF_STATE_BUCKET>/`. Never read recovery bodies. With no state history, only complete, released `.tflock` version/delete-marker pairs may remain from prior diagnostics. Each fresh diagnostic must add exactly one released pair and preserve earlier pairs. State deletion, release history without state, unresolved attempts, incidents, active writers and partial listings require private reconciliation. Never delete state or force-unlock. Existing state requires an exact version read with compatible lineage, serial, journal, network, DNS, certificate and cursor identities. Recheck state after planning. Only sanitized counts are reported; there is no saved plan or product handoff.

**Full execution remains blocked.** The internal custody review is empty. Direct checks cannot rule out previously purged history, certify effective IAM or establish that no historical buckets exist. If prior loss or migration is suspected, stop and reconcile privately. Full execution requires current, authoritative historical and recovery exclusions, including affirmative evidence for an empty inventory. Reject overlap with state, console, release or truststores.

Private plans use only `plans/test/<plan-run-id>.tfplan`. Require exclusive use, enabled versioning, SSE-S3, public access blocked, no holds or removal barriers, and unconditional current and noncurrent expiration at exactly `plans/test/`. Retained-version exceptions, conflicting rules and expiry covering state, lock companions, reservations, audit or recovery block custody. Keep the existing `first-test/<TF_STATE_BUCKET>/stack/` and `product/` records outside plan expiry. Reconcile unexpected prefix history before another attempt.

Plan access must be separate from state and lock access: prefix-limited listing, conditional writes and version reads for authorized plans only, cleanup limited to exact plan versions. Never grant general deletion, state-version deletion or bucket management. Native locks keep their separate permissions. Bucket metadata cannot prove effective grants or historical isolation. No permissions are added by this flow.

Confirm all writers respect locking. Fresh stacks allow only managed creates. Existing stacks also allow unchanged resources and reviewed in-place updates. DNS and console bucket absence checks apply to creates; DNS overwrite stays disabled. Imports, moves, drift, replacements, deletes and manual console release activation are refused. The candidate is verified even for a no-change result.

1. A maintainer other than Fernando dispatches `deploy-product` once with `operation: APPLY`. Fernando approves PLAN in `test`. For saved changes, PLAN requires exactly one approved owner review, binds that count, Environment ID and validated protection rules into the digest, writes `plans/test/<plan-run-id>.tfplan` and publishes a sanitized summary. A previous standalone `PLAN` cannot be promoted.
2. Fernando checks the commit, run, target, change counts, expiry and hashes in the summary. Review the sole version privately with pinned Terraform. Compare its SHA-256 and expiry, and inspect every change, dependency, identity and backend. The review digest binds the plan hash, private version and expiry, run, commit, account, role, backend version/lineage/serial, custody, parsed inputs and immutable candidate identity. Remove private review copies immediately after review.
3. Only after review, approve APPLY via **Review deployments** for `test` in that run. Reject any discrepancy. Before requesting OIDC and again before reservation, APPLY checks the current run, protected Environment binding and exactly two approved owner reviews against the PLAN baseline of one. Missing or ambiguous evidence, rejection, API errors or retries block APPLY. Never rerun a job to reuse a plan.
4. For Lambda installs the writer revalidates CI provenance at that commit and compares the reviewed SSE-S3 object version, size and checksum with the verified CI bundle before reservation. Missing or expired CI evidence blocks installation.
5. APPLY reads the exact version, checks the digest before rendering and rechecks the backend and expiry. After reserving `attempts/<plan-run-id>/start`, it deletes that plan version and verifies empty history **before** applying the private runner copy. It never replans. A confirmed `success` beside `start` permits a new plan, never reuse. Legacy reservations, deleted records or incomplete attempts block further custodial runs pending separate reconciliation.
6. Check the sanitized removal confirmation. Expired plans are unusable. Expiry alone never authorizes deletion. APPLY must verify the exact version, checksum, expiry and review digest and recheck identity before removal. A replacement, even with identical bytes, must be preserved for private reconciliation. PLAN can clean up its own verified conditional upload. For expiry, abandonment, cancellation or uncertain cleanup, verify lifecycle removal of all versions privately; expiration can leave noncurrent bytes pending asynchronous removal. Record only run ID, time and cleanup outcome. A delete marker is not proof of removal.

#### Failed APPLY and emergency state

The 24-minute job starts a conservative 1,200-second clock before checkout and OIDC. Allow at most 120 seconds to reach reservation, 90 for reservation and verified deletion, 720 for APPLY (including lock wait), 60 for interrupt cleanup, 180 for recovery (12 seconds per check/write), and 30 margin. The helper checks remaining time before reservation and again before APPLY. This is a ceiling, not evidence that Aurora and CloudFront will finish. If timings do not fit, stop for an owner decision on the operating window. A failure after reservation is an incident even if APPLY never started.

Stop all writers. Keep attempt records, locks and every state version. Confirm plan cleanup separately. If Terraform leaves `errored.tfstate`, the run fails even if Terraform exits zero. Look up `first-test/<TF_STATE_BUCKET>/stack/incidents/<apply-run-id>/errored.tfstate` in the external state bucket. The writer rechecks privacy and uses an encrypted conditional write with version and checksum confirmation. The incident key is never the live state or a temporary plan.

If that write is not confirmed, the job reports runner-only recovery. The restricted copy is under `$RUNNER_TEMP/first-recovery-*/errored.tfstate` (original private Terraform root if relocation failed). Hosted runner cleanup can destroy it. Check the incident key for ambiguous writes. Never print, attach, commit or publish state. Under separate recovery authority, secure any remaining copy privately, compare checksums, lineage, serial, lock ownership and actual resource identities against backend versions, then review a reconciliation plan. If state is missing or ambiguous, escalate for reconstruction. Do not force-unlock, push state, remove the reservation or redispatch as fresh.

## Product consumption and remaining blockers

For `deploy-product` only, Fernando's 2026-12-14 decision authorizes product steps under the native PLAN approval on verified full no-change. For changes, only the independent native APPLY approval covers product execution after successful application of the exact reviewed plan. There is no PRODUCT review. Product runs before that protected job finalizes, only after Terraform checks, private workspace cleanup and clearing the Terraform session. Recheck authorization and obtain a distinct `test-release` session with the same role. Both phases share the 24-minute job limit.

The terminal job consumes its own stack step's allowlisted `release`: two REST API IDs, distribution ID, result, issue time and digests binding the reviewed change, CI candidate, run, target, publication and state. It checks non-sensitive string outputs against actual managed instances, including the proxy resource, ANY/CUSTOM method, request authorizer and POST integration. The console bucket contains the masked account ID, so the writer re-derives and verifies it locally. No raw state, plan, role, credentials or transfer file crosses the workflow boundary. A missing, masked, mismatched or 20-minute-old handoff stops the writer. A new run must start with PLAN.

Full PLAN consumes the protected revision's issuer, image, service identity and trust pins independently of backend installation. The regional extension pin and TEST profile are absent here, so binding stops before OIDC. With verified pins, the writer must also confirm the SecureString version without decryption and the current truststore versions and checksums before ZIP publication. APPLY and the consumer separately require reviewed service handlers, execution settings and ownership evidence matching the verified CI package. The existing four stack handlers cannot substitute for these services.

Before reserving a product attempt, verify that the console digest prefix is empty or has exactly one current version of every expected asset. Reject partial histories, extra keys, deletion markers, version ambiguity and mismatched bytes or metadata. Reuse a complete match without writing; recheck the published inventory and run smoke even on reuse. Each product write and smoke initiation checks the original receipt lifetime. An interruption after reservation requires reconciliation; never automatically retry a potentially completed write.

Under the same writer lock, recheck protected main, approval attribution, identity, state, artifact version, distribution and integration targets. The product writer publishes immutable processor and ACL versions and verifies their TEST aliases and invoke grants. It stages the exact console assets under the manifest digest, checks readback, then requires isolated synthetic smoke including no additional claims or sends. An incomplete `first-test/<TF_STATE_BUCKET>/product/attempts/<run>/` pair blocks subsequent releases; reconcile privately before retrying. There is no automatic resend or rollback.

**Unavailable:** verified backend access, historical isolation and custody, trusted per-job approval attribution, verified runtime pins, issuer and service identity, mTLS lifecycle, authenticated backend builds/configuration, isolated preview transport and authoritative smoke evidence. Run-level approval counts are insufficient. The existing CI package does not prove the two backend contracts. Console staging is not public activation; this route does not replan or take over Terraform's serving function. No release inventory, manual ARN, private stack JSON, lifecycle flip or second dispatch unlocks this path. Independent QA, Security and human acceptance remain pending.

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
