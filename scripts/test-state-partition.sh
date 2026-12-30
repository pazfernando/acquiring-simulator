#!/usr/bin/env bash
# Synthetic files only, in an empty local-backend directory. Never use a caller's backend.
set -euo pipefail
umask 077
repo=$PWD
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
cd "$tmp"
unset TF_CLI_ARGS TF_CLI_ARGS_state TF_CLI_ARGS_state_mv
export TF_DATA_DIR="$tmp/data" TF_WORKSPACE=default CHECKPOINT_DISABLE=1
jq -n '
  def resource($type;$name;$module;$key):
    {mode:"managed",type:$type,name:$name,provider:"provider[\"registry.terraform.io/hashicorp/aws\"]",
     instances:[{schema_version:0,attributes:{id:("mock-"+$name)}}+
       (if $key then {index_key:$key} else {} end)]}+
       (if $module then {module:$module} else {} end);
  {version:4,terraform_version:"1.17.2",serial:7,lineage:"11111111-2222-3333-4444-555555555555",outputs:{},
   resources:[resource("aws_s3_bucket";"console";"module.console";null),
              resource("aws_s3_object";"config";"module.console";null),
              resource("aws_s3_object";"console_asset";null;"js/app.js")]}' > original
cp original working.tfstate
move() {
  terraform state mv -state=working.tfstate -state-out="$1.tfstate" "$2" "$2" >/dev/null
}
move foundation module.console.aws_s3_bucket.console
move application module.console.aws_s3_object.config
move application 'aws_s3_object.console_asset["js/app.js"]'
verify() {
  jq -es --slurpfile f "$repo/infra/terraform-stack/envs/foundation/ownership.json" \
    --slurpfile a "$repo/infra/terraform-stack/envs/stack/ownership.json" \
    -f "$repo/scripts/verify-split-state.jq" original working.tfstate "$1" "$2"
}
verify foundation.tfstate application.tfstate
reject() {
  local code=0
  verify "$1" "$2" >/dev/null || code=$?
  [[ $code == 4 ]]
}
reject application.tfstate foundation.tfstate
for mutation in '.resources=[]' '.resources+=.resources' '.resources[0].instances[0].attributes.id="different"' \
    '.resources[0].instances[0].status="tainted"' '.lineage="11111111-2222-3333-4444-555555555555"'; do
  jq "$mutation" application.tfstate > bad
  reject foundation.tfstate bad
done
# Rehearse restoring the untouched pre-migration bindings before any cloud writes.
cp original restored.tfstate
terraform state list -state=restored.tfstate > restored
[[ $(wc -l < restored) == 3 ]]
echo 'Offline partition, six refusal cases and recovery passed'

# Exercise the destructive workflow's reverse dependency guard.
export TARGET=test OPERATION=TEARDOWN AWS_REGION=us-east-2 AWS_ACCOUNT_ID=650251690024
export TF_STATE_REGION=us-east-1 TF_STATE_BUCKET=mock-backend work="$tmp"
export key=env/test/terraform.tfstate-application
aws() {
  [[ $1 == s3api ]]
  case "$2" in
    list-objects-v2)
      jq -n '{IsTruncated:(env.bad=="truncated"),Contents:([{Key:env.key}]+
        (if env.bad=="lock" then [{Key:(env.key+".tflock")}] else [] end))}' ;;
    get-object)
      [[ $bad != denied && ${!#} == "$work/application.raw" ]]
      case $bad in
        populated) cp "$work/original" "${!#}" ;;
        malformed) echo '{}' > "${!#}" ;;
        *) cp "$work/working.tfstate" "${!#}" ;;
      esac
      jq -n '{ServerSideEncryption:(if env.bad=="plain" then null else "AES256" end)}' ;;
    *) return 1 ;;
  esac
}
export -f aws
guard='source "$1/scripts/stack-checks.sh"; require_empty_application; touch "$work/allowed"'
bad=none bash -euo pipefail -c "$guard" _ "$repo"
test -f allowed
rm allowed
for refusal in lock truncated denied populated malformed plain; do
  if bad=$refusal bash -euo pipefail -c "$guard" _ "$repo" >out 2>err; then exit 1; fi
  [[ ! -e allowed ]]
  if grep -Eq 'compile error|command not found|unbound variable|syntax error' err; then exit 1; fi
done
echo '7 teardown state checks passed'
