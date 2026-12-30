#!/usr/bin/env bash
# Diff both sides of renames. Unknown paths fail towards delivery, not a silent skip.
set -euo pipefail
export LC_ALL=C
kind() {
  case "$1" in
    scripts/test-delivery-groups.sh|scripts/test-foundation-readiness.sh|scripts/test-delivery-authority.sh|scripts/test-release-admission.sh|scripts/test-state-partition.sh|scripts/verify-split-state.jq|docs/*|*.md|*.mmd|LICENSE|LICENSE.*) echo none ;;
    infra/terraform-stack/envs/foundation/contract.tf|infra/terraform-stack/envs/stack/certificate.tf|infra/terraform-stack/modules/foundation-check/*) echo both ;;
    infra/terraform-stack/envs/foundation/*|infra/terraform*/modules/console/*|infra/terraform*/modules/network/*|infra/terraform*/modules/data/*|infra/terraform*/modules/identity/*|infra/terraform*/modules/keycloak/*|infra/terraform*/modules/shared-alarms/*|.github/workflows/deploy-foundation.yml|scripts/foundation.sh) echo foundation ;;
    .github/actions/*|infra/terraform/envs/stack/versions.tf|infra/terraform/envs/stack/backend.tf|infra/terraform/test-diagnostic/supply.json|infra/terraform*/modules/target/*|scripts/delivery-scope.sh|scripts/stack-authority.sh|scripts/stack-checks.sh|.github/workflows/ci.yml|.github/workflows/deploy-product.yml|.github/workflows/deploy-environment.yml|.github/workflows/terraform-checks.yml|.github/workflows/teardown.yml|.github/workflows/test-admission.yml) echo both ;;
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
# CI only: never read AWS or dispatch a workflow. A green run that merely
# selected a candidate is not an installation. Compare cumulative changes
# against a terminal writer at an ancestor, not just the previous push.
baseline() {
  local repo=repos/pazfernando/acquiring-simulator/actions/workflows runs removes run sha started jobs rows
  runs=$(gh api --method GET "$repo/deploy-product.yml/runs?branch=main&status=success&per_page=5") || return 2
  removes=$(gh api --method GET "$repo/teardown.yml/runs?branch=main&per_page=1") || return 2
  jq -e '(.workflow_runs | length) == ([.total_count,1]|min) and
    (.total_count == 0 or (.workflow_runs[0].created_at | type == "string"))' <<<"$removes" >/dev/null || return 2
  jq -e '(.workflow_runs|length) == ([.total_count,5]|min)' <<<"$runs" >/dev/null || return 2
  rows=$(jq -r '.workflow_runs[] | select(.head_branch=="main" and .repository.id==1464183820 and
    .head_repository.id==1464183820 and .run_attempt==1 and .path==".github/workflows/deploy-product.yml" and
    .conclusion=="success" and .status=="completed" and (.event=="workflow_run" or .event=="workflow_dispatch")) |
    [.id,.head_sha,.created_at]|@tsv' <<<"$runs") || return 2
  [[ -n $rows ]] || return 1
  while read -r run sha started; do
    [[ $run =~ ^[1-9][0-9]*$ && $sha =~ ^[a-f0-9]{40}$ ]] || return 2
    # A later teardown (even a partial one) invalidates this baseline.
    jq -e --arg start "$started" '.total_count == 0 or .workflow_runs[0].created_at < $start' <<<"$removes" >/dev/null || return 1
    git merge-base --is-ancestor "$sha" HEAD || return 2
    jobs=$(gh api --method GET "repos/pazfernando/acquiring-simulator/actions/runs/$run/jobs?per_page=100") || return 2
    jq -e '.total_count == (.jobs|length)' <<<"$jobs" >/dev/null || return 2
    if jq -e --arg sha "$sha" --argjson run "$run" '
      any(.jobs[];
        .head_sha==$sha and .run_id==$run and .run_attempt==1 and .conclusion=="success" and
        (.name|contains("TEST INSTALL (PLAN + APPLY") or contains("TEST Foundation /")) and
        any(.steps[]?; .name=="Report verified result" and .conclusion=="success"))' <<<"$jobs" >/dev/null; then
      printf '%s\n' "$sha"
      return 0
    fi
  done <<<"$rows"
  return 1
}

case "$1" in
  delivery)
    # A documentation-only push must never provision a dismantled environment.
    current=$(bash "$0" push "$2" "$3")
    if [[ $current == $'foundation=false\napplication=false' ]]; then
      printf '%s\n' "$current"
    elif previous=$(baseline); then
      bash "$0" push "$previous" "$3"
    else
      [[ $? == 1 ]] || { echo 'Could not verify delivery history.' >&2; exit 1; }
      echo 'No verified installation baseline; require both TEST groups.' >&2
      printf 'foundation=true\napplication=true\n'
    fi ;;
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
