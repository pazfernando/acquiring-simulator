# Product repository instructions for coding agents

Start in this repository. Read `docs/ai-sdlc/README.md` and the selected `docs/ai-sdlc/work-items/<id>/WORK_ITEM.md`; follow its checked-out requirements, acceptance scenarios, approved architecture decision and owner decisions. Verify document revisions and approval evidence before implementing. Do not use the former agent-workspace work-item paths as live specifications. Historical snapshots under `revisions/` are evidence, not current instructions.

Follow the repository's code and test conventions. Report actual test results, unverified paths and the branch/commit used. A local implementation commit is not independent QA, Security review or human acceptance. Do not push, open a PR, merge, deploy or release without explicit scoped human authorization.

## Product context

Product routing context is declared in [PRODUCT_CONTEXT.md](docs/ai-sdlc/PRODUCT_CONTEXT.md) (schema v1). Use the declared [product ontology](ontology/acquiring.yaml) for canonical business terminology and the exact functional guide revision selected by the work item for behavior. The context indexes the [working functional guide](docs/ai-sdlc/sources/acquiring_simulator_functional_guide.md) and its review status. Use the [Operation A operational guide](docs/aws-operation-a.md) for AWS implementation and local verification and the [browser demo guidance](docs/ai-sdlc/README.md#browser-demo-verification) for presenter communication and evidence. [PRODUCT_CONSTRAINTS.md](docs/ai-sdlc/PRODUCT_CONSTRAINTS.md) owns data-safety and simulation boundaries. Reusable team procedure remains in the shared AI-SDLC workspace. These references do not grant approval, permissions or release authority; source-status conflicts stay recorded and unresolved until a work item selects exact revisions.

## Shared Semantic Context

For engineering tasks, explicitly read `/home/pazfernando/.openclaw/workspace/shared/ontology/engineering.yaml` and the Shared Semantic Context rules in `/home/pazfernando/.openclaw/workspace/shared/ai-sdlc/PRODUCT_CONTEXT_CONTRACT.md`. For this project, load the business ontology declared in `docs/ai-sdlc/PRODUCT_CONTEXT.md`, resolving its path from the actual authorized checkout root. Verify and return both files' paths, namespaces, versions and hashes against Coordinator's semantic binding before dependent work. Do not assume OpenCode ACP inherits OpenClaw workspace instructions; read the Implementation role AGENTS.md supplied in the task prompt as well.

Use canonical concepts and relationship directions while preserving existing artifact IDs and references. Do not redefine canonical terms, mix business ontologies or modify ontology files without human approval. Report unknown concepts, ambiguities, conflicts or unavailable/mismatched inputs through Coordinator and pause affected work. Follow the shared contract for draft status, source precedence and project isolation; semantic loading grants no implementation or release authority.

## Diagram presentation convention

In current product Markdown, present diagrams as a rendered PNG first. Keep the exact Mermaid source in an editable `.mmd` file beside the image and link it as the source of truth; do not embed a Mermaid code block as the primary view. The PNG must be rendered from the same exact `.mmd` source, and the Markdown image/source links must resolve relative to their file. When extracting diagram source from a guide, copy it byte-for-byte and do not change diagram semantics. Historical baselines, imports, revisions, signed/pinned manifests and fixture evidence are exempt: preserve their original bytes and Mermaid content. External publication or Drive synchronization requires separate authority and is not implied by a local PNG export.
