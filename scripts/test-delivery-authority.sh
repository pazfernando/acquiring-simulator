#!/usr/bin/env bash
# No network. Use the production admission entry point and simulated GitHub API.
set -euo pipefail
export RUNNER_TEMP
RUNNER_TEMP=$(mktemp -d)
trap 'rm -rf "$RUNNER_TEMP"' EXIT
export GITHUB_REPOSITORY=pazfernando/acquiring-simulator GITHUB_REPOSITORY_ID=1464183820 GITHUB_REPOSITORY_OWNER_ID=819418
export GITHUB_REF=refs/heads/main GITHUB_REF_PROTECTED=true GITHUB_RUN_ID=12 GITHUB_RUN_ATTEMPT=1
export GITHUB_SHA=1111111111111111111111111111111111111111 CANDIDATE_SHA=1111111111111111111111111111111111111111
export TARGET=test AWS_ACCOUNT_ID=650251690024 AWS_REGION=us-east-2 TF_STATE_REGION=us-east-1 TF_WORKSPACE=default
export TF_STATE_BUCKET=acq-sim-tfstate-650251690024-us-east-1-an DNS_ZONE_ID=Z04859459S1V8RXNLR90 BASE_DOMAIN=test.acq-sim.cloudio.click
export GITHUB_STEP_SUMMARY="$RUNNER_TEMP/summary" GITHUB_EVENT_PATH="$RUNNER_TEMP/event"
export CI_RUN_ID=2 ARTIFACT_ID=3
work="$RUNNER_TEMP/direct-bundle"
mkdir "$work"
jq -n '{expired:false,expires_at:((now+3600)|todate)}' > "$work/item"
git() { [[ $* == "rev-parse HEAD" ]] && echo "$GITHUB_SHA"; }
gh() {
  [[ $1 == api && $2 == repos/$GITHUB_REPOSITORY/* ]]
  case "${2#repos/$GITHUB_REPOSITORY/}" in
    branches/main) jq -n '{protected:(env.fault!="branch"),commit:{sha:env.GITHUB_SHA}}' ;;
    actions/workflows/ci.yml) echo '{"id":4,"state":"active","path":".github/workflows/ci.yml"}' ;;
    actions/workflows/ci.yml/runs\?*)
      jq -n '{total_count:1,workflow_runs:[{id:2,workflow_id:4,head_sha:env.GITHUB_SHA,run_attempt:1,
        path:".github/workflows/ci.yml",repository:{id:1464183820},head_repository:{id:1464183820},
        head_branch:"main",event:"push",status:"completed",conclusion:(if env.fault=="ci" then "failure" else "success" end)}]}' ;;
    actions/workflows/deploy-product.yml/runs\?*)
      echo '{"total_count":2,"workflow_runs":[{"id":12},{"id":10,"status":"completed","conclusion":"success","run_attempt":1}]}' ;;
    actions/runs/10/approvals) if [[ $fault == prior ]]; then echo '[{}]'; else echo '[]'; fi ;;
    actions/runs/10/jobs\?*) echo '{"total_count":2,"jobs":[{"name":"candidate","conclusion":"success"},{"name":"infrastructure","conclusion":"skipped","steps":[]}]}' ;;
    actions/artifacts/3) jq '.expired=(env.fault=="artifact")' "$RUNNER_TEMP/direct-bundle/item" ;;
    actions/runs/2) jq -n '{id:2,run_attempt:1,head_sha:env.GITHUB_SHA,conclusion:"success",head_branch:"main",event:"push",path:".github/workflows/ci.yml"}' ;;
    actions/runs/12)
      jq -n '{repository:{id:1464183820},head_repository:{id:1464183820},path:(".github/workflows/"+env.caller),
        status:"in_progress",run_attempt:1,event:env.GITHUB_EVENT_NAME,head_sha:env.GITHUB_SHA,created_at:((now-10)|todate)}' ;;
    environments/test)
      echo '{"id":7,"name":"test","can_admins_bypass":false,"deployment_branch_policy":{"custom_branch_policies":true},
       "protection_rules":[{"type":"required_reviewers","prevent_self_review":false,"reviewers":[{"type":"User","reviewer":{"type":"User","login":"reviewer","id":5}}]}]}' ;;
    environments/test/deployment-branch-policies\?*) echo '{"total_count":1,"branch_policies":[{"type":"branch","name":"main"}]}' ;;
    actions/runs/12/approvals)
      jq -n '[{state:(if env.fault=="approval" then "rejected" else "approved" end),user:{type:"User",id:5,login:"reviewer"},environments:[{id:7,name:"test"}]}]' ;;
    collaborators/reviewer/permission) echo '{"permission":"write"}' ;;
    *) return 1 ;;
  esac
}
export -f git gh
export fault=none
reject() {
  if "$@" bash scripts/stack-authority.sh 2>"$RUNNER_TEMP/rejected"; then
    echo 'Admission failed open.' >&2
    exit 1
  fi
  grep -q 'Stack admission refused:' "$RUNNER_TEMP/rejected"
}
for path in foundation:FOUNDATION application:INSTALL foundation:TEARDOWN application:TEARDOWN; do
  export DELIVERY_GROUP=${path%:*} OPERATION=${path#*:}
  export AWS_ROLE_ARN="arn:aws:iam::$AWS_ACCOUNT_ID:role/github-oidc-$DELIVERY_GROUP"
  export TF_STATE_KEY="env/test/$DELIVERY_GROUP/terraform.tfstate"
  export GITHUB_EVENT_NAME=workflow_dispatch CONFIRM="DELETE test $DELIVERY_GROUP ALL DATA NO NEW BACKUPS"
  case $OPERATION in
    FOUNDATION) export caller=deploy-foundation.yml ;;
    INSTALL) export caller=deploy-product.yml ;;
    TEARDOWN) export caller=teardown.yml ;;
  esac
  export GITHUB_WORKFLOW_REF="$GITHUB_REPOSITORY/.github/workflows/$caller@$GITHUB_REF"
  echo '{"inputs":{"ci_run":"2","ci_attempt":"1"}}' > "$GITHUB_EVENT_PATH"
  bash scripts/stack-authority.sh
  for b in fault=branch fault=approval TARGET=prod TF_STATE_KEY=env/test/terraform.tfstate AWS_ROLE_ARN=arn:aws:iam::650251690024:role/github-oidc GITHUB_RUN_ATTEMPT=2; do
    reject env "$b"
  done
  if [[ $DELIVERY_GROUP == foundation ]]; then reject env fault=ci; fi
  if [[ $OPERATION == TEARDOWN ]]; then reject env CONFIRM=wrong; fi
  if [[ $OPERATION == INSTALL ]]; then
    reject env fault=prior
    reject env fault=artifact
    echo '{"workflow_run":{"id":2,"run_attempt":1}}' > "$GITHUB_EVENT_PATH"
    GITHUB_EVENT_NAME=workflow_run bash scripts/stack-authority.sh
  fi
done
echo '35 admission cases passed (manual, automatic, same CI and both teardown groups)'
