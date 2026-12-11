# DevOps delivery evidence — local candidate packaging

- Product: acquiring-simulator; physical checkout: `/home/pazfernando/projects/acquiring-simulator`.
- Coordinator/Implementation ACP base evidence: `feat/wi-acq-auth-001`, `fcdb15cad1f44ff273c7eda397d6af46a80690cf`. DevOps did not run Git. Existing Terraform workflow changes were preserved. Local changes are uncommitted by DevOps.
- Inputs: `docs/ai-sdlc/PRODUCT_CONTEXT.md` SHA-256 `b2cda64b9c7fc18bcf78749c581091cb0849e1c5bcf147be63f8fac079cbcd8c`; adjacent `WORK_ITEM.md` SHA-256 `2664ef7b711614dbc5dbdb59a0e9328adfdc3a18a7b9752605c47d24fcd0bbfc`; Linear FER-3 document `14ddd98f-feed-4fa1-bc68-e62d6d0b8b69` imported adjacent `requirements.md` SHA-256 `49c5d412e3705c320a2f78b190555f49e7e0fa4662cff9329d259f89e2b459df`. Independent domain reviewer routing: `ai-sdlc-acquiring-domain`; this is not a new requirements review or application behavior change.
- Semantic binding: `/home/pazfernando/.openclaw/workspace/shared/ontology/engineering.yaml`, `engineering` v0.1.1, SHA-256 `79ca3257e1d69ec9b87f81e8a4fd7347f0e73bbf8a08cc368869881f9f0d677f`; `ontology/acquiring.yaml`, `acquiring` v0.1.1, SHA-256 `c36de3ff225cb407d026a73d6b80c04793c2193589a8b8a514d446f4c66f5e06`. Both are `draft-for-human-review`.

## Changes and bindings

This packaging change (engineering:Implementation) — engineering:changesComponent → `.github/workflows/ci.yml` candidate pipeline (engineering:SoftwareComponent). `scripts/package_candidate.py` constructs deterministic-layout ZIPs with exact SHA-256 in hex and base64, size, source revision/ref/repository, workflow ref, run ID and attempt. PRs run offline package fixture and workflow checks with no AWS access added. The main job checks out the same source revision as upstream gates; it publishes a static ZIP once as a component payload, not as a complete release. It then cleans and stages the Maven Lambda layout and runs a mandatory handler/dependency gate before writing/uploading a Lambda ZIP. Uploads have unique commit/run/attempt names; console-only success cannot satisfy the required workflow summary when the Lambda gate fails. No new code runs with AWS credentials; no infrastructure or runtime mutation is authored here.

Documentary component-to-artifact mapping (no canonical ontology edge declared):

| Component / implementation reference | Artifact or stack input | Local finding |
|---|---|---|
| `console-ui/`: eight static HTML/CSS/JS files, including both imported token modules | `console.zip`; `config.json` remains environment-specific | Local bytes packaged; not browser-tested, published or deployed |
| `infra/terraform/modules/api` / `ConsoleHandler::handleRequest` | `console_api_artifact` | Method found in existing `target/lambda` staging |
| `infra/terraform/modules/ws` / `WsConnectAuthorizerHandler::handleRequest` | `ws_authorizer_artifact` | Missing from staging and Java source |
| `infra/terraform/modules/ws` / `WsNotifierHandler::handleRequest` | `ws_notifier_artifact` | Missing from staging and Java source |
| `infra/terraform/modules/mtls` / `MtlsAuthorizerHandler::handleRequest` | `mtls_authorizer_artifact` (both mTLS module instances) | Missing from staging and Java source |

The MVP check resolves existing module defaults and inspects exact class entries with `javap` without initialization. It is not a general HCL parser, complete Lambda invocation/signature/linkage proof, or validation of environment overrides/external backend Lambda ARNs. No Spring Boot JAR is published as a Lambda payload. The old manual promotion workflow was not changed; it expects the old name and Boot JAR and cannot consume these uploads. No test or production deployment exists for this change: no `engineering:deploys` or `engineering:targets` assertion.

## Local evidence

- Python 3.12.3: `PYTHONDONTWRITEBYTECODE=1 python3 scripts/test_package_candidate.py`: 5 PASS. Covers exact/reproducible console bytes and digests, output reuse refusal, missing/extra files, handler mapping and staged layout, missing class/method and public-method check (synthetic subprocess result).
- `python3 scripts/check_delivery_workflows.py`: 61/61 properties. Negative control adding `continue-on-error: true` to the Lambda validation step in a temporary copy was rejected.
- `actionlint .github/workflows/ci.yml` (1.7.12): PASS.
- CLI smoke with synthetic main provenance: `console.zip` SHA-256 `601355d8d18e657e8fdabfbfbd6ff4a8a19fe6aea86a2bd50d373ec132822673`; local fixture manifest SHA-256 `7275eea88715bfc52ccb2fbba0f0bacb100831b983827d6a8aa44808c4cc3399`; fixture files cleaned. PR-ref provenance rejected without output.
- CLI Lambda check against the pre-existing `target/lambda/` contents using `javap` 25.0.5: rejected the three missing handlers; no Lambda output created. No fresh local Maven build, AWS execution, new security scans, independent QA/Security, or deployment ran.
- Node 24.22.2 imported actual `assertStartable` and passed synthetic values using only the keys emitted by Terraform's console `config.json`: rejected missing `mode`. The config also lacks required `audience`, `scope`, and `pkce` for OIDC (it currently emits `apiAudience`). This was an offline config-contract check, not a browser/login test. Real OIDC branch needs explicit verification; don't enable the dev stub in an externally reachable environment.

## Resume conditions and ownership

1. Coordinator/Implementation reconcile the three authored Lambda handler contracts with actual application handlers under applicable approved Architecture and Security design; no fake handlers or payload substitutions. Confirm whether one common runtime ZIP or distinct component ZIPs are approved and document input mapping and the external backend Lambda inventory.
2. Implementation reconciles Terraform-generated public console configuration with actual UI start and real OIDC/PKCE behavior, including CloudFront/identity routing and synthetic browser validation. Preserve immutable UI bytes and keep config separate.
3. Coordinator must obtain approved test inventory, environment-scoped OIDC/least-privilege roles, private state/backends, versioned artifact storage and verified controls. Wire candidate-only exact digest checks at download/upload and bind S3 object versions and hashes to plans; use approved apply roles and reconcile test only after all prerequisites. No deployment or rollout enabled by this change.
4. Replace legacy promotion only with candidate-bound test/QA and applicable Security evidence for both payloads and config, serialization/isolation of test deployments, and authorized platform-enforced manual approval bound to exact digests and production target. Verify rejection of missing/failed evidence, missing/stale approval, digest mismatch, rebuild, and superseded/concurrent candidate; these production controls were not exercised. Plan production IaC separately; retain prior known-good package/config versions for gated rollback and health checks.

Configured MCP integration was incomplete in this run; no MCP-backed check was attempted or claimed. Neither this local slice nor the fixture evidence is authorization for commit, publication, remote runs, deployment, production mutation or release.
