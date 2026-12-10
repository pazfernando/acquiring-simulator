# PR #1 — test activation and idle revocation correction

Implementation → Coordinator. This note supersedes the staging and notifier status paragraphs of [the prior local handoff](local-candidate-handoff.md). Historical evidence is sealed. See that handoff for Linear `P-FER-1` / FER-3 document `14ddd98f-feed-4fa1-bc68-e62d6d0b8b69` rev `2026-12-10T21:08:14.914Z` (Coordinator verified), reviewed FER-2 r3/v0.5.1, and the local acceptance checkpoint and domain review pins.

`WI-ACQ-OBS-001` (engineering:WorkItem) — engineering:hasSpecification → `FER-3` (engineering:Specification) — engineering:statesRequirement → `R25` (engineering:Requirement). Adopted rev3 `G5-12` (engineering:AcceptanceScenario) — engineering:illustrates → `R25`.

## Delivery behavior and remaining inputs

The initial protected-main push is the only automatic test writer. It consumes the single build's exact bundle and uses the existing pipeline OIDC role. PR jobs run checks only. The production workflow is outside this correction.

`scripts/deploy_test_release.py` is the preflight and writer entry point. With a reviewed smoke adapter, it stages versioned payloads, installs guarded runtime changes without switching the console prefix, reads back the runtime, and requests smoke under the same writer reservation. Activation checks fresh runner evidence against the same repository, run, reservation, source, digest, test account/region, backend/lineage, post-install serial and exact staged receipt. Readback, saved-plan shape, state, reservation and protected-main checks still guard the activation apply. Failure after acquisition retains the marker for reconciliation; a failed smoke can leave the candidate runtime installed with the previous console prefix. Never clear a failed marker blindly or retry the purchase.

**Missing:** a reviewed runner adapter for `resolve_smoke_runner()`, an isolated test preview origin/route serving the exact staged digest *before* the public switch (including permitted auth callbacks and target API/WS/config binding), approved synthetic demo-user identity with credential custody, and authoritative read-only admission/dispatch evidence access for that same synthetic transaction. These are not present in the pinned sources. DevOps/Coordinator need approved target coordinates, the identity/permissions, an approved fixture and expected result, and a reviewed means for the runner to record the seven checks in `cutover_test_release.SMOKE_CHECKS`. The adapter must run the observations against the staged target, returning a `RunnerSmokeEvidence` bound to the incoming `RunnerSmokeRequest` and a sanitized report's SHA-256 with real start/finish times. The local gate allows at most 600 seconds from the request through activation. A manifest, digest readback, prior report, or the old serving origin cannot supply success. Until an adapter is reviewed and implemented, CLI preflight stops before role assumption or release writes. Local fake-adapter success is not hosted evidence.

## Existing protected test input contract

The workflow currently reads these exact files from the reviewed checkout. Both are absent. The examples below describe the exact key shape; angle-bracket placeholders deliberately fail validation. No source for the missing values or permissions is inferred.

`infra/terraform/test-release-inventory.json`:

```json
{
  "schema_version": 1,
  "environment": "test",
  "region": "us-east-2",
  "account_id": "<12-digit isolated test account>",
  "apply_role_arn": "<existing same-account pipeline role ARN>",
  "backend": {
    "bucket": "<versioned test state bucket>",
    "key": "<test path ending in .tfstate>",
    "kms_key_arn": "<same-account us-east-2 KMS key ARN>",
    "lineage": "<verified test state lineage>"
  },
  "stack_inputs_sha256": "<lowercase SHA-256 of exact TEST_STACK_INPUTS bytes>",
  "dependencies": {
    "acl": {
      "function_arn": "<same-account numeric Lambda version ARN>",
      "code_sha256": "<lowercase SHA-256 of pinned code>",
      "scope": "console.dispatch",
      "owner_ref": "<reviewed dependency reference>"
    },
    "processor": {
      "function_arn": "<distinct same-account numeric Lambda version ARN>",
      "code_sha256": "<lowercase SHA-256 of pinned code>",
      "scope": "sim.iso87a.authorize",
      "owner_ref": "<reviewed dependency reference>"
    }
  }
}
```

`infra/terraform/test-stage-policy.json`:

```json
{
  "artifact_bucket": "<versioned test artifact bucket>",
  "console_bucket": "<distinct versioned test console bucket>"
}
```

An optional `runtime_plan_sha256` pins the reviewed permitted runtime plan additions/configuration delta; it is never an activation override. Both publication buckets differ from the backend bucket. The policy does not have `publisher_arn` or `planner_arn` fields.

| Protected `test` environment setting | Exact binding |
|---|---|
| Variables `APPROVED_TEST_INVENTORY_SHA256`, `APPROVED_TEST_STAGE_SHA256` | Lowercase SHA-256 of the respective file's exact bytes. |
| Variables `TEST_AWS_ACCOUNT_ID`, `AWS_ACCOUNT_ID`, `AWS_ROLE_ARN`, `AWS_REGION`, `ENVIRONMENT` | Inventory account twice, existing `apply_role_arn`, `us-east-2`, and `test`, respectively. |
| Variables `OIDC_SUBJECT`, `TF_STATE_BUCKET`, `TF_STATE_KEY`, `TF_STATE_KMS_KEY_ARN` | `repo:<owner>/<repo>:environment:test` for the executing repository, and exact inventory backend values. |
| Secret `TEST_STACK_INPUTS` | Exact Terraform stack JSON bytes pinned by `stack_inputs_sha256`. It must match environment, account, region, console bucket, state bucket ARN/key ARN and OIDC subject; bind both backend Lambda names and exact versioned invoke ARNs; enable test live trace and supply reviewed `test_live_demo_context`, `test_service_subjects`, and `test_acl_identity` (parameter name/version, KMS key ARN, extension ARN and assertion key ID). Release artifact coordinates and `test_console_release_sha256` are supplied by the writer. |

Provider restrictions, role access to state/reservation and the staged resources, runtime identity and dependency contracts still need independent verification. No AWS access request or provider-side change was made.

## Idle revocation

An idle tick continues checking other connections after a close fails. The failed connection's saved closing marker blocks further delivery and allows a later tick to retry. The invocation still signals failure after completing the sweep, preserving the existing failure signal. Isolated regression coverage uses two subscriptions and a transient callback failure; hosted scheduling, callback behavior and **≤30-second revocation remain unverified**.

Independent QA and Security must retest the exact correction and, separately, the real post-squash build, staged smoke and cutover when the inputs exist. Hosted browser acceptance and human acceptance remain pending.
