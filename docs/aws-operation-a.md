# Operation A: AWS implementation and local verification

This is a synthetic CP authorization slice, not an AWS deployment or a certified network integration. See [PROJECT.md](ai-sdlc/PROJECT.md), [PRODUCT_CONTEXT.md](ai-sdlc/PRODUCT_CONTEXT.md) and the [architecture update](ai-sdlc/work-items/WI-ACQ-AUTH-001/aws-architecture-update.md) for execution facts, source routing and the approved scope.

## Build and test

```sh
export JAVA_HOME="$HOME/.local/opt/jdk-25"
"$HOME/.local/opt/maven/bin/mvn" test package
```

`target/lambda/` contains top-level compiled classes/resources and dependencies in `lib/`, suitable for the SAM template's CodeUri. The Spring Boot executable jar remains a separate local harness; do not upload its nested layout as the Lambda artifact. Unit tests mock Lambda transport; integration tests use disposable DynamoDB Local and PostgreSQL containers plus local SQLite. No AWS account is contacted by those tests.

## Infrastructure (not applied)

`infra/template.yaml` defines HTTP API JWT validation, three Java 25 ARM64 Lambdas, two on-demand DynamoDB tables, scoped IAM, API throttling and seven-day log retention. JWT issuer/audience have no permissive defaults. Processor can invoke only Mastercard and cannot read issuer truth; Mastercard can invoke only Issuer. The account's operators must restrict direct function invocation because event requestContext is trusted only at the API Gateway/IAM boundary. Independent Security review remains required. The first-provisioning workflow below uses the separate [Terraform design](../infra/terraform/README.md).

## First test provisioning

The checked-in lifecycle is `pending-first-provisioning`. Initial CI on protected `main` packages the candidate once and records commit, run ID, artifact ID and manifest SHA-256. It reports **Test not deployed by CI**. Normal PLAN and automatic releases require `ready`.

### Before dispatch

Use the canonical repository's **terraform** `workflow_dispatch` on protected, current `main`, `target: test`, first run attempt. With separate authorization, confirm actual required checks/review for `main` and the `test` Environment's main-only deployment policy. Confirm the existing role's scoped permissions and trust for the repository-issued immutable subject (`repo:pazfernando@819418/acquiring-simulator@1464183820:environment:test`, audience `sts.amazonaws.com`). Confirm cross-environment and out-of-band writer isolation. These are provider controls and readbacks; the YAML alone does not verify them.

Both phases and normal updates use the exact `test` Environment's `AWS_ROLE_ARN` and `AWS_ACCOUNT_ID`. A role may have a custom path. The job compares each value with a fingerprint taken outside any Environment; an equal value, missing proof, invalid role or cross-account ARN stops the route. A repository-level production value can coexist when the bound test value is provably different. No `OIDC_SUBJECT` variable is consumed. Terraform leaves the existing deployment identity and GitHub OIDC provider outside test state.

### Phase 1 — initialize the state bucket separately

Dispatch `BOOTSTRAP_PLAN` with the selected test role, `AWS_REGION=us-east-2`, dedicated `TF_STATE_BUCKET` and test `TF_STATE_KEY`. The bucket must return an explicit absence response; a collision, denial or unclear response blocks. The `bootstrap-sse-s3` root checks only creates for the dedicated bucket and its settings. A diagnostic plan uses disposable local state; an applyable plan uses a separate locked S3 backend in private custody. The existing role must have the specific read permission to establish absence and, only for an eventually authorized apply, the approved bootstrap permissions. No separate bootstrap role is selected.

Preserve bootstrap state at `first-test/<TF_STATE_BUCKET>/bootstrap/bootstrap.tfstate` in the private bucket. The stack backend uses a different state file. Never publish bootstrap state or use the legacy recovery root for this phase.

### Phase 2 — first stack plan

After approved bootstrap and bucket readback, dispatch `FIRST_PLAN`. The existing role checks owner, region, versioning, SSE-S3, public-access controls and a complete version listing. A prior state version, delete marker for state, active lock, unrelated object, denied read or truncated listing blocks the fresh path. Only completed native lock history on the exact test key is allowed. Never replay an attempted apply as fresh; preserve and reconcile its state and lock first.

Use the existing `TF_TEST_*` settings and history-cursor secret configured for the [stack inputs](../infra/terraform/README.md#required-inputs-fail-closed). First provisioning takes release coordinates from verified CI, leaves the Console release inactive and rejects enabling LIVE. No release enrollment files or prior stack state are inputs. Existing external prerequisites still need approved test bindings: DNS zone and names, issued certificates, versioned truststores, pinned Keycloak image, and the two versioned synthetic Lambda backends. Check permission for the exact dependencies and name/collision semantics in the reviewed plan; a create-only plan alone cannot prove every provider operation will reject an existing resource.

Supply the successful first-attempt main CI `candidate_run`, `candidate_artifact` and `candidate_manifest` from its summary. The already approved test artifact bucket must contain that exact ZIP at `releases/test/<manifest-sha256>/lambda.zip` with SSE-S3 and a SHA-256 checksum. Supply its `lambda_object_version` and the reviewed `acl_code_sha256` and `processor_code_sha256` (hex). Staging the initial ZIP, if needed, needs separate authorization. The workflow compares the version, size and checksum against the verified bundle and checks both dependency versions and code digests. It uses pinned providers, the default workspace and native S3 locking. The plan guard accepts only creates and rejects identity management, DNS overwrite, import, move and drift.

### Private review and APPLY

For an applyable plan, set `TF_TEST_PRIVATE_BUCKET` **only** in `test` before planning. Use an existing approved private custody location in the test account (`us-east-2`, SSE-S3, versioning, public access blocked), separate from application, recovery and stack buckets. Limit access to the existing writer and authorized private reviewers. Check effective access, deny unapproved writes/deletion, set short plan retention and retain state, lock history and attempt records for recovery. The workflow checks ownership, public status, versioning and encryption, not every effective grant. Without this setting the workflow can still check a diagnostic plan; it discards those bytes and cannot apply them. No plan, state or private inputs go into GitHub artifacts or logs.

Both phases with custody require `TF_TEST_LEGACY_STATE_BUCKET_NAMES` as an explicit JSON list of all historical and recovery buckets (`[]` only if none). Before credentials and again before execution, custody and fresh state must be distinct from each other, that list, declared console and release buckets, and both declared truststore locations. This does not require prior release enrollment.

1. A maintainer other than Fernando dispatches the pending phase. The private key prefix is `first-test/<TF_STATE_BUCKET>/<phase>/`, where phase is `bootstrap` or `stack`. The workflow conditionally writes `plans/<plan-run-id>.tfplan` and prints the plan SHA-256 and review reference. Use the Terraform dispatch ID here, not the CI `candidate_run` or the later owner APPLY run ID. Confirm successful completion on the current protected commit.
2. Review those exact bytes privately with the pinned Terraform version. Compare the SHA-256 to the producer log and inspect every create, dependency, role, account and backend. Do not paste plan output into a ticket. The review digest binds phase, plan run, commit, account, role, backend, custody, candidate inputs and plan hash. A plan-start review alone does not approve APPLY.
3. Only after approval, Fernando dispatches `APPLY` on the same protected `main` with `approval` equal to `APPROVE:` followed by the exact review reference (`test:<phase>:<plan-run-id>:<review-sha256>`). Repeat the same stack candidate and dependency inputs for `stack`. The owner dispatch is the approval record. The workflow checks the GitHub sender, immutable owner ID, different planner, original run and current revision before OIDC. Denied or ambiguous readback stops the run. Protect the owner account and dispatch credentials; the workflow cannot distinguish an owner's API token from interactive use.
4. The writer repeats freshness and input checks, verifies the digest before rendering the plan, and reserves `attempt` with a conditional write before applying the exact saved bytes under native locking. It never replans. Prior attempts (including deleted versions), changed inputs, re-runs and stale plans fail closed. After interruption preserve the marker, lock and state, including any emergency state. Stop for separately authorized reconciliation; do not delete evidence or retry as fresh. Neither apply switches lifecycle or activates a release.

#### Failed APPLY and emergency state

Stop all writers. Keep the `attempt` marker, locks, private plan and every state version. If Terraform leaves `errored.tfstate`, the run fails even if Terraform exits zero. Look up `incidents/<apply-run-id>/errored.tfstate` under the same phase prefix in private custody, then in the dedicated test state bucket. Both destinations require fresh private-bucket checks and an encrypted conditional write with version and checksum confirmation. The fallback uses only existing access. Before authorizing APPLY, confirm both destinations restrict recovery data to approved principals and retain incident versions. The incident object is never the active state.

If neither write is confirmed, the job reports runner-only recovery. The restricted copy is under `$RUNNER_TEMP/first-recovery-*/errored.tfstate` (original private Terraform root if relocation failed). Hosted runner cleanup can destroy it; cancellation, forced termination or an outage of both destinations can prevent durable recovery. Check both private locations for ambiguous writes. Never print, attach, commit or publish state. Under separate recovery authority, secure any remaining copy privately, compare checksums, lineage, serial, lock ownership and actual resource identities against backend versions, then review a reconciliation plan. If state is missing or ambiguous, escalate for reconstruction. Do not force-unlock, push state, remove the reservation or redispatch as fresh.

### Enroll normal updates after real state exists

Keep pending until bootstrap and stack applies have independent readback of the actual backend, account, version, lineage and permissions plus the required QA, Security and human decisions. Prepare the release evidence below from that real state. For manual `PLAN`, independently review and pin the current S3 version, lineage, digest of workload and backend inputs, and the restricted session policy in `scripts/terraform_test_plan.py`. A subsequent state version invalidates the manual plan pin and requires fresh review. The automatic writer reads current versioned state on the reviewed lineage.

## Automatic test release prerequisites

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

The release writer still requires a reviewed smoke runner, isolated staged preview, approved synthetic identity and authoritative admission/dispatch evidence. No hosted smoke is implemented by the first-provisioning path. The writer takes a conditional `.test-release` reservation and keeps it after an interrupted attempt. Reconcile state and serving readback before any separately authorized recovery; the candidate runtime may be installed while the previous console prefix is still active.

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
