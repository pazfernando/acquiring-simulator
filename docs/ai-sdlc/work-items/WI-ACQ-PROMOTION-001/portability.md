# AC07 — early saved-plan portability experiment

**PASS for the independent synthetic experiment only.** Terraform 1.17.2 applied the exact non-empty plan once in a clean second runner, without planning there. This does **not** verify the promotion implementation or authorize deployment. No candidate files used or changed.

**From / To / Intent:** ai-sdlc-qa → ai-sdlc-coordinator · early verification result · OpenClaw subagent `16da6340-84d3-4a1d-9c81-f557a6c95744`, observed model `gpt-6.3-astra`. **Run:** 2026-12-23T21:48:49.442207Z. [Sanitized observations](portability/observations.txt) SHA-256 `99bdb4f1d15791534a35096e99bbd103b0142ebc4b01c40c0eb793c4f65b37bb`; [fixture](portability/proof.py) `bb7ae479dca79d08086c5175b569799a1e7039cbc6aa55d600c9f7995aba3fd5`. Earlier full pass at 21:48:22.282413Z on identical fixture. Each fresh plan has its own digest; compare **within** each transfer.

## Expected vs observed

Oracle: Fernando Paz's 2026-12-23 directive §§5–8 and [requirements](requirements.md) §§5–7, §8 row 07. Related probes cover only parts of rows 04–06 and 11. No implementation tests used as the oracle.

| Synthetic input | Expected | Observed |
|---|---|---|
| First use: absent local state; payload `alpha`; built-in `terraform_data.proof` | Init and plan leave state absent on return. A saves one create, B consumes it once under lock at identical absolute path. | Plan 2, apply 0. No residual state before apply or lock during transfer. Create provisioner verified nonempty absolute file and native lock info during apply. Verified resource output path and payload digest in resulting state. A, transfer and B before/after SHA-256 `4351772fe95fa3e30e03f3014ef1c7aa0df9d62a18af434ec76c7d8f0c4150fb`. |
| Existing state held with POSIX exclusive record lock | Immediate plan refusal, no saved file or state change | Exit 1, matched native lock error; no plan, identical state bytes. |
| Same `alpha` | One saved no-op; apply once; preserve state | 0 → 0; identical state bytes and matching output. Plan SHA-256 `52f81b984ca1a1dd37ca67e3ffb068134290e6c08d6bf6bde0dc9f85a88280df`. |
| A plans `beta` update; vary only root to `/work/other`, local payload to `changed`, or append one byte to a plan copy | Independently reject each mismatch before apply | Plan 2; **fixture** fingerprint checks identified all three, zero apply calls and unchanged state. Not Terraform-native path detection. |
| While `beta` waits, independent A/B pair plans and applies `gamma` | One in-place update, invalidate waiting plan | 2 → 0; verified new output, changed state; SHA-256 `204090492ebb0f0894250952b96da28e616a0d1aa284e384baec2546f2dfe928`. Fixture then rejected stale state before apply. |
| Separate native stale-plan negative control, unchanged waiting plan bytes | Terraform itself refuses under advanced state | One native attempt, exit 1, matched “Saved plan is stale”, no state change or remaining lock. SHA-256 `f3d444115e2178c06e1c7071f35c06311d870e890d625050727da62179176372`. No retry. |

## Reproduction and isolation

From the authorized worktree root (Terminal, local only), Linux x86_64 7.0.0-44-generic, Python 3.12.3, bubblewrap 0.9.0 with nested namespaces, installed Terraform linux_amd64 SHA-256 `dbfef0be43ba2117481be510d3b83a2d8cdfa6ae7ec69c5aeb04b3947956ff7e`:

```sh
cd docs/ai-sdlc/work-items/WI-ACQ-PROMOTION-001/portability
env -i PATH=/usr/bin:/bin /usr/bin/python3 -I -B proof.py /home/pazfernando/.local/bin/terraform
```

The recorded run redirected only fixture stdout to `observations.txt`; rerun to the terminal, not over the record. Each phase starts a new `bwrap --unshare-all` inside a disposable outer namespace. Before Terraform, each checks only `lo`, a fixed credential-free environment, no host home/run directories or Docker socket, empty scratch and `aws`/`gh` deny shims first in PATH. No hits. No host repository mount, plugin cache, CLI credentials, agent sockets, inherited initialization or previous runner workspace. Each uses read-only system tools, fixture and Terraform, private tmpfs scratch, and the same disposable local backend at `/state/synthetic.tfstate`. A exits before B; the harness holds the producer record in memory after reading A's private output, B receives only the selected plan read-only plus expected bindings. A and B independently create `/work/root`, HCL, local payload and credential-free backend config. Path, HCL, payload, backend config, plan and state checks precede normal consumption. No raw Terraform output exported. Outer exit discarded tmpfs. This is **not** a model of authenticated/encrypted S3 custody.

Actual per-phase commands (Terraform output captured privately):

```text
terraform version -json
terraform init -input=false -lockfile=readonly -backend-config=backend.hcl
terraform validate
A: terraform plan -input=false -lock=true -lock-timeout=60s -detailed-exitcode -out=review.tfplan
A: terraform show -json review.tfplan
B: terraform apply -input=false -lock=true -lock-timeout=60s review.tfplan
```

Only the contention probe uses `-lock-timeout=0s` instead of 60s. No replan on B. Preflight refusals stop before apply. During fixture calibration, isolation correctly stopped before Terraform on bubblewrap's extra `PWD`; now checked exactly as `/tmp`. A BSD `flock` did **not** contend (no-op plan returned 0); switched the **stimulus** to POSIX `lockf`, retaining the refusal assertion. Do not rely on an unrelated advisory lock. The local backend may create transient files while locking; absence checked at boundaries is not proof of no intermediate filesystem writes.

## Binding and limits

- `acquiring-simulator` / `acquiring-payments` schema v1, `/home/pazfernando/projects/acquiring-simulator-promotion`, `feat/plan-promotion` from `dec2014f133798503f4465a0745d7e2127f63d89` per Implementation ACP `b97e8c75-24a4-443c-815e-0b83de9801f6`, not a specialist Git inspection. [WORK_ITEM.md](WORK_ITEM.md) intake SHA-256 `e9400487e98da9af79f4a08833c6f4e8f43b1dbf86098d8c1b72e8fcfc9f8c41` pins instructions, project, constraints, operational guides, functional v0.5.1 and FER-3. All 18 supplied inputs matched via absolute containment and SHA-256 on intake and recheck. Required `payment-behavior-review` discovered and loaded for QA. No new payment scenarios.
- `docs/ai-sdlc/PRODUCT_CONTEXT.md` `b2cda64b9c7fc18bcf78749c581091cb0849e1c5bcf147be63f8fac079cbcd8c`; `/home/pazfernando/.openclaw/workspace/shared/ontology/engineering.yaml` engineering `79ca3257e1d69ec9b87f81e8a4fd7347f0e73bbf8a08cc368869881f9f0d677f`; `ontology/acquiring.yaml` acquiring `c36de3ff225cb407d026a73d6b80c04793c2193589a8b8a514d446f4c66f5e06`; both 0.1.1 draft-for-human-review.
- Owner attachment `a02ae95e27dcb1cbc92ea93dd280b4e257eb16daabcce6113447835157d23764` supersedes conflicting delivery rules only. Local delta `requirements.md` `57f2a0ace0aedd6763f27bd90bd59aa14729aca890cca53342b8c88b9780f08b`, ai-sdlc-acquiring-domain PASS `domain-review.md` `a75194f91abca50688f7f5458cc1aec09d6b268751c26f3106eb5742ba5de1a5`, `ADR-001.md` `a777ae85413206c0c01e90d9bbeeb014fcb4799a603e214dc35a176437a1c64f`, `impact.md` `decee694470fa38834b737c13ce76d8bd314a0522457ef0cbc34eba0be61a6da`, `trust.md` `bad49c66957036c067e7643e148486ce01b14ef2e0c22d893d02552b3ebceb6c`.
- WI-ACQ-PROMOTION-001 (engineering:WorkItem) — engineering:hasSpecification → requirements.md (engineering:Specification) — engineering:statesRequirement → §7 (engineering:Requirement). Promotion task (engineering:Task) — engineering:implements → requirements.md (planned). §8 AC07 (engineering:AcceptanceScenario) — engineering:illustrates → §7. Run above (engineering:TestExecution) — engineering:checksScenario → AC07 (synthetic scope); same run — engineering:producesEvidence → observations.txt and this report (engineering:Evidence).
- Official Linear P-FER-1, [FER-3](https://linear.app/pazfernando/document/wi-acq-obs-001-requirements-specification-565b3849d73a) at 2026-12-23T19:24:43.966Z, local snapshot `7f4fa297ca89a332b5665ea90b0fe103b08fe17eb88f95eb9fb0e8f6cea4bf99`. WI-ACQ-OBS-001 (engineering:WorkItem) — engineering:hasSpecification → FER-3 (engineering:Specification) — engineering:statesRequirement → R25 (engineering:Requirement); G5-12 (engineering:AcceptanceScenario) — engineering:illustrates → R25. Not exercised. Operation A unchanged.
- Same physical host, different isolated processes/filesystems. Only built-in provider, no external plugins or module/lockfile drift test. No proof of candidate guards, full stack paths, AWS/random provider compatibility, S3 first-use permissions or lock behavior, remote lifecycle, reviewer enforcement, installation, functional acceptance, recovery or deployment. No live systems or MCP-backed checks (MCP incomplete by policy). Recheck the actual candidate and full dependencies separately; hosted activation remains unverified.
