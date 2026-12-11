# WI-ACQ-DELIVERY — PR #1 delivery checkpoint

**2026-12-10 · PR checks green at the recorded baseline · hosted test deployment NO-GO as written.**

## PR evidence

[PR #1](https://github.com/pazfernando/acquiring-simulator/pull/1) was open on `feat/wi-acq-auth-001` at `2bef4b0a122ced169e4d7cdde0710a632ed8ae60` against `main` at `07cd985dc86e82254f710d01e242c3005e2a50f7`, with no auto-merge request or merge queue entry at preflight.

The `pull_request` [CI run 48672622524](https://github.com/pazfernando/acquiring-simulator/actions/runs/48672622524) completed successfully for that exact PR head. The passing jobs were **Resolve candidate revision**, **Delivery workflow property checks**, **Build and unit/integration tests**, **Secret scan**, **IaC and dependency scan**, **SAST (CodeQL)**, **terraform-static / Format, validate, lint, policy**, and **Required checks summary**. The separate **CodeQL** check also passed. **Build release artifact (main only)**, **Verify automatic test release inputs**, and **Install verified test release and require smoke before console activation** were skipped. These are baseline results; checks for any successor revision are tracked separately on the PR.

## Owner scope and deployment disposition

Fernando requested the existing deployment path as-is and declined an isolated preview and an additional evidence reader. That path remains **NO-GO**: the checked-in test release requires reviewed inputs (including the inventory and stage policy, both absent from the baseline tree), and even with valid inputs the staged smoke resolver refuses because there is no approved hosted preview binding or authoritative admission and dispatch reader. The workflow runs this preflight before AWS role assumption. No role was assumed, no hosted smoke or cutover ran, and no deployment occurred as part of this checkpoint.

The local predecessor commits `889ed056e7c748e991405b0f4cb7d7c00f44a88f` and `79fa3015bed947214f42d575cf6c4a7264500f63` remain preserved on `feat/wi-acq-pr1-delivery-candidate`. Both are excluded from the PR update, including the preview and evidence-handling changes, the design proposal, and deployment behavior changes. The checkpoint changes only this Markdown file; the existing controls still limit automatic PR runs to checks.

## Requirements and tracking

- The Coordinator reports updating evidence on Linear `FER-2`, `FER-3`, and `FER-48` and moving `FER-39` to **In Progress**. Those updates do not establish acceptance.
- The official source remains Linear project `P-FER-1`, FER-3 document `14ddd98f-feed-4fa1-bc68-e62d6d0b8b69`, revision `2026-12-10T21:08:14.914Z` per Coordinator readback. The selected [work-record delta](test-acceptance-delta.md) is pinned at SHA-256 `dc4dfae31541cb8d88be106ec6e684140039be2ddb4f5734c033baf6b2f486fa`. The [independent domain review](evidence/domain-review-test-acceptance-r3.md) by `ai-sdlc-acquiring-domain` is pinned at SHA-256 `bb6d424f45b2a79a8befcb2d3a7d5ec345888e101a561af5d521c429079aa89d`; its PASS is bounded to the exact local draft reviewed.
- FER-2/AUTH r3 remains bound to the original [v0.5.1 guide](../../sources/imports/agent-workspace/acquiring_simulator_functional_guide.md), MD5 `703fd59f66a3d097147eee79141e2524`; v0.5.2 is mapping input only. [WI-ACQ-OBS-001](../WI-ACQ-OBS-001/WORK_ITEM.md) (`engineering:WorkItem`) — `engineering:hasSpecification` → FER-3 (`engineering:Specification`) — `engineering:statesRequirement` → R25 (`engineering:Requirement`); adopted rev3 G5-12 (`engineering:AcceptanceScenario`) — `engineering:illustrates` → R25. This checkpoint changes no requirements.

Hosted browser acceptance evidence, applicable independent QA and Security verification, and human acceptance remain outstanding.
