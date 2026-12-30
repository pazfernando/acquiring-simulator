#!/usr/bin/env bash
# Diff both sides of renames. Unknown paths fail towards delivery, not a silent skip.
set -euo pipefail
export LC_ALL=C
kind() {
  case "$1" in
    scripts/test-delivery-groups.sh|scripts/test-foundation-readiness.sh|scripts/test-delivery-authority.sh|scripts/test-release-admission.sh|scripts/test-state-partition.sh|scripts/verify-split-state.jq|docs/*|*.md|*.mmd|LICENSE|LICENSE.*) echo none ;;
    infra/terraform-stack/envs/foundation/*|infra/terraform*/modules/console/*|infra/terraform*/modules/network/*|infra/terraform*/modules/data/*|infra/terraform*/modules/identity/*|infra/terraform*/modules/keycloak/*|infra/terraform*/modules/shared-alarms/*|.github/workflows/deploy-foundation.yml|scripts/foundation.sh) echo foundation ;;
    .github/actions/*|infra/terraform/envs/stack/versions.tf|infra/terraform/envs/stack/backend.tf|infra/terraform/test-diagnostic/supply.json|infra/terraform*/modules/target/*|scripts/delivery-scope.sh|scripts/stack-authority.sh|scripts/stack-checks.sh|.github/workflows/ci.yml|.github/workflows/terraform-checks.yml|.github/workflows/teardown.yml|.github/workflows/test-admission.yml) echo both ;;
    infra/terraform*/modules/api/*|infra/terraform*/modules/ws/*|infra/terraform*/modules/mtls/*|infra/terraform*/modules/lambda-package/*|infra/terraform*/modules/config/*|infra/terraform*/modules/observability/*) echo application ;;
    infra/terraform*/modules/*) echo both ;;
    *) echo application ;;
  esac
}
classify() {
  local path foundation=false application=false
  while IFS= read -r -d '' path; do
    case "$(kind "$path")" in
      foundation) foundation=true ;;
      application) application=true ;;
      both) foundation=true; application=true ;;
    esac
  done
  printf 'foundation=%s\napplication=%s\n' "$foundation" "$application"
}
case "$1" in
  paths) classify ;;
  push)
    [[ $2 =~ ^[0-9a-f]{40}$ && $3 =~ ^[0-9a-f]{40}$ && $(git rev-parse HEAD) == "$3" ]]
    if [[ $2 == 0000000000000000000000000000000000000000 ]]; then
      git ls-tree -rz --name-only "$3" | classify
    else
      git diff --no-renames --name-only -z "$2" "$3" | classify
    fi ;;
  digest)
    # Include both symlink blobs and the resolved shared module sources.
    git ls-tree -rz HEAD -- infra/terraform-stack/envs/foundation \
      infra/{terraform,terraform-stack}/modules/{target,console,network,data,identity,keycloak,shared-alarms} \
      infra/terraform/envs/stack/{versions,backend}.tf infra/terraform/test-diagnostic/supply.json | grep -zvE '\.(md|mmd)$' | sha256sum | cut -d' ' -f1 ;;
  *) exit 2 ;;
esac
