# Minimum Viable Ontology — implementation report

Status: **DRAFT FOR HUMAN REVIEW**. Version 0.1.0 for each ontology, independently versioned. This is a source-grounded semantic proposal, not requirements approval, operational integration, deployment evidence or certification.

## Deliverables

- Engineering: `/home/pazfernando/.openclaw/workspace/shared/ontology/engineering.yaml` (16 concepts, 16 directed relationships).
- Acquiring: `/home/pazfernando/projects/acquiring-simulator/ontology/acquiring.yaml` (22 concepts, 19 directed relationships).
- Report: `/home/pazfernando/projects/acquiring-simulator/ontology/implementation-report.md`.

## Discovery and sources

The existing team shared root is `/home/pazfernando/.openclaw/workspace/shared`; reusable AI-SDLC procedure is in its `ai-sdlc/` subdirectory. The requested ontology is in `shared/ontology/`, not a second shared workspace. The existing product repository is `/home/pazfernando/projects/acquiring-simulator`; product-local `ontology/` follows the requested root-level placement. No checkout, mirror or parallel workspace was created.

Inspected all seven AI-SDLC role AGENTS.md files; shared README, GLOSSARY, WORK_ITEM_TEMPLATE, PROJECT_EXECUTION, PRODUCT_CONTEXT_CONTRACT and VERIFICATION_DELIVERY; repository AGENTS.md; product README, PRODUCT_CONTEXT, GLOSSARY, PRODUCT_CONSTRAINTS and ERRATA; functional guide v0.5.3 and preserved v0.5.1; AUTH-001 requirements; OBS-001 requirements, channel and observation contracts, delivery-status and requirement-traceability; ecosystem diagram source; CI and release-promotion workflow definitions. Read the installed payment-behavior-review skill, which reinforces sourcing and separates issuer decisions, processor rejection and uncertainty. Workflow files are authored configurations, not remote execution evidence. Source inspection was bounded to relevant sections, not an exhaustive audit of historical revisions or code.

Exact defining sources and SHA-256 pins are embedded in each YAML source registry. Registry hashes identify inspected bytes and do not certify approval. Registries are provenance metadata, not concept declarations.

## Identified concepts and relationships

Engineering covers scoped work, requirements/specifications, tasks, components and implementation, architecture decisions, acceptance scenarios, actual test runs and evidence, reviews, human acceptance, artifacts, environments, deployments and deployment approvals. Relationships capture document traceability, realization, checks/evidence, review and delivery. Names and definitions are lightweight normalizations of existing procedure; the team glossary is currently a communication glossary, not a formal engineering ontology.

Acquiring prioritizes Operation A: actors and acquiring mandate, merchant/acquirer/issuer identifiers, authorization, routing, attempts/idempotency, confirmed decisions versus processor rejection and uncertainty, result evidence, observed runtime tasks/events and demo interface composition. The directed cross-scope link `hasRecordedTestEvidence` references `engineering:Evidence` without copying it. No engineering definition embeds a product actor, payment rule, simulator currency, route or outcome.

See `concepts` and `relationships` in each YAML for the complete named inventory, meaning, direction and source locator. Aliases are exact equivalent labels only; protocol types, outcomes and unlike actors are not silently collapsed. Relationship existence implies neither execution order nor universal cardinality. There is no runtime state registry, workflow gate engine or inferred approval.

## Semantic inconsistencies and duplication

- AUTH-001 historically points at a mutable source path as v0.5.1, but it now resolves to v0.5.3. ERRATA E-001 identifies the preserved v0.5.1 bytes. The ontology uses that preserved source, without rewriting the historical record.
- A bounded documentation/sequence PASS is not domain requirements approval of the current v0.5.3 bytes (ERRATA E-002). Neither guide version is promoted here.
- “Task” means commissioned engineering work in team procedure but an instrumented runtime step in observation documents. `engineering:Task` and `acquiring:TaskExecution` are intentionally distinct, not aliases.
- “Evidence” includes engineering verification records and financial confirmation. `engineering:Evidence` is not `acquiring:PaymentResultEvidence`; task success, spans and event arrival do not establish payment approval.
- “Console” and “form” historically blur the full demo, its purchase form and AWS Console. Existing shared/product glossary ownership is retained; DemoInterface and TestPurchaseForm remain separate with existing Spanish aliases. Glossary definitions were neither deleted nor edited.
- Requirement/specification and task/work-item overlap informally in procedure. The proposed distinctions are explicit review questions, not retroactive renaming of records.
- NOT_CONFIRMED/business UNKNOWN is not DECLINED; processor rejection is not issuer decline. A timeout is not proof that nothing was sent. Stored observations are not automatically authoritative financial state.
- Domain PASS/CONDITIONAL/BLOCKED and QA/Security PASS/FAIL/BLOCKED are role-specific, not competing definitions of one universal verdict. No status enums, thresholds or approval sequences were encoded as semantic classes.
- Authorization is not settlement, reversal is not refund, and transaction inquiry is not network management. The latter operations and wider CNP/3DS ecosystem are deferred rather than invented or added to the approved first slice.
- Repeated glossary-loading and source-selection procedures across roles are intentional procedural pointers, not duplicate business definitions to migrate into the ontology.

## Human review required

Review ENG-01/02 and ACQ-01–04 in the YAML: confirm minimal canonical distinctions, retain role-specific verdict metadata, decide source-baseline adoption through its existing independent review, confirm deferred operations and public outcome mappings, and confirm product-local runtime observation terms. No new business behavior is proposed. Proposed numerical limits, runtime topology, historical statuses and live work-item state were deliberately not modeled.

The product ontology has its own version and lifecycle. Its engineering import pins 0.1.0 for documentary cross-reference; changing either file does not automatically upgrade the other or an agent. No AGENTS, skills, configs, workflows, approvals or routing were integrated or edited. No Git/provider operations, commits, publication, network payment calls, deployments, dependency installs or validation engine were introduced.

## Verification

Using preinstalled PyYAML, both written files were parsed with `safe_load`. Five in-memory unit tests passed: YAML/version/review status; all directed relationship endpoints (including the qualified import); provenance registry keys and file SHA-256; disjoint concept sets and engineering independence; unchanged protected Markdown and workflow files. All relationships resolve to declared concepts. These are structural and provenance checks, not independent domain approval or proof that a semantic interpretation is correct. Validation ran inline; no validation engine, persistent test framework or dependency was added.

Final on-disk readback also rejected duplicate YAML keys and rechecked all 35 directed relationship endpoint pairs and every source SHA-256 after refining the cross-ontology evidence citation to the existing traceability matrix. Both ontologies remain draft-for-human-review.
