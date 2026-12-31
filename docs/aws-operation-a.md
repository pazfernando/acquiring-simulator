# Operation A: AWS implementation and local verification

> **Current TEST delivery:** [Foundation and Application](delivery-groups.md). This supersedes single-state, shared-writer, trigger and teardown instructions below. Historical diagnostics remain context, not activation authority.

This is a synthetic CP authorization slice, not an AWS deployment or a certified network integration. See [PROJECT.md](ai-sdlc/PROJECT.md), [PRODUCT_CONTEXT.md](ai-sdlc/PRODUCT_CONTEXT.md) and the [architecture update](ai-sdlc/work-items/WI-ACQ-AUTH-001/aws-architecture-update.md) for execution facts, source routing and the approved scope.

**TEST technical checks.** Each REST root must map to its own API and `v1` deployment. IAM-authenticated POST resources are literal: `/console/v1/authorizations` (ACL) and `/internal/sim-iso87a/v1/authorizations` (Processor). The ACL domain also exposes the [signed GET /version integration probe](delivery-groups.md#fresh-test-login-and-purchase-free-integration). Check the processor → network → issuer function ARNs, including region, account and target qualifier. Check the Keycloak primary rollout and the running task's service, revision and image digest. These are technical checks, not browser acceptance or a purchase. See [current limits](ai-sdlc/work-items/WI-ACQ-PROMOTION-001/operations.md#installation-and-teardown).

## Build and test

```sh
export JAVA_HOME="$HOME/.local/opt/jdk-25"
"$HOME/.local/opt/maven/bin/mvn" test package
```

`target/lambda/` contains top-level compiled classes/resources and dependencies in `lib/`, suitable for the SAM template's CodeUri. The Spring Boot executable jar remains a separate local harness; do not upload its nested layout as the Lambda artifact. Unit tests mock Lambda transport; integration tests use disposable DynamoDB Local and PostgreSQL containers plus local SQLite. No AWS account is contacted by those tests.

## Infrastructure (not applied)

`infra/template.yaml` defines HTTP API JWT validation, three Java 25 ARM64 Lambdas, two on-demand DynamoDB tables, scoped IAM, API throttling and seven-day log retention. JWT issuer/audience have no permissive defaults. Processor can invoke only Mastercard and cannot read issuer truth; Mastercard can invoke only Issuer. The account's operators must restrict direct function invocation because event requestContext is trusted only at the API Gateway/IAM boundary. Independent Security review remains required. The TEST preview uses the separate [Terraform stack](../infra/terraform-stack/envs/stack).

<a id="manual-test-terraform"></a>

## TEST installation and manual teardown (local design, 27 December)

![TEST Operation A access and evidence paths](architecture/operation-a-test.png)

[Editable TEST diagram](architecture/operation-a-test.mmd) · intended topology, not deployment evidence. All TEST AWS access is through protected GitHub Actions with the existing OIDC role. The direct SAM example below is a separate harness, never a TEST setup path.

**Hosted execution requires separate authorization.** Successful protected `main` push CI starts **deploy-test** (`deploy-product.yml`) automatically. [The shared orchestrator](delivery-groups.md#release) serializes the selected groups, Foundation before Application. An eligible reviewer, possibly the initiator, must explicitly approve **each selected group** in `test` before its OIDC or planning. This permits real changes; never reuse preview consent.

TEST INSTALL uses the shared `github-oidc` role without an IAM isolation audit. Native concurrency covers cooperating jobs only. Cross-target denial and exclusive writes are unverified. PROD and teardown readiness are independent of INSTALL.

After review, `terraform.yml` rechecks protections, tip, CI attempt, bundle and TEST settings before using the existing role. Application requires the encrypted TEST state created by the [first approved Foundation job](delivery-groups.md#first-use-of-the-test-backend). Native locking creates and removes a transient S3 `.tflock`. The approved job saves one private locked stack plan and applies those exact bytes once, even on no-op. It requires a consistent PLAN exit (0 or 2) and zero removals in Terraform’s native summary. This rules out deletions and replacements. Incorrect creates or updates may be detected only after writes. The direct ZIP and console assets are the installation. Readiness and purchase-free smoke, including anonymous denial and signed GET `/version`, are mandatory. `DEPLOYED` does not establish browser acceptance.

**Current authority:** [Operations and blockers](ai-sdlc/work-items/WI-ACQ-PROMOTION-001/operations.md#installation-and-teardown). Teardown alone is manual and destructive, one target per approval. PROD delivery remains disabled. Earlier manual deployment, second writer, staging and plan-transfer procedures below are historical references only.

### TEST delivery decision

**Fernando Paz · 20 December 2026 · TEST only.** A failed apply may leave valid but incomplete state. Keep one versioned [TEST configuration](../infra/terraform-stack/envs/stack/main.tf) and separate private inputs. Preserve addresses, indexes, regions, provider aliases, backend and lock file. Terraform owns refresh, dependencies, counts, unknowns, locking and lifecycle. The workflow verifies the candidate and target, checks ownership and proposed effects, then verifies actual readiness before release. State is the only persistent deployment control record.

This supersedes conflicting [saved-plan](ai-sdlc/work-items/WI-ACQ-OBS-001/adr-test-demo-saved-plans-20261213.md), [first-install](ai-sdlc/work-items/WI-ACQ-DELIVERY/adr-test-first-install-20261218.md) and [full-plan](ai-sdlc/work-items/WI-ACQ-DELIVERY/adr-test-full-infra-plan-20261218.md) procedures and the changed-plan approval clause in the [IAM and issuer decision](ai-sdlc/work-items/WI-ACQ-DELIVERY/adr-test-iam-issuer-20261218.md). Those deployment instructions are historical. Keep service identity and issuer-only signing. No storage-first step, reservations, saved-plan transfer or second approval. Each protected APPLY attempt requires its own prior authorization and fresh private plan. The [private plan exception](#private-test-plan-and-apply) applies only to necessary prior-state origin material under state-equivalent protection.

### Finding a TEST failure in Actions

Open **Inspect or apply the private TEST plan** and expand the last group. Both modes run `init`, `validate`, `plan` and `show`. Only authorized APPLY consumes that same plan once (including exit 0), then reads `output`. Never regenerate or transfer a plan.

Read the command exit and the accompanying annotation together. Only `plan` accepts exit 2. A successful command followed by a failed validation, cleanup or recovery group is a failed run. Check the Actions job conclusion for cancellation or expiry. Neither exit 124 nor 137 proves a timeout. Check state, locks and recovery evidence privately before taking further action.

Actions limits the entire writer to 80 minutes, including other steps. Terraform has no separate command timer. Both lock waits remain 60 seconds. On cancellation the shell forwards an interrupt to Terraform, waits for it to exit and cleans up remaining providers in its process group. Forced runner termination can prevent cleanup and recovery.

Terraform diagnostics use `repo infra/terraform-stack/…` for matching checked-in declarations and `scratch` for runner-only paths. For an unreadable module, check the relative module links. For a missing input, compare the prepared input names with the root variables.

Terraform diagnostics are sanitized allowlists, not raw prose. APPLY (`scripts/stack-checks.sh`) shows up to 32 error diagnostics; PLAN reports the total error count and at most three examples. Both retain only approved summary or message text and validated tracked locations. An unclassified APPLY diagnostic is shown as `Unrecognized diagnostic; text withheld`; an unknown PLAN summary is shown as `Summary withheld`. For those unknown cases, bounded non-sensitive provider fields may be retained: a recognized operation (APPLY's approved operation list; in PLAN only HTTP API `CreateAuthorizer`/`UpdateAuthorizer`, REST `UpdateStage`, and IAM/KMS operations), a valid three-digit HTTP `StatusCode`, and an allowlisted exception code; any other exception is shown as `exception withheld`. APPLY may append fixed approved explanations for specific errors. Arbitrary identifiers, ARNs, secrets, URLs, provider input and unapproved text are never printed, and raw summary/detail prose is not promised. If no safe wording remains, only the withheld label remains.

`IAM: CreateRole — HTTP 403 — AccessDenied` describes one Terraform diagnostic. It does not independently confirm an AWS call or identify the necessary permission. Check the target and session privately. A direct readback label such as `s3api get-bucket-ownership-controls` identifies the command the guard actually requested. Never infer the failed operation from progress. If no useful category or location survives, reconstruct the bound revision offline using synthetic inputs. Do not replay APPLY or assume an IAM denial.

Never paste raw logs, state, inputs or plans into a ticket. The runner discards private diagnostics with scratch and does not upload them. **NT-SEC-01:** the 4 MiB per-stream parsing limit does not cap bytes written. A noisy provider can compete with emergency state for runner disk. Assess scratch headroom against representative peak output during hosted readiness review.

### Before dispatch

Dispatch `deploy-product` on protected, current `main`. The deployment attempt is independent of the CI attempt that produced the candidate. GitHub Required reviewers on `test` alone governs human approval, including who may review a run they initiated. The scripts verify the caller, revision and active run attempt, not the identities of the initiator or reviewers. With separate authorization, confirm actual required checks/review for `main` and the `test` Environment’s deployment restrictions. Confirm the existing role's scoped permissions and trust for the repository-issued immutable subject (`repo:pazfernando@819418/acquiring-simulator@1464183820:environment:test`, audience `sts.amazonaws.com`). Confirm cross-environment and out-of-band writer isolation. These are provider controls and readbacks; the YAML alone does not verify them.

Both operations use the exact `test` Environment's `AWS_ROLE_ARN` and `AWS_ACCOUNT_ID`. A role may have a custom path. The job compares each value with a fingerprint taken outside any Environment; an equal value, missing proof, invalid role or cross-account ARN stops the route. A repository-level production value can coexist when the bound test value is provably different. No `OIDC_SUBJECT` variable is consumed. Terraform leaves the existing deployment identity and GitHub OIDC provider outside test state.

### PLAN

Set `AWS_REGION=us-east-2` (Ohio) for workloads, the existing `TF_STATE_BUCKET` and a dedicated test `TF_STATE_KEY`. The workflow never provisions, imports or configures the backend bucket. Versioning is optional for this external TEST backend only. The workflow checks owner, region, SSE-S3, public access controls and available history. Only complete listings without state or contrary deployment evidence permit a new stack. Without versioning, lost state may be undetectable and unrecoverable. Stop and reconcile privately if loss is suspected.

#### Exact `test` Environment settings

These are the seven ordinary TEST settings. Both operations cover networking, data, runtime IAM, DNS, server certificates, API, console, WebSocket, Keycloak, both REST integrations and observability. [First-use discovery and refusal reasons](test-installation.md) are automatic; no local session or separate foundation command. The reviewed [supply pins](../infra/terraform/test-diagnostic/supply.json) select LIVE and the Linux amd64 Keycloak manifest. Account availability and running identity require actual readback.

Use a lowercase `BASE_DOMAIN` without a wildcard or trailing dot. The test workflow adds `api`, `console`, `auth`, `ws`, `acl` and `processor` as single labels. It derives `acq-sim-test-console-<account>-us-east-2` and uses `expiresAt` for connections. Full stack state must identify the test journal in the bound account and region. The workflow discovers the external bucket location independently with the expected owner, then binds and rechecks that region for backend initialization, state and release reads. An explicit null location means `us-east-1`; missing evidence blocks execution. Never migrate state or change the external bucket.

| Required variables | Names |
| --- | --- |
| Identity and state (5) | `AWS_ACCOUNT_ID`, `AWS_ROLE_ARN`, `AWS_REGION`, `TF_STATE_BUCKET`, `TF_STATE_KEY` |
| Hosts and zone (2) | `BASE_DOMAIN`, `DNS_ZONE_ID` |

Discovery checks the exact public zone and host collisions. It preserves each known Ohio subnet index and fills only missing positions from available zones. The `*.BASE_DOMAIN` wildcard needs two ACM identities: `us-east-1` for the CloudFront viewer and `us-east-2` for the five regional hosts. Discovery lists all seven ACM key types across all pages and checks account, region, ARN, full wildcard SAN coverage and Amazon issuance type. A managed wildcard keeps its address, ARN and primary name. A unique external certificate stays external. PLAN counts candidates regardless of key algorithm or status, even when those fields are unavailable. Failed reads, missing managed identities, contradictory SANs and ambiguous ownership are not absence.

Only confirmed absence permits requesting a certificate in that region. For mixed reuse, discovery passes the external wildcard challenge (name, type and target) when available, even if DNS is missing. PLAN can inspect missing evidence. Conflicting records stop discovery; Terraform rejects contradictory evidence when its preconditions resolve. Terraform checks the wildcard, CNAME type, exact zone, ACM target and regional agreement before creating one missing record with overwrite disabled. A matching external CNAME stays read-only.

If a managed certificate has no validation option yet, Terraform plans no new shared CNAME. A new certificate with a planned option can still supply its DNS values during APPLY. If the record is already managed and an option disappears, `prevent_destroy` stops the plan. Check ACM and state ownership privately; do not remove the record to retry.

Immediately before APPLY, the writer rechecks key compatibility and status evidence for every existing certificate, including managed certificates. External certificates must be issued and currently valid. Mixed reuse also requires a successful external challenge matching the plan. Terraform owns managed validation and issuance dependencies. After APPLY, both live certificate outputs must match the expected identities, be issued and satisfy `NotBefore <= now < NotAfter`. After any versioning propagation wait, the release session repeats the live issuance and validity checks on the same state-bound ARNs before publishing. There is no extra minimum lifetime.

For both regional and viewer certificates, readiness accepts RSA 2048 (`RSA_2048` or `RSA-2048` in the certificate description) and `EC_prime256v1`.

PLAN shows sanitized actions, counts, unknown fields and write restrictions. The GitHub summary lists drift separately from proposed actions, with sanitized addresses and changed top-level field names only. It hides string indexes and groups unlisted fields under `other`. Terraform evaluates the [versioned TEST root](../infra/terraform-stack/envs/stack/main.tf), refreshes the graph, expands instances and resolves dependencies. A partial state, missing release outputs or a pending validation is not a deployment verdict. Neither PLAN nor the presence of state proves installed software ownership.

APPLY rejects unauthorized drift, deletion, replacement, import, moves, retargeting and unsafe ownership changes. Existing DNS aliases and TLS attachments must retain known destinations. New bindings may depend on pending values. For console policy and configuration creates, see [ownership checks](test-installation.md#reading-a-refusal). An unsafe public route or listener stops writes even if the action summary was produced.

Clearly owned partial state, including storage alone, permits inspection. It does not authorize repair or empty recreation of missing data. Existing managed release storage requires all six verified no-ops before writes. Preserve the issuer key; a missing policy can be created, never redirected to a different key. Verify live installed code before changes; an inactive installation may have only some stack functions. After apply, require complete state, REST routes, outputs, issued certificates and verified storage before release. On conflicts, interrupted operations or uncertain effects, reconcile state and live resources privately before a protected retry.

**Hosted verification pending.** Manual certificate and AZ overrides are refused. Both operations use the same regional discovery rules. The validated auth host determines `https://auth.<BASE_DOMAIN>/realms/acq-test`. The TEST realm template defines two audiences (`acq-test-console`, `acq-test-observation`) and the demo subject `acq-test-console-demo`. These values alone cannot authenticate a presenter. The protected TEST revision enables LIVE and its fixed synthetic context, including on initial creation. Service authentication is independent. Each history GET checks the ordinary HTTP login and exact server-defined POS scope before and after reading.

Follow the [TEST IAM and issuer decision](ai-sdlc/work-items/WI-ACQ-DELIVERY/adr-test-iam-issuer-20261218.md) and [TEST Keycloak hosting decision](ai-sdlc/work-items/WI-ACQ-DELIVERY/adr-test-keycloak-quay-20261218.md). Verify the running Fargate task against the official Quay Linux amd64 manifest and check presenter JWTs. Console and ACL sign the exact HTTPS POST, body, profile where applicable and C1 assertion reference using their distinct execution sessions. Check Gateway caller, exact server-defined POS scope and request binding independently. No service tokens, mTLS, administrative realm comparison or out-of-band keys. Stop on incompatible state.

For a first purchase, start live trace for the new console or launcher payment reference before submitting once. A validated TEST observation lease can receive a zero-head subscription acknowledgment before the payment exists. This grants no history access. Delivery still requires an exact matching recorded owner and terminal. Acceptance requires a live event for that same purchase; the acknowledgment and HTTP recovery do not count.

**[Presenter expiry](ai-sdlc/work-items/WI-ACQ-DELIVERY/adr-test-presenter-expiry-20261219.md).** Keycloak session withdrawal alone may leave issued TEST access usable until its original expiry. Reassess historical FI-01 against this cutoff and all remaining access controls. Hosted verification remains outstanding.

Sign out to clear this tab and attempt issuer logout. If access ends during a purchase, keep the original reference. Sign in again and use authorized history; do not resubmit or infer a decline. Verify that a delayed reply cannot populate the result or tab history after expiry, sign-out or a replacement login.

Read `/console/v1/transactions/{id}/events?after=0&limit=50` through the console API. Only `after` (default 0, 1–12 digits) and `limit` (default 50, 1–100) are supported. Each GET observes its own head. Advance to `coveredThrough` only on contiguous progress with more to read. Stop on gaps or stalls. A page does not establish earlier coverage or a payment result. WebSocket connectivity is independent.

No pagination key or read-pass grant is provisioned. Both Test operations stop before ZIP staging and initialization on legacy cursor state. Prior state and both plan sides are checked again during local plan validation. Leave resources and rows intact for separately authorized private reconciliation. Never print state or bypass the controlled path.

Standalone PLAN, full PLAN, APPLY and the product handoff require the effective `AWS_REGION` to be `us-east-2` (Ohio). The same value may be set outside the `test` Environment. The other six settings must differ from nonempty outside values. The workflow checks these bindings before OIDC and again at execution. Retired settings, including host overrides and cursor secrets, are neither read nor fingerprinted. Freeze settings through review and execution; independently verify actual Environment configuration, permissions and external dependencies. No settings discovery permission is assumed.

Use `TF_STATE_KEY` matching `(?:[A-Za-z0-9_-]+/)*test/(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_.-]+\.tfstate` in full (maximum 1024 bytes including `.tflock`).

Choose the existing `test` Environment in `target`. The route rejects every other value before the Environment job. Both operations validate inputs before requesting AWS identity. Conflicting bindings or malformed known exclusions stop the run. Terraform takes its native lock in every mode. Only standalone PLAN skips APPLY.

#### First ZIP from protected CI

Follow the [TEST delivery decision](#test-delivery-decision). No manual AWS step. The existing role needs location, owner controls, public blocks, policy/status, encryption, lifecycle and versioning reads and narrowly scoped creation and configuration for the derived ZIP bucket only. Require restricted package listing, exact version and checksum reads and conditional writes. No deletion, policy bypass or self-grant. Check the actual TLS and role restrictions, BucketOwnerEnforced, all four blocks, AES256, Enabled versioning, no expiration and explicit nonpublic status. Conforming external storage stays external.

Only an owner-bound `GetBucketLocation` / `NoSuchBucket` with confirmed state absence permits creating release storage. Verify absence again before creation. Inspect clearly owned partial storage, but require six no-ops before writing to a previously managed stack. Missing storage, a missing journal or suspected data loss requires private reconciliation before effects. Leave legacy remote objects untouched.

Review the summary by address, action, changed fields and unknowns. Only approved field labels appear; “other” groups additional attributes for private inspection. A fixed local archive containing only `INACTIVE.txt` supplies three initial functions. Invocations may fail until installation. The writer verifies the archive and copies the pinned lockfile and static sources into private scratch. The derived realm JSON stays separate from Terraform code.

CI builds the bundle without AWS access. PLAN checks candidate provenance, hash and size without publishing. Inspection of managed storage does not depend on ZIP history or availability. After successful approved APPLY, verify complete state and storage, clear Terraform credentials and wait 905 seconds before any new ZIP publication, including after interruption. Only the separate release session may stage the package. Conflicts and uncertain effects require private reconciliation.

The dedicated `acq-sim-test-releases-<account>-us-east-2` bucket must be private, versioned, SSE-S3 and separate from state, recovery and console storage. Unverified storage, incomplete REST handlers or known historical collisions stop publication. Only `releases/test/<manifest SHA-256>/lambda.zip` is conditionally created. Reuse requires one current version, no deletion history and exact size and checksum readback. Reconcile uncertain writes before retry.

### Private TEST plan and APPLY

Terraform state is the only persistent deployment control record. Require complete version listings for the exact key and native `.tflock`, state read/write, conditional lock creation and lock removal, and lifecycle readback excluding expiry or transitions affecting either key. Retain `use_lockfile=true`, default workspace, encrypted writes and state isolation. Bind version or conditional null-version ETag, size and SHA-256, lineage and serial. Verify stable state before applying and unchanged state on no-op or advancing version and serial on change. No remote plan permissions, transfer, retention rules or tracking records are needed.

Keep the full plan (including necessary prior-state origin material) and derived files only in private, encrypted, isolated runner scratch under state-equivalent controls. Never export raw state, plans or inputs. Require verified cleanup before release. The 2,700-second Terraform session budget starts conservatively before setup. Before apply reserve 720 seconds for execution, 60 for interruption, 180 for recovery and 30 margin. Verify actual session duration before hosted use. Clear credentials before propagation and the separate 1,200-second `test-release` session.

#### Failed APPLY and emergency state

Stop writers on failure, interruption, missing cleanup confirmation or uncertain effects. Preserve state versions and locks. Terraform emergency state is moved outside scratch to a private runner directory, never written over the backend. Runner loss can destroy this only copy: protected recovery and encrypted runner disposal remain unverified hosted blockers. Reconcile actual resources, versions, grants, state and locks privately. No force-unlock, automatic rollback, destructive cleanup or blind retry.

After reconciliation, rerun PLAN or APPLY only if the original revision is still protected `main` and the candidate and target remain valid. Dispatch again for a different revision or candidate. PLAN only inspects. Each APPLY, including a retry or rollback, requires protected authorization before planning, a fresh single-use plan and a release handoff from that same attempt. Terraform handles state lifecycle metadata; the writer still rejects ambiguous identities, deletes and replacements.

## Product consumption and remaining blockers

TEST PLAN and APPLY do not probe for the absence of functions planned for creation. Terraform creates the three stack functions. With no serving generation, the release writer verifies their exact inactive bootstrap and calls `CreateFunction` for the four backends without first looking them up. A name collision stops deployment without adopting or overwriting the conflicting function. For updates, require one complete serving generation matching immutable staged assets and the protected versioned ZIP. Verify all seven code digests and configurations, aliases, revisions and grants before updates. Both sessions need scoped readback. Agreement among live hashes alone is insufficient. Stop on mixed or unproven installation.

Validate request scope before OIDC. Verify the actual caller, managed APIs and key after federation. Require exactly the listed methods and integrations in state, distinct API IDs, and each root mapping on its own `v1` stage and deployment. Refuse extra routes, service authorizers or a stage canary. Independently verify what the deployed stages actually serve. Three Terraform functions and four product handlers use the shared verified ZIP. Check the deployed key ARN digest and public key after APPLY, including no-op and again in the release session. Recheck task, actual REST bindings, private Lambda policies and issuer key controls during release. Do not infer permissions from Terraform.

Verify an empty or complete immutable candidate console prefix. Recheck protected main, active run, identity, state, artifact version, distribution and integrations. Install issuer, network, processor and ACL, then notifier, WS authorizer and console API with revision guards. Check all seven before conditionally publishing root assets, index last, and again after smoke. Reconcile any interrupted generation privately.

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
