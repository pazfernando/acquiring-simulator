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

# Exercise the actual teardown shell, with service, archive and Terraform doubles.
# A native plan is never run. Use private temporary files and no live credentials.
export GITHUB_WORKSPACE=$PWD GITHUB_ENV="$RUNNER_TEMP/github-env"
extract() {
  awk -v step="$1" '
    index($0, "      - name: " step)==1 {found=1}
    found && /^        run: \|$/ {body=1; next}
    body && NF && !/^          / {exit}
    body {print substr($0,11)}' .github/workflows/teardown.yml > "$RUNNER_TEMP/$2"
  test -s "$RUNNER_TEMP/$2"
  bash -n "$RUNNER_TEMP/$2"
}
extract 'Check human TEARDOWN approval' authorize
extract 'Plan destroy and apply' destroy
extract 'Clear session' cleanup
git() {
  case "$1" in
    rev-parse) [[ $2 == HEAD ]] && echo "$GITHUB_SHA" ;;
    ls-tree) printf 'mock source\0' ;;
    archive) [[ $2 == HEAD ]] && command git "$@" ;;
    *) return 1 ;;
  esac
}
aws() {
  local app=env/test/application/terraform.tfstate
  case "$1 $2" in
    'sts get-caller-identity')
      jq -n '{Account:env.AWS_ACCOUNT_ID,Arn:("arn:aws:sts::"+env.AWS_ACCOUNT_ID+":assumed-role/github-oidc-"+env.DELIVERY_GROUP+"/terraform-test-plan")}' ;;
    'route53 get-hosted-zone')
      jq -n '{HostedZone:{Id:("/hostedzone/"+env.DNS_ZONE_ID),Config:{PrivateZone:false},Name:env.BASE_DOMAIN}}' ;;
    's3api get-bucket-location') echo '{"LocationConstraint":null}' ;;
    's3api get-bucket-encryption') echo '{"ServerSideEncryptionConfiguration":{"Rules":[{"ApplyServerSideEncryptionByDefault":{"SSEAlgorithm":"AES256"}}]}}' ;;
    's3api get-bucket-ownership-controls') echo '{"OwnershipControls":{"Rules":[{"ObjectOwnership":"BucketOwnerEnforced"}]}}' ;;
    's3api get-public-access-block') echo '{"PublicAccessBlockConfiguration":{"BlockPublicAcls":true,"IgnorePublicAcls":true,"BlockPublicPolicy":true,"RestrictPublicBuckets":true}}' ;;
    's3api head-object')
      [[ ${!#} == "$TF_STATE_KEY" ]] || return 1
      echo '{"ContentLength":200,"ServerSideEncryption":"AES256"}' ;;
    's3api list-objects-v2')
      [[ $DELIVERY_GROUP == foundation && $* == *"--prefix $app --no-paginate" ]] || return 1
      jq -n --arg k "$app" '{IsTruncated:false,Contents:([{Key:$k}]+(if env.fault=="lock" then [{Key:($k+".tflock")}] else [] end))}' ;;
    's3api list-object-versions')
      [[ $DELIVERY_GROUP == foundation && $4 == acq-sim-test-console-650251690024-us-east-2 &&
        $6 == "$AWS_ACCOUNT_ID" && $7 == --no-paginate && $fault != denied && $fault != partial ]] || return 1
      jq -n --arg b "$4" '{Name:$b,IsTruncated:(env.fault=="page"),
        Versions:(if env.fault=="version" then [{}] else [] end),
        DeleteMarkers:(if env.fault=="marker" then [{}] else [] end)}' ;;
    's3api get-object')
      [[ $DELIVERY_GROUP == foundation && $* == *"--key $app "* ]] || return 1
      local live=false
      if [[ $fault == populated || ( $fault == late && -e $RUNNER_TEMP/planned ) ]]; then live=true; fi
      jq -n --argjson live "$live" '{version:4,lineage:"12345678-1234-1234-1234-123456789abc",serial:2,
        resources:(if $live then [{mode:"managed",instances:[{}]}] else [] end)}' > "${!#}"
      echo '{"ServerSideEncryption":"AES256"}' ;;
    *) return 1 ;;
  esac
}
terraform() {
  local plan="$RUNNER_TEMP/direct-bundle/review.tfplan"
  case "$1" in
    init)
      [[ $PWD == "$RUNNER_TEMP/direct-bundle/infra/terraform-stack/envs/$ROOT_NAME" ]] || return 1
      [[ $* == *"-backend-config=key=$TF_STATE_KEY "* && $* == *use_lockfile=true* && $* == *encrypt=true* ]] || return 1
      [[ ! -e ../../bundle && ! -L ../../bundle && ! -e ../../console-assets && ! -L ../../console-assets ]] || return 1
      if [[ $DELIVERY_GROUP == application ]]; then
        [[ -d $TF_VAR_delivery_dir/bundle && -s $TF_VAR_delivery_dir/console-ui/index.html ]] || return 1
      fi
      [[ $TF_VAR_teardown_confirmation == "DELETE test $DELIVERY_GROUP ALL DATA NO NEW BACKUPS" ]] || return 1
      [[ ! -e protection_override.tf.json && $(find .. -name protection_override.tf.json | wc -l) == 1 ]] || return 1
      [[ -s protection_override.tf && -s ../$([[ $ROOT_NAME == stack ]] && echo foundation || echo stack)/protection_override.tf.json ]] ;;
    plan)
      [[ $2 == -destroy && $* == *-lock=true* && ${!#} == "-out=$plan" ]] || return 1
      touch "$RUNNER_TEMP/planned"
      if [[ $fault == noop ]]; then return 0; fi
      echo sealed > "$plan"
      return 2 ;;
    show)
      [[ $2 == -json && $3 == "$plan" ]] || return 1
      jq -n '{complete:true,errored:false,resource_changes:[{mode:"managed",
        address:(if env.fault=="partial" then "aws_ssm_parameter.contract"
                 elif (env.DELIVERY_GROUP=="foundation") != (env.fault=="cross")
                 then "module.console.aws_s3_bucket.console" else "aws_kms_key.issuer" end),
        change:{before:{bucket:"acq-sim-test-console-650251690024-us-east-2"},actions:(if env.fault=="replace" then ["delete","create"] else ["delete"] end)}}]}'
      if [[ $fault == tamper ]]; then chmod 600 "$plan"; echo changed >> "$plan"; fi ;;
    apply)
      echo apply >> "$RUNNER_TEMP/writes"
      [[ ${!#} == "$plan" && $* == *-lock=true* && $(cat "$plan") == sealed ]] ;;
    *) return 1 ;;
  esac
}
export -f git aws terraform
export OPERATION=TEARDOWN GITHUB_EVENT_NAME=workflow_dispatch caller=teardown.yml
export GITHUB_WORKFLOW_REF="$GITHUB_REPOSITORY/.github/workflows/$caller@$GITHUB_REF"
rm -r "$work"
# Real Git archive and sparse patterns, synthetic repository only. Never use
# the runner's actual index, configuration, credentials or deployment state.
checkout="$RUNNER_TEMP/checkout"
mkdir "$checkout"
cp -a infra console-ui scripts "$checkout/"
export GIT_CONFIG_NOSYSTEM=1 HOME="$RUNNER_TEMP" GITHUB_WORKSPACE="$checkout"
unset GIT_DIR GIT_INDEX_FILE GIT_WORK_TREE GIT_OBJECT_DIRECTORY
patterns=$(awk '/^          sparse-checkout: [|]$/{active=1;next}
  active && !/^            /{exit} active{print substr($0,13)}' .github/workflows/teardown.yml)
[[ $patterns == $'/*\n!/infra/terraform-stack/envs/${{ env.ROOT_NAME }}/protection_override.tf.json' ]]
cd "$checkout"
command git init -q
command git add -f infra console-ui scripts
command git -c user.name=Fixture -c user.email=qa@example.invalid commit -qm 'Synthetic split checkout'
for DELIVERY_GROUP in application foundation; do
  export DELIVERY_GROUP CONFIRM="DELETE test $DELIVERY_GROUP ALL DATA NO NEW BACKUPS"
  export AWS_ROLE_ARN="arn:aws:iam::$AWS_ACCOUNT_ID:role/github-oidc-$DELIVERY_GROUP"
  export TF_STATE_KEY="env/test/$DELIVERY_GROUP/terraform.tfstate"
  faults=(none cross replace tamper noop restored modified)
  if [[ $DELIVERY_GROUP == foundation ]]; then
    export ROOT_NAME=foundation
    faults+=(partial lock populated late denied page version marker)
  else
    export ROOT_NAME=stack
  fi
  export TF_VAR_teardown_confirmation="$CONFIRM" TF_VAR_delivery_dir="$work"
  command git sparse-checkout set --no-cone '/*' "!/infra/terraform-stack/envs/$ROOT_NAME/protection_override.tf.json"
  [[ ! -e infra/terraform-stack/envs/$ROOT_NAME/protection_override.tf.json ]]
  [[ $(find infra/terraform-stack/envs -name protection_override.tf.json | wc -l) == 1 ]]
  for fault in "${faults[@]}"; do
    rm -f "$RUNNER_TEMP/"{planned,writes}
    if [[ $DELIVERY_GROUP == foundation ]]; then
      bash -eo pipefail "$RUNNER_TEMP/authorize"
      [[ ! -e $work/bundle && ! -e $work/candidate ]]
    else
      # Supply the already admitted candidate; this block tests destruction, not archive download.
      mkdir -p "$work/bundle"
      printf '2:3:%064d\n' 1 > "$work/candidate"
    fi
    selected=infra/terraform-stack/envs/$ROOT_NAME
    case $fault in
      restored) command git show "HEAD:$selected/protection_override.tf.json" > "$selected/protection_override.tf.json" ;;
      modified) echo '# changed' >> "$selected/main.tf" ;;
    esac
    rc=0
    bash -eo pipefail "$RUNNER_TEMP/destroy" 2>"$RUNNER_TEMP/err" || rc=$?
    case $fault in
      restored) rm "$selected/protection_override.tf.json" ;;
      modified) command git restore -- "$selected/main.tf" ;;
    esac
    case $fault in
      none|partial) [[ $rc == 0 && $(cat "$RUNNER_TEMP/writes") == apply ]] ;;
      noop) [[ $rc == 0 && -f $RUNNER_TEMP/planned && ! -e $RUNNER_TEMP/writes ]] ;;
      *) [[ $rc != 0 && ! -e $RUNNER_TEMP/writes ]]
         grep -q 'TEARDOWN stopped' "$RUNNER_TEMP/err"
         case $fault in
           denied|page|version|marker) grep -q 'cannot prove the console bucket' "$RUNNER_TEMP/err" ;;
         esac
         if [[ $fault == lock || $fault == populated || $fault == restored || $fault == modified ]]; then
           [[ ! -e $RUNNER_TEMP/planned ]]
         else
           [[ -f $RUNNER_TEMP/planned ]]
         fi ;;
    esac
    bash -eo pipefail "$RUNNER_TEMP/cleanup"
    [[ ! -e $work ]]
  done
done
echo '22 teardown scenarios passed'
