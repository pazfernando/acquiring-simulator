# WI-ACQ-PROMOTION-001 — Requirements amendment 2026-12-24

**Status: Draft, pending exact-revision review.** Scope: wording only, in `requirements.md`. Authority: owner decision of Fernando Paz, 2026-12-24, recorded in [owner-decisions.md](owner-decisions.md) ("no Python in the promotion flow; base branch"). This note documents the change; it adds no requirement, gate, input, tool or prerequisite, and it does not rewrite any business rule or acceptance scenario.

## Owner decision applied

- Python is removed from the CI/CD promotion flow; no Python dependency, direct or indirect.
- The promotion flow is implemented with native Terraform plus bash, using `gh` for GitHub API reads and `jq` for JSON.
- Promotion workflow files only: `.github/workflows/terraform.yml`, `.github/workflows/deploy-product.yml`, `.github/workflows/release-promotion.yml`.
- Base is `feature/wi-acq-delivery-shared` at `52d8e5f55b816ed861a68024bb4b66c4c789bb84` (retired the Python workflow and policy checks), not `origin/main` `dec2014f133798503f4465a0745d7e2127f63d89` (which still contains Python).
- Out of scope: `.github/workflows/ci.yml` packaging and tests, and the WS-ACQ-DELIVERY documentation.

## Hashes

| Artifact | Before | After |
|---|---|---|
| `requirements.md` | `57f2a0ace0aedd6763f27bd90bd59aa14729aca890cca53342b8c88b9780f08b` | `f0ebdc0b88b9fa83b3c0155847eea9563c7cd03095393dbdbc9f5dfcd755644d` |
| `ADR-001.md` | `a777ae85413206c0c01e90d9bbeeb014fcb4799a603e214dc35a176437a1c64f` | unchanged |
| `FER-3-baseline.md` | `7f4fa297ca89a332b5665ea90b0fe103b08fe17eb88f95eb9fb0e8f6cea4bf99` | unchanged |
| `owner-decisions.md` | `f2c99c9ce0d8266e3e8f21f17186579b788ced664fd4a481f4ee951d839f7e7a` | unchanged |

Line count 76 → 76. No line added or removed; five lines contain edits (3, 10, 19, 20, 72).

## Old → new wording by section

### Header (line 3)
- Old label: `**Draft · local owner delta · 2026-12-23.**`
- New label: `**Draft · local owner delta · 2026-12-23; revision 2026-12-24.**`
- Added, after the pending-review sentence: `**Revision 2026-12-24 (owner decision, Fernando Paz):** Python is removed from the CI/CD promotion flow; the promotion workflows use native Terraform plus bash with \`gh\` (GitHub API reads) and \`jq\` (JSON), on base \`feature/wi-acq-delivery-shared\`. See the [amendment note](requirements-amendment-20261224.md).`
- All existing pins kept verbatim: Linear P-FER-1/FER-3, snapshot SHA-256 `7f4fa297…`, directive SHA-256 `a02ae95e…`, "SOURCED", pending domain review.

### §1 Mandate (line 10)
- Old: `Work locally on \`feat/plan-promotion\` from verified \`origin/main\` \`dec2014f133798503f4465a0745d7e2127f63d89\`; preserve unrelated work and historical evidence.`
- New: `Work locally on \`feat/plan-promotion\` from the verified base \`feature/wi-acq-delivery-shared\` at \`52d8e5f55b816ed861a68024bb4b66c4c789bb84\` (not \`origin/main\` \`dec2014f133798503f4465a0745d7e2127f63d89\`, which still contains Python); preserve unrelated work and historical evidence.`
- Effect: base revision corrected. Branch name, preservation rule and the rest of the mandate are unchanged.

### §3 Impact and retained scope — FER-3 bullet (line 19)
- Old: `§§3, 5–6, 9 call for updating existing validators and post-apply publication/reuse and installation: retain compatible main checks and release separation where these conflict with no-Python/direct-install-only wording.`
- New: `§§3, 5–6, 9 call for retaining the existing verification outcomes and post-apply publication/reuse and installation behavior: keep compatible main checks and release separation where these conflict with no-Python/direct-install-only wording, expressed with native Terraform and bash (\`gh\`, \`jq\`) instead of Python helpers.`
- Effect: "updating existing validators" is replaced by retaining the outcomes expressed with the approved tools; the "not blanket permission" and "do not import the divergent branch" sentences are unchanged.

### §3 Impact and retained scope — base inspection bullet (line 20)
- Old: `Actual TEST root: \`infra/terraform-test/envs/stack/\` (partial encrypted S3 \`backend.tf\`, native locking), materialized by \`scripts/test_terraform_root.py\`, not proof of a PROD root. Correct active paths. Adapt \`scripts/\` candidate, package and policy checks (\`release_candidate.py\`, \`package_candidate.py\`, \`verify_test_release.py\`, \`check_delivery_workflows.py\`) and TEST-specific routing, bindings, private scratch and installation (\`deploy_product.py\`, \`test_aws_binding.py\`, \`terraform_test_plan.py\`, \`provision_test.py\`) and associated tests.`
- New: `Actual TEST root: \`infra/terraform-test/envs/stack/\` (partial encrypted S3 \`backend.tf\`, native locking), not proof of a PROD root; the legacy \`scripts/test_terraform_root.py\` materialization is not part of the promotion flow. Correct active paths. **Promotion flow (owner decision, 2026-12-24):** the promotion workflows — \`.github/workflows/terraform.yml\`, \`deploy-product.yml\`, \`release-promotion.yml\` — are implemented with native Terraform plus bash using \`gh\` for GitHub API reads and \`jq\` for JSON. No Python dependency, direct or indirect, and no Python helper invocation in that flow. The candidate, package, policy and TEST-specific verification outcomes previously carried by the Python helpers named in the earlier revision (…) remain required and are verified inside those workflows with the approved tools only; those helpers and their tests are not used or ported, and no replacement orchestrator, script, dependency, input, gate or prerequisite is added. **Out of scope:** \`ci.yml\` packaging and tests, and the WS-ACQ-DELIVERY documentation.`
- Effect: the eight Python helpers are named only as superseded carriers of outcomes, never as deliverables. In PR-skills verification outcomes, evidence requirements and PROD independence are unchanged.

### §9 Delivery and activation (line 72)
- Old: `equivalent-or-stronger validators/tests`
- New: `equivalent-or-stronger bash/Terraform validation and tests`
- Effect: tool choice stated explicitly; the strength requirement and every other §9 obligation are unchanged.

## What remained unchanged

- §§2, 5, 6, 7 and the whole §8 acceptance scenario table: byte-identical. §4: byte-identical — its evidence sentence already reads "verify via API"; the owner decision adds no API-verification change there.
- All business rules, payment semantics, identity/configuration rules, private transfer/freshness/recovery rules, §8 scenarios 01–13, the design assumption (two-hour lifetime), the unresolved activation items, and all `DESIGN ASSUMPTION` / `UNRESOLVED` labels.
- Semantic traceability bullets under the header (WorkItem/Specification/Requirement/AcceptanceScenario edges).
- Pins, hashes and quotes of the directive, the FER-3 baseline snapshot and the Linear source of record.
- No new gate, tool, input, prerequisite, script or dependency is introduced. `gh` and `jq` were already used by the workflows inspected at base.

## Contradictions and points needing Coordinator decision

1. **`release-promotion.yml` is absent from the verified base.** The owner decision names it among the three promotion workflow files, but at `feature/wi-acq-delivery-shared` `52d8e5f` the tracked `.github/workflows/` contains `ci.yml`, `deploy-product.yml`, `terraform-checks.yml`, `terraform.yml` only. A `release-promotion.yml` exists only in untracked QA/scratch snapshots (e.g. `target/qa77.O19mxP9H/snapshot/`, `.openclaw/tmp/…`) that reference Python. requirements.md §3 still describes `release-promotion.yml` as "a manual placeholder, not PROD" as found at the earlier base. Decision needed: is `release-promotion.yml` to be authored anew under this work item on the new base, or is the owner's file list aspirational? Requirements wording was left as-is because the source decision itself names the file; it needs an owner/Coordinator ruling before Implementation.
2. **Python helpers still tracked at the base.** `git ls-files scripts/` at `52d8e5f` still lists 40 Python files including the eight named helpers, and `scripts/test_terraform_root.py` still exists, although the workflows no longer invoke Python (`grep -rni python .github/workflows/` → no matches). This is consistent with the decision (workflows only are in scope) but means "no Python in the promotion flow" is a statement about the workflows, not about the repository. Requirements wording states this explicitly; no cleanup of `scripts/` is authorized or implied.
3. **`test_terraform_root.py` materialization.** The earlier text relied on this script to materialize the TEST root. Owner decision forbids Python in the promotion flow; whether the root must now be materialized by other means (or is already checked in at the base) is an Implementation/DevOps question. requirements.md now says the legacy materialization "is not part of the promotion flow" and leaves the mechanism unresolved rather than inventing a replacement.

## Review

This revision changes wording only and must receive a fresh exact-revision independent `ai-sdlc-acquiring-domain` verdict for hash `f0ebdc0b88b9fa83b3c0155847eea9563c7cd03095393dbdbc9f5dfcd755644d`; the prior PASS no longer applies. `ADR-001.md`, `FER-3-baseline.md` and `owner-decisions.md` were read and are unmodified.
