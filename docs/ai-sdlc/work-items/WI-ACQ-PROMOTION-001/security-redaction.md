# WI-ACQ-PROMOTION-001 — Independent diagnostic redaction retest

**SEC-PROM-01 · IMPORTANT · CLOSED at the reviewed reporter revision.** All six formerly disclosing inputs were refused with a fixed fallback and no private text. **Security PASS for this localized retest only.** Full AC12 and promotion Security remain **BLOCKED**: the legacy workflow test did not reach assertions, and no end-to-end delivery or hosted evidence was reviewed. This does not replace [the original review](security-review.md), authorize activation or waive any gate.

**From / To / Intent:** ai-sdlc-security → ai-sdlc-coordinator, independent retest result, 2026-12-23. OpenClaw subagent, observed model `gpt-6.3-astra`. Authorized root `/home/pazfernando/projects/acquiring-simulator-promotion`, `feat/plan-promotion` from `dec2014f133798503f4465a0745d7e2127f63d89`, origin `https://github.com/pazfernando/acquiring-simulator.git`, isolated ownership per Coordinator / Implementation ACP `b97e8c75-24a4-443c-815e-0b83de9801f6`. Reviewed local bytes, not a new commit or fresh Git attestation. Only this file written in the checkout.

## Boundary and disposition

Terraform/provider failures may contain private inputs in ordinary prose. Previously a refusal still copied that text into reader-visible Actions annotations (6/6, original review §Diagnostic observation). In `scripts/provision_test.py:786–928,1017–1021`, the public phase comes from the caller; summary/detail may select fixed categories, never supply the wording. Unknowns fall back to fixed text. Locations derive from a pre-execution declaration snapshot, not a printed diagnostic filename; line and column must be in-range integers, excluding booleans. The operator description at `docs/aws-operation-a.md:48–54` now agrees. The new regressions at `scripts/test_native_terraform.py:21–74` do not depend on a particular workflow job. Superseded affected hashes are in the original review ledger; current ones below.

This relies on trusted phase identifiers and reviewed materialized source names. A scratch label denotes a snapshotted name, not proof of a repository match or protection against a compromised pre-snapshot workspace. No provider call is inferred from a diagnostic category. Public artifact publication, runner logs outside this function, actual scratch disposal and disk headroom were not tested.

## Execution and observations

Local terminal: `pwd -P`, `realpath -e`, `sha256sum`, `cat`, `sed -n`, `grep -nE`, `nl -ba`; all supplied pins and realpaths matched before and after. Bubblewrap 0.9.0, Python 3.12.3. Each shell ran with `env -i PATH=/usr/bin:/bin /usr/bin/bwrap --unshare-all --die-with-parent --new-session`, read-only /usr and checkout scripts, infra, .github under /work, private /proc and /dev, tmpfs /tmp and /deny, cwd /work/scripts. Before tests, `python3 -IB -` asserted only lo, known credential-free environment, empty temporary HOME, metadata disabled, no Docker sockets and logging exit-126 aws/gh/git/docker/terraform shims first in PATH. **Zero deny hits**, including the failing legacy run. No test or verifier edits.

| Actual command / input | Expected | Observed |
|---|---|---|
| `python3 -B -m unittest -v test_native_terraform.NativeDiagnostics` | Both focused tests run; fixed hints/fallback, valid locations only, no public prose | Exit 0, 2/2 passed. These mock checkpoint only; independent run below uses the real checkpoint. |
| `python3 -B -m unittest -v test_native_terraform.NativeWriter.test_unsafe_or_invalid_diagnostics_fall_back` | Reach legacy workflow assertions | Exit 1, setUp line 173: KeyError 'writer'. **Not passed**. The fixture still assumes the removed job. Adapt to the final caller without weakening its assertions; do not restore a writer to satisfy the fixture. |
| `python3 -IB - 3>/tmp/phases` · original six | Six refusals, six generic annotations, no private word | 6/6 as expected, 0 disclosures (formerly 6). |
| Same run · other cases | Reject every failed phase; exact fixed messages only, suppress unsafe locations | 216 prose/type, 84 invalid locations, 24 valid-location controls, 24 malformed/empty records passed. Exit 0 for all 354 including original six. |
| Separate `python3 -IB - 3>/tmp/phases` · seven original legacy input pairs read via ast.literal_eval from the named test's loop, plan.err | Generic refusal for every pair | Exit 0, 7/7 as expected at reporter level only. Not a substitute for workflow execution. |

**Independent reproduction:** Inline Python, /work/scripts on sys.path; rehashed both scripts. Per case, create private temporary work, write one JSON severity-error diagnostic to `<phase>.err` (validate: diagnostics array; others: diagnostic event), initial summary “Resource unavailable”, empty detail. Replace either field with “Cannot locate ” plus the 12-letter lowercase synthetic marker from NativeDiagnostics. Call the real `provision_test.native_phase(work, phase, {})` with StringIO status 1 and newline for validate, plan and apply. Assert one matching FD 3 checkpoint, exact ReleaseRefused reason, no stdout, exact single stderr annotation (source unavailable and unknown error for the six), no marker, no GITHUB_STEP_SUMMARY/GITHUB_OUTPUT/GITHUB_ENV files and no added scratch files. All 361 independent cases met these assertions with their expected annotation. The nonzero phase status was supplied, not an executed Terraform exit.

Extended matrix: both fields and streams across init, validate, plan, apply, show and output; short words, ordinary phrases, Unicode/multiline, near-category, credential-labelled, quoted, long, null and object values, plus private snippet/address. For show/output the private stdout document is ignored. Validate/plan/apply on both streams also used a real diagnostic_sources snapshot of synthetic example.tf, a symlink and a file created after snapshot. Absolute, parent, unlisted, linked, control-character and malformed names or invalid coordinates all yielded source unavailable. Valid ./example.tf:1:3 retained only the expected scratch label and fixed unknown/index/specific or generic 403 hint. Malformed bytes, invalid JSON, empty and null-record inputs did not echo content.

## Binding, trace and remaining evidence

Acquiring-simulator (`acquiring-simulator` / `acquiring-payments`, schema 1); context and ontology paths and SHA-256 below. Namespaces engineering and acquiring, both 0.1.1 draft-for-human-review. Historical ontology source pins are not current routing. [WORK_ITEM.md](WORK_ITEM.md) identifies Fernando Paz's local delivery-only amendment, ADR-001 and ai-sdlc-acquiring-domain PASS. Payment-behavior-review is not routed to Security. Linear P-FER-1 remains official; [FER-3](FER-3-baseline.md) 2026-12-23T19:24:43.966Z verified locally only. Operation A (acquiring:PaymentAuthorization) v0.5.1 unchanged and not exercised.

- WI-ACQ-PROMOTION-001 (engineering:WorkItem) — engineering:hasSpecification → requirements.md (engineering:Specification); promotion task (engineering:Task) — engineering:implements → requirements.md (engineering:Specification), no completion claim.
- WI-ACQ-OBS-001 (engineering:WorkItem) — engineering:hasSpecification → FER-3 (engineering:Specification) — engineering:statesRequirement → R25 (engineering:Requirement); G5-12 (engineering:AcceptanceScenario) — engineering:illustrates → R25 (engineering:Requirement).
- security-redaction.md (engineering:Review) — engineering:assesses → requirements.md §§5,7,8 AC12 (engineering:Specification, scoped); same review — engineering:usesEvidence → original review observations and observations above (engineering:Evidence). Independent local runs (engineering:TestExecution) — engineering:checksScenario → AC12 (engineering:AcceptanceScenario, error subset only); same runs — engineering:producesEvidence → observations above (engineering:Evidence). Finding and affects are undeclared; SEC-PROM-01 path associations are documentary only.

No other script review, live provider, Git, Terraform, Docker, AWS/state, credential, tag, deployment or external operation. MCP incomplete by policy; no MCP-backed claim. DevOps reports no executed scans; no SAST, DAST, dependency or secret scan result inferred. Coordinator should return final adapter and workflow hashes for independent review, including state, plan, indexes, drift, attributes, cancellation/cleanup, receipts, logs and artifact handling, plus updated scan evidence. No human acceptance or release decision here.

## Verified SHA-256 (root-relative unless absolute)

```text
53d880c16a457c0370eb0b1e914c0e701f3cf31d38f626e469dc3f2a01052ed0  AGENTS.md
4966e117fa33330e4750f880ea2a2bade9552915b0befa27e7bde81f43c44e90  docs/ai-sdlc/README.md
4892f1b34413f96e0a96cfa756c8f97ad64269c027e0c6c1733b7ffa85ae7825  docs/ai-sdlc/PROJECT.md
b2cda64b9c7fc18bcf78749c581091cb0849e1c5bcf147be63f8fac079cbcd8c  docs/ai-sdlc/PRODUCT_CONTEXT.md
31b88c4297402ba4852e8b10b9cfab904a533497addbe4e9e989cae5b25d6917  docs/ai-sdlc/PRODUCT_CONSTRAINTS.md
4444de0b4dbeeb4e03c597f2cfd1597f1dd7b4e52ffb7a1e19abe732cb2a3576  docs/aws-operation-a.md
c36de3ff225cb407d026a73d6b80c04793c2193589a8b8a514d446f4c66f5e06  ontology/acquiring.yaml
a777ae85413206c0c01e90d9bbeeb014fcb4799a603e214dc35a176437a1c64f  docs/ai-sdlc/work-items/WI-ACQ-PROMOTION-001/ADR-001.md
7f4fa297ca89a332b5665ea90b0fe103b08fe17eb88f95eb9fb0e8f6cea4bf99  docs/ai-sdlc/work-items/WI-ACQ-PROMOTION-001/FER-3-baseline.md
bc0cae0f6123266338a724288c3eb2aca7f1f7bdb72a9f648d383b141d4c09b3  docs/ai-sdlc/work-items/WI-ACQ-PROMOTION-001/WORK_ITEM.md
11e07acb9cb13b0d0b7316e2d705cd616da8790f2d85625dfbd6d5db47b264ad  docs/ai-sdlc/work-items/WI-ACQ-PROMOTION-001/devops-report.md
a75194f91abca50688f7f5458cc1aec09d6b268751c26f3106eb5742ba5de1a5  docs/ai-sdlc/work-items/WI-ACQ-PROMOTION-001/domain-review.md
57f2a0ace0aedd6763f27bd90bd59aa14729aca890cca53342b8c88b9780f08b  docs/ai-sdlc/work-items/WI-ACQ-PROMOTION-001/requirements.md
b1559022ab15d86b40552b4916da3ea5d22130336d9969604d4e9145eb0fff86  docs/ai-sdlc/work-items/WI-ACQ-PROMOTION-001/owner-decisions.md
aee095cd9df898b8dc30aaddd8a35ffea1c357eb2f6a34abd040cbc09e19507e  docs/ai-sdlc/work-items/WI-ACQ-PROMOTION-001/security-review.md
decee694470fa38834b737c13ce76d8bd314a0522457ef0cbc34eba0be61a6da  docs/ai-sdlc/work-items/WI-ACQ-PROMOTION-001/impact.md
bad49c66957036c067e7643e148486ce01b14ef2e0c22d893d02552b3ebceb6c  docs/ai-sdlc/work-items/WI-ACQ-PROMOTION-001/trust.md
e3d83508bdf29f49cdc9fa8e88c2c086255cf03eb96217c221c983e3ad3c0a37  scripts/provision_test.py
bb841c74a6db4f52270995b3aa5e681d351457eacf63a5a76f14bc196937db11  scripts/test_native_terraform.py
a02ae95e27dcb1cbc92ea93dd280b4e257eb16daabcce6113447835157d23764  /home/pazfernando/.openclaw/media/inbound/AI-SDLC-promocion-terraform---f090e660-2531-4987-8d5d-fc4cc1c80f0e.md
79ca3257e1d69ec9b87f81e8a4fd7347f0e73bbf8a08cc368869881f9f0d677f  /home/pazfernando/.openclaw/workspace/shared/ontology/engineering.yaml
afe0d4ae3f02228ef1880946f8713682e23d3d7512785f010df1b38c9959a996  /home/pazfernando/.openclaw/workspace/shared/ai-sdlc/README.md
e6621362f826976af965cdb2e86b25db96cfd2b9bee018524b34a91b99629525  /home/pazfernando/.openclaw/workspace/shared/ai-sdlc/PRODUCT_CONTEXT_CONTRACT.md
17eaaf2d9f62df11ccaa73511c638501725412744b625a2f62959cb07dad8876  /home/pazfernando/.openclaw/workspace/shared/ai-sdlc/PROJECT_EXECUTION.md
d3a289b83c4697e49da16ee3f4f4b88ee9299b86762adcb11027b86e452249f4  /home/pazfernando/.openclaw/workspace/shared/ai-sdlc/VERIFICATION_DELIVERY.md
d3a289b83c4697e49da16ee3f4f4b88ee9299b86762adcb11027b86e452249f4  /home/pazfernando/.openclaw/workspace/shared/ai-sdlc/VERIFICATION_DELIVERY.md
650b547b571dacbaca2dcc94bcf281a21f2ccbef4c6bf25cbd2aa2659f307331  .github/workflows/terraform.yml
```
