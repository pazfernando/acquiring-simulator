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

![TEST Operation A access and evidence paths](architecture/operation-a-test.png)

[Editable TEST diagram](architecture/operation-a-test.mmd) · intended topology, not deployment evidence. All TEST AWS access is through protected GitHub Actions with the existing OIDC role. The direct SAM example below is a separate harness, never a TEST setup path.

**Hosted release blocked.** `deploy-product.yml` is the only manual TEST entry. Select `target: test` and `operation: PLAN` (both defaults) for inspection or `operation: APPLY` for the release route. Other selections fail before entering an Environment. `terraform.yml` is reusable only. Standalone PLAN permits native locking but no provisioning, package writes or deployment. The plan stays on the runner, is discarded and cannot be promoted. The [test demo ADR](ai-sdlc/work-items/WI-ACQ-OBS-001/adr-test-demo-saved-plans-20261213.md) covers private plan custody.

Both operations verify the unique successful push CI run, artifact ID, archive digest, manifest and bundle for current protected `main`. CI may recover on a later attempt. It publishes only on confirmed absence, otherwise verifying and reusing the original immutable bundle and its producing attempt. A failed or in-progress CI run is ineligible. Both operations select the same starting phase from validated TEST state and storage. The outer release and inner test writer use distinct concurrency groups. The planning and apply jobs each hold the `test` writer lock through any product steps.

Standalone PLAN ends at `inspected` only after complete stack inspection. APPLY starts its own full plan:

| Full PLAN | APPLY | Product handoff |
| --- | --- | --- |
| Verified exit 0, complete, no changes | Separate native approval and successful exact saved APPLY | Verified unchanged state only |
| Verified exit 2, allowed changes | Separate native approval, successful exact saved plan, matching review digest | Post-apply resources only |
| Anything else, including cancellation or missing evidence | Never retry or replan in APPLY | Blocked |

### Finding a TEST failure in Actions

Open **Terraform init, validate, plan or approved apply** in the failed job. Expand the last group. The shell runs Terraform directly against the private, generated TEST tree. `init` binds the external backend; `validate` checks the final declarations, including any first-install storage. The planning job alone runs `plan`. The approved job retrieves the reviewed bytes instead. Both run `show` for private classification. Only after verified consumption may `apply` run, followed by state and `output` checks.

Read the command exit and the accompanying annotation together. Only `plan` accepts exit 2. A successful command followed by a failed review, custody or recovery group is a failed run. Check the Actions job conclusion for cancellation or expiry. Neither exit 124 nor 137 proves a timeout. Check attempts, locks and recovery evidence privately before taking further action.

Actions limits the entire PLAN job to 24 minutes and APPLY to 58 minutes, including other steps. Terraform has no separate command timer. Both lock waits remain 60 seconds. On cancellation the shell forwards an interrupt to Terraform, waits for it to exit and cleans up remaining providers in its process group. Forced runner termination can prevent cleanup and recovery.

For example, `Terraform plan: generated envs/stack/example.tf:5:17; unknown error` points to the generated declaration even without a recognized category. A `repo infra/terraform/…` location instead matches checked-in bytes. For an unreadable module, check the generated module layout. For a missing required input, compare the prepared input names with the root variables.

`provider-reported S3 HeadBucket 403 AccessDenied` describes one Terraform diagnostic. It does not independently confirm an AWS call or identify the necessary permission. Check the target and session privately. A direct readback label such as `s3api get-bucket-ownership-controls` identifies the command the guard actually requested. Never infer the failed operation from progress. If no useful category or location survives, reconstruct the bound revision offline using synthetic inputs. Do not replay APPLY or assume an IAM denial.

Never paste raw logs, state, inputs or plans into a ticket. The runner discards private diagnostics with scratch and does not upload them. **NT-SEC-01:** the 4 MiB per-stream parsing limit does not cap bytes written. A noisy provider can compete with emergency state for runner disk. Assess scratch headroom against representative peak output during hosted readiness review.

### Before dispatch

Dispatch `deploy-product` on protected, current `main`, first run attempt. GitHub Required reviewers on `test` alone governs human approval, including who may review a run they initiated. The scripts verify the caller, revision and active run, not the identities of the initiator or reviewers. With separate authorization, confirm actual required checks/review for `main` and the `test` Environment’s deployment restrictions. Confirm the existing role's scoped permissions and trust for the repository-issued immutable subject (`repo:pazfernando@819418/acquiring-simulator@1464183820:environment:test`, audience `sts.amazonaws.com`). Confirm cross-environment and out-of-band writer isolation. These are provider controls and readbacks; the YAML alone does not verify them.

Both operations use the exact `test` Environment's `AWS_ROLE_ARN` and `AWS_ACCOUNT_ID`. A role may have a custom path. The job compares each value with a fingerprint taken outside any Environment; an equal value, missing proof, invalid role or cross-account ARN stops the route. A repository-level production value can coexist when the bound test value is provably different. No `OIDC_SUBJECT` variable is consumed. Terraform leaves the existing deployment identity and GitHub OIDC provider outside test state.

### PLAN

Set `AWS_REGION=us-east-2` (Ohio) for workloads, the existing `TF_STATE_BUCKET` and a dedicated test `TF_STATE_KEY`. The workflow never provisions, imports or configures the backend bucket. Versioning is optional for this external TEST backend only. The workflow checks owner, region, SSE-S3, public access controls and available history. Only complete listings without state or contrary deployment evidence permit a new stack. Without versioning, lost state may be undetectable and unrecoverable. Stop and reconcile privately if loss is suspected.

#### Exact `test` Environment settings

These are the seven ordinary TEST settings. Both operations cover networking, data, runtime IAM, DNS, server certificates, API, console, WebSocket, Keycloak, both REST integrations and observability. [First-use discovery and refusal reasons](test-installation.md) are automatic; no local session or separate foundation command. The reviewed [supply pins](../infra/terraform/test-diagnostic/supply.json) select LIVE and the Linux amd64 Keycloak manifest. Account availability and running identity require actual readback.

Use a lowercase `BASE_DOMAIN` without a wildcard or trailing dot. The test workflow adds `api`, `console`, `auth`, `ws`, `acl` and `processor` as single labels. It derives `acq-sim-test-console-<account>-us-east-2` and uses `expiresAt` for connections. Full stack state must identify the test journal in the bound account and region. The workflow discovers the external bucket location independently with the expected owner, then binds and rechecks that region for backend initialization, state, custody and terminal reads. An explicit null location means `us-east-1`; missing evidence blocks execution. Keep state keys outside `plans/test/` and `first-test/`. Never migrate state or change the external bucket.

| Required variables | Names |
| --- | --- |
| Identity and state (5) | `AWS_ACCOUNT_ID`, `AWS_ROLE_ARN`, `AWS_REGION`, `TF_STATE_BUCKET`, `TF_STATE_KEY` |
| Hosts and zone (2) | `BASE_DOMAIN`, `DNS_ZONE_ID` |

Discovery checks the exact public zone, host collisions and both existing Ohio subnet placements. One name, `*.BASE_DOMAIN`, needs two regional ACM identities: `us-east-1` for CloudFront and `us-east-2` for the five regional hosts. Each search follows listing pages and checks full certificate details, including missing or truncated SAN summaries. One suitable Amazon-issued wildcard SAN per region can be reused even with a different primary name. A managed certificate must retain its ARN, wildcard primary name and validation proof. Ambiguity or incomplete evidence stops the run.

Only absence permits requesting a certificate in that region. When reusing one certificate, discovery binds its successful wildcard challenge (name, type and target) to the review even if DNS is missing. Missing, ambiguous or changed evidence stops the run. During approved APPLY, Terraform checks the wildcard, CNAME type, exact zone, ACM target and regional name/value agreement before creating one missing validation record with overwrite disabled. An external CNAME already verified against ACM stays read-only and must match the new challenge exactly. Both regional attachments wait for their respective certificates to be issued.

Both plans and the saved-plan readback reject drift, deletion, replacement, imports, moves, incomplete inventory, deferred actions and inconsistent detailed exits. The runner compares both resource views with the isolated TEST declarations and expected instances, including the private endpoints, issuer WAF association, both HTTPS service modules and alarms. Every expected check and enabled instance must appear once. Empty groups must pass.

Review counts by component, type and action, including no-ops and output-only changes. Pending validations are limited to the guarded ACM challenge and the paired origin checks bound to the newly generated sensitive password. Pending does not mean verified. Standalone PLAN provides no handoff. Changed APPLY requires native approval of the exact private bytes and repeats classification on readback without replanning. Other unknowns block the run. On a challenge conflict, race, failed issuance or interrupted apply, stop and reconcile ACM, DNS, state and attempt evidence privately.

**Hosted verification pending.** Manual certificate and AZ overrides are refused. Both writers use the same regional discovery rules. The validated auth host determines `https://auth.<BASE_DOMAIN>/realms/acq-test`. The TEST realm template defines two audiences (`acq-test-console`, `acq-test-observation`) and the demo subject `acq-test-console-demo`. These values alone cannot authenticate a presenter. The protected TEST revision enables LIVE and its fixed synthetic context, including on initial creation. Service authentication is independent. Each history GET checks the ordinary HTTP login and exact server-defined POS scope before and after reading.

Follow the [TEST IAM and issuer decision](ai-sdlc/work-items/WI-ACQ-DELIVERY/adr-test-iam-issuer-20261218.md) and [TEST Keycloak hosting decision](ai-sdlc/work-items/WI-ACQ-DELIVERY/adr-test-keycloak-quay-20261218.md). Verify the running Fargate task against the official Quay Linux amd64 manifest and check presenter JWTs. Console and ACL sign the exact HTTPS POST, body, profile where applicable and C1 assertion reference using their distinct execution sessions. Check Gateway caller, exact server-defined POS scope and request binding independently. No service tokens, mTLS, administrative realm comparison or out-of-band keys. Stop on incompatible state.

For a first purchase, start live trace for the new console or launcher payment reference before submitting once. A validated TEST observation lease can receive a zero-head subscription acknowledgment before the payment exists. This grants no history access. Delivery still requires an exact matching recorded owner and terminal. Acceptance requires a live event for that same purchase; the acknowledgment and HTTP recovery do not count.

**[Presenter expiry](ai-sdlc/work-items/WI-ACQ-DELIVERY/adr-test-presenter-expiry-20261219.md).** Keycloak session withdrawal alone may leave issued TEST access usable until its original expiry. Reassess historical FI-01 against this cutoff and all remaining access controls. Hosted verification remains outstanding.

Sign out to clear this tab and attempt issuer logout. If access ends during a purchase, keep the original reference. Sign in again and use authorized history; do not resubmit or infer a decline. Verify that a delayed reply cannot populate the result or tab history after expiry, sign-out or a replacement login.

Read `/console/v1/transactions/{id}/events?after=0&limit=50` through the console API. Only `after` (default 0, 1–12 digits) and `limit` (default 50, 1–100) are supported. Each GET observes its own head. Advance to `coveredThrough` only on contiguous progress with more to read. Stop on gaps or stalls. A page does not establish earlier coverage or a payment result. WebSocket connectivity is independent.

No pagination key or read-pass grant is provisioned. Both Test operations stop before ZIP staging and initialization on legacy cursor state. Prior state and both plan sides are checked again during plan review and saved readback. Leave resources and rows intact for separately authorized private reconciliation. Never print state or bypass the controlled path.

Standalone PLAN, full PLAN, APPLY and the product handoff require the effective `AWS_REGION` to be `us-east-2` (Ohio). The same value may be set outside the `test` Environment. The other six settings must differ from nonempty outside values. The workflow checks these bindings before OIDC and again at execution. Retired settings, including host overrides and cursor secrets, are neither read nor fingerprinted. Freeze settings through review and execution; independently verify actual Environment configuration, permissions and external dependencies. No settings discovery permission is assumed.

Use `TF_STATE_KEY` matching `(?:[A-Za-z0-9_-]+/)*test/(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_.-]+\.tfstate` in full (maximum 1024 bytes including `.test-release`).

Choose the existing `test` Environment in `target`. The route rejects every other value before either Environment job. Both operations validate inputs before requesting AWS identity. Conflicting bindings or malformed known exclusions stop the run. Terraform takes its native lock in every mode. Only standalone PLAN skips APPLY.

#### First ZIP from protected CI

The [TEST installation decision](ai-sdlc/work-items/WI-ACQ-DELIVERY/adr-test-full-infra-plan-20261218.md) supersedes earlier first-use instructions. No manual AWS step. The existing role needs location, owner controls, public blocks, policy/status, encryption, lifecycle and versioning reads and narrowly scoped creation and configuration for the derived ZIP bucket only. Require restricted package listing, exact version and checksum reads and conditional writes. No deletion, policy bypass or self-grant. Check the actual TLS and role restrictions, BucketOwnerEnforced, all four blocks, AES256, Enabled versioning, no expiration and explicit nonpublic status. Conforming external storage stays external.

Only an owner-bound `GetBucketLocation` / `NoSuchBucket` with no state or prior attempt permits planning six storage creates alongside the entire stack. Verify absence again before creation. Preserve historical storage attempts and incidents; a verified legacy storage-only state requires a new full review and six no-ops. Never reuse an old storage plan. A combined completion binds the backend and state lineage. If it or a legacy storage attempt survives without all six managed entries, stop for private reconciliation, even if the live bucket passes all controls.

Review the summary by address, action, changed fields and unknowns. Only approved field labels appear; “other” groups additional attributes for private inspection. A fixed local archive containing only `INACTIVE.txt` supplies three initial functions. Invocations may fail until installation. Both jobs regenerate and verify the same archive, lockfile and specialized modules.

CI builds the bundle without AWS access. PLAN checks candidate provenance, hash, size and any existing immutable version without publishing. After successful approved APPLY, verify complete state and storage, clear Terraform credentials and wait 905 seconds for newly enabled versioning. Only the reserved product writer may stage the package. Conflicts and uncertain effects require private reconciliation.

The dedicated `acq-sim-test-releases-<account>-us-east-2` bucket must be private, versioned, SSE-S3 and separate from state, recovery and console storage. Unverified storage, incomplete REST handlers or known historical collisions stop publication. Only `releases/test/<manifest SHA-256>/lambda.zip` is conditionally created. Reuse requires one current version, no deletion history and exact size and checksum readback. Reconcile uncertain writes before retry.

### Private review and APPLY

**APPLY is blocked.** All planning and apply jobs use the same `test` Environment. GitHub must gate PLAN first and, even without changes, request a separate APPLY decision in the same run after the exact plan summary is available. The dependency orders the jobs; it cannot prove that GitHub requests each required independent decision. Without Required reviewers, or if the gate is bypassed, the scripts cannot supply a missing decision. Do not release under those conditions.

If GitHub rejects or skips PLAN, APPLY cannot start. A rejected or skipped required APPLY cannot run product steps. Cancellation stops the release path; reconcile any work already started. For full runs the result check accepts only a successful product step on the correct terminal job. Standalone PLAN never runs product steps.

The existing external state bucket is the only possible plan store. There is no manual custody, certificate or historical inventory setting. Do not change bucket configuration or grants. Never put plan contents, state or private inputs in Git, logs, outputs, tickets or GitHub artifacts.

**Both operations:** even a no-op plan can contain prior state. Keep runner scratch private. Standalone inspection needs no remote plan permissions or lifecycle. Before initialization and after the locked plan, verify the caller-bound backend's location, SSE-S3 and all four public access blocks. Only after all four are true, accept either `PolicyStatus.IsPublic: false` or an explicit `NoSuchBucketPolicy` from `GetBucketPolicyStatus` for the external Test state bucket. Denied or uncertain reads stop the run. Release and console buckets still require affirmative non-public status.

Inspect complete listings for the exact state key and companions and metadata under `first-test/<TF_STATE_BUCKET>/`. Terraform takes its native lock; a released lock need not leave an archive. Known state deletion, release history without state, unresolved attempts, incidents, active writers, denied reads and ambiguous or partial listings stop the run. Never delete state or force-unlock. Read bounded, encrypted state by real version ID when available. A listed `null` version is a current object: match its size and ETag, read conditionally and bind its SHA-256, lineage and serial. Check journal, network, DNS, certificate and legacy resource identities and recheck state after planning.

The release receipt binds attempt history. Require paired stack markers for this run and review, including no-op APPLY. Combined creation also seals the backend and lineage. Check legacy storage provenance separately. Reject incomplete, conflicting or ambiguous evidence before reservation.

**History limits.** Neither TEST nor production requires an SSM custody record. Reject every known historical overlap with state, console or release storage. An empty exclusion list means no known exclusions; it cannot establish complete history. See the [decision and residual risks](ai-sdlc/work-items/WI-ACQ-DELIVERY/adr-no-custody-record-20261217.md). If prior loss or migration is suspected, stop and reconcile privately.

Private plans use `plans/test/<plan-run-id>.tfplan` for every APPLY dispatch. Require exclusive use without overwrites, SSE-S3, public access blocked, no holds or removal barriers, and unconditional current expiration at exactly `plans/test/`. Require noncurrent expiration too unless a successful versioning read shows no configuration and no observed versions or markers contradict it. Retained-version exceptions, conflicting rules and expiry covering state, lock companions, reservations, audit or recovery block custody. Keep the existing `first-test/<TF_STATE_BUCKET>/stack/` and `product/` records outside plan expiry. Reconcile unexpected prefix history before another attempt.

All modes need scoped `s3:ListBucketVersions` for complete history, even without versioning. Only the current-only expiry exception needs `s3:GetBucketVersioning` on the backend. A successful blank response or `{}` means no configured status; failed requests, Enabled, Suspended and ambiguous responses cannot qualify. A `null` object alone proves nothing about suspension. Any observed real backend version or delete marker contradicts the exception. The review digest binds expiry coverage. If a verified conditional upload unexpectedly returns a real version, PLAN attempts removal of only that version, checks for empty history and stops. Privately reconcile uncertain writes, changed observations or denied cleanup. A blank PUT cannot prove encryption and checksum; a blank successful conditional DELETE still needs empty history. Keep custody and lifecycle stable through abandonment and cleanup; point-in-time checks cannot prevent later configuration changes.

Plan access must be separate from state and lock access: prefix-limited listing, conditional writes and exact reads for authorized plans only. Cleanup targets the specific version or uses `If-Match` for unversioned plans. The latter requires conditional object deletion; version deletion rights alone do not establish it. Never grant general deletion, state deletion or backend management. Native locks keep their separate permissions. Bucket metadata cannot prove effective grants or historical isolation. No permissions are added by this flow.

Confirm all writers respect locking. Fresh stacks allow only managed creates apart from verified storage no-ops. Existing stacks also allow unchanged resources and reviewed in-place updates. DNS and console bucket absence checks apply to creates; DNS overwrite stays disabled. Imports, moves, drift, replacements, deletes and manual console release activation are refused. The candidate is verified even for a no-change result.

1. Dispatch `deploy-product` once with `operation: APPLY`. Review PLAN in `test`. Even without changes, PLAN writes `plans/test/<plan-run-id>.tfplan` and publishes a sanitized summary. A previous standalone `PLAN` cannot be promoted.
2. Check the commit, run, target, change counts, expiry and hashes in the summary. Independent private inspection of the exact saved bytes with pinned Terraform is still required. Compare SHA-256 and expiry and inspect every change, dependency, identity and backend. The review digest binds those bytes, object identity, expiry, run, commit, target, lineage/serial, custody, parsed inputs and immutable candidate. If the protected route cannot support that inspection and private cleanup, **stop**. A summary alone is insufficient; do not retrieve plans in a local AWS session.
3. Only after reviewing the exact plan, approve APPLY via **Review deployments** for `test` in that run. Reject any discrepancy. APPLY checks the current run before requesting OIDC and again before reservation. Never rerun a job to reuse a plan.
4. Verify the reviewed CI manifest, package digest, size and any previously observed immutable version. A missing previously observed object blocks release. Never predict a new version ID.
5. APPLY reads the exact saved plan, checks the digest before rendering and rechecks the backend and expiry. After reserving `attempts/<plan-run-id>/start`, it removes the reviewed object and verifies empty history **before** applying the private runner copy. It never replans. A confirmed `success` beside `start` permits a new plan, never reuse. Legacy reservations, deleted records or incomplete attempts block further custodial runs pending separate reconciliation.
6. Check the sanitized removal confirmation. Expired plans are unusable. Expiry alone never authorizes deletion. APPLY must verify the object identity, checksum, expiry and review digest and recheck identity before removal. Preserve detected replacements for private reconciliation. Without versions, identical replacements can be indistinguishable and ETag conditions cannot detect every concurrent rewrite. Exclusive custody is essential. PLAN can clean up its own verified conditional upload. For expiry, abandonment, cancellation or uncertain cleanup, verify lifecycle removal of all versions privately; expiration can leave noncurrent bytes pending asynchronous removal. Record only run ID, time and cleanup outcome. A delete marker is not proof of removal.

#### Failed APPLY and emergency state

The conservative 1,200-second session clock starts before checkout and OIDC. The latest reservation check is at 60 seconds elapsed; the latest APPLY check is at 210 seconds. The 150-second allowance covers reservation, verified deletion **and** journal, target, storage, state and active-run rechecks. The remaining allowance is 720 seconds for APPLY including lock wait, 60 for interrupt cleanup, 180 for recovery (12 seconds per check/write) and 30 margin. These checks decide whether work can start. They do not interrupt a running command or extend credentials. A stalled APPLY can outlive its session and leave no authenticated recovery window. Use the elapsed and remaining session times at the checks. If the window is inadequate, stop for an owner decision.

Any failure after reservation is an incident even if APPLY never started. Check the **last confirmed custody** annotation. An unconfirmed reservation or deletion may have taken effect. Only verified removal and empty history establish consumption; they do not prove APPLY ran. If interrupted before an annotation, verify both the attempt and plan history privately.

Stop all writers. Keep attempt records, locks and every state version. Confirm plan cleanup separately. If Terraform leaves `errored.tfstate`, the run fails even if Terraform exits zero. Look up `first-test/<TF_STATE_BUCKET>/stack/incidents/<apply-run-id>/errored.tfstate` in the external state bucket. The writer rechecks privacy and uses an encrypted conditional write with checksum confirmation and a version ID when available. The incident key is never the live state or a temporary plan.

If that write is not confirmed, the job reports runner-only recovery. The restricted copy is under `$RUNNER_TEMP/first-recovery-*/errored.tfstate` (original private Terraform root if relocation failed). Hosted runner cleanup can destroy it. Check the incident key for ambiguous writes. Never print, attach, commit or publish state. Under separate recovery authority, secure any remaining copy privately, compare checksums, lineage, serial, lock ownership and actual resource identities against backend versions, then review a reconciliation plan. If state is missing or ambiguous, escalate for reconstruction. Do not force-unlock, push state, remove the reservation or redispatch as fresh.

## Product consumption and remaining blockers

**Repeat installations:** A previous product success must identify all seven functions, the immutable object version, lineage and review. Verify its bytes and checksum against the current listing, live function configuration and code. Legacy markers without this proof and any reported Terraform drift (including computed code metadata) stop delivery. Do not retry a partial installation. Preserve the reservation, object versions and state for private reconciliation. Every release requires full review and successful APPLY.

Only independent APPLY approval and successful execution of the exact reviewed full plan authorize product steps. No separate product approval. Verify cleanup and session clearance, then obtain a distinct `test-release` session with the same role. The apply job allows 58 minutes including propagation; each role session remains limited to 1,200 seconds.

The terminal job consumes its own stack step's allowlisted `release`: two REST API IDs, distribution ID, result, issue time and digests binding the reviewed change, CI candidate, run, target, publication, issuer key ARN and state. Verify POST/AWS_IAM on both REST proxies and GET/AWS_IAM only on ACL `/version`, no service authorizer, exact `:test` Lambda integrations and processor `application/octet-stream` binary handling. The console bucket contains the masked account ID, so the writer re-derives and verifies it locally. No raw state, plan, role, credentials or transfer file crosses the workflow boundary. A missing, masked, mismatched or expired handoff (20 minutes after the fixed propagation interval, if any) stops the writer. A new run must start with PLAN.

Validate request scope before OIDC. Verify the actual caller, managed APIs and key after federation. Require exactly the listed methods and integrations in state, distinct API IDs, and each root mapping on its own `v1` stage and deployment. Refuse extra routes, service authorizers or a stage canary. Independently verify what the deployed stages actually serve. Three Terraform functions and four product handlers use the shared verified ZIP. Check the deployed key ARN digest and public key after APPLY, including no-op and again in the release session. Recheck task, actual REST bindings, private Lambda policies and issuer key controls during release. Do not infer permissions from Terraform.

Before reserving a product attempt, verify that the console digest prefix is empty or has exactly one current version of every expected asset. Reject partial histories, extra keys, deletion markers, version ambiguity and mismatched bytes or metadata. Reuse a complete match without writing; recheck the published inventory and run smoke even on reuse. The review binds the complete prior attempt inventory and checksums. Both sessions need scoped metadata and exact marker reads, including legacy records. Each product write requires the approved stack pair and intact product reservation. Recheck the original receipt lifetime before writes and smoke. An interruption after reservation requires reconciliation; never automatically retry a potentially completed write.

Under the same writer lock, recheck protected main, run, stack receipt, identity, state, artifact version, distribution and integration targets. Verify immutable backend versions, TEST aliases and grants. Verify the state-owned notifier, WS authorizer and console API, update with revision guards and the exact package version, and check all seven targets before recording success. Stage the exact console bytes under the manifest digest and conditionally serve them at the root, index last. This is a multi-object update. An interrupted generation or incomplete `first-test/<TF_STATE_BUCKET>/product/attempts/<run>/` pair requires private reconciliation.

Technical smoke checks HTTPS assets, configuration and issuer discovery. Anonymous `GET https://acl.<BASE_DOMAIN>/version` must return 401 or 403. The same request signed by `test-release` must return the published ACL version. Compare all four TEST aliases (issuer, network, processor, ACL) and the console function with the candidate code digest. The external role needs `execute-api:Invoke` only on the verified `version_read_arn` for this read; never grant payment access for smoke. A failed check means `DEPLOYMENT_FAILED`. `DEPLOYED` leaves functional acceptance `NOT_RUN`. Use the [independent browser contract](ai-sdlc/work-items/WI-ACQ-DELIVERY/staged-smoke-contract.md) for the same installed revision and digest. [TEST event recording](ai-sdlc/work-items/WI-ACQ-OBS-001/adr-test-event-recording-20261218.md) needs no allocation input at plan, release or startup. Effective hosted isolation, signed admission and recovery still require verification.

Product failure fails the protected job and caller. A status-only job checks completion on the correct branch, including refusal of skipped required APPLY or missing product success. It has no deployment permissions.

## SAM harness only: registry provisioning

The following fixture, direct HTTP example, fault settings and diagram apply to `infra/template.yaml`, **not** the TEST demo. Never repeat a purchase during acceptance or use the harness endpoint to recover a TEST result.

Generate a reviewable fixture document offline:

```sh
python3 scripts/render_aws_fixtures.py REVIEWED_JOURNAL_TABLE TEST_SUBJECT > fixtures.json
```

This reads the existing allowlisted synthetic fixture profile from application.properties and renders two DynamoDB items: `CONFIG#ACTIVE/PROFILE` and `CALLER#<subject>/PROFILE`. It does not write to AWS. The default caller is scoped to MERCH-SIM-001 in ACQ-SIM-001; review scope before any separately approved table write. Never use a JWT token as the subject argument. Seeding and JWT provider configuration are intentionally not performed by the application.

### SAM HTTP request

`POST /authorizations` accepts the existing PurchaseRequest fields only. Use a valid JWT issued for the configured audience; its `sub` must have a registry mapping. Acquirer/caller identity and permissions do not come from headers or body supplied by the test client. Unknown JSON fields, including network fault overrides, are rejected. API responses contain only outcome/reference, not journal contents or issuer truth.

Example body:

```json
{"merchantRef":"MERCH-SIM-001","terminalRef":"TERM-SIM-001","channelPaymentReference":"ORDER-001","amount":10.00,"currency":"USD","credentialRef":"SIM-APP-001","entryMode":"SIMULATED_CONTACT","cvmIndicator":"SIMULATED_VERIFIED","cryptogramPresent":true,"riskIndicator":"PASS","priorReference":null}
```

HTTP 200 carries a business result, including processor rejection and uncertainty. Unknown/unregistered identity is 403, malformed payload 400, unsupported path 404, infrastructure failure 503. After 503 or timeout, retry the SAME business reference; never invent a new purchase reference to resolve uncertainty.

### SAM fault exercises

`NETWORK_FAULT` is a Mastercard Lambda operator setting: NONE, REJECT_BEFORE_ISSUER, UNAVAILABLE, DROP_RESPONSE, MALFORMED_RESPONSE, MISMATCHED_RESPONSE, LATE_RESPONSE. It cannot be selected by an HTTP caller. `DROP_RESPONSE` invokes and journals the issuer decision before suppressing delivery. `SIM-DEC-*` exercises issuer decline; `SIM-TMO-*` exercises issuer no response. Logical delays do not sleep or claim real AWS scheduling fidelity. Failure configurations are deterministic fixtures, not scheme rules.

![Operation A AWS implementation](architecture/operation-a-aws.png)

[PNG: Operation A AWS implementation](architecture/operation-a-aws.png)

Editable diagram source: [`architecture/operation-a-aws.mmd`](architecture/operation-a-aws.mmd).

The editable scoped diagram is `architecture/operation-a-aws.mmd`, with matching `operation-a-aws.png` export; the imported upstream C1/C2 and PNG links remain proposals for the broader A/B/C system. Do not label them as the deployed topology.
