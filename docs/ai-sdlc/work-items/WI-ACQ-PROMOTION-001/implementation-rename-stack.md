# Implementation report: target-neutral Terraform root rename

- Branch/HEAD: `feature/wi-acq-delivery-shared` @ `52d8e5f55b816ed861a68024bb4b66c4c789bb84`
- Checkout: `/home/pazfernando/projects/acquiring-simulator`
- Model: `tinfoil/deepseek-v4-1-flash`
- Scope: local-only; no commit, push, tag, PR, AWS, GitHub API writes or settings changes.

## Semantic binding confirmed before editing

- engineering ontology `/home/pazfernando/.openclaw/workspace/shared/ontology/engineering.yaml` sha256 `79ca3257e1d69ec9b87f81e8a4fd7347f0e73bbf8a08cc368869881f9f0d677f`
- product context `docs/ai-sdlc/PRODUCT_CONTEXT.md` sha256 `b2cda64b9c7fc18bcf78749c581091cb0849e1c5bcf147be63f8fac079cbcd8c` (product `acquiring-simulator`, domain `acquiring-payments`, requirements_review `ai-sdlc-acquiring-domain`)
- business ontology `ontology/acquiring.yaml` sha256 `c36de3ff225cb407d026a73d6b80c04793c2193589a8b8a514d446f4c66f5e06`
- owner decisions `docs/ai-sdlc/work-items/WI-ACQ-PROMOTION-001/owner-decisions.md` sha256 `cfe8e1488e12f1546b15db2cef6d2ee085a8b9c8fcda002e5f1d0caa01371712`

## Destination occupancy check

`infra/terraform-stack` did not exist before the move (`test ! -e` passed). It now contains the moved tracked tree; `git ls-files infra/terraform-stack` = 56 files.

## Files moved

All 56 tracked files moved with `git mv infra/terraform-test infra/terraform-stack` (history/rename preserved):
`envs/stack/**` (root, lockfile, tests), `modules/**` (api, console, data, identity, keycloak, lambda-package, mtls, network, observability, target, ws). Pre-existing uncommitted edits in `envs/stack/lambda.tf`, `envs/stack/main.tf` and `modules/lambda-package/main.tf` were preserved through the move. The root untracked file `s:notifier_handler:WsNotifier mtls:authorizer_handler:MtlsAuthorizer; do` was not touched.

## Files edited

- `.github/workflows/terraform.yml`: path updates (TF_ROOT, configuration fingerprint root/modules, bundle/console-assets symlink targets and cleanup, working-directory anchors, module paths) and target-stop removal.
- `.github/workflows/terraform-checks.yml`: fmt path list, stack validate working-directory, tflint `--chdir` path.
- `.github/workflows/ci.yml`: lines 613-615 packaging handler-check module specs `terraform-test/modules/{api,ws}` -> `terraform-stack/modules/{api,ws}`. The path broke after the move; all other pre-existing uncommitted changes in this workflow were preserved.
- `.gitignore`: active ignore rules for `modules/target` updated to `infra/terraform-stack/modules/target/...` to preserve stack behavior.
- `infra/terraform-stack/envs/stack/tests/direct-bundle.tftest.hcl`: mock caller ARN session artifact `terraform-test-plan` -> `terraform-stack-plan` (test name artifact only).
- `infra/terraform/README.md`: only the two links pointing at the active root updated to `../terraform-stack/envs/stack/main.tf`; legacy Terraform code untouched.
- `docs/aws-operation-a.md`: three active path references updated to `infra/terraform-stack/...`.
- `docs/test-installation.md`, `docs/ai-sdlc/PROJECT.md`: no `terraform-test` references found; no edits.
- `.github/workflows/release-promotion.yml`, `.github/workflows/deploy-product.yml`: no path references found; unchanged.

No HCL logic, resources, versions, variables, secrets or `state.tfbackend` were changed.

## Removed PROD target stop locations (pre-edit line numbers)

Both stops were the identical step `Require an approved Terraform root for this target` with `if [[ $TARGET != test ]]` and fixed `PROD Terraform root and target mapping are not approved.` error:

1. Plan job: lines 364-371 (`if` at 367-370, `printf TF_ROOT` at 371).
2. Apply job: lines 974-981 (`if` at 977-980, `printf TF_ROOT` at 981).

Replaced with target-neutral step `Bind the Terraform root for this target` that only sets `TF_ROOT=infra/terraform-stack/envs/stack` (now at lines 364-367 and 970-973). All other fail-closed controls were left unchanged, including the PROD admission diagnostic at `.github/workflows/release-promotion.yml:292-293` (needed: the fixed missing QA/Security/functional acceptance record error) and the offline `Stop before cloud credentials or infrastructure access` steps.

## Workflow SHA-256 before/after

| Workflow | Before | After |
| --- | --- | --- |
| `.github/workflows/terraform.yml` | `fb910868babe8f9c2b8e563066038e4dab02b1d81b585e62ae1fd57c14f5cac4` | `9cafc8fa6b704a1debe04cee962d417f2e043a69b8de6fac044e7a042298880f` |
| `.github/workflows/terraform-checks.yml` | `6aac397d1d50d75787599153149c5607207129748e785d9ffc8ee0bb01c4e825` | `63ff85654eb4814e2a0f0bd96881d4d8a5e9efc20de9da8f0cf7f1dc4cf002f6` |
| `.github/workflows/release-promotion.yml` | `38fcc9e52922b7615f658be53db06ca98375c31e671bb33fa113486c05a5ddc2` | `38fcc9e52922b7615f658be53db06ca98375c31e671bb33fa113486c05a5ddc2` |
| `.github/workflows/deploy-product.yml` | `6b11a7fb1f35bae587d0c5508ee1f3959ea08c6981927aebb19ff49f056ac739` | `6b11a7fb1f35bae587d0c5508ee1f3959ea08c6981927aebb19ff49f056ac739` |

Also changed: `.github/workflows/ci.yml` `fe65c80115829de81759d707d2c5a32d98d2d0f291eb1902844e4f923e9f4ee6` -> `efaa9d364431fe93341e43de752b8873588333c2f7687017f943433ceeb41f66`.

## Verification results

1. Workflow hashes: captured above.
2. `actionlint` on the four workflows: rc 0, no findings.
3. `bash -n` on all 74 `run` blocks extracted from the four workflows: rc 0, 0 malformed blocks.
4. `terraform fmt -check -recursive infra/terraform` rc 0; `terraform fmt -check -recursive infra/terraform-stack` rc 0.
5. Leftover-reference grep (excluding `target/`, `.git/`, historical evidence, `.openclaw/`):
   - `scripts/test_terraform_root.py:180` (`with_name("terraform-test")`), `scripts/provision_test.py:860-861` (`infra/terraform-test` labels/paths), `scripts/terraform_test_plan.py:17` (`SESSION = "terraform-test-plan"`): outside promotion flow and explicitly not modified.
   - Match in `scripts/__pycache__/*.pyc`: compiled cache artifacts, not edited.
   - `docs/ai-sdlc/work-items/WI-ACQ-PROMOTION-001/*` (requirements, trust, admission-security, WORK_ITEM, requirements-amendment, owner-decisions, operations, ADR-001, impact, security-review, permissions): Coordinator-owned doc set, intentionally untouched.
   - `.openclaw/tmp/**` QA copies: outside repository scope, untouched.
   - Historical evidence under `docs/ai-sdlc/work-items/WI-ACQ-DELIVERY/**` and WI-ACQ-OBS-001 reviews/revisions: intentionally untouched.
   - No active leftover references remain in workflows, active docs, `.gitignore`, or moved stack.
6. Legacy `infra/terraform/**`: no Terraform/code changes. `git diff --stat -- infra/terraform` shows only `infra/terraform/README.md` (2 link-only line changes); all legacy HCL and other files byte-identical.
7. Destination occupancy check passed before `git mv`; 56 files tracked at new path.

## Unresolved items

- PROD continues to fail closed at the existing `release-promotion.yml` missing acceptance-record diagnostic; no acceptance record, gate or prerequisite was added.
- `scripts/*.py` legacy references remain by instruction and out of scope for the promotion flow.
- No commit created; hosted/live GitHub Environment and OIDC controls remain unverified locally.
