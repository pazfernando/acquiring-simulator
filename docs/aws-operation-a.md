# Operation A: AWS implementation and local verification

This is a synthetic CP authorization slice, not an AWS deployment or a certified network integration. See `ai-sdlc/work-items/WI-ACQ-AUTH-001/aws-architecture-update.md` for owner evidence, scope, upstream sources, scenario mapping and remaining review gates.

## Build and test

```sh
export JAVA_HOME="$HOME/.local/opt/jdk-25"
"$HOME/.local/opt/maven/bin/mvn" test package
```

`target/lambda/` contains top-level compiled classes/resources and dependencies in `lib/`, suitable for the SAM template's CodeUri. The Spring Boot executable jar remains a separate local harness; do not upload its nested layout as the Lambda artifact. Unit tests mock Lambda transport; integration tests use disposable DynamoDB Local and PostgreSQL containers plus local SQLite. No AWS account is contacted by those tests.

## Infrastructure (not applied)

`infra/template.yaml` defines HTTP API JWT validation, three Java 25 ARM64 Lambdas, two on-demand DynamoDB tables, scoped IAM, API throttling and seven-day log retention. JWT issuer/audience have no permissive defaults. Processor can invoke only Mastercard and cannot read issuer truth; Mastercard can invoke only Issuer. The account's operators must restrict direct function invocation because event requestContext is trusted only at the API Gateway/IAM boundary. Independent Security review remains required.

A deployment requires separate human authorization and isolated account/region, JWT provider, verified Java 25 runtime availability, reviewed transformed CloudFormation and cost controls. No deploy/push/PR commands were executed. SAM/CloudFormation service deployment and real JWT delivery are not established by local tests.

## First test provisioning

`infra/terraform/test-lifecycle.txt` starts at `pending-first-provisioning`.
CI still checks and packages the first push attempt on `main`. Its summary
records the source commit, run ID, artifact ID and manifest SHA-256, and
reports **Test not deployed by CI**. Both hosted release jobs and manual
existing-state PLAN wait for `ready`.

Run the following only as a separately authorized operator in a clean
checkout of the successful, current protected `main` candidate. Use a trusted
terminal with Python 3.12+, the repository-pinned Terraform, AWS CLI and
read-only `gh` access to the canonical repository and run. Store the workspace,
private inputs and approvals outside the checkout, in an operator-owned,
encrypted location (`0700` directory, `0600` files). Use existing short-lived
session credentials in the operator environment for each AWS phase; the
script checks the exact role and account and does not acquire credentials.
Keep CI and other principals from writing to this target throughout first
provisioning and review, including outside GitHub. The target must be an
isolated Organizations **member** account with all features and SCPs
enabled. A standalone or management account cannot use this procedure.

Under separate authorization, the Organizations custodian must attach a
dedicated customer-managed service control policy (SCP) directly to the test
account **before bootstrap**. Its complete JSON must have this shape, with
the actual reviewed test account ID in place of `<account-id>`:

```json
{
  "Version": "2012-10-17",
  "Statement": [{
    "Effect": "Deny",
    "Action": "*",
    "Resource": "*",
    "Condition": {
      "ArnEquals": {
        "aws:PrincipalArn": "arn:aws:iam::<account-id>:role/acq-sim-test-github-deploy"
      }
    }
  }]
}
```

The deny covers update-role sessions even if GitHub can obtain a token;
the two operator roles are outside its scope. Independently verify
propagation, effective operator permissions, the absence of alternate
hosted writers, and freeze custody (operators and hosted roles cannot
modify it or move the account). Retain management-account readback
and scope/propagation evidence in the private inventory. The script
independently reads the current organization, SCP enablement, direct
attachment and exact policy during both phases, including immediately before
each saved-plan apply and again before success readback. It cannot install
or lift the freeze. Keep it continuously enforced until approved enrollment.

Supply a separate pre-established, short-lived management-account
**read-only** session in `ACQ_FREEZE_READER_AWS_ACCESS_KEY_ID`,
`ACQ_FREEZE_READER_AWS_SECRET_ACCESS_KEY` and
`ACQ_FREEZE_READER_AWS_SESSION_TOKEN` for AWS phases. The reader needs only
the Organizations `DescribeOrganization`, `ListRoots`,
`ListPoliciesForTarget` and `DescribePolicy` calls plus identity readback.
Provisioning and Terraform use the operator session; Git/GitHub does not
receive either AWS session.

1. **Verify the main bundle and provision the artifact prerequisite.** Prepare
   private `target.json` with these exact keys:
   - `environment` = `test`, `region` = `us-east-2`, independently verified
     `account_id` (string), `state_bucket`, `artifact_bucket`, `console_bucket`
     (distinct names), and exact `bootstrap_role` and `provision_role` IAM
     ARNs in the account. Neither may be the CI update role.
   - `source_commit`, `run_id`, `artifact_id`, `manifest_sha256` from the CI
     summary (strings), `artifact_version` (`null` until the upload), and
      `dependency_code_sha256` (object with exact reviewed lowercase SHA-256
      values for `acl` and `processor`).
   - `writer_freeze` (object with the exact `reader_role` IAM ARN in the
     management account, `policy_id`, and lowercase `content_sha256` of
     the UTF-8 bytes of the actual `DescribePolicy` `Policy.Content` string,
     with no extra newline). The reviewer pins the actual readback, not a
     local source copy or a statement of intent. The approved plan receipt
     binds the target hash and the fresh inventory hash.

   Have the reviewer supply the exact file's SHA-256 through the approved
   channel. Set the shell variables below to those reviewed values and paths:

   ```bash
   umask 077
   binding=(--work "$PRIVATE_WORK" --target "$TARGET_JSON" --target-sha256 "$APPROVED_TARGET_SHA")
   python3 -B scripts/provision_test.py verify-bundle "${binding[@]}"
   ```

   Under separate approval, the storage custodian provisions the dedicated
   artifact bucket with private policy, public-access block, versioning,
   default SSE-S3, and protection against replacement or deletion of the
   pinned object version. Upload only the verified Lambda ZIP from the
   operator workspace. For the authorized upload:

   ```bash
   zip="$PRIVATE_WORK/bundle/lambda/lambda.zip"
   hex=$(sha256sum "$zip")
   checksum=$(python3 -c 'import base64,sys; print(base64.b64encode(bytes.fromhex(sys.argv[1])).decode())' "${hex%% *}")
   aws --region us-east-2 s3api put-object \
     --bucket "$REVIEWED_ARTIFACT_BUCKET" --expected-bucket-owner "$VERIFIED_TEST_ACCOUNT_ID" \
     --key "releases/test/$CI_MANIFEST_SHA256/lambda.zip" --body "$zip" \
     --if-none-match '*' --checksum-sha256 "$checksum" --server-side-encryption AES256 \
     --content-type application/zip
   ```

   Record the returned `VersionId` in `target.json`, obtain the new reviewed
   SHA-256 and rebuild the `binding` array. Terraform uses that version only.
   Keep the console ZIP inside the verified bundle; first provisioning does
   not publish its assets or set a serving release prefix.

2. **Bootstrap the state bucket separately.** Custodians must positively
   establish freshness from authorized listings and deployment/history
   records. For each phase, create a private inventory JSON with `phase`
   (`bootstrap` or `stack`), `target_sha256`, `inputs_sha256` (`null` for
   bootstrap), UTC ISO 8601 `checked_at`, and `checks`. In `checks`, list
   the exact keys below with values of the form
   `{"result":"clear","evidence_sha256":"<SHA-256 of retained evidence>"}`.
   Independent review verifies the actual private evidence and supplies the
   JSON hash; the script checks the binding and a two-hour validity window.

   | Phase | Required `checks` keys |
   | --- | --- |
   | `bootstrap` | `account-and-writer-isolation`, `state-bucket-and-history` |
   | `stack` | `account-and-writer-isolation`, `state-and-history`, `regional-and-global-resources`, `dns-and-certificates`, `artifact-and-synthetic-dependencies`, `iam-and-shared-resources` |

   Inventory all planned names and provider-side upsert surfaces, including
   global/edge resources, API domains, IAM/OIDC, log policies, DNS, and
   permissions on externally owned synthetic functions. Verify DNS zone
   ownership, test-only names and certificate bindings, exact truststore
   versions, Keycloak image/realm and credential custody, and each synthetic
   dependency's version, code and contract. Review state/backend history,
   intended writers, locks and effective permissions. A missing resource
   response alone, partial resources, denied visibility or an ambiguous
   inventory cannot establish freshness. The script supplements this review
   with owner-bound S3 version enumeration and live identity, bucket, DNS,
   IAM and artifact checks. It does not discover every service-side collision.

   ```bash
   bootstrap=( "${binding[@]}" --inventory "$BOOTSTRAP_INVENTORY" --inventory-sha256 "$REVIEWED_BOOTSTRAP_INVENTORY_SHA" )
   python3 -B scripts/provision_test.py bootstrap-plan "${bootstrap[@]}"
   # After explicit human approval of the exact bootstrap review:
   python3 -B scripts/provision_test.py bootstrap-apply "${bootstrap[@]}" \
     --approved-review-sha256 "$HUMAN_APPROVED_BOOTSTRAP_REVIEW_SHA"
   ```

   Retain `bootstrap-sse-s3.tfstate` in private operator custody. This local
   bootstrap state is separate from the stack's remote state. The apply
   readback confirms the bucket and an empty version inventory.

3. **Plan and apply the initial stack with the provisioning identity.** The
   stack uses `acq-sim/test/stack/terraform.tfstate` in the fresh bucket,
   with native locking. Prepare full private stack inputs from the
   [Terraform input table](../infra/terraform/README.md#required-inputs-fail-closed),
    including the exact test OIDC subject below and six distinct canonical
    lowercase FQDNs without trailing dots. Set `create_oidc_provider` to
    `false` and pin the existing account-local GitHub OIDC provider ARN.
    In an empty account, the identity custodian first establishes the
    provider and intended audience in a separately approved identity setup,
    outside either Terraform state. Keep the same provider and setting
    through enrollment. The initial plan creates the test update role.

   Set `enable_test_live_trace` to JSON `true` and supply all three
   [test live-trace objects](../infra/terraform/README.md#required-inputs-fail-closed)
   with approved synthetic context, exact service subjects and the pinned
   ACL identity reference. First provisioning checks these inputs before
   Terraform, using the same validation as release preparation and the
   updater. Retain the exact reviewed private JSON bytes for enrollment as
   `TEST_STACK_INPUTS`; enabling trace later changes the infrastructure and
   is not a repinning step. Omit the four Lambda artifact inputs and
   `test_console_release_sha256`. Keep secrets in the approved stores,
   reference them by version/ARN, and protect sensitive Terraform inputs.
   Use the stack-specific inventory and reviewed SHA-256 values:

   ```bash
   stack=( "${binding[@]}" --inventory "$STACK_INVENTORY" --inventory-sha256 "$REVIEWED_STACK_INVENTORY_SHA"
     --inputs "$PRIVATE_STACK_JSON" --inputs-sha256 "$REVIEWED_STACK_INPUTS_SHA" )
   python3 -B scripts/provision_test.py stack-plan "${stack[@]}"
   # After explicit human approval of the exact stack review:
   python3 -B scripts/provision_test.py stack-apply "${stack[@]}" \
     --approved-review-sha256 "$HUMAN_APPROVED_STACK_REVIEW_SHA"
   ```

   In both phases, reviewers privately inspect the saved plan using
   `terraform show` in a private working root with matching pinned provider
   schemas, and compare its changes with the inventory and target. Verify
   the plan and target SHA-256 values in `<phase>.review.json`; have the
   designated human record owner, time, decision and exact review SHA-256
   and supply that hash via the approved channel. The apply command requires
   that independently supplied digest, rechecks the saved plan and target,
   and applies the saved plan without replanning. This operator gate relies
   on custody of the privileged session and the human approval channel.
   Never copy the printed digest into an apply without the recorded decision.
   Keep binary plans, emergency state and plan output out of CI, logs and
   version control. Inspect plans locally without redirecting to shared logs.

   If an apply was attempted and interrupted or verification failed, retain
   the attempt marker, working directory, local and remote state, and
   investigate under a separate reconciliation approval. Do not recreate
   the workspace, clear locks, import resources or retry as fresh.

4. **Enroll normal updates only after successful apply and readback.**
   Use `stack.state-metadata.json` as a starting point for independent
   verification of the real state version, lineage, account, backend and
   role. Keep the SCP in place and the lifecycle pending while reviewing
   the actual state, effective scopes, exact OIDC trust, eligible token
   consumers and protected `test` environment/deployment branch rules.
   Prepare the existing manually dispatched PLAN path and both release
   files below using the independently verified pins. Resolve the hosted
   smoke runner and its prerequisites before approving enrollment.

   The enrollment approval must bind the exact target, current state
   version/lineage, role/trust, hosted protections, release inputs and
   proposed Organizations change. The Organizations custodian must ensure
   that any role sessions issued before enrollment remain denied or have
   expired before lifting the unconditional deny. For example, under the
   approved change, retain the deny on the same role for tokens issued at
   or before the independently reviewed cutover time using
   `aws:TokenIssueTime`. Verify the frozen writer denial and operator access
   under a separately authorized test, then independently verify the
   enrolled identity and effective scopes after the cutover. Enrollment is
   an external policy change; it does not reapply the first plan, edit
   Terraform state, or change provider ownership. Leave the lifecycle
   pending on any ambiguous result. After successful enrollment, the
   separately approved switch of `test-lifecycle.txt` to `ready` enables
   the guarded update path on the next initial protected-main push.
   Initial provisioning does not activate the browser demo.

   A successful hosted update can immediately make the manual PLAN's
   exact S3 state-version pin stale. Before the next manual PLAN, have the
   custodian independently read and review the current version, lineage,
   workload digest and inline policy, and update any stale environment
   pins and their approval. Never relax the equality check. The automatic
   writer checks its own current state on the reviewed lineage; it does
   not consume the manual PLAN's version pin.

## Automatic test release prerequisites

### Prepare the two release files offline

Copy the [inventory example](../infra/terraform/examples/test-release-inventory.example.json) and [stage policy example](../infra/terraform/examples/test-stage-policy.example.json) into a private working directory outside the checkout. Replace every placeholder with custodian-verified values: isolated test account, existing deploy role, current SSE-S3 state bucket/key/lineage, distinct versioned publication buckets, and both synthetic dependency version ARNs, code digests (lowercase hex) and reviewed owner references. Each dependency's `owner_ref` must be an immutable, publicly shareable ID of 1–32 ASCII characters: a letter-only segment followed by optional hyphen-separated alphanumeric segments (for example, `ACL-123`). Keep URLs, free text, tokens and credentials out of the inventory; keep any private supporting references in the custodian's separate record. Prep and release validation both enforce the ID format. Include `runtime_plan_sha256` in the policy only when there is an independently reviewed runtime delta to pin.

Create the drafts and the separate, exact UTF-8 `TEST_STACK_INPUTS` JSON file with owner-only permissions (`0600`). The stack file must contain the custodian's full stack configuration, including the matching target/backend/buckets/OIDC settings below, pinned dependency names and versioned invoke ARNs, and the live-trace demo context, service subjects and ACL identity references. JSON numbers must remain finite at every depth; overflow such as `1e400` is refused by both prep and the writer. Leave producer-supplied artifact coordinates and `test_console_release_sha256` out. Do not add `stack_inputs_sha256` to the inventory draft; the helper computes it from the exact private bytes, including whitespace and final newline.

```sh
# After creating /private/test-release and filling the two copied drafts:
python3 -B scripts/prepare_test_release_inputs.py \
  --inventory /private/test-release/inventory.json \
  --stage-policy /private/test-release/stage-policy.json \
  --stack-inputs /private/test-release/stack-inputs.json \
  --test-account "$VERIFIED_TEST_ACCOUNT_ID" \
  --output-dir /private/test-release/candidate
```

The output directory must be new. After a refusal, fix the drafts and retry; if the directory already exists, use a new name. The helper validates local bindings, creates two candidate files exclusively with owner-only permissions (`0600`) and prints their exact SHA-256 values for review. After independent review and separate authorization, place those unchanged files at `infra/terraform/test-release-inventory.json` and `infra/terraform/test-stage-policy.json` and set `APPROVED_TEST_INVENTORY_SHA256` and `APPROVED_TEST_STAGE_SHA256` to their independently reviewed hashes. Never commit the private stack file. Changes to its bytes require a new inventory and review; changes to either public file require a new pin for that file.

For the automatic release, provision only three configuration variables in the GitHub `test` environment: `AWS_ACCOUNT_ID` as the independent account binding and the two approval SHA-256 values above. Also store the exact stack JSON bytes approved by `stack_inputs_sha256` in the `test` secret `TEST_STACK_INPUTS`. Before enabling, have an authorized operator attest by metadata readback that these four names are exclusive to `test`, including the absence of broader definitions accessible to the repository. CI rejects visible repository/organization variable collisions by name and rejects missing scope evidence; that check does not establish the secret's scope. Do not publish or log the stack JSON.

The automatic release no longer reads `AWS_ROLE_ARN`, `AWS_REGION`, `ENVIRONMENT`, `OIDC_SUBJECT`, `TF_STATE_BUCKET` or `TF_STATE_KEY` from GitHub variables. It reads the existing role ARN, region and backend from the independently verified inventory and fixes the environment to `test`. Leave names used by manual Terraform or other workflows in their required scopes; this change does not require changing those settings.

### SSE-S3 state input and approval pins

The [state encryption decision](ai-sdlc/work-items/WI-ACQ-DELIVERY/state-encryption-sse-s3.md)
changes the backend binding only. The exact release inventory `backend` fields
are `bucket`, `key` and `lineage`. Omit `kms_key_arn` there, `state_kms_key_arn`
from `TEST_STACK_INPUTS`, and `TF_STATE_KMS_KEY_ARN` from hosted variables when
separately authorized. The ACL identity's KMS input is unchanged. Review and
repin `stack_inputs_sha256` and `APPROVED_TEST_INVENTORY_SHA256` over the new
exact bytes; the staging policy remains separately pinned.

Example backend and `apply_role_arn` fields (synthetic coordinates):

```json
{
  "backend": {
    "bucket": "example-fresh-test-state",
    "key": "acq-sim/test/stack/terraform.tfstate",
    "lineage": "12345678-0000-0000-0000-000000000001"
  },
  "apply_role_arn": "arn:aws:iam::123456789012:role/acq-sim-test-github-deploy"
}
```

Bind the exact backend key again as `state_key` in `TEST_STACK_INPUTS`. Supply
`release_artifact_bucket_name` from the staging policy and an explicit
`legacy_state_bucket_names` array from the reviewed historical inventory.
Use `[]` only if the custodian confirmed there are no historical buckets.
For manual PLAN, use `TF_TEST_RELEASE_ARTIFACT_BUCKET_NAME` and
`TF_TEST_LEGACY_STATE_BUCKET_NAMES` (JSON array); these are included in the
reviewed workload digest. Both routes reject overlaps between the historical
inventory and fresh state, publication or truststore buckets. State keys must
be literal ASCII paths and leave space for both suffixes (at most 1,011 bytes).

Both routes reuse the exact existing test role, with the automatic release
deriving its ARN from the approved inventory and manual PLAN still using the
`test` environment's `AWS_ROLE_ARN` matched to the reviewed workload digest.
For manual planning, re-review the backend/workload digest (five AWS coordinates
plus the workload and HCL defaults), state version and lineage, and the inline
session policy in `scripts/terraform_test_plan.py`. The policy needs bucket
location/versioning/encryption readback, version-specific state read and the
native lock operations. Keep approved session and scope restrictions. The
1,011-byte S3 key check does not guarantee that exact-ARN policies fit their
size limits; qualify the enrolled key and policies without wildcarding it. Both
workflows require the approved owner, region, versioned bucket and current state
with `AES256` before backend initialization. The release writer verifies `AES256`
and ETag on its conditional `.test-release` reservation and retains it after a
failure for reconciliation. Follow the [fresh bootstrap and recovery
boundaries](../infra/terraform/README.md#backend-bootstrap-human-once-separate-from-the-stack).

The writer checks the reviewed stack JSON's `github_oidc_subject` against the canonical immutable subject `repo:pazfernando@819418/acquiring-simulator@1464183820:environment:test`. GitHub's repository settings determine the issued subject. The stack inputs must set `create_oidc_provider` to `false` and bind the account's existing `token.actions.githubusercontent.com` provider ARN. Before enabling, have the custodian verify exact subject and `sts.amazonaws.com` audience in the existing role trust and verify the `test` deployment branch policy separately. Review any environment protection requiring per-run approval with the Coordinator.

Resolve the repository-level `AWS_ACCOUNT_ID` collision with the settings owner after checking other consumers; a matching value still fails the scope check. Hosted writer preflight also requires a reviewed smoke runner, approved isolated preview, synthetic identity and authoritative admission/dispatch reader. An Actions rerun does not enter the automatic writer: it requires an initial push run on current protected `main` after those prerequisites are resolved. If a writer fails after acquiring its reservation, reconcile the recorded state and marker before any separately authorized attempt; the candidate runtime might already be installed while the old console prefix still serves. Do not clear the marker blindly or retry a purchase.

Rollout remains blocked until independent readback verifies the prior backend,
historical recovery, all effective role policies and grants, and absence of
overlap between workflow access and historical recovery access.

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
