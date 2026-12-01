# AWS Operation A update

The current AWS adapter path uses API Gateway, Processor Lambda, separate Mastercard/Issuer Lambdas and DynamoDB. Operation A only; no reversal, inquiry or 3DS. Start with [AWS usage and verification](docs/aws-operation-a.md) and [architecture delta](docs/ai-sdlc/work-items/WI-ACQ-AUTH-001/aws-architecture-update.md). Legacy local SQL harness instructions below remain for regression tests, not the current AWS target.

# acquiring-simulator

Local acquiring simulator service. Spring Boot + PostgreSQL, Java 25 toolchain.

Product specifications, acceptance scenarios, independent domain reviews and the approved architecture decision are versioned under [`docs/ai-sdlc/`](docs/ai-sdlc/README.md). Coding agents start from the checked-out product documents and verify approval/revision evidence before implementation.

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

The delivery model has exactly two environments, `test` and `production`. The
pipeline reads its non-secret configuration from GitHub Actions variables
(`vars.*`) and holds no long-lived cloud credentials: authentication to AWS
uses GitHub OIDC, which trades a short-lived workflow identity token for
temporary role credentials. `ci.yml` references no variables; `terraform.yml`
references 16 (`vars.*`) and `release-promotion.yml` references none (it only
reads the automatic `secrets.GITHUB_TOKEN`). Every value below is a
**placeholder** and nothing here is configured or verified.

| Variable | test value | production value | Purpose |
| --- | --- | --- | --- |
| `AWS_ACCOUNT_ID` | `123456789012` | `123456789012` | 12-digit account that owns the deploy role and resources (`TF_VAR_aws_account_id`). |
| `AWS_REGION` | `us-east-2` | `us-east-2` | Region for OIDC role assumption and the Terraform state backend. |
| `AWS_ROLE_ARN` | `arn:aws:iam::123456789012:role/gha-acquiring-simulator-test` | `arn:aws:iam::123456789012:role/gha-acquiring-simulator-production` | Role assumed via OIDC; no access keys are stored. |
| `ENVIRONMENT` | `test` | `production` | Environment name passed to Terraform (`TF_VAR_environment`); appears in resource names, the realm and the OIDC subject. |
| `OIDC_SUBJECT` | `repo:pazfernando/acquiring-simulator:environment:test` | `repo:pazfernando/acquiring-simulator:environment:production` | Exact subject the role trust policy must accept for this environment (`TF_VAR_github_oidc_subject`); no wildcard. |
| `TF_STATE_BUCKET` | `acq-sim-tfstate-123456789012` | `acq-sim-tfstate-123456789012` | S3 bucket for remote state (`-backend-config bucket`). |
| `TF_STATE_BUCKET_ARN` | `arn:aws:s3:::acq-sim-tfstate-123456789012` | `arn:aws:s3:::acq-sim-tfstate-123456789012` | State bucket ARN from the bootstrap root (`TF_VAR_state_bucket_arn`). |
| `TF_STATE_KEY` | `env/test/terraform.tfstate` | `env/production/terraform.tfstate` | State object key inside the bucket; keeps the two environments apart. |
| `TF_STATE_KMS_KEY_ARN` | `arn:aws:kms:us-east-2:123456789012:key/PLACEHOLDER-KEY-ID` | `arn:aws:kms:us-east-2:123456789012:key/PLACEHOLDER-KEY-ID` | State CMK from the bootstrap root, used for backend encryption (`TF_VAR_state_kms_key_arn`). |
| `DNS_ZONE_ID` | `ZPLACEHOLDER0000000000` | `ZPLACEHOLDER0000000001` | Route 53 hosted zone containing every FQDN below (`TF_VAR_dns_zone_id`). |
| `CONSOLE_FQDN` | `console.test.example.org` | `console.production.example.org` | Public console hostname (`TF_VAR_console_fqdn`). |
| `API_FQDN` | `api.test.example.org` | `api.production.example.org` | Regional custom-domain hostname for the console HTTP API, also the CloudFront `/api/*` origin (`TF_VAR_api_fqdn`). |
| `AUTH_FQDN` | `auth.test.example.org` | `auth.production.example.org` | Keycloak issuer hostname (`TF_VAR_auth_fqdn`). |
| `WS_FQDN` | `ws.test.example.org` | `ws.production.example.org` | WebSocket hostname (`TF_VAR_ws_fqdn`). |
| `ACL_FQDN` | `acl.test.example.org` | `acl.production.example.org` | mTLS hostname for the console-to-ACL boundary (`TF_VAR_acl_fqdn`). |
| `PROCESSOR_FQDN` | `processor.test.example.org` | `processor.production.example.org` | mTLS hostname for the ACL-to-processor ISO boundary (`TF_VAR_processor_fqdn`). |

All placeholder hostnames use the `test.example.org` and
`production.example.org` subdomains of `example.org`; replace them with real
records in the hosted zone before any deployment is attempted.

### OIDC subjects

GitHub's OIDC subject claim is environment-scoped when the job declares an
`environment:` and ref-scoped when it does not. A role trust policy must accept
exactly these three subject strings:

- `repo:pazfernando/acquiring-simulator:environment:test` — jobs that enter the
  `test` environment (`test-deploy` and `test-verify` in
  `release-promotion.yml`).
- `repo:pazfernando/acquiring-simulator:environment:production` — jobs that
  enter the `production` environment (`apply` in `terraform.yml` and
  `production-deploy` in `release-promotion.yml`).
- `repo:pazfernando/acquiring-simulator:ref:refs/heads/main` — the `plan` job in
  `terraform.yml`, which declares no environment and is therefore ref-scoped.

The `plan` job declares no environment, so GitHub resolves its `vars.*` only at
repository (or organization) scope, never from an environment. Its
`AWS_ACCOUNT_ID`, `AWS_REGION`, `AWS_ROLE_ARN`, `ENVIRONMENT`, `OIDC_SUBJECT`,
`TF_STATE_BUCKET`, `TF_STATE_BUCKET_ARN`, `TF_STATE_KEY`, `TF_STATE_KMS_KEY_ARN`
and `*_FQDN` variables must therefore exist as repository-level Actions
variables, and whichever role is configured there must also trust the
`ref:refs/heads/main` subject.

### Secrets

No custom secret is required. The only secret referenced by the workflows is
the automatic `GITHUB_TOKEN` (used by `release-promotion.yml` to download the
stored candidate artifact), and no cloud credential is stored in GitHub; AWS
access is obtained only through OIDC at run time.

> **Warning — placeholders.** Every value in the table above is an example. A
> real deployment requires a real account, region, role, state bucket, KMS key
> and DNS zone/records. The environment variables must be created per
> environment in GitHub under **Settings → Environments → <name> → Environment
> variables**; the `plan` job's values go under **Settings → Secrets and
> variables → Actions → Variables** (repository scope). Documenting these names
> does not create them and does not configure a deployment; the deployment steps
> in `release-promotion.yml` remain explicit fail-closed placeholders.
