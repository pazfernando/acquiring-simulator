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

# Run the actual transition policy with synthetic S3 receipts and a private Git index.
unset -f git gh
repo=$PWD
export CHECKPOINT_DISABLE=1 TF_VAR_receipts="$work" TF_VAR_operation=teardown
export TF_VAR_aws_region="$AWS_REGION" TF_VAR_aws_account_id="$AWS_ACCOUNT_ID"
export TF_VAR_state_bucket_arn="arn:aws:s3:::$TF_STATE_BUCKET"
wf=.github/workflows/teardown.yml
patterns=$(awk '/^          sparse-checkout: [|]$/{active=1;next}
  active && !/^            /{exit} active{print substr($0,13)}' "$wf")
[[ $patterns == $'/*\n!/infra/terraform-stack/envs/${{ env.ROOT_NAME }}/protection_override.tf.json' ]]
grep -Fq "if: steps.effects.outputs.writes == 'true'" "$wf"
grep -Fq 'run: terraform plan -destroy -refresh=true -json -input=false -lock=true' "$wf"
grep -Fq 'run: test ! -e "infra/terraform-stack/envs/$ROOT_NAME/protection_override.tf.json"' "$wf"
grep -Fq 'run: test -f "infra/terraform-stack/envs/$SIBLING/protection_override.tf.json"' "$wf"
grep -Fq 'run: git diff --exit-code --quiet HEAD -- infra console-ui .github' "$wf"
grep -Fq 'run: sha256sum --check --strict --status "$RUNNER_TEMP/direct-bundle/seal"' "$wf"
export GIT_CONFIG_NOSYSTEM=1 HOME="$RUNNER_TEMP"
unset GIT_DIR GIT_INDEX_FILE GIT_WORK_TREE GIT_OBJECT_DIRECTORY
mkdir "$RUNNER_TEMP/checkout"
cd "$RUNNER_TEMP/checkout"
for dir in stack foundation; do
  mkdir -p "infra/terraform-stack/envs/$dir"
  cp "$repo/infra/terraform-stack/envs/$dir/"{main.tf,protection_override.tf.json} "infra/terraform-stack/envs/$dir/"
done
git init -q
git add infra
git -c user.name=Fixture -c user.email=qa@example.invalid commit -qm 'Synthetic split checkout'
policy() {
  TF_VAR_phase=$1 terraform -chdir="$repo/infra/terraform-stack/modules/transition" plan -input=false -no-color >"$RUNNER_TEMP/result" 2>&1
}
echo '{"Status":"Enabled"}' > "$work/versioning.json"
echo '{"ServerSideEncryption":"AES256"}' > "$work/application.meta"
echo '{"version":4,"lineage":"12345678-1234-1234-1234-123456789abc","serial":2,"resources":[]}' > "$work/before.raw"
size=$(stat -c %s "$work/before.raw")
echo "$size" > "$work/before.raw.size"
jq -n --argjson size "$size" '{ETag:"etag",VersionId:"one",ContentLength:$size,ServerSideEncryption:"AES256"}' > "$work/head.json"
cp "$work/head.json" "$work/before.raw.meta"
echo 6 > "$work/plan.size"
simulate() {
  test ! -e "$selected/protection_override.tf.json" || return 1
  test -f "infra/terraform-stack/envs/$sibling/protection_override.tf.json" || return 1
  git diff --exit-code --quiet HEAD -- infra console-ui .github || return 1
  policy before || return 1
  echo saved > "$work/review.tfplan"
  sha256sum "$work/review.tfplan" > "$work/seal"
  policy plan || return 1
  if [[ $fault == tamper ]]; then echo changed >> "$work/review.tfplan"; fi
  if [[ $fault == late ]]; then cp "$work/populated" "$work/application.raw"; fi
  policy current || return 1
  if grep -q 'delete_bucket=true' "$RUNNER_TEMP/result"; then
    policy collision || return 1
  fi
  sha256sum --check --strict --status "$work/seal" || return 1
  if grep -q 'writes=true' "$RUNNER_TEMP/result"; then echo apply > "$RUNNER_TEMP/writes"; fi
}
for group in application foundation; do
  export TF_VAR_delivery_group="$group" TF_VAR_state_key="env/test/$group/terraform.tfstate"
  jq -n --argjson size "$size" '{Versions:[{Key:env.TF_VAR_state_key,ETag:"etag",VersionId:"one",IsLatest:true,Size:$size}]}' > "$work/before.raw.history"
  for suffix in raw raw.size raw.meta raw.history; do cp "$work/before.$suffix" "$work/current.$suffix"; done
  faults=(none cross replace tamper noop restored modified)
  root=stack sibling=foundation
  if [[ $group == foundation ]]; then
    root=foundation sibling=stack
    faults+=(partial lock populated late denied page version marker)
  fi
  selected=infra/terraform-stack/envs/$root
  git sparse-checkout set --no-cone '/*' "!/$selected/protection_override.tf.json"
  for fault in "${faults[@]}"; do
    rm -f "$RUNNER_TEMP/writes" "$work/review.tfplan" "$work/collision.json"
    jq -n '{IsTruncated:false,Contents:([{Key:"env/test/application/terraform.tfstate"}]+
      (if env.fault=="lock" then [{Key:"env/test/application/terraform.tfstate.tflock"}] else [] end))}' > "$work/application.list"
    jq '.lineage="22345678-1234-1234-1234-123456789abc"' "$work/before.raw" > "$work/application.raw"
    jq '.resources=[{mode:"managed",instances:[{}]}]' "$work/application.raw" > "$work/populated"
    if [[ $fault == populated ]]; then cp "$work/populated" "$work/application.raw"; fi
    if [[ $fault != denied && $fault != partial ]]; then
      jq -n '{Name:"acq-sim-test-console-650251690024-us-east-2",IsTruncated:(env.fault=="page"),
        Versions:(if env.fault=="version" then [{}] else [] end),
        DeleteMarkers:(if env.fault=="marker" then [{}] else [] end)}' > "$work/collision.json"
    fi
    jq -n '{complete:true,errored:false,applyable:(env.fault!="noop"),resource_changes:
      (if env.fault=="noop" then [] else [{mode:"managed",
        address:(if env.fault=="partial" then "aws_ssm_parameter.contract"
          elif (env.TF_VAR_delivery_group=="foundation") != (env.fault=="cross")
          then "module.console.aws_s3_bucket.console" else "aws_kms_key.issuer" end),
        change:{before:{bucket:"acq-sim-test-console-650251690024-us-east-2"},
          actions:(if env.fault=="replace" then ["delete","create"] else ["delete"] end)}}] end)}' > "$work/plan.json"
    case $fault in
      restored) git show "HEAD:$selected/protection_override.tf.json" > "$selected/protection_override.tf.json" ;;
      modified) echo '# changed' >> "$selected/main.tf" ;;
    esac
    rc=0
    simulate || rc=$?
    case $fault in
      restored) rm "$selected/protection_override.tf.json" ;;
      modified) git restore -- "$selected/main.tf" ;;
    esac
    case $fault in
      none|partial) [[ $rc == 0 && $(cat "$RUNNER_TEMP/writes") == apply ]] ;;
      noop) [[ $rc == 0 && -f $work/review.tfplan && ! -e $RUNNER_TEMP/writes ]] ;;
      *) [[ $rc != 0 && ! -e $RUNNER_TEMP/writes ]]
         case $fault in
           denied|page|version|marker) grep -q 'Console absence or empty bucket history' "$RUNNER_TEMP/result" ;;
           lock|populated|late) grep -q 'Application must be empty' "$RUNNER_TEMP/result" ;;
           cross|replace) grep -q 'Incomplete, drifted' "$RUNNER_TEMP/result" ;;
         esac
         case $fault in
           lock|populated|restored|modified) [[ ! -e $work/review.tfplan ]] ;;
           *) [[ -f $work/review.tfplan ]] ;;
         esac ;;
    esac
  done
done
echo '22 teardown scenarios passed'
