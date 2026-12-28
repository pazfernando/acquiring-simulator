#!/usr/bin/env bash
set -Eeuo pipefail
umask 077
exec 3>&2 >/dev/null 2>&1
stage='target admission'
trap 'echo "::error::TEARDOWN stopped: $stage. Reconcile possible writes, pending effects, locks and surviving protections privately." >&3; exit 1' ERR TERM INT
work="$RUNNER_TEMP/direct-bundle"
# Direct invocation must pass the workflow's admission stop before any state access.
bash scripts/stack-authority.sh preflight
bash scripts/stack-authority.sh
source scripts/stack-checks.sh
[[ $remove == true && $TF_STATE_KEY != env/*/*/* ]]
export TF_DATA_DIR="$work/data"
export TF_VAR_candidate TF_VAR_environment="$TARGET" TF_VAR_base_domain="$BASE_DOMAIN"
export TF_VAR_aws_region="$AWS_REGION" TF_VAR_aws_account_id="$AWS_ACCOUNT_ID" TF_VAR_aws_role_arn="$AWS_ROLE_ARN"
export TF_VAR_state_bucket_arn="arn:aws:s3:::$TF_STATE_BUCKET" TF_VAR_state_key="$TF_STATE_KEY" TF_VAR_dns_zone_id="$DNS_ZONE_ID"
prior_release
TF_VAR_candidate=$(jq -er .candidate "$work/installed-release")
stage='reviewed private root'
git archive HEAD infra/terraform-stack infra/terraform/{modules,envs/stack,test-diagnostic/supply.json} console-ui | tar -x -C "$work"
find "$work/infra/terraform-stack" -type l -print0 > "$work/links"
links=0
while IFS= read -r -d '' link; do
  dest=$(realpath -e "$link")
  [[ -f $dest && ( $dest == "$work/infra/terraform/modules/"* || $dest == "$work/infra/terraform/envs/stack/"* ) ]]
  links=$((links+1))
done < "$work/links"
[[ $links == 23 ]]
cd "$work/infra/terraform-stack/envs/stack"
sha256sum --check --strict <<'PINS'
b5b4085522dfce4cb54e4ef390b8dd41feea1c57457b15ac26f2e0f8fe0470a6  backend.tf
f8f9d93e68804b9f689cbf90e19909af3140c912b3825a5ec9a5ae1e9a328598  versions.tf
9242c5a9543faeceec3c1da723088aab288d5ff85a689c4612054e46efa581ca  .terraform.lock.hcl
97e6972b25a4c3c593730784cef2d8ffe38266f86e50f1396bc2183ba422f194  main.tf
061fbf40d649a468f390f2f411eab4c77f6a8672d103b694c6b97f56ee18bfdf  certificate.tf
dd7811b240f7ea43a67f138fa3d0f4dca683e85f246122a05502d12edc272cbe  iam.tf
448c304257bf7c3d968f2610939e96ab699b1f36a697bf2d281d8e43e0cce48b  ../../modules/data/main.tf
1bb155829c62f7b743f179630a3d16743e83485428de6cef55db771d009eb549  ../../modules/console/main.tf
fb9dd9303d0eeb967802204edc325d3b426c77e0ed8df0f888de988873d9747c  ../../modules/keycloak/main.tf
PINS
# Six literal lifecycle guards, never the normal checkout. No force_destroy.
[[ $(grep -hEc '^[ ]*prevent_destroy += true$' main.tf certificate.tf iam.tf | paste -sd,) == 2,3,1 ]]
sed -i -E 's/^( +prevent_destroy +)= true$/\1= false/' main.tf certificate.tf iam.tf
[[ $(grep -hEc '^[ ]*prevent_destroy += false$' main.tf certificate.tf iam.tf | paste -sd,) == 2,3,1 ]]
stage='backend and live generation'
snapshot_identity=$(aws sts get-caller-identity)
jq -e '.Account==env.AWS_ACCOUNT_ID and .Arn==("arn:aws:sts::"+.Account+":assumed-role/"+(env.AWS_ROLE_ARN|split("/")|last)+"/terraform-"+env.TARGET+"-plan")' <<< "$snapshot_identity"
state_api get-bucket-location | jq -e 'has("LocationConstraint") and (.LocationConstraint//"us-east-1")==env.TF_STATE_REGION'
mkdir -p "$work/bundle/"{console,lambda}
cp -R "$work/console-ui" "$work/assets"
ln -s "$work/bundle" ../../bundle
ln -s "$work/assets" ../../console-assets
terraform init -input=false -lockfile=readonly -backend-config="bucket=$TF_STATE_BUCKET" \
  -backend-config="key=$TF_STATE_KEY" -backend-config="region=$TF_STATE_REGION" \
  -backend-config=use_lockfile=true -backend-config=encrypt=true -backend-config="allowed_account_ids=[\"$AWS_ACCOUNT_ID\"]"
capture
for file in release-manifest.json lambda/{artifact-manifest.json,lambda.zip} console/{artifact-manifest.json,console.zip}; do
  unzip -p "$work/prior.zip" "$file" > "$work/bundle/$file"
done
inputs > "$work/inputs"
stage='destructive plan or ownership'
rc=0
terraform plan -destroy -input=false -json -lock=true -lock-timeout=60s -detailed-exitcode \
  -out="$work/review.tfplan" > "$work/plan.ui" || rc=$?
[[ $rc == 2 ]]
seal
terraform show -json "$work/review.tfplan" > "$work/plan.json"
inspect
stage='key policy, protected tables or console version ownership'
objects="$work/before.objects"
key=$(jq -er '.[]|select(.address=="aws_kms_key.issuer")|.values.arn' "$objects")
aws kms describe-key --key-id "$key" | jq -e --arg key "$key" '.KeyMetadata|.Arn==$key and .KeyState=="Enabled" and .MultiRegion==false'
aws kms list-grants --key-id "$key" | jq -e '.Grants==[]'
# No self-grant. The current issuer policy does not authorize scheduling.
aws kms get-key-policy --key-id "$key" --policy-name default |
  jq -e '(.Policy|fromjson) as $policy |
    any($policy.Statement[];
      .Effect=="Allow" and .Principal.AWS==env.AWS_ROLE_ARN and
      ([.Action]|flatten|index("kms:ScheduleKeyDeletion")!=null))'
jq -er '[.[]|select(.type=="aws_dynamodb_table" and .values.deletion_protection_enabled)|.values.name] |
  select(length==4 and (unique|length)==4)[]' "$objects" > "$work/tables"
table_identity() {
  aws dynamodb describe-table --table-name "$1" | jq -cer --arg name "$1" --argjson protected "$2" --slurpfile old "$objects" '
    .Table|select(.TableStatus=="ACTIVE" and .TableName==$name and .DeletionProtectionEnabled==$protected and
      (.Replicas//[])==[] and .TableArn==("arn:aws:dynamodb:"+env.AWS_REGION+":"+env.AWS_ACCOUNT_ID+":table/"+$name)
      and .TableArn==($old[0][]|select(.type=="aws_dynamodb_table" and .values.name==$name)|.values.arn)
      and (.TableId|test("^[a-f0-9]{8}(-[a-f0-9]{4}){3}-[a-f0-9]{12}$")))|.TableId'
}
while read -r table; do
  table_identity "$table" true > "$work/id-$table"
done < "$work/tables"
versions() {
  aws s3api list-object-versions --bucket "$bucket" --expected-bucket-owner "$AWS_ACCOUNT_ID" |
    jq -ceS --slurpfile old "$objects" '
      [(.Versions//[])[],(.DeleteMarkers//[])[]] |
      select(length>0 and all(.[]; .Key as $key|(.VersionId|type=="string" and length>0 and .!="null")
        and any($old[0][];.type=="aws_s3_object" and .values.key==$key))) |
      map({Key,VersionId})|sort_by(.Key,.VersionId)'
}
versions > "$work/versions"
aws s3api list-multipart-uploads --bucket "$bucket" --expected-bucket-owner "$AWS_ACCOUNT_ID" | jq -e '(.Uploads//[])==[]'
digest=$(hash "$work/review.tfplan")
printf 'TEARDOWN %s: %s managed deletes, %s owned versions/markers, four table unlocks, scheduled key deletion, no new backups. Plan `%s`.\n' \
  "$TARGET" "$(jq length "$objects")" "$(jq length "$work/versions")" "$digest" >> "$GITHUB_STEP_SUMMARY"
stage='final evidence and state comparison'
(cd "$GITHUB_WORKSPACE" && bash scripts/stack-authority.sh)
unchanged
versions | cmp "$work/versions" -
generation before
stage='unavailable exclusive writer, durable recovery and historical TableId and object version ownership'
# Current names and IDs cannot prove historical ownership. No protection
# release even if this script is invoked independently of job admission.
false
stage='table protection release'
unchanged
versions | cmp "$work/versions" -
while read -r table; do
  table_identity "$table" true | cmp "$work/id-$table" -
done < "$work/tables"
while read -r table; do
  table_identity "$table" true | cmp "$work/id-$table" -
  aws dynamodb update-table --table-name "$table" --no-deletion-protection-enabled |
    jq -e --arg name "$table" --arg id "$(cat "$work/id-$table")" '.TableDescription|.TableName==$name and .TableId==$id and .DeletionProtectionEnabled==false'
  aws dynamodb wait table-exists --table-name "$table"
  table_identity "$table" false | cmp "$work/id-$table" -
done < "$work/tables"
stage='owned console versions'
(cd "$GITHUB_WORKSPACE" && bash scripts/stack-authority.sh)
unchanged
versions | cmp "$work/versions" -
jq -c '.[]' "$work/versions" > "$work/version-lines"
while read -r item; do
  aws s3api delete-object --bucket "$bucket" --expected-bucket-owner "$AWS_ACCOUNT_ID" \
    --key "$(jq -er .Key <<< "$item")" --version-id "$(jq -er .VersionId <<< "$item")"
done < "$work/version-lines"
aws s3api list-object-versions --bucket "$bucket" --expected-bucket-owner "$AWS_ACCOUNT_ID" |
  jq -e '(.Versions//[])==[] and (.DeleteMarkers//[])==[]'
stage='locked removal or retained backend verification'
apply_checked
jq -e 'length==0' "$work/after.objects"
aws kms describe-key --key-id "$key" | jq -e '.KeyMetadata|.KeyState=="PendingDeletion" and .DeletionDate!=null'
aws dynamodb list-tables | jq -e --slurpfile old "$objects" '.TableNames as $names |
  all($old[0][]|select(.type=="aws_dynamodb_table"); .values.name as $t|($names|index($t))==null)'
aws s3api list-buckets | jq -e --arg bucket "$bucket" 'all(.Buckets[];.Name!=$bucket)'
echo 'TEARDOWN applied; backend retained. KMS deletion pending. Verify residual services and provider retention privately; erasure not established.' >> "$GITHUB_STEP_SUMMARY"
