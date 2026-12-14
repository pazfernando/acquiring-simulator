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

Use `PLAN` for inspection or `APPLY` to plan first and request owner review in the same run. The [test demo ADR](ai-sdlc/work-items/WI-ACQ-OBS-001/adr-test-demo-saved-plans-20261213.md) permits a temporary state-protected plan for new stacks and updates. CI still reports **Test not deployed by CI** while `pending-first-provisioning` is checked in. Manual dispatch neither reads nor changes that lifecycle.

### Before dispatch

Use the canonical repository's **terraform** `workflow_dispatch` on protected, current `main`, `target: test`, first run attempt. With separate authorization, confirm actual required checks/review for `main` and the `test` Environment's main-only deployment policy. Confirm the existing role's scoped permissions and trust for the repository-issued immutable subject (`repo:pazfernando@819418/acquiring-simulator@1464183820:environment:test`, audience `sts.amazonaws.com`). Confirm cross-environment and out-of-band writer isolation. These are provider controls and readbacks; the YAML alone does not verify them.

Both operations use the exact `test` Environment's `AWS_ROLE_ARN` and `AWS_ACCOUNT_ID`. A role may have a custom path. The job compares each value with a fingerprint taken outside any Environment; an equal value, missing proof, invalid role or cross-account ARN stops the route. A repository-level production value can coexist when the bound test value is provably different. No `OIDC_SUBJECT` variable is consumed. Terraform leaves the existing deployment identity and GitHub OIDC provider outside test state.

### PLAN

Set `AWS_REGION=us-east-2`, the existing `TF_STATE_BUCKET` and a dedicated test `TF_STATE_KEY`. The workflow never provisions, imports or configures the backend bucket. It checks owner, region, versioning, SSE-S3, public access controls and version history. Only a complete listing with no state history allows a new stack. Existing state requires a bounded, encrypted read of the current version with valid lineage and serial. Deleted state, an active writer, ambiguous or truncated history, denied reads and changed versions stop the run.

#### Exact `test` Environment settings

PLAN requires **34 variables and one secret** (previously 40 and one). Custodial PLAN and APPLY require **36 variables and one secret** (previously 42 and one). Including all conditional settings: **43 variables and one secret** instead of 49 and one. The only dispatch fields are `target` and `operation`. Use these names directly, without environment prefixes or aliases:

| Required variables | Names |
| --- | --- |
| Identity and state (5) | `AWS_ACCOUNT_ID`, `AWS_ROLE_ARN`, `AWS_REGION`, `TF_STATE_BUCKET`, `TF_STATE_KEY` |
| Hosts and zone (7, reported configured) | `API_FQDN`, `CONSOLE_FQDN`, `AUTH_FQDN`, `WS_FQDN`, `ACL_FQDN`, `PROCESSOR_FQDN`, `DNS_ZONE_ID` |
| Certificates (6) | `API_CERTIFICATE_ARN`, `CONSOLE_CERTIFICATE_ARN`, `AUTH_CERTIFICATE_ARN`, `WS_CERTIFICATE_ARN`, `ACL_CERTIFICATE_ARN`, `PROCESSOR_CERTIFICATE_ARN` |
| Identity and runtime (8) | `CONSOLE_AUDIENCE`, `ACL_AUDIENCE`, `SIMULATOR_AUDIENCE`, `WS_AUDIENCE`, `DEMO_SUBJECT`, `KEYCLOAK_IMAGE_DIGEST`, `CONNECTIONS_TTL_ATTRIBUTE`, `AVAILABILITY_ZONES` (JSON pair) |
| Synthetic dependencies (6) | `ACL_BACKEND_LAMBDA_INVOKE_ARN`, `PROCESSOR_BACKEND_LAMBDA_INVOKE_ARN`, `ACL_TRUSTSTORE_URI`, `ACL_TRUSTSTORE_VERSION`, `PROCESSOR_TRUSTSTORE_URI`, `PROCESSOR_TRUSTSTORE_VERSION` |
| Publication (2) | `CONSOLE_BUCKET_NAME`, `LAMBDA_PACKAGE` (JSON below) |

The secret is `HISTORY_CURSOR`. Custody adds `PRIVATE_BUCKET` and `LEGACY_STATE_BUCKET_NAMES`. Conditional variables: `ALARM_TOPIC_ARN`, `BOOTSTRAP_ADMIN_SECRET_ARN`, `SERVICE_SUBJECTS`, `ACL_IDENTITY`, `ENABLE_LIVE_TRACE`, `LIVE_DEMO_CONTEXT`, `CONSOLE_RELEASE_SHA256`. See [stack formats](../infra/terraform/README.md#required-inputs-fail-closed). Leave LIVE and console release inactive for a new stack. Backend names come only from distinct, same-account, regional API Gateway Lambda invoke ARNs with positive numeric versions.

For the 16 reported duplicate names and any future overlaps, compare the outside and bound views before OIDC and again at execution. Equal nonempty variable values cannot prove Environment origin and block even if intentionally identical; resolve externally. The sole fixed region is validated as `us-east-2` regardless of scope. `PRIVATE_BUCKET` must be absent outside `test`; an outside cursor secret blocks the route by presence alone. No cursor value or digest is exported. Freeze settings through review and execution; independently verify actual Environment enrollment, permissions and external dependencies. No settings discovery permission is assumed.

Use `TF_STATE_KEY` matching `(?:[A-Za-z0-9_-]+/)*test/(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_.-]+\.tfstate` in full (maximum 1024 bytes including `.test-release`). Set `CONNECTIONS_TTL_ATTRIBUTE` and Environment secret `HISTORY_CURSOR` (JSON with exactly `key_id` and `key_b64`; nonempty ID, base64 key of at least 32 decoded bytes).

`PLAN` ends after planning. Without custody or verified retention, a diagnostic can report changes without saving a plan. Missing historical exclusions with configured custody block `APPLY`. Invalid or conflicting bindings stop the run. Terraform takes its native lock in every mode. Diagnostic and unchanged plans never request approval or enter APPLY.

#### First ZIP, separately authorized

1. Confirm the existing private versioned **test release** bucket, its dedicated writer scope, SSE-S3, public blocks and existing role access for bucket checks, version listing, conditional put and version readback. Verify exclusions first: the five identity/state variables above, `CONSOLE_BUCKET_NAME`, both truststore URIs, reviewed `LEGACY_STATE_BUCKET_NAMES` and any `PRIVATE_BUCKET`. Missing access, bucket, certificates, synthetic backends, truststores, approved identity or image are external gaps; stop rather than bootstrap or grant permissions.
2. Only with separate authorization, Fernando dispatches **stage-initial-zip** on current protected `main`, first attempt, with `authorization` exactly `STAGE:test:<release-bucket>:<ci-run-id>:<artifact-id>:<release-manifest-sha256>`. Use successful first-attempt push CI for that commit. This is a separate writer under the same lock and test role. It verifies the bundle and conditionally stages only its Lambda ZIP at `releases/test/<manifest-sha256>/lambda.zip`. Prior history or uncertain completion requires private reconciliation, never blind overwrite. PLAN never stages release objects.
3. Separately enroll the verified non-secret `LAMBDA_PACKAGE` receipt: exactly `bucket`, `key`, `version`, `sha256_b64` (canonical ZIP SHA-256), `run`, `artifact_id`, all strings. The key binds the manifest digest. The receipt supplies the release bucket and all four artifact slots. For unchanged code, reuse the exact installed common coordinates; the two CI IDs may be omitted together. If installed slots differ, stop and reconcile before planning. No new CI download is needed for unchanged code. Changing the receipt invalidates review.

### Private review and APPLY

**Provider verification required before use.** Under separate authority, verify that `test-apply-approval` exists with **Protected branches only**, Fernando (`pazfernando`, user ID `819418`) as sole Required reviewer, self-review prevented and administrator bypass disabled. The workflow additionally requires the current protected `main` SHA at checkout and rechecks it during execution. Null, missing and custom branch policies are refused. Keep this Environment free of AWS configuration, variables and secrets. Confirm a different authorized human can dispatch, freeze settings through execution and independently demonstrate that bypass cannot produce an indistinguishable owner approval in [run review history](https://docs.github.com/en/rest/actions/workflow-runs#get-the-review-history-for-a-workflow-run). History alone cannot prove that distinction.

Only a changed, savable `APPLY` plan reads the [review Environment](https://docs.github.com/en/rest/deployments/environments#get-an-environment) before upload. Its numeric ID, protection rule IDs, reviewer, policy, update timestamp, wait timer if present and bypass verification are fingerprinted with the commit and run. Compare the IDs, controls and gate SHA-256 in the summary with the expected configuration. The gate fingerprint travels directly from PLAN to APPLY and is also included in the review digest. A replacement or observed change invalidates the run; start over after independent verification.

The readback must report `can_admins_bypass: false`. The key is not guaranteed by the published schema. **Only if omitted**, a separately reviewed, protected-main `.github/test-apply-approval.json` may attest to this setting. No attestation ships by default. Require `can_admins_bypass` (boolean false), `expires` (future Unix seconds), `evidence_sha256` (lowercase SHA-256 of the independently reviewed private settings evidence) and `snapshot_sha256` (lowercase SHA-256 of the complete parsed Environment response serialized with Python `json.dumps(response, sort_keys=True, allow_nan=False)` in UTF-8 without a trailing newline). Require a provider `updated_at` and a short validity window covering review and execution. Independently verify evidence content and provenance before merging the attestation; the helper checks the binding and expiry, not the private evidence itself. Renew after any change. This cannot override true, null, a denied read, other missing protections or absent native approval. Never supply this through dispatch or include private evidence in Git.

Set `PRIVATE_BUCKET` **only** in `test` after verifying the existing custody location in the test account (`us-east-2`, SSE-S3, versioning, public access blocked). Confirm state-equivalent access for the existing writer and state-authorized reviewers only, encrypted transport and temporary storage, and isolation from application, historical and state buckets. Check actual grants and retention externally; workflow readbacks alone cannot establish every effective grant. Never put plan contents, state or private inputs in Git, logs, outputs, tickets or GitHub artifacts.

Verify existing enabled, unconditional day-based expiry for current and noncurrent versions at the exact `first-test/<TF_STATE_BUCKET>/stack/plans/` prefix, with no retained version count. Confirm no holds or other barriers to removal. The writer must be able to read lifecycle configuration and version history and remove individual plan versions only. Do not broaden deletion rights. Leave custody unset if these prerequisites are unconfirmed.

`LEGACY_STATE_BUCKET_NAMES` is optional for PLAN. For custody and APPLY supply the reviewed JSON list of historical and recovery buckets (`[]` only if confirmed none). Omission never asserts an empty set. Invalid lists or known overlaps fail even for diagnostics. State and custody must be distinct from each other, historical buckets, console, release and both truststores. Confirm external denial of recovery access even for diagnostic runs.

Confirm all writers respect locking. Fresh stacks allow only managed creates. Existing stacks also allow unchanged resources and reviewed in-place updates. DNS and console bucket absence checks apply to creates; DNS overwrite stays disabled. Imports, moves, drift, replacements, deletes and manual console release activation are refused. Unchanged Lambda code needs no installation evidence.

1. A maintainer other than Fernando dispatches `APPLY` once. PLAN conditionally writes `first-test/<TF_STATE_BUCKET>/stack/plans/<plan-run-id>.tfplan` and publishes a sanitized summary. The writer lock is released during native review. A previous `PLAN` cannot be promoted.
2. Fernando checks the commit, run, target, change counts, expiry and hashes in the summary. Review the sole version privately with pinned Terraform. Compare its SHA-256 and expiry, and inspect every change, dependency, identity and backend. The review digest binds the plan hash, private version and expiry, run, commit, account, role, backend version/lineage/serial, custody, parsed inputs and observed dependency code hashes. Remove private review copies immediately after review.
3. In that run, use **Review deployments** for `test-apply-approval`. Reject any discrepancy. On gate success APPLY reacquires the same writer lock in `test`. Before requesting OIDC and again before reservation it checks the rules, current run and one unambiguous native owner approval for the exact Environment using `actions: read`. Missing evidence, rejection, API errors or retries block APPLY. Never rerun a job to reuse a plan.
4. For Lambda installs the writer revalidates CI provenance at that commit and compares the reviewed SSE-S3 object version, size and checksum with the verified CI bundle before reservation. Missing or expired CI evidence blocks installation.
5. APPLY reads the exact version, checks the digest before rendering and rechecks the backend and expiry. After reserving `attempts/<plan-run-id>/start`, it deletes that plan version and verifies empty history **before** applying the private runner copy. It never replans. A confirmed `success` beside `start` permits a new plan, never reuse. Legacy reservations, deleted records or incomplete attempts block further custodial runs pending separate reconciliation.
6. Check the sanitized removal confirmation. Expired plans are unusable. For expiry, abandonment, cancellation or uncertain cleanup, verify lifecycle removal of all versions privately; expiration can leave noncurrent bytes pending asynchronous removal. Record only run ID, time and cleanup outcome. Reconcile any remaining copies privately. A delete marker is not proof of removal.

#### Failed APPLY and emergency state

The 24-minute job starts a conservative 1,200-second clock before checkout and OIDC. Allow at most 120 seconds to reach reservation, 90 for reservation and verified deletion, 720 for APPLY (including lock wait), 60 for interrupt cleanup, 180 for recovery (12 seconds per check/write), and 30 margin. The helper checks remaining time before reservation and again before APPLY. This is a ceiling, not evidence that Aurora and CloudFront will finish. If timings do not fit, stop for an owner decision on the operating window. A failure after reservation is an incident even if APPLY never started.

Stop all writers. Keep attempt records, locks and every state version. Confirm plan cleanup separately. If Terraform leaves `errored.tfstate`, the run fails even if Terraform exits zero. Look up `incidents/<apply-run-id>/errored.tfstate` under the same stack prefix in private custody, then in the dedicated test state bucket. Both destinations require fresh private-bucket checks and an encrypted conditional write with version and checksum confirmation. The fallback uses only existing access. Before authorizing APPLY, confirm both destinations restrict recovery data to approved principals and retain incident versions. The incident object is never the active state.

If neither write is confirmed, the job reports runner-only recovery. The restricted copy is under `$RUNNER_TEMP/first-recovery-*/errored.tfstate` (original private Terraform root if relocation failed). Hosted runner cleanup can destroy it; cancellation, forced termination or an outage of both destinations can prevent durable recovery. Check both private locations for ambiguous writes. Never print, attach, commit or publish state. Under separate recovery authority, secure any remaining copy privately, compare checksums, lineage, serial, lock ownership and actual resource identities against backend versions, then review a reconciliation plan. If state is missing or ambiguous, escalate for reconstruction. Do not force-unlock, push state, remove the reservation or redispatch as fresh.

## Automatic test release prerequisites

Keep automatic release pending until independent backend, identity and permissions readback, QA, Security and human decisions are complete. The following enrollment is for automatic delivery only.

Copy the [inventory example](../infra/terraform/examples/test-release-inventory.example.json) and [stage policy example](../infra/terraform/examples/test-stage-policy.example.json) into a private directory outside the checkout. Use independently verified post-apply state for the test account and backend bucket/key/lineage, the exact bound role ARN, distinct versioned publication buckets and both synthetic dependency ARNs and code digests. Dependency `owner_ref` is a shareable immutable ID of 1–32 ASCII characters, with a letter-only first segment and optional hyphen-separated alphanumeric segments (for example `ACL-123`). Pin `runtime_plan_sha256` only for a separately reviewed runtime delta.

Prepare the exact UTF-8 `TEST_STACK_INPUTS` privately (`0600`). It includes the test target, backend and publication bindings, versioned dependency references, plus reviewed live-trace demo context, service subjects and ACL identity references. Leave out producer-supplied Lambda artifact coordinates and `test_console_release_sha256`. Use finite JSON numbers, omit state CMK fields, and explicitly list `legacy_state_bucket_names` (`[]` if none). Omit `github_oidc_subject`, `create_oidc_provider` and `existing_oidc_provider_arn`.

```sh
python3 -B scripts/prepare_test_release_inputs.py \
  --inventory /private/test-release/inventory.json \
  --stage-policy /private/test-release/stage-policy.json \
  --stack-inputs /private/test-release/stack-inputs.json \
  --test-account "$VERIFIED_TEST_ACCOUNT_ID" \
  --output-dir /private/test-release/candidate
```

The helper computes `stack_inputs_sha256` over the exact private bytes; omit that field from the inventory draft. After independent review and separate authorization, place the unchanged public files at `infra/terraform/test-release-inventory.json` and `infra/terraform/test-stage-policy.json`. Bind their SHA-256 values using `APPROVED_TEST_INVENTORY_SHA256` and `APPROVED_TEST_STAGE_SHA256` exclusively in `test`, and preserve the exact private bytes in the `test` secret `TEST_STACK_INPUTS`. The role in the inventory is evidence compared against `AWS_ROLE_ARN`; it cannot choose the assumed role. Confirm secret scope through authorized metadata readback. Do not commit or log the private JSON.

The release writer still requires a reviewed smoke runner, isolated staged preview, approved synthetic identity and authoritative admission/dispatch evidence. No hosted smoke is implemented by the manual Terraform path. The writer takes a conditional `.test-release` reservation and keeps it after an interrupted attempt. Reconcile state and serving readback before any separately authorized recovery; the candidate runtime may be installed while the previous console prefix is still active.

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
