# AWS Operation A update

[TEST event recording](docs/ai-sdlc/work-items/WI-ACQ-OBS-001/adr-test-event-recording-20261218.md) needs no allocation input at plan, release or startup.

For [hosted synthetic TEST](docs/ai-sdlc/work-items/WI-ACQ-DELIVERY/adr-test-iam-issuer-20261218.md), one presenter signs in with Keycloak and submits one POS purchase. IAM authenticates the service calls. Only the issuer signs the decision; the processor verifies and records it atomically. [Installation and independent browser acceptance](docs/test-installation.md) remain blocked.

The current AWS adapter path uses API Gateway, Processor Lambda, separate Mastercard/Issuer Lambdas and DynamoDB. Operation A only; no reversal, inquiry or 3DS. Start with [AWS usage and verification](docs/aws-operation-a.md) and [architecture delta](docs/ai-sdlc/work-items/WI-ACQ-AUTH-001/aws-architecture-update.md). Legacy local SQL harness instructions below remain for regression tests, not the current AWS target.

# acquiring-simulator

Local acquiring simulator service. Spring Boot + PostgreSQL, Java 25 toolchain.

Start with [PROJECT.md](docs/ai-sdlc/PROJECT.md) for execution facts and [PRODUCT_CONTEXT.md](docs/ai-sdlc/PRODUCT_CONTEXT.md) for the official Linear project, pinned sources and review routing.

## Status

Authorization core (validation, idempotent replay, linked retries, timeout and
late-evidence handling, rejection audit) is implemented with JDBC persistence
and Spring integration tests. Tests currently execute against SQLite; the
PostgreSQL path is present in configuration but has not been executed.

## Toolchain

Verified on this machine (2026-11-18):

| Component | Version | Path |
| --- | --- | --- |
| JDK | Temurin 25.0.5 (25.0.5+8-LTS) | `~/.local/opt/jdk-25` |
| Maven | Apache Maven 3.10.1 | `~/.local/opt/maven` |
| PostgreSQL | not installed natively; Docker image `postgres:17-alpine` | see `docs/toolchain.md` |

Nothing is installed globally; both tools are unpacked under `~/.local/opt`.

## Build

```bash
export JAVA_HOME=$HOME/.local/opt/jdk-25
export PATH=$JAVA_HOME/bin:$HOME/.local/opt/maven/bin:$PATH

mvn -B verify
```

## Configuration

Runtime settings come from `src/main/resources/application.yml` and are
overridable by environment variables:

- `SIM_DB_URL` (default `jdbc:postgresql://localhost:5432/acquiring_simulator`)
- `SIM_DB_USERNAME` (default `acquiring`)
- `SIM_DB_PASSWORD` (default `acquiring`)
- `SIM_SERVER_PORT` (default `8080`)

Defaults are local-development placeholders only; no credentials are committed.

## Delivery configuration

CI tests and publishes one immutable protected-main candidate. **deploy-product**
is the single TEST operator workflow. Its full Terraform PLAN approval covers
product execution only on verified no-change. Changes require independent
APPLY approval and successful application of the exact reviewed plan. The
terminal job verifies deployed outputs, installs product Lambdas, stages the
console and runs technical smoke. On confirmed first-use storage absence,
standalone **PLAN** previews storage only. **APPLY** uses separate exact
storage and stack reviews in one dispatch. Otherwise **PLAN** inspects the
full stack and may conditionally stage the missing verified CI ZIP in
existing release storage. It cannot pass a plan to APPLY or release. Both
use the existing `test` Environment and its OIDC role. No local AWS setup.

**Hosted delivery remains blocked.** See [TEST operation and limits](docs/aws-operation-a.md#manual-test-terraform)
for configuration, native GitHub reviews, runtime gaps and recovery. The state
bucket is external. No cloud execution or production promotion is authorized.
