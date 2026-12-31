# TEST delivery and recovery — current procedure

[ADR and matrix](ai-sdlc/work-items/WI-ACQ-PROMOTION-001/ADR-002.md) · [Local evidence](ai-sdlc/work-items/WI-ACQ-PROMOTION-001/split-report.md)

**Not activated.** No credentials or approval are implied by these instructions. Never use PROD, a repository fork, an unprotected ref, a branch override, routine targeting, manual release uploads, stale plans, forced state writes or a second apply of the same plan.

## Before activation (external administration, separate authorization)

Every demo bucket must use [SSE-S3 (AES256), ADR 003](ai-sdlc/work-items/WI-ACQ-PROMOTION-001/ADR-003.md).
Verify both the external backend default and the state objects. If either uses KMS, stop for separate recovery review; do not change existing keys or state.

Keep the existing account, public zone and environment pins (TEST_AWS_ACCOUNT_ID, TEST_AWS_REGION us-east-2, TEST_BASE_DOMAIN, TEST_DNS_ZONE_ID, TEST_TF_STATE_BUCKET and TEST_TF_STATE_REGION us-east-1). Preserve default workspace, owner-enforced private S3, encryption, version history, native .tflock, no lifecycle expiry of state or locks. Require versioning for Foundation and teardown. Do not assume a reported teardown proves either AWS or state is empty.

### First use of the TEST backend

Do **not** create state files manually. The first approved Foundation job
checks both state prefixes after identity, logging, DNS and storage checks.
If both exist, no bootstrap write occurs. Only two unused prefixes and a
complete clean history allow initialization. The unsuffixed legacy object,
if present, must be the only version, encrypted with AES256 and have no
managed instances. It is read privately, never modified or copied. A
partial pair, conflicting history, lock or inconclusive result cannot
authorize initialization. A live legacy deployment needs migration below.

Before product init, provider-free Terraform generates two empty local
states with distinct lineages. S3 PutObject uses If-None-Match: * and
AES256 on each fixed destination. The action verifies version IDs, ETags,
encryption and exact contents. This initial pair is the only cross-group
creation: Application, rechecks, retries during apply and teardown never
initialize state. The normal encrypted-object and continuity gates still
run. No extra dispatch, permission grant or operator-side script is needed.

S3 cannot commit both keys atomically. Keep external writers and lifecycle
deletion disabled. If interrupted, a state may remain: inspect versions
privately, do not delete, force or auto-repair a partial pair. Complete
purge of all versions cannot be distinguished from a new namespace using
S3 history alone. Preserve versions and reconcile physical resources before
approving first use.

### Shared TEST role and suffixed state keys — owner decision, 2026-12-30

Keep the existing repository variables. Both groups use TEST_AWS_ROLE_ARN
(role github-oidc), TEST_TF_STATE_BUCKET and TEST_TF_STATE_KEY. The latter
is a **base**, not a destination. Append the lowercase delivery group:

| Group | State key | Lock |
|---|---|---|
| Foundation | env/test/terraform.tfstate-foundation | env/test/terraform.tfstate-foundation.tflock |
| Application | env/test/terraform.tfstate-application | env/test/terraform.tfstate-application.tflock |

Never write the unsuffixed legacy key or copy its lineage to either group.
Do not create extra variables, deployment roles or buckets. Recheck the
actual suffixed keys and their histories before initialising: a previous
inventory of directory-style paths does not establish their absence.

The shared role has the combined permissions of the two groups. The
separation is enforced by workflow admission, exact HCL key checks and the
resource matrix, **not by separate AWS identities**. Keep the protected
main branch, TEST Environment approval, group-specific confirmation and
single-writer concurrency. Verify the OIDC provider, audience sts.amazonaws.com
and exact immutable repository subject for environment test. Inspect all
trust statements privately, including legacy or wildcard grants. Do not
change the repository-wide subject template or grant additional PowerUser
access. Check effective permissions, including role passing by exact role
and service, the two state objects and histories, and only their own locks
for deletion. Restrict access to the two Foundation contract parameters, the
two TEST login parameters described below and reviewed
resources. Never use the historical permission supplement as a bootstrap.

### One-time regional logging setup

The first **TEST Foundation** approval permits detecting the regional logging
setting and deploying if it is already configured. No dispatch checkbox,
repository hold variable or second CI run is needed. Detection reads STS and
API Gateway after federation. No AWS data or plan crosses runners.

- **Configured:** a valid role in the approved account is not changed.
  Foundation continues in the same job without an extra approval.
- **Missing:** only a valid GetAccount response can request setup. The first
  job stops before backend access, cleans up and emits no ready SHA. The same
  run requests a second TEST approval for **CREATE SHARED API GATEWAY LOG ROLE
  IN us-east-2 + DEPLOY**. This authorizes a persistent change shared by all
  regional APIs and the subsequent Foundation install. Approve only during
  an exclusive change window authorized by the regional owner. Otherwise reject.
- **Invalid, incomplete or denied:** stop. Inspect privately. Do not create or
  replace a role based on a failed read.

The setup runner revalidates the protected SHA, CI, TEST policy and both
human reviews, assumes a fresh session and checks absence again. If another
writer assigned a role during review it stops before creation. Both routes
use the same installation action. Only successful verification and cleanup
publish the ready SHA. A mixed delivery then needs its own Product approval.

The one-time setup uses AWS CLI commands and local Terraform checks before
the backend is initialized. It creates only acq-sim-test-apigateway-logs,
trusted by apigateway.amazonaws.com, and attaches only the AWS-managed
service-role/AmazonAPIGatewayPushToCloudWatchLogs policy. It rejects a
taken role name, unexpected caller or existing regional assignment. It
rechecks the role ID, trust, policy and empty regional setting before
updating the account, then verifies the assigned ARN. The last read and
PATCH are not atomic; GitHub concurrency cannot exclude external writers.

The operator must verify effective permissions separately. The pipeline
never grants privileges to its own deployment role. The TEST owner keeps
the existing acq-sim-* IAM role scope. The writer needs iam:CreateRole,
iam:GetRole and iam:ListAttachedRolePolicies. Include apigateway.amazonaws.com
in iam:PassedToService for iam:PassRole, and the exact AWS policy ARN
arn:aws:iam::aws:policy/service-role/AmazonAPIGatewayPushToCloudWatchLogs
in iam:PolicyARN for the existing attachment statement. The shared wildcard
permits attachment and detachment across matching roles; the pipeline only
attaches the logging policy to the exact role above and never detaches it.
API Gateway needs apigateway:GET and apigateway:PATCH on
arn:aws:apigateway:us-east-2::/account. Retain the regional GET for normal
preflight. A broad managed policy is not proof of the IAM permissions.

The regional role and setting persist outside both Terraform states even
if deployment fails or TEST is removed. On partial failure, inspect IAM
and the regional setting privately before doing anything else. Never
delete or adopt a role on a retry. If the correct ARN is already set, the
probe skips creation; otherwise reconcile the incomplete change with the regional
owner first. A matching readback does not prove end-to-end log delivery.

Before backend initialization, Foundation reads STS and API Gateway with AWS CLI and passes private JSON files to the provider-free target module. After the caller and regional role check, the job rechecks approval and reads the public DNS zone and its own backend metadata. Every Foundation S3 receipt uses the expected bucket owner. Require us-east-1, bucket-owner-enforced ownership, encryption, all four public access blocks, enabled versioning and a nonempty encrypted Foundation state. The initial Foundation entry inspects both prefixes as described above. It reads Application state contents only to verify its own new empty write. Later preflights require existing state. Native Terraform init and validate use the same private data directory as the locked plan, with the lockfile read-only. Snapshot checks still run before planning, before applying and after applying. Application checks the same logging rule alongside its storage receipts. A missing or wrong-account role ARN blocks installation. This does not prove that IAM trust and permissions work. An operator can inspect the regional setting with `aws apigateway get-account --profile Demos2024 --region us-east-2 --query cloudwatchRoleArn --output text`. Do not post credentials, logs or state.

Application alone consumes the reviewed release from the runner's private direct-bundle directory. No artifact symlinks in the checkout. For the offline direct_bundle fixture, set TF_VAR_delivery_dir to the absolute directory ending in /direct-bundle that contains bundle/ and assets/ from the same synthetic build as TF_VAR_candidate. For the offline Application root test also stage synthetic discovery.json and jwks.json with the pinned TEST issuer, JWKS URI and a synthetic RSA signing key, plus discovery.status and jwks.status containing exactly the three ASCII bytes 200. Never use runner paths as dispatch inputs. Installation compares extracted assets to source; destroy reads console-ui/ from the verified private archive and must not publish assets.

## Direct read-only evidence in TEST

Foundation and teardown call `test-admission.yml` before requesting the TEST
Environment. This read-only check has no ID token. It binds the dispatched
workflow, group, exact role and state key, age (under two hours), attempt 1,
protected main SHA and reviewer permissions. Foundation also requires one
successful push CI run on that SHA, not an Application release. Teardown
requires the exact group-specific phrase. The approved job uses the verified
checkout SHA and repeats the authority checks before writes; a successful
preflight is never an approval. The reusable check cannot deploy on its own.

Application checks the protected workflow SHA with a full checkout (lifecycle
guards included). Before Environment approval, before role assumption and
again before apply, direct GitHub GETs refresh the run, workflow, TEST policy,
paginated collaborator identities, deployment policy, main rules and tip.
The provider-free `modules/admission` rejects every reviewer without a unique
matching user ID, login, push permission and write/maintain/admin role. The
actual human approval remains a separate mandatory check.

Before downloading the ZIP, `modules/producer` verifies the checkout, successful
main CI attempt, single unexpired artifact, size limit and complete job pages.
The one original upload must bracket artifact creation and have successful
store and verification steps. A later run attempt that skipped upload is not
the producer. The candidate job and approved writer independently resolve the
same upload and compare the manifest and payloads. Download and extraction
use bounded CLI calls (`prlimit`, `gh api`, `unzip -p`); the destination list is
fixed. No path from an archive becomes a command or a destination.

### Native TEST execution

The three writers use the declarative composites in `.github/actions`.
Each runner step invokes one CLI command. The runner uses Bash as the command
launcher, not as a deployment program. There are no sourced deployment
functions or Terraform provisioners. CI build, classification, offline QA
and operator-only migration utilities are outside the deployment route.

- The local policy roots under `infra/terraform-stack/modules` have no remote
  backend or managed resources. Checks that need to return fields use the
  local Terraform CLI with a private `-state` file followed by `output -raw`.
  Those files contain only the declared output fields, are never uploaded
  and are removed with the private workspace. They are not product states.
- Only the selected product root creates a locked infrastructure plan. Its
  private input fingerprint covers modules, root, providers and release files.
  The workflow seals the saved bytes, checks the proposed managed addresses
  and actions, refreshes authority and state, compares inputs and applies
  the same file at most once. A no-change teardown does not call apply.
- A failed or interrupted write may leave real effects. Never retry the
  saved plan. Check state history, locks, installed version and service health
  privately. An emergency `errored.tfstate` in the root fails cleanup and
  is not copied to an artifact. Ephemeral runners are not recovery storage.
- The direct GET sequence checks up to four previous writers on the same
  revision and searches the five latest successful runs for an installation.
  More writers or missing proof stop the operation; never assume an empty
  deployment from missing history.

### Public realm initialization

The same digest-pinned official Keycloak image runs twice **in one Fargate
task**. A nonessential init container mounts an empty task-local volume writable,
drops all capabilities and receives no database secrets. GNU `env -i` replaces
the environment with only `REALM=<public ASCII JSON>`. GNU `dd` reads that
process's own environment, skipping the six-byte prefix and copying exactly
the JSON length, without a trailing NUL. Exclusive creation prevents overwrite.
This uses Linux procfs and the tools in the pinned image; repeat the byte and
clean-start tests on any digest change. No ECR, second registry, derived image
or persistent volume is involved.

The server waits for ECS `SUCCESS`, mounts the volume read-only at
`/opt/keycloak/data/import` and uses the official entry point with
`start --import-realm`. Check both container digests, init exit 0, service
stability and live discovery/JWKS. [Keycloak startup import](https://www.keycloak.org/server/importExport)
does not update an existing realm. Reconcile existing installations separately.
For TEST, `console-demo` excludes Keycloak's extra `session_state` parameter
(`exclude.session.state.from.auth.response=true`). The browser requires
exactly `code`, `iss` and `state` on success. Keep issuer, state and S256
checks enabled. Recheck this compatibility setting on Keycloak upgrades:
26.8.3 marks it deprecated. Discovery and JWKS alone do not test the callback.
A local container test is not Fargate, PostgreSQL or hosted acceptance evidence.

### Fresh TEST login and purchase-free integration

On a new TEST database, Foundation generates independent 40-character ephemeral
passwords. Parameter Store SecureStrings `/acq-sim/test/keycloak/admin` and
`/acq-sim/test/keycloak/console` hold the credentials for `acq-test-admin`
(Keycloak bootstrap administrator in master) and `acq-test-console-demo`
(presenter in acq-test). Terraform uses write-only values; never print them
or put them in the release contract. Grant presenter access only to the
console parameter, never the parent path. The ECS execution role can fetch
only these two login parameters. Only the server container receives them;
the public import references a placeholder. The admin endpoint stays private.
Keycloak's bootstrap account is temporary in purpose, not self-expiring.
The two credentials are for disposable TEST only. Ordinary task restarts
do not rotate passwords or overwrite existing users. Do not change SSM to
reset Keycloak. Full teardown removes both parameters; a new installation
generates new values. CI runs the pinned image on loopback with throwaway
credentials and checks admin login, both presenter grants, PKCE and the real callback.

The release role still calls only the signed GET on the ACL domain's
`/version`. Its exact method permission targets Console, which checks the
REST API, domain, stage and release session before sending a fixed non-payment
probe through the normal signed POST paths to ACL and Processor. No JWT route,
mandate, journal write or payment handler participates. Both published versions
must match. The access log separates integration and function status; only
bounded diagnostic codes reach CI. The POST resources are literal, not greedy.
This is a clean-install change; do not replace an active deployment in place.

- All protected jobs re-read the run reviews and TEST Environment with GitHub CLI GET before federation. Terraform requires one eligible approval per protected job in this run and equality with the private authority record. The existing authority check still verifies collaborator permissions and approval continuity. Do not substitute the triggering user for the reviewer.
- Application rechecks the protected tip, unique successful main push CI run, event-bound attempt (automatic or manual), original artifact, expiry and archive digest before federation and again before applying. A failed GET, malformed response or failed check stops the job. Never paste these private files into an issue.
- Foundation waits for ECS stability and the ALB discovery health check. After its apply the job fetches public discovery and JWKS separately, without following redirects. Transfer failures can retry for up to 260 seconds per URL plus the last transfer. Non-200 responses and invalid documents cannot pass Terraform verification. No Keycloak probe is required to tear down a broken installation.
- The retained SSM ready value is an ordering identifier, not a health attestation. The contract may exist even if Foundation failed its final checks. A failed Foundation job blocks the rest of its release. Reconcile the partial installation and check public DNS, certificate, realm import and signing keys before a fresh approval. Application independently checks both endpoints before federation, binds the evidence to its installation plan, refreshes it before apply and checks again before smoke. A failed post-write check is not a rollback.

## Release

1. Require successful CI push on current protected main, including mandatory tests, scans and Terraform checks. Delivery scope uses the complete before-to-after diff, both sides of renames and linked module sources. Docs-only and Foundation-only pushes skip the Application writer. Skipped admissions are not successful installations.
2. **deploy-test** (stable workflow ID/path: deploy-product.yml) is the sole TEST installation entry. Successful push CI for protected current main triggers it. CI classifies paths once, comparing the candidate to a recent successful installation with a terminal verified job, not simply the last commit. Documentation alone selects neither group. A later removal or no known installation selects both; an unreadable history fails CI. This is routing, not proof of live AWS state.
3. **deploy-environment.yml** orders the selected reusable writers. For mixed changes approve Foundation, wait for its verified SHA and then approve Application in the same run. There is no second dispatch. Changes to the shared SSM contract and consumer contract checks select both groups. Foundation-only skips Application; Application-only still verifies the live contract, source digest and OIDC. Rejection, missing readiness, cancellation and failed dependencies never authorize a downstream write. A new main revision invalidates a pending attempt. For authorized manual entry supply the exact CI run and attempt at the current tip. If regional logging is unset, approve the separately named [one-time setup](#one-time-regional-logging-setup) in this same run.
4. Review each TEST gate separately. Approval precedes plan, not review of a rendered diff. Revalidate before applying exactly the sealed bytes; keep sensitive artifacts private. Verify smoke, assets, caller, routes, prior and current generation, and issuer permissions. Browser login, WebSocket trace and synthetic payment acceptance are separate authorized tests. Stop on any failure. The last successful installation must still be discoverable among the latest five successful runs and its original evidence available.
5. Remove only by teardown.yml, TEST, explicit group, separate approvals and exact confirmation DELETE test application ALL DATA NO NEW BACKUPS followed by DELETE test foundation ALL DATA NO NEW BACKUPS. Inspect partial states, pending keys, DNS, retention and backups before either. Only the disposable teardown copy removes scoped prevent_destroy guards. Foundation refuses a populated or locked Application state. If the plan deletes the console bucket, the Foundation role also needs s3:ListBucketVersions on that exact bucket. Before apply, any remaining version, delete marker, incomplete response or denied read blocks the entire operation. Review retention with the owner; do not grant bulk delete or use force_destroy. Versioned bucket history or deletion protections may block removal; stop for owner reconciliation, never force empty or silently disable protections.

### Manual TEST resume after cancellation

Use a **new** deploy-test dispatch on protected main with the exact successful
`ci_run` and `ci_attempt` at that tip, not **Re-run jobs**. The CI-selected
groups and immutable artifact do not change. Never resume over a partial
installation. A merged workflow fix cannot retroactively change an older SHA.

For a manual dispatch including Application, the candidate job now checks
prior attempts before requesting any review. Application repeats the live
checks before assuming the role and before apply. An earlier cancelled run
is eligible only on its first attempt, for this same repository, workflow
and revision, with a successful candidate, complete jobs and empty review
history. Only read-only candidate and admission jobs may have executed.
Cancelled or skipped writers must have no steps and no assigned runner.
No approval is inherited: approve each required TEST gate again.

Stop on an approval, rejection, assigned writer, ambiguous or incomplete
history, or a changed tip. Reconcile any possible effects privately before
considering a fresh reviewed revision. Do not delete history to retry.

### TEST removal safeguards

Each group needs its own manual dispatch and one TEST Environment approval. No protection-changing PRs are required. Keep both protection_override.tf and protection_override.tf.json in the normal checkout of each root. The HCL file lists the protected addresses. The JSON file adds only prevent_destroy to those resources. Only the approved teardown checkout omits its group's JSON file, and the approved sparse checkout must match that exact selection. The other group stays protected.

On a scope mismatch, incomplete checkout or altered policy, stop. Do not edit the HCL, remove the files manually or reuse the plan. Reconcile the protected revision, state, locks and any partial effects privately before a new approval. A fresh normal checkout restores the full policy automatically.

## Partial TEST Application: issuer key teardown

Use this only after the owner chooses **destruction of Application**, not
recovery in place. Do not approve an automatic TEST installation over a
partial state. Wait for other writers to finish; cancel only an unapproved,
not-yet-writing run. Confirm the protected main CI and its artifact are
available. A cancelled or previously approved attempt may require a fresh
reviewed main revision for the next install.

1. Freeze writes. Privately record the current Application state version,
   lineage, serial, inventory and lock status. Match the **single** root
   `aws_kms_key.issuer` UUID to the key in the TEST account in Ohio. Check
   tags, description `TEST Operation A issuer decisions`, customer ownership,
   enabled single-region AWS_KMS Ed25519 signing key, no grants and no other
   consumers. Stop on uncertainty. Never untaint, force-unlock, edit state,
   schedule deletion manually or select a key by its description alone.
2. New keys have the two statements below in the Application root. **A destroy
   plan cannot install the fix on an existing key.** For an older key only,
   the authorized key administrator must save its original policy privately,
   then use KMS → Customer managed keys → verified UUID → Key policy → Edit.
   Append only missing statements to the existing `Statement` array after
   checking for duplicate Sids, conflicting permissions and concurrent edits.
   Keep every existing statement, including administration and signing
   restrictions. Review the diff, save and read back. Never attach this JSON
   as an identity policy: `Resource: "*"` means only this key **in its own
   key policy**. The schedule permission applies to the shared TEST role,
   not exclusively to a particular workflow. If abandoning recovery before
   destruction, have the administrator review and remove only the added
   access. The teardown job never calls PutKeyPolicy.

```json
[
  {
    "Sid": "DeliveryReadRotationStatus",
    "Effect": "Allow",
    "Principal": {"AWS": "arn:aws:iam::650251690024:role/github-oidc"},
    "Action": "kms:GetKeyRotationStatus",
    "Resource": "*"
  },
  {
    "Sid": "DeliveryScheduleIssuerDeletion",
    "Effect": "Allow",
    "Principal": {"AWS": "arn:aws:iam::650251690024:role/github-oidc"},
    "Action": "kms:ScheduleKeyDeletion",
    "Resource": "*"
  }
]
```

3. Dispatch `teardown.yml` on protected main, target `test`, group
   `application`, confirmation `DELETE test application ALL DATA NO NEW BACKUPS`.
   Review and approve only that operation. The state gate accepts a tainted
   instance only at that exact issuer address for this teardown. The job
   checks live key metadata, grants and the two explicit policy statements
   before planning and again before applying. This is not proof of effective
   access under SCPs, permission boundaries or session restrictions.
   The sealed destroy plan must delete that same key, not replace it.
4. Confirm empty Application inventory, no active lock, no orphaned resources,
   and the key's pending deletion date. Scheduling is not immediate erasure.
   Leave Foundation, both backend objects and their histories intact. On
   failure, stop and reconcile partial effects; do not re-run the saved plan.
   The APPLY failure report shows counts and up to eight classified examples
   from the private JSON stream, never instance keys or raw provider text.

## Existing or partial environments: non-destructive migration

This is an operator procedure, not a workflow step. No remote writes are authorized by this document.

1. Freeze all writers and retries. Disable the legacy workflow's access to the unsuffixed key before enabling the new workflows. Confirm account, region, bucket, key, protected revision, lock absence and versioning. Privately back up env/test/terraform.tfstate and any destinations, recording VersionId, ETag, SHA-256, Terraform/provider versions, serial, lineage and physical-resource inventory. Keep encrypted, offline, access-limited copies and rehearse recovery. Never upload state to CI. Stop on unknown ownership, failed writes, deposed/tainted instances, locks or nonempty destinations.
2. Reconcile actual AWS IDs, aliases, KMS keys, object versions, pending deletions and orphaned resources with state. For a partial environment classify **only present instances**. Do not manufacture missing resources or assume an empty state means an empty account. Reconcile imports separately with owner review; no ordinary install until known clean.
3. Work offline on disposable encrypted copies, Terraform 1.17.2 local backend only, no cloud credentials. Use terraform state list and the exact ownership.json registry (remove the instance suffix for lookup). Move each managed instance including quoted keys from working.tfstate with terraform state mv -state=working.tfstate -state-out=foundation.tfstate ADDRESS ADDRESS or the corresponding application.tfstate. Preserve whole instance keys, module labels and provider aliases. No wholesale module move for console or observability. Never copy the original twice as two writable destinations. Require zero unmanaged leftovers among managed instances, distinct destination lineages, and disjoint inventories whose exact union including IDs equals the original. Data reads and root outputs are recomputed, not duplicated bindings.
4. A legacy state has no SSM publications. Treat bootstrap as a **separately reviewed** additive change, not a migration apply. Review Foundation plan without refresh first: only the two declared parameters may be new on a complete legacy deployment. Preserve the existing random password, exact issuer key, DNS and bucket names. Any other create, update, deletion or replacement stops migration. Incomplete deployments require an explicit inventory of missing resources and a separate completion plan. Validate Application against the matching contract and original verified bundle. No guessed passwords, state edits or silent imports.
5. Under an approved maintenance lock, check unchanged backup versions and serials again. Retire the original writable key first (retain immutable backup); publish each reviewed destination only to its matching empty backend using Terraform lineage/serial protections, never force. Keep all writers disabled throughout. Read back and compare both inventories. Separately authorize SSM publication if required; verify both refreshed plans using the migrated original candidate. Require zero unintended writes and no replacement/deletion. Account for any changed runtime caller ARN explicitly before a normal release. Only then enable the new paths. A partially installed app that fails prior-generation checks requires private recovery; never bypass that gate.
6. On interruption freeze both paths, preserve current versions and any emergency local state, re-inventory actual IDs and compare serials. Before infrastructure writes, retire both split bindings and restore the verified legacy version under exclusive control with the old revision and security settings. Restore exactly one ownership set. After any cloud writes, first reconcile drift and new bindings under separate approval; never restore stale state over live writes. Confirm no-op plans and locks before reopening.

### Private offline partition verification

Run only against protected local copies **after the state moves and before any refresh or write**. Use the reviewed revision and jq 1.6+. The four inputs, in order, are the untouched legacy backup, the working legacy copy after moves, Foundation and Application. Use an isolated directory, restrictive permissions and no shell tracing. For an empty destination initialize its own valid empty, independent state; do not copy the other lineage.

```sh
umask 077
jq -es --slurpfile f infra/terraform-stack/envs/foundation/ownership.json \
  --slurpfile a infra/terraform-stack/envs/stack/ownership.json \
  -f scripts/verify-split-state.jq \
  "$PRIVATE/original.tfstate" "$PRIVATE/working.tfstate" \
  "$PRIVATE/foundation.tfstate" "$PRIVATE/application.tfstate" \
  2>"$PRIVATE/check.err"
```

Require exit zero and exactly one count summary. Any other outcome blocks cutover. Do not publish stderr, plans, object identifiers or backups. The filter compares original and destination managed instance addresses, indices, provider bindings, schema, private payload, attributes and sensitive markers. It rejects residual, duplicated, missing, tainted or deposed objects and shared lineages. Data sources and outputs are intentionally recomputed. This does not prove AWS inventory, check live locks, approve migration or replace zero-unintended-change reviews. Rehearse locally with `bash scripts/test-state-partition.sh`; it generates only synthetic state files in a temporary directory.
