# WI-ACQ-PROMOTION-001 · Common teardown ownership · 2026-12-28

**ai-sdlc-acquiring-domain → ai-sdlc-coordinator · Independent domain review · PASS** for [requirements.md §9:98–109](requirements.md#L98) only, SHA-256 `b2eaa0347bd0aae2d2f2689c2c7d32394e4b503b9c485c57114b4a820c789e3c`. No business corrections, new simulator assumptions or open financial questions. **Teardown remains blocked for both targets.** This local amendment neither changes Linear nor authorizes implementation, activation or deletion.

## Findings — SOURCED

- **Same rule in all four cases.** [Fernando Paz, 27–28 Dec](owner-decisions.md#L41):41–45,63–65; §9:100–107. For complete or partial TEST or PROD, prior INSTALL success is neither necessary nor sufficient. Reconcile state and live evidence for the entire inventory and all direct and dependent effects, including table generations, object versions and delete markers. Skip only proven absence. Even after a successful INSTALL, a failed or incomplete read, ambiguous drift or ownership, or risk to foreign/shared assets stops the whole attempt before protection release or destruction. Never remove just the proven subset.
- **One target and attempt.** §9:104–105; §4; [FER-3](FER-3-baseline.md#L117):115–119,135; [ADR-001](ADR-001.md):23–26. Require explicit loss confirmation and separate native human TEARDOWN approval bound to target, ref, SHA and attempt before privilege. Revalidate protected current main for TEST or the authorized protected stable tag for PROD. Retain accepted TEST evidence and separate production infrastructure authorization. Verify selected settings, identity, zone, backend, continuity, isolation, exclusive writing and recovery. No incident exception, TEST INSTALL waiver carried over or change to clean-start eligibility.
- **Loss and recovery.** §9:108–109. Release only necessary protections for that attempt. Remove the whole owned stack, including synthetic history, tables, demo users, console versions and issuer key, without new final backups. Preserve external backups, DNS zones/delegation, federation/role, shared assets, other target and backend/state lineage and history through normal locked updates. On interruption stop, reconcile privately, restore survivor protections before use and require fresh checks and consent for retry. Report sanitized residuals: empty state or scheduled key deletion is not erasure.
- **Operation A unchanged.** §3:21; reviewed [v0.5.1](../../sources/imports/agent-workspace/acquiring_simulator_functional_guide.md) §§1,5A,6 within AUTH-001 only, not draft v0.5.3; [constraints](../../PRODUCT_CONSTRAINTS.md); FER-3:101–109,143–155. Synthetic POS only. Preserve acquirer/merchant/terminal isolation, issuer-only signed decisions, atomic processor receipt, distinct processor rejection and `NOT_CONFIRMED`, and no redispatch. Losing history neither decides a payment nor satisfies joined browser acceptance.

**UNRESOLVED — execution only.** [Operations](operations.md#L9):9–17, [permissions](permissions.md#L5):5–7 and [trust](trust.md#L7):7 document missing isolation/exclusive-writer proof, durable recovery, historical ownership and key scheduling authority. PROD also lacks a verified distinct zone (never reuse TEST), publisher, accepted release and enforceable infrastructure review. Retain refusals; ADR alignment pending. No code review, execution, QA, Security, provider verification or human approval inferred.

## Binding and traceability

OpenClaw `gpt-6.3-astra`; required reviewer confirmed; `payment-behavior-review` discovered and loaded. Actual root `/home/pazfernando/projects/acquiring-simulator`; branch/base via Implementation ACP only ([WORK_ITEM.md](WORK_ITEM.md#L729):729–733). All 27 handoff SHA-256 pins matched. Schema 1, acquiring-simulator / acquiring-payments. Both ontologies 0.1.1, draft-for-human-review.

| Input | SHA-256 |
|---|---|
| docs/ai-sdlc/PRODUCT_CONTEXT.md | `b2cda64b9c7fc18bcf78749c581091cb0849e1c5bcf147be63f8fac079cbcd8c` |
| /home/pazfernando/.openclaw/workspace/shared/ontology/engineering.yaml · engineering | `79ca3257e1d69ec9b87f81e8a4fd7347f0e73bbf8a08cc368869881f9f0d677f` |
| ontology/acquiring.yaml · acquiring | `c36de3ff225cb407d026a73d6b80c04793c2193589a8b8a514d446f4c66f5e06` |
| WORK_ITEM.md | `f18ae397c083351f7ee2d016745bc48b4783dbe5aa9438308716329afc6e3750` |
| owner-decisions.md | `6e08c878aebfe28857cdc00a421f81fa9f90a5ca8c068722e20456b0e314af60` |
| ADR-001.md | `c73b0f9e925044902a27c895008d7d2cdaed1d961bdcdc0bac7ca4899e9e61e5` |
| [Linear P-FER-1 / FER-3](https://linear.app/pazfernando/document/wi-acq-obs-001-requirements-specification-565b3849d73a) · 2026-12-23T19:24:43.966Z · FER-3-baseline.md | `7f4fa297ca89a332b5665ea90b0fe103b08fe17eb88f95eb9fb0e8f6cea4bf99` |

- domain-review-20261228.md (engineering:Review) — engineering:assesses → requirements.md (engineering:Specification).
- WI-ACQ-PROMOTION-001 (engineering:WorkItem) — engineering:hasSpecification → requirements.md (engineering:Specification) — engineering:statesRequirement → §9 (engineering:Requirement).
- Promotion task (engineering:Task) — engineering:implements → requirements.md (engineering:Specification); planned change (engineering:Implementation) — engineering:constrainedBy → ADR-001.md (engineering:ArchitectureDecision).
- WI-ACQ-OBS-001 (engineering:WorkItem) — engineering:hasSpecification → FER-3 (engineering:Specification) — engineering:statesRequirement → R25 (engineering:Requirement). Adopted rev3 G5-12 (engineering:AcceptanceScenario) — engineering:illustrates → R25 (engineering:Requirement), not execution.
