# Foundation / Application — local implementation report, 2026-12-29

Branch feat/foundation-application from fetched origin/main 75192dca16806185f7a7582051991d792a89916f. No push, merge, AWS operation, remote state access or migration. TEST only. [Decision and ownership](ADR-002.md) · [Operator procedure](../../../delivery-groups.md). Retain WI-ACQ-PROMOTION-001 engineering/acquiring v0.1.1 draft pins and historical evidence. This is local engineering evidence, not independent QA/security sign-off or release approval.

## Acceptance evidence

- 1–2: Separate root/module graph and workflow checks. No bundle input in Foundation. Application uses SSM, named decryption and live probes, not another state. These are local structural and synthetic checks, not live provisioning.
- 3–5: Nine path cases including UI, transaction engine, module/symlink targets, shared supply, docs and mixed changes. Automatic Application holds mixed changes pending a fresh dispatch against the same successful CI run and attempt.
- 6: Ten synthetic contract cases (valid, absent and invalid fields). A valid contract alone is not proof of resource health. OIDC/JWKS and ECS checks precede Application planning.
- 7–8: Two successful Terraform 1.17.2 provider-free target module plans and rejection of legacy key. Disjoint allowlists: 85 Foundation and 101 Application declarations (not instance counts). Eight positive/negative saved-plan fixtures covering cross-state actions, replacement, teardown and deletion. No AWS provider plans executed.
- 9: Bash syntax, actionlint on seven workflows, recursive terraform fmt and local TFLint on both roots passed. CI still requires provider validation and AWS rules. Check the live OIDC subjects, trust policies, branch protection, approvals, artifact provenance and actual deny boundaries externally before rollout. No assertion that these external changes have been made.
- 10: Java 25 offline Maven unit subset excluding IntegrationTest and IT: 990 tests, zero failures/errors/skips. Node console tests: 44 passed, zero skipped. Full regression acceptance remains open.

## Unresolved checks — do not activate

- Provider registry unavailable inside the offline pilot; no cached AWS 6.74.0 or random 3.9.1. Backend-disabled init failed, so complete root validate, real plan behavior, drift and migration rehearsal remain unverified.
- CI-like Maven verify: 1,039 tests, 25 errors, zero assertion failures. Integration suites rely on Testcontainers/DynamoDB Local; the isolated pilot exposes no Docker socket. No browser or payment acceptance.
- Python discovery on original tracked files and staged split each reported 249 tests, 141 failures and 115 errors including subtests. Equal counts do not prove identical causes or a clean baseline. Recheck in the supported integration environment.
- The historical isolated test-stack-delivery.sh passed native summary, partial inventory, diagnostics and seal checks, then exited 2 on the missing contract fixture. It models one state, old role and one teardown. No tests were disabled or legacy writer fallback enabled. Port its fixtures and the legacy root mock before claiming regression closure.
- Before activation, complete the external prerequisites in the runbook, including the regional CloudWatch role, distinct restricted IAM writers and protected backend initialization. Recover partial installs privately. Validate actual GitHub push/dispatch, approval rejection and teardown order in separately authorized TEST. PROD remains disabled.

## Follow-up — 2026-12-29, local verification only

Reduced SSM v1 to canonical table names/ARNs and the stream reference. Both workflows now check the exact runtime guardrail, DynamoDB stream identity, bucket protection, HTTPS status 200 without redirects, issuer, JWKS URI and an RS256 signing key including key ID, modulus and exponent. The saved-plan gate rejects incomplete/deferred plans, unsupported data-source actions and plan rendering errors. Application admission also requires the default workspace.

Executed the complete five-script offline step extracted from terraform-checks.yml with TF_IN_AUTOMATION and TF_INPUT=false:

| Test | Observed |
|---|---|
| test-delivery-groups.sh | 9 path, 10 contract, 3 target and 8 plan cases; unchanged disjoint inventories |
| test-foundation-readiness.sh | 15 cases against the production readiness function with network clients doubled, including secret rotation, missing CloudWatch role, bad discovery and stale stream |
| test-delivery-authority.sh | 35 decisions using the real admission shell, mocked GitHub and revision lookup; rejected wrong state/role, prior approval, stale artifact, review rejection and PROD |
| test-release-admission.sh | 7 candidate decisions executing the actual workflow selection block against fixture CI data, including identical automatic/manual selection; 6 real provider-free Terraform package plans including altered archives/manifests |
| test-state-partition.sh | Real Terraform local state moves with synthetic v4 bindings: 3 original, 1 Foundation, 2 Application, 0 leftovers; 6 refusal cases, restore/list check and 7 teardown guard cases |

Final local run: all five passed, actionlint, Bash syntax, Terraform recursive format, TFLint on both roots and 44/44 JavaScript tests passed. No AWS or GitHub mutation. These checks exercise the current split without changing the historical suites to obtain a green result. The original 990-test Java subset result above was not re-counted as a new run.

Remaining limits above still apply. Direct reproductions of historical Python errors include missing infra/terraform-test/envs/stack/.terraform.lock.hcl, an absent writer job and an expectation of three candidate steps. The current root is not that historical materializer. Do not restore a third writable root, relax approvals or point old writers at new backend keys to satisfy these tests. The original delivery fixture and direct-bundle mock still target the former topology. Full provider-backed validation and Docker-based acceptance remain unverified. Local rehearsal is not a remote state change.

## Local provider validation — 2026-12-29

This supersedes the earlier provider availability blocker only. On feat/foundation-application (base 75192dca16806185f7a7582051991d792a89916f), Terraform 1.17.2 initialized both roots with backend disabled and lockfile read-only, then validated both successfully (combined exit 0). Foundation had no validation warnings. Application (envs/stack) reported Invalid override target at tests/direct-bundle.tftest.hcl:17: the former module.keycloak is no longer in the Application graph. This is a fixture migration item, not a successful terraform test run.

The network-isolated CLI used a private filesystem mirror of hashicorp/aws 6.74.0 and hashicorp/random 3.9.1. ZIP SHA-256 values matched the reviewed lockfile entries before use; the local mirror reported unauthenticated, not publisher signature verification. No remote backend, AWS API calls, plan, apply, state migration or production activation. Provider validation does not replace integration or live deployment evidence.

Semantic pins verified against WORK_ITEM.md: engineering 0.1.1 /home/pazfernando/.openclaw/workspace/shared/ontology/engineering.yaml (79ca3257e1d69ec9b87f81e8a4fd7347f0e73bbf8a08cc368869881f9f0d677f); acquiring 0.1.1 ontology/acquiring.yaml (c36de3ff225cb407d026a73d6b80c04793c2193589a8b8a514d446f4c66f5e06). Both are draft references, not approvals.
