# Operation A — current status and completion backlog

Start with [current delivery status and traceability](work-items/WI-ACQ-OBS-001/delivery-status.md) and the [actionable completion plan](work-items/WI-ACQ-OBS-001/operation-a-completion-plan.md). Historical work-item paragraphs and specification headers retain their original approval context; later owner decisions and dated implementation evidence must be considered before inferring current status. Component test counts are not product acceptance.

## Product context and split

Product routing context: [PRODUCT_CONTEXT.md](PRODUCT_CONTEXT.md) (schema v1 declaration). Use the declared [product ontology](../../ontology/acquiring.yaml) for canonical business terminology. Use the functional guide revision selected by the work item for behavior; the context records the review status of the [working functional guide](sources/acquiring_simulator_functional_guide.md) and the [reviewed v0.5.1 baseline](sources/imports/agent-workspace/acquiring_simulator_functional_guide.md). See the [Operation A operational guide](../aws-operation-a.md) for AWS implementation and local verification and the [browser demo guidance](#browser-demo-verification) below for presenter communication and evidence. Data-safety and simulation boundaries: [PRODUCT_CONSTRAINTS.md](PRODUCT_CONSTRAINTS.md). Reusable team procedure remains in the shared AI-SDLC workspace. These links do not grant approval, permissions or release authority.

The review status of functional guide v0.5.3 is now recorded by review type, not as a contradiction. A **bounded independent documentation/sequence review** passed on 2026-11-19 (`work-items/WI-ACQ-OBS-001/domain-review.md`, MD5 `0ce3d9fc2f2eea5dcc2dc1cba9bcdb56`) on guide MD5 `db00cd4ef3c57166b18f188b3db9fa8c`; the current guide bytes differ (MD5 `d59bfa43d0be030f1c80fac8c549edc2`, SHA-256 `90a798c7e2a1de362993cb4974d306497d7de3567c163a3511c07b194a5ae094`), and no independent **domain requirements** approval of v0.5.3 exists. The reviewed v0.5.1 baseline (MD5 `703fd59f66a3d097147eee79141e2524`) remains the governing Operation A baseline where v0.5.3 differs on its semantics. Whether to commission a domain review of the v0.5.3 delta and adopt it is a precise human decision, not resolved by this split. Details: [ERRATA.md](ERRATA.md). This split does not recertify any approval and does not change any work item, review, manifest or functional guide; dependent new implementation stays blocked until exact source/approval selection is recorded.

## Level 1 ontology baseline — PASS (2026-12-03)

Independent QA confirmed functional glossary retirement for shared AI-SDLC operations and the original Operation A documentary handoff (`WI-ACQ-AUTH-001`, R15/R20). Fresh Requirements, Acquiring Domain and OpenCode ACP sessions preserved the pinned v0.5.1 behavior and typed traceability and rejected an undefined concept without relying on either retired glossary.

The shared AI-SDLC team owns `engineering` 0.1.1 (`/home/pazfernando/.openclaw/workspace/shared/ontology/engineering.yaml`), the canonical source for reusable engineering terms and directed relationships. This repository owns [`acquiring` 0.1.1](../../ontology/acquiring.yaml), the canonical source for product business terms and relationships. Both remain `draft-for-human-review`. Record and verify the exact ontology paths, namespaces, versions and hashes in each handoff; route conflicts and proposed ontology changes through Coordinator for human review. Work-item-pinned specifications, owner decisions and functional guides govern behavior in their approved scope; shared and product operating guides govern usage and verification.

Evidence: independent QA run `87d4fcd1-1365-4ce2-8af6-9f6e6bd0eb4f`, recorded in `/home/pazfernando/.openclaw/workspace/ai-sdlc-coordinator/audits/ontology-integration-2026-12-03/level1-retirement-qa.md`; see also the closure in `LEVEL1-OPERATIONAL.md` in the same directory. The PASS covers functional independence only. Implementation was simulated; no application or browser tests ran. OS-level isolation, other products, disclosure, public mapping, production retention, Security review and delivery approval are outside this result.

# Current implementation update

For the Operation A AWS path, read `work-items/WI-ACQ-AUTH-001/aws-architecture-update.md` and `../aws-operation-a.md`. The current working functional source is `sources/acquiring_simulator_functional_guide.md`, **version 0.5.3 — local merged draft dated 2026-11-19, publication pending**. Upstream guide v0.5.2 and consolidated AWS mapping v0.3.0 remain pinned as historical imports under `sources/imports/2026-11-18/`. Version 0.5.1 remains the baseline against which the Operation A requirements were drafted and independently reviewed; no independent domain requirements review of 0.5.3 exists yet (the bounded documentation/sequence PASS recorded above covers earlier bytes). Where 0.5.3 differs on Operation A semantics, the reviewed 0.5.1 baseline governs until the difference is reviewed. Previous local approval hashes are historical evidence and are not rewritten. No new independent review or deployment approval is claimed.

# Product specification and decision record

This repository is the source of truth for the acquiring simulator's product specifications, reviews, owner decisions and architecture decisions. Start implementation from the checked-out revision of `work-items/WI-ACQ-AUTH-001/WORK_ITEM.md`, its linked requirements, approved `architecture-decision.md` and `PROJECT.md`. The shared AI-SDLC workspace contains reusable team procedure, not a second copy of these product decisions.

`sources/acquiring_simulator_functional_guide.md` is the product-local copy of the supplied functional guide. Preserve the approval scope and exact content identities recorded in the work item; moving a file does not constitute a new approval. Confirm unresolved QA/Security/acceptance gates independently.

## Migration from the agent workspace

On 2026-11-18, the product record and complete work-item directory were first copied to the repository with their original bytes preserved. Immutable `revisions/` and the approved requirements, scenarios, profile, review and architecture retained their original hashes; the mutable `PROJECT.md` and `WORK_ITEM.md` were then updated to point to product-local documents. Former locations:

- `/home/pazfernando/.openclaw/workspace/shared/ai-sdlc/projects/acquiring-simulator/PROJECT.md` to `PROJECT.md`
- `/home/pazfernando/.openclaw/workspace/shared/ai-sdlc/work-items/acquiring-simulator/WI-ACQ-AUTH-001/` to `work-items/WI-ACQ-AUTH-001/`

Historical documents can still contain their original absolute paths, status at the time of writing and MD5 references. Those strings are historical evidence, not live file locations or current status. Resolve a historical path by replacing the old directory prefix with this repository's `docs/ai-sdlc/work-items/WI-ACQ-AUTH-001/`; do not rewrite sealed revisions or alter hashes to make them look current. Use current Git revisions and the latest owner decisions for new handoffs.

No remote, publication, QA, Security sign-off or human acceptance is implied by this migration.

### Remaining workspace artifacts (2026-11-22)

- [Original simulator-specific agent pack and functional guide](sources/imports/agent-workspace/) are historical imports with their original bytes. The guide in that directory does not replace the current product-local guide or alter the reviewed baseline.
- [Coordinator dispatch note for WI-ACQ-OBS-001](work-items/WI-ACQ-OBS-001/revisions/pending-dispatch-20261120.md) is a point-in-time record, not the current task list or a new approval.
- [Project-bound OpenCode ACP preflight](tools/opencode-acp-preflight.py) is retained as a historical diagnostic. It was not executed during migration and is not the current setup procedure.

## Browser demo verification

In Spanish conversations, progress updates and handoffs, use the ontology aliases **Pantalla web de la demo** for the whole demo interface and **Formulario de compra de prueba** for the purchase form. Use the specific label for the interface or part you mean; avoid bare “consola” or “formulario web” for the whole demo.

For browser-demo verification (**Prueba de la demo desde el navegador**), record which presenter steps actually ran in the browser and which did not. Direct service checks may supplement this evidence, but do not establish that the presenter completed the browser journey.
