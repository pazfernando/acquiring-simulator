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

## Post-commit verification — 2026-12-29

Base commit b03d18b on feat/foundation-application, parent 75192dc (fetched origin/main).
The following evidence supersedes the direct-bundle warning and the missing contract in the installed-generation rehearsal, not the full regression limitations.

- Replaced the removed Keycloak module override and obsolete input names with Application's TEST writer, key, public zone and mocked SSM v1 and origin reads. The original direct_bundle run and all its ZIP assertions are unchanged. Both roots passed Terraform 1.17.2 init (backend disabled, lockfile read-only) and validate without validation warnings. This does **not** run terraform test or provision resources.
- The actual shell contract validator accepted the synthetic SSM document and rejected a mismatched digest. Ran the installed-generation block of scripts/test-stack-delivery.sh with its fixture setup, adjusting only mount paths for the isolated test runner. Seven-function checks, prior release and revision continuity, grant scopes, outputs, OIDC/JWKS and HTTP smoke doubles passed after saving. Not a full execution of the historical script: downstream single-group teardown and combined-plan fixtures still require migration.
- actionlint passed. The real readiness and authority scripts passed 15 and 35 synthetic cases respectively. Node console: 44 passed, none skipped.
- Python discovery in this sandbox: 249 tests; 141 failures, 112 errors, four skips (no Terraform executable in the general test sandbox). Counts include subtests; the different skip count is not evidence of improvement. Of 253 failure/error entries, 230 came from test_provision_test and 15 from test_native_terraform. The remaining four modules reproduced eight errors in 82 tests: five missing legacy root lockfiles, two obsolete job lookups (route/result) and a three-step candidate assumption. No legacy writer, third root or access exception was added.
- Offline Maven verify reproduced Testcontainers' "Could not find a valid Docker environment". The sandbox does not expose a Docker socket. Repeat the non-isolated CI step with JDK 25 and a usable Docker daemon in a trusted environment:

```bash
docker info --format '{{.ServerVersion}}' &&
mvn -B -ntp -Daether.transport.http.retryHandler.count=0 -Daether.connector.http.retryHandler.count=0 \
  '-Dtest=!ConsoleHistoryRouteDynamoIntegrationTest,!ConsolePurchaseBrowserIT,!WsNotifierHandlerIT' verify
```

This command does not cover the separate isolated browser and integration jobs. TEST rollout remains gated. No live AWS, backend or GitHub deployment evidence was collected.

## Independent delivery and teardown rehearsal — 2026-12-29

Follow-up on b03d18b, local only. No permissions, live resources or backends were changed. The two workflow gates use the existing TEST Environment. No PROD route was enabled.

- Added 18 scenarios in test-delivery-authority.sh running the actual teardown command and cleanup blocks with Git, AWS, Terraform and GitHub doubles. Both groups accept a sealed, scoped delete exactly once or a no-op. Neither accepts another group's plan, replacement or a modified seal. Foundation refuses Application locks, existing instances and a late change before apply. Partial Foundation without a planned console bucket deletion needs no bucket scan. A denied, truncated or nonempty version/marker listing now stops Foundation before apply, not after other deletions. This needs s3:ListBucketVersions only on the named console bucket. No version purging or forced deletion. A read is not an atomic cross-state lock: keep all other writers frozen.
- Added 29 caller/metadata checks in test-delivery-groups.sh using extracted shell from deploy-product.yml and terraform.yml. Also reran 9 path, 10 contract, 8 plan-boundary and 7 candidate decisions. Inventories remain disjoint (85 and 101 declarations). The Terraform CLI plan portions were not rerun in this sandbox.
- Repeated 35 authority cases, 15 readiness cases, 7 synthetic reverse-dependency checks, actionlint, Bash syntax and 44 Node tests. Extracted historical diagnostic and saved-plan checks passed. No full pass claimed for test-stack-delivery.sh.
- Separate disposable rehearsals (not CI jobs): scripts/foundation.sh without a bundle accepted simulated initial and update paths and refused state drift, an existing console bucket on initial creation, cross-group ownership and missing regional logging. The Application teardown archive step accepted a synthetic CI bundle and rejected modified bytes. No real provider execution, AWS calls, state access, browser or payment acceptance.
- Python discovery repeated: 249 tests, 141 failures, 112 errors, 4 skips. Of 253 failure/error records including subtests: StackDispatch 230, NativeWriter 15, Installation 3, ProductGate 3, WorkflowTests 1, PreviewChecks 1. The retired route/writer/result jobs and missing legacy materializer are confirmed examples, not proof that all failures are harmless. The additional checks above do not establish one-to-one coverage. Keep historical tests visible pending reviewed migration of their remaining guarantees. Do not restore the old deployment path or waive mandatory checks. Docker-dependent acceptance remains outstanding.

## Native-delivery transition — QA only, 2026-12-29

Six migrated regression cases passed against the tracked Terraform roots and declarative workflow graph: TEST Fargate/RDS dependencies, federated realm and service grants, two-region certificate and secret boundaries, Application Lambda ownership, protected candidate routing and terminal job/cleanup ordering. Five independent disposable mutations were rejected (EC2, larger database, registration enabled, DNS overwrite and misplaced Lambda permission). Graph checks do not attest to the actual GitHub environment or runtime approval.

Full Python discovery still fails: 249 tests, 141 failures, 106 errors, four skips. Records including subtests: StackDispatch 230, NativeWriter 15, WorkflowTests 1, Installation 1. No tests were removed from discovery. Replace the remaining retired execution contracts only against verified native equivalents. The existing script-based deployment and teardown do not satisfy the updated ADR. No remote changes or release approval.

## Native delivery — TEST preflight and Keycloak

Application now runs offline init and validate separately. The provider-free target module retains the pinned bucket check. Before backend initialization, direct AWS CLI commands collect only identity and configuration evidence in the private runner directory. Terraform checks the STS account and exact assumed-role session before storage reads. A second provider-free check requires the same identity, the regional API Gateway logging role, bucket location and owner, enforced ownership, encryption, all public access protections and a nonempty encrypted state object. No state body is read by these steps. A syntactically valid logging ARN does not prove the role's trust or write permissions.

The TEST ALB target now requires HTTP 200 at the realm discovery path instead of accepting 3xx from the root. ECS waits for a steady service with a 180-second startup grace period. Neither check verifies public TLS, DNS, issuer identity, JWKS URI or signing keys. Retain the strict external checks pending an equivalent native implementation. The reviewed hashicorp/http implementation follows redirects and does not retry HTTP 404; it was not added. No new action or provider pin was introduced.

Both roots passed backend-disabled Terraform 1.17.2 validation. Actionlint, six migrated Python cases, 44 Node cases, the existing offline admission, readiness and teardown simulations passed. Eleven new synthetic receipt plans are pending CI; validate alone does not execute their assertions. The historical regression and Docker limitations above remain. The workflows are not script-free: artifact custody, protected-run verification, fingerprinting, locked operations, external probes, teardown and realm staging remain open. No publication, live operations or activation.

## Follow-up after 6e47483 — TEST writer boundaries

Local only. Both delivery jobs now bind target metadata declaratively. Each root fixes its own group, and the provider-free target requires the matching TEST role, state key, backend region, account, domain and zone before federation. Environment admission, OIDC, artifact checks and post-federation receipts are still required. Application no longer generates its target environment via a Bash step. Foundation no longer exports the same target inputs from its install script.

Offline evidence:
- Both roots passed Terraform 1.17.2 validate with backend disabled, locked AWS 6.74.0 and random 3.9.1. No remote state, AWS or deployment operations.
- Actionlint passed. Non-plan delivery checks passed: 9 change ranges, 10 contract cases, 85 Foundation and 101 Application disjoint resource declarations, 24 protected caller cases plus declarative bindings, 8 saved-plan boundaries and 7 candidate decisions.
- 15 readiness cases, 35 authority cases, 18 teardown scenarios and 44 Node tests passed. The admission test exercises both dispatch and CI events. All 12 Installation tests passed, including real synthetic Git tree fingerprints and rejection of a stale Foundation contract after replacing the ALB source group with public ingress in a temporary fixture.
- Python discovery remains red: 249 tests, 141 failures, 104 errors, 4 skipped. Reports include subtests: StackDispatch (230) and NativeWriter (15). Confirmed examples reference retired route/writer jobs and the absent infra/terraform-test/envs/stack/.terraform.lock.hcl. A traced execution reached the missing lock before its intended assertion. This does not classify every failure as obsolete. Port remaining cases with equivalent coverage; do not waive them or restore the old deployment path.
- Not run here: the 3 existing provider-free target cases, 7 new rejection cases (including a paired Foundation role/key supplied to Application), 11 synthetic receipt plans and other Terraform plan-based tests. The local Terraform runner permits validate, not plan. Docker-dependent verification remains outstanding. Locked operations, artifact handling, scope detection, approval checks, probes, realm staging and teardown still contain scripted steps; the no-deployment-scripts requirement is not yet met.

## TEST delivery QA — current jobs only

No new retention requirement or backward-compatible installer. The superseding TEST INSTALL requirements (§9, AC06/AC11–12) retain technical safeguards for evidence, locks and recovery. Those are not a requirement to execute the former single-state delivery workflow.

Removed the obsolete StackDispatch harness (including its fake CLI and 61 test methods) and replaced NativeWriter (18 methods) with FoundationDispatch (15 methods) and ApplicationJob (20 methods). The release candidate fixture remains independently reusable. The removed harnesses targeted a missing infra/terraform-test tree, route/writer jobs, a Python guard, separate PLAN/APPLY dispatch or release storage that these jobs do not use. No deletion of live or stored data, state, approval records, product features or test evidence. No workflow or deployment change in this QA update.

- Application: execute the checked-in plan, apply, clear-session and cleanup steps. Exercise sealed bytes, repeat refusal, native locking, plan counts, state/input/approval changes, owner and destructive-action rejection, 186 foreign declaration subcases, redacted diagnostics (including the regional API Gateway logging failure), interrupted apply and emergency cleanup.
- Foundation: exercise the current manual entry without a release bundle, initial/update/no-op, external prerequisite refusals, state and input comparisons, one-shot apply, origin secret continuity, inventory and readiness failures.
- Offline doubles replace external commands and selected boundaries (including snapshot capture, authority and readiness). These are not end-to-end deployment tests. Separate authority/readiness suites exercise those boundaries with simulated service responses. No one-for-one parity claim for tests of the retired installer.
- Full Python discovery: 205 methods discovered, 201 passed, 0 failures/errors, 4 skipped (Terraform CLI absent in the Python sandbox: identity key boundary, missing module/input, local saved plan, DNS console predicates). The previous 249-method baseline is not the same suite. Node 44/44, actionlint, readiness 15, authority 35, teardown 18, scope 9, contract 10, protected caller 24, saved-plan boundaries 8 and candidate selection 7 passed. No new Terraform plan, Docker or cloud verification. Script removal remains separate work.

## Local follow-up to a4c2f8a — preflight and remaining activation gates

Teardown now binds its selected role and state to the target module declaratively before federation. Application checks the Route 53 public zone receipt before backend initialization, in addition to the existing snapshot and DNS checks. Terraform consumes the backend arguments directly, without generating review-backend.tfbackend. Both writer roles remain pinned to their own TEST key. No new cloud operations were executed.

Both roots passed backend-disabled Terraform 1.17.2 validation with locked providers. Actionlint, 201 Python tests, 44 Node tests, 15 readiness, 35 authority, 18 teardown, 9 path, 10 contract, 24 caller, 8 saved-plan and 7 candidate cases passed. Four Python Terraform cases were skipped. The expanded set of 15 receipt plans (including 4 zone mutations), 10 target plans and other Terraform plan/state exercises still need a runner with isolated local Terraform. The Docker engine was unavailable. Treat the checks as local evidence only.

Activation remains blocked. The native-only requirement is not met. In particular, the current teardown edits eight literal prevent_destroy settings in a temporary working tree; the normal roots must remain protected. Terraform documents [literal lifecycle arguments](https://developer.hashicorp.com/terraform/language/meta-arguments/lifecycle). Native Environment gating alone is not a test of the approval record, the producer attempt or the applied artifact. The workflows still use scripts for live review records, archive inspection, state and plan comparison, post-apply verification and cleanup. Keycloak still stages the realm with a shell and verifies public OIDC and JWKS through local-exec. Do not drop these checks or enable the deployment as a workaround. No exception to ADR 002 has been granted.

## Declarative TEST lifecycle selection — local follow-up to 75ba580

The approved design replaces the temporary sed edits described above. Normal checkout verifies Terraform lifecycle overrides for the two ACM certificates, validation record, two SSM parameters, console assets, index and issuer KMS key. Teardown omits only the selected group's JSON policy. No third state, cross-group apply or source restoration. Existing template and KMS single-declaration regression checks remain in force.

Both normal roots passed backend-disabled Terraform 1.17.2 validation. Local Git sparse checkout and archive verification ran against a synthetic repository. All 22 removal scenarios passed with Terraform, AWS and GitHub service responses simulated, including unexpected restored guards and source changes rejected before planning. Actionlint, 35 admission, 15 readiness, 9 change ranges, 10 contract cases, 8 lifecycle guard checks, 24 caller cases, 8 ownership boundary cases and 44 Node tests passed. Python: 201 passed, 4 skipped, no failures. The 16 new provider-free selection plans are for CI, not run here. No real destroy, live approval, remote state access or deployment. The no-deployment-scripts requirement remains open outside lifecycle selection, including archive handling, admission, locked execution, verification, recovery and Keycloak.

## Local follow-up to 5fab90e — artifact paths and regional preflight

Application passes its private release directory to Terraform rather than creating and removing checkout symlinks. Both installation and removal keep the original ZIPs. Four new offline checks exercise the actual console extraction step: valid, altered, extra and missing files. Foundation now uses direct STS and regional API Gateway reads plus a target-module precondition before backend init. Missing receipts, wrong caller and invalid role ARN must fail closed. Neither root manages the regional account setting. Later readiness probes remain in force.

Both roots passed Terraform 1.17.2 backend-disabled validation with locked providers (local installation reported unauthenticated; no independent signature verification claimed). Actionlint passed. Python: 206 passed, 4 skipped for unavailable Terraform CLI in that suite. Node: 44 passed. Offline runs: 7 candidate decisions, 9 change ranges, 10 contract cases, 8 lifecycle guards, 24 caller cases, 8 plan boundaries, 35 admission cases, 22 teardown scenarios, 15 readiness cases. No shared managed declarations found (85 Foundation, 101 Application). External services simulated. No AWS or remote state access.

Outstanding: actual Terraform plan tests including 16 lifecycle and 22 synthetic AWS receipt cases (7 new), Docker-dependent integration tests and complete regression coverage. Validation does not exercise output preconditions on live data. Native-only activation remains blocked: approval evidence, release extraction and integrity, fingerprinting, locked execution, recovery, smoke probes, Keycloak realm staging and OIDC readiness still use scripts. Do not bypass those controls or deploy either workflow.

## Foundation backend preflight — local continuation on 5fab90e

Direct AWS CLI metadata reads and provider-free target preconditions precede native Terraform init and validate. The Foundation writer retains the snapshot checks, plan seal, ownership checks and pre-apply approval recheck. Application retains the canonical owner check. No IAM grants or managed resource changes. The target module and Terraform checks workflow are shared changes; use the mixed-change procedure.

- Saved sources: Terraform 1.17.2 validated both roots with backend disabled and lockfile SHA-256 verified (AWS 6.74.0, random 3.9.1). This does not evaluate the synthetic plans. Actionlint passed. Python discovery: 210 run, 206 passed, 4 skipped for missing Terraform in the test sandbox. Node: 44 passed.
- FoundationDispatch: 16 tests including failure injection at 14 preflight boundaries, using simulated commands and separate YAML assertions. Readiness 15, admission 35, teardown 22 passed with service doubles. Seven candidate decisions passed before the first package plan stopped with exit 127 (no Terraform in the general test environment). Non-plan delivery-group sections passed: 9 change ranges, 10 contract cases, 8 lifecycle guards, 24 caller cases, 8 saved-plan boundaries, disjoint inventory 85/101.
- Terraform CI now explicitly requires the CLI and runs FoundationDispatch, ApplicationJob and ChallengePredicates with system Python and PyYAML. Local selection: 41 discovered, 37 passed, same 4 skipped (not additional tests). Hosted execution remains unverified. Ten new Foundation storage plans (valid and nine invalid fixtures) join the existing receipt, package, lifecycle, state and target tests; none of those Terraform plans was run here.
- Do not activate. Native-only delivery remains incomplete: review evidence, release handling, plan custody, recovery, teardown, readiness and Keycloak realm staging still include scripting. Keep the strict issuer, JWKS and redirect checks. Docker integration was not run; the isolated runner has no socket. No hosted CI, remote state, AWS or publication.

## Native initialization and diagnostic routing — local follow-up

Both jobs run init and validate directly after the receipt gates, with read-only provider locks, a pinned account, encryption and S3 locking. The GitHub API token is not assigned to these steps. On failure only, the provider-free target module reads the private log and exposes a fixed label for lock, authorization, provider installation or disk exhaustion; missing, oversized (>65536 bytes), ambiguous or unknown diagnostics return cause undetermined. No raw log output. The failure step cannot turn a failed installation into a successful one. The redaction threshold limits classification, not disk usage.

Local evidence on feat/foundation-application based on 5fab90e: both roots passed Terraform 1.17.2 backend-disabled validate, actionlint passed, Python 207 passed / 4 skipped / 0 failures (211 discovered), JS 44 passed. The hosted subset selects 42 tests, 38 passed locally and the same 4 CLI-dependent tests skipped. Offline simulations passed: 15 readiness, 35 authority and 22 teardown. Non-plan checks passed: 9 change ranges, 10 contracts, 8 lifecycle guards, 24 caller cases, 8 plan boundaries and 85/101 disjoint declarations. The 10 new real Terraform log-classification fixtures are pending along with the previously documented plan, Docker and hosted checks. Workflow tests with simulated commands verify routing and private capture, not execution of the HCL classifier.

**Activation remains blocked.** The [GitHub actor context](https://docs.github.com/en/actions/reference/workflows-and-actions/contexts) identifies the initiator, not the eligible human reviewer in the [run approval history](https://docs.github.com/en/rest/actions/workflow-runs#get-the-review-history-for-a-workflow-run). Keep reviewer identity, permissions, protection settings, approval continuity and provenance checks. Do not replace strict first-response 200 checks with an HTTP client that follows redirects. [Keycloak startup import](https://www.keycloak.org/server/importExport) needs a realm file even with environment substitutions. The digest-pinned image does not include our realm. No new registry, image, access grant, tooling exception or alternate approval policy is assumed. Neither cloud access nor a deployment was performed.

## Direct GET evidence and Keycloak — local follow-up on 5fab90e

Owner approved direct GitHub GET and HTTPS checks, not general scripts or cloud operations. The workflows use private receipts and the existing provider-free target module. The approval must match the recorded environment, reviewer login and ID, not the initiating actor. Application replaces the scripted currency step with direct GETs and plan-time checks including the SHA-256 of the unchanged release archive. Existing authorization and collaborator permission checks remain.

Removed the Foundation OIDC local-exec without renaming its Terraform address. The retained marker alone is not proof of readiness. Foundation verifies discovery and JWKS after writes; the Application root requires both on install and the job probes again before apply and after smoke. Teardown is independent of issuer availability. A failed post-apply check requires private reconciliation.

Local evidence: Terraform 1.17.2 validated both saved roots without backend (locked provider hashes verified); actionlint passed. Python 215 discovered, 210 passed, 5 skipped, no errors. Node 44 passed. CI's selected subset ran locally with 41 passed, 5 skipped; the skipped IDs match discovery. CLI-dependent HCL receipt tests are selected by CI but NOT executed here. Offline doubles exercise ordering, read failures, URL/GET scope and redirection of private output, not actual GitHub, Keycloak, certificate or HCL responses. The infrastructure readiness suite now has 11 cases; its four former shell OIDC negatives (issuer, use, exponent, redirect) moved into the provider-free evidence test, alongside reviewer, attempt, archive, expiry, HTTP status and signing-key mutations. Authority 35, teardown 22, scope 9, contract 10, lifecycle guards 8, caller 24, saved-plan boundaries 8 and candidate decisions 7 passed. No change to the 85/101 disjoint resource declarations.

Still blocked for activation: hosted checks, full Terraform plans and container integration, remaining scripted review and release handling, locked operations, smoke, cleanup, teardown and realm file staging. No cloud, state access, push or release. No independent QA or security sign-off implied.
