# Promotion access and configuration — WI-ACQ-PROMOTION-001

**27 December · local only.** [INSTALL and TEARDOWN](operations.md#installation-and-teardown) supersede the conflicting preview and transfer matrix below. No IAM, GitHub or provider changes. TEST INSTALL uses shared `github-oidc` after one native `test` approval, with exact account, role, backend/lock and scoped readback checks. Only INSTALL dispenses with proof of cross-target IAM denial and exclusive writes (§9 AC10). Neither is established. Use only the approved job's current session for signed GET `/version`. No issuer signing or payment permission. No remote plan permissions.

Teardown additionally needs verified target-only table protection updates, exact console version deletion and authorized scheduling of the one issuer key. The TEST Application key policy grants the pinned writer rotation-status read and deletion scheduling only on that key. For existing keys, follow the [operator procedure](../../../delivery-groups.md#partial-test-application-issuer-key-teardown); refuse before mutation if the policy has not been reconciled. Do not let a teardown writer grant itself authority. No permissions to delete backend/state versions, existing external backups, zones or federation. The PROD zone is still unresolved; neither the TEST ID nor a guessed replacement is usable. No production delivery.

Required reads, not grants or hosted test results: GitHub branch and ref protection, rulesets, comparisons, contents, Environment rules, review history, collaborator permission, Actions runs/jobs and artifact bytes. Verify actual token access before activation. AWS checks require caller and public zone identity; backend location, owner, encryption, versioning, public access, version listings and current/previous state reads; console object and version reads; Lambda configuration, aliases and policies at function, alias and numeric scope; API Gateway stage and deployed export; ACM, ECS and CloudFront readback; KMS description, grants, public key and policy; and signed invocation only of the version route. Teardown also reads table identities, object versions, multipart uploads and residual inventory. These are in addition to Terraform provider reads, scoped stack effects and native backend state/lock operations. No account-wide inspection, permission expansion or policy simulation is a substitute for effective isolation.

**TEST preview (§9, 26 December 2026):** [Inspection only](operations.md#test-demo-preview-only-26-december-2026) uses the existing `test` Environment, eight pinned `TEST_` variables and one existing OIDC role after review. Native locking needs temporary `.tflock` creation and removal beside existing state. No settings changes, live variable enumeration, new grants or plan storage. The following delivery checklist, including versioning and policy requirements for plan custody, is deferred.

**Target design only; enforcement unverified.** Both targets stay disabled pending the checks below and [activation sequence](operations.md). [ADR-001](ADR-001.md), [requirements §§4–7, 9](requirements.md) and [Security conditions](trust.md) govern. Use existing protected settings and evidence. Examples show boundaries, not installable policies, new required variable names or permission to make changes. Reconcile with the exact reviewed workflow, root, provider operations and effective account policies before use.

The local correction also consumes the owner-checked backend ACL owner ID, prefix-filtered S3 ListBuckets, REST base path mappings and ECS ListTasks/DescribeTasks. These reads and their response shapes are unverified on the hosted identity. Missing access blocks the corresponding check; this record grants no permission. No independent write receipt or approved PROD installation record is available.

## GitHub configuration checklist

- [ ] **Settings → Rules → Rulesets:** one protected permanent branch, `main`. Require short-branch PR review, current merge-result CI checks and re-review on change. Protect workflows, reusable callers, actions, scripts, IaC, dependencies/pins and ownership rules with required owner review. Block direct unreviewed changes, force pushes, deletion and bypass. Retain workflow policy, build/tests, secret, dependency/IaC, SAST and Terraform checks. Only integrated push CI produces the release bundle. Verify check source and workflow IDs, not display names.
- [ ] **Tags:** restrict creation of release refs to authorized publishers. Use separate update/delete prohibitions without publisher bypass; cover all release trigger refs including lookalikes. Test actual inherited rules and exceptions for users, admins, apps and automation. A glob is not a stable-version parser or proof of trusted code. A tag can point to arbitrary workflow code unless separately constrained. Verify immutable object, peeled commit, protected ancestry, approved workflow content and numerical release ordering per [runbook](operations.md).
- [ ] **Settings → Environments:** preconfigure only `test` (selected **branch** `main`) and `prod` (selected **tags** for releases only; no branches). Neither `production` nor a planning Environment is valid. Require eligible human Required reviewers per target. Verify **Prevent self-review** is off (`prevent_self_review=false`) for both demo targets. The initiator may review if eligible; one manual native approval after inspecting the plan summary is mandatory. Disallow administrator bypass and prove no alternate bypass. Check effective initiator, rerunner, publisher and reviewer eligibility. If eligibility or enforcement cannot be shown, stay disabled. Verify actual IDs, names, rules and ref types before admitting an Environment job; never derive a free-form name or depend on auto-creation. Freeze settings across the attempt and invalidate on changes.
- [ ] **Settings → Actions:** minimize default token grants; restrict and pin actions to reviewed full commits. CI/validate/status receive no AWS access or OIDC. Give validation only required reads (e.g. contents, Actions and deployment evidence); verify working readback of controls by authorized means, not an assumed admin token. Grant `id-token: write` only across necessary caller/callee boundaries and to the planning and protected execution jobs. Every step there can mint tokens. No untrusted code, candidate tools, unsafe interpolation, inherited secrets or cross-trust caches. Verify canonical caller and reusable workflow, disable legacy writers and remove old trust including rerunnable historical paths. Diagnostic plans cannot feed apply.

## OIDC / IAM matrix

Separate trusts and permissions, even in one account. No cross-target assumption, chained escalation, static keys or non-workflow writer. Each row requires the authorized caller **and** reviewed reusable workflow. Plan has no Environment; apply is gated from its first step. No caller input can switch target.

| Session | GitHub origin required | AWS ceiling |
| --- | --- | --- |
| TEST plan | Verified protected `refs/heads/main` TEST flow following successful current main push CI | TEST discovery, read state, native lock, conditional TEST plan create |
| TEST apply | `test` on main, fresh after approval | Bound TEST plan version read, TEST state write and lock, authorized TEST Terraform effects |
| PROD plan | Authorized protected stable `refs/tags/vMAJOR.MINOR.PATCH` creation in PROD flow | PROD discovery, read state, native lock, conditional PROD plan create |
| PROD apply | `prod` on protected release tag, fresh after approval | Bound PROD plan version read, PROD state write and lock, authorized PROD Terraform effects |
| Publication per target | Same approved apply job after successful state/readiness checks; fresh isolated session after clearing Terraform credentials | Target readbacks, conditional release publication, installation and purchase-free smoke; no plan access, state write or payment access |

**Trust example:** one statement per respective role, not a shared list. Use the actual GitHub issuer (`https://token.actions.githubusercontent.com`) registered in the destination account. Never log tokens. The following placeholders must not resolve to a name-only or ref-only subject.

```json
{
  "Effect": "Allow",
  "Principal": {"Federated": "arn:aws:iam::<target-account>:oidc-provider/token.actions.githubusercontent.com"},
  "Action": "sts:AssumeRoleWithWebIdentity",
  "Condition": {"StringEquals": {
    "token.actions.githubusercontent.com:aud": "sts.amazonaws.com",
    "token.actions.githubusercontent.com:sub": "<verified-exact-sub-for-this-role-and-approved-workflow>"
  }}
}
```

Verify actual effective `sub` includes immutable owner and repository IDs and distinguishes ref-only planning from protected execution. Bind workflow and caller identities and approved revisions via supported subject customization and protected code/ref controls. Check actual claim order, encoding and propagation through reuse. Environment context may replace the ref; verify deployment restrictions separately. Do not invent IAM condition keys for arbitrary claims. For variable tags prove any pattern cannot authorize another caller or an unreviewed tagged workflow; `v*`, a YAML check, a self-asserted session name and post-login STS validation are insufficient. If the enforced subject/controls cannot distinguish trusted code, **block federation**. Separate publication capabilities by actual permissions, not session labels; same-job OIDC alone cannot prove step order. Restrict the whole job to reviewed code and test effective grants.

## One binding per target

Illustrative metadata mapping (not a settings import):

| Source | Example / rule |
| --- | --- |
| Reviewed public configuration | TEST workload `us-east-2`, viewer alias `us-east-1`, root `infra/terraform-stack/envs/stack/` (single root shared by TEST and PROD since the owner decision of 2026-12-24; target differences limited to the commit tag and Environment variables) |
| Repository variables, nonsecret | `TEST_` or `PROD_` plus `AWS_ACCOUNT_ID`, `AWS_REGION`, `TF_STATE_BUCKET`, `TF_STATE_KEY`, `BASE_DOMAIN`, `DNS_ZONE_ID` as appropriate; scope the single target role, real backend region and plan-store location/owner/prefix likewise. No duplicate sources for a value. |
| Protected input store | Only needed target input versions, read-only to corresponding plan and revalidation identities; no Environment secrets for plan |
| Exact Environment | Apply identity (formerly shared `AWS_ROLE_ARN`) and applicable publication identity; never fall back to repository or other target |

Replace the seven-value outside-Environment inequality test with positive binding checks. Reject shadowing, fallback, missing/conflicting values, shared state, unsupported roots and unapproved overrides. In both jobs compare with independently reviewed target expectations, verify STS account and actual assumed role including path/role identity and intended session, expected bucket owners and regions, exact state key, domain and public DNS zone. Discover backend location with expected owner (explicit null location means `us-east-1`, missing proof fails); do not infer from workload. Preserve existing external TEST bucket and `env/test/terraform.tfstate`. Generate the same private partial file for `terraform init -backend-config=backend.tfbackend`: bucket, key, backend region, allowed account IDs, encryption and `use_lockfile=true` in default workspace. No credentials and no backend role switch. Compare private fingerprints of effective settings, root, backend and input versions across jobs; verify intended identities separately. Never expose private values or low-entropy input hashes.

## AWS configuration checklist

- [ ] **State and discovery.** Scope `s3:ListBucket` and `s3:ListBucketVersions` to necessary prefixes on the bound bucket; allow exact state `s3:GetObject` / `s3:GetObjectVersion` and only apply `s3:PutObject`. Neither deletes state. Both get `s3:GetObject`, `s3:PutObject` and `s3:DeleteObject` only for native lock operations on the exact `<state-key>.tflock`. No lifecycle expiry or transitions on state or lock, no version deletion. Read location, ownership, encryption, public blocks, policy/status, lifecycle, versioning and complete history. Preserve external TEST SSE-S3 controls; existing TEST state may lack versioning, **not** plan storage. Prove absent-state init separately; if it writes, stop for separately authorized backend bootstrap outside the ordinary planner. Never broaden plan or reset existing state.
- [ ] **Live reads.** Bound provider refresh and ownership checks to needed resources and regions: AZs, subnets, zone and records, ACM in both regions, API/stages, distribution, ECS task/image, database and journal metadata, IAM policies, KMS public key/status/policy/grants, Lambda configuration, versions, aliases and grants, release storage and console history. Account for list/describe APIs requiring broader resource scope with supported conditions; review each exception. No business-row or signing rights. No plan infrastructure, state, IAM, release or application mutations.
- [ ] **Writes.** Derive exact service actions and resource boundaries from each approved root. Limit `iam:PassRole` to named runtime roles and matching `iam:PassedToService`; constrain role/policy creation to approved runtime scope with no self-grant, federation changes or bootstrap rights. Preserve issuer-only signing. For release, scope conditional ZIP creation/version readback, revision-guarded function updates, aliases, expected grants and console cutover; TEST `execute-api:Invoke` only on the verified `version_read_arn`. No blanket deploy policy. Verify exclusions under effective resource, identity, key and organization policies.

### Temporary S3 custody

- [ ] Before first plan, require separate private encrypted versioned storage per target or demonstrated disjoint prefix/policies in suitable existing storage. Never rely on a resource to be created by this plan. Verify expected owner, BucketOwnerEnforced (ACLs disabled), all four public blocks, nonpublic policy/status, TLS-only access, approved default encryption with overrides denied, and versioning **Enabled**. If using KMS, scope key use to required operations, S3 service and target encryption context; never use the issuer key. Separate state, locks, releases, console and emergency recovery from plan IAM and lifecycle. Check overlapping existing rules, replicas and retention holds before use.
- [ ] Only target plan may `s3:PutObject` under its unique target/full-SHA/run/attempt prefix with `If-None-Match: *`. Enforce at the bucket too. No overwrite, ordinary delete, version delete, ACL or policy edits. Only target apply reads the bound object with `s3:GetObjectVersion` and explicit VersionId (narrow to exact key/version where enforceable); no `s3:GetObject` latest fallback. Scope any private inspection separately, read-only by exact version, audited and time-limited. Deny other principals and cross-target paths. Require protected audit records for object access and cleanup.
- [ ] **Cleanup:** independently expire current and noncurrent versions, remove expired delete markers and abort incomplete uploads. Example below: TEST-only fragment for a **new isolated** prefix, one-day lifecycle units for illustration, not a guaranteed deletion deadline. Mirror only under the independently bound PROD prefix. Merge, never replace unrelated rules. Use a separate scoped custodian to verify complete paginated version/marker and upload listings and remove abandoned, rejected, expired or consumed objects by exact version under the agreed cleanup window. Do not disturb active reviews. Verify actual disappearance, record sanitized counts/time, investigate failures or holds and suspend use if cleanup is unproven. Lifecycle is asynchronous; the workflow enforces validity independently.

Example bucket **deny fragment** for single-request uploads and matching lifecycle rules (two different S3 configurations; neither grants access):

```json
{
  "Sid": "RequireConditionalPlanCreate",
  "Effect": "Deny",
  "Principal": "*",
  "Action": "s3:PutObject",
  "Resource": "arn:aws:s3:::<plan-bucket>/plans/test/*",
  "Condition": {"StringNotEquals": {"s3:if-none-match": "*"}}
}
```

```json
{
  "Rules": [
    {
      "ID": "TestPlanVersions",
      "Status": "Enabled",
      "Filter": {"Prefix": "plans/test/"},
      "Expiration": {"Days": 1},
      "NoncurrentVersionExpiration": {"NoncurrentDays": 1},
      "AbortIncompleteMultipartUpload": {"DaysAfterInitiation": 1}
    },
    {
      "ID": "TestPlanMarkers",
      "Status": "Enabled",
      "Filter": {"Prefix": "plans/test/"},
      "Expiration": {"ExpiredObjectDeleteMarker": true}
    }
  ]
}
```

- [ ] **Prove isolation before activation:** wrong issuer/audience/IDs, PR/fork, wrong workflow or ref, missing Environment, plan-to-apply, cross-target, state overwrite by plan, unconditional plan PUT, latest read, unrelated lock and policy escalation must fail. Verify positive paths, negative outcomes and recovery under separate authority. Record sanitized role/control identities, evidence references and date; a local example or policy simulator alone is not hosted enforcement.
