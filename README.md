# AWS Operation A update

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

The delivery model has `test` and `production`. The checked-in lifecycle is
`pending-first-provisioning`: CI builds the immutable candidate, and the manual
Terraform workflow on protected `main` separates the test state bucket plan
from the first stack plan. APPLY requires private custody of the exact saved
plan and a separate digest-bound owner dispatch after review. Normal updates require
real enrolled state and a reviewed switch to `ready`.

All test cloud jobs use the existing GitHub `test` Environment's `AWS_ROLE_ARN`
and `AWS_ACCOUNT_ID` through OIDC. Repository-scope fallback and unproven scope
fail preflight. See [first provisioning](docs/aws-operation-a.md#first-test-provisioning)
for dispatch inputs and approval prerequisites, and
[automatic release prerequisites](docs/aws-operation-a.md#automatic-test-release-prerequisites)
for post-apply evidence and secret inputs.
