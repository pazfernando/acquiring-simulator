#!/usr/bin/env bash
set -Eeuo pipefail
umask 077
exec 3>&2 >/dev/null 2>&1
failure='Admission, identity or storage controls failed.'
trap 'echo "::error::TEST Foundation: $failure Reconcile privately before retrying." >&3; exit 1' ERR INT TERM
[[ $OPERATION == FOUNDATION && $DELIVERY_GROUP == foundation && $TARGET == test ]]
work="$RUNNER_TEMP/direct-bundle"
source scripts/stack-checks.sh
bash scripts/stack-authority.sh
export TF_DATA_DIR="$work/data" TF_VAR_environment="$TARGET" TF_VAR_base_domain="$BASE_DOMAIN" TF_VAR_dns_zone_id="$DNS_ZONE_ID"
export TF_VAR_aws_region="$AWS_REGION" TF_VAR_aws_account_id="$AWS_ACCOUNT_ID" TF_VAR_aws_role_arn="$AWS_ROLE_ARN"
export TF_VAR_state_bucket_arn="arn:aws:s3:::$TF_STATE_BUCKET" TF_VAR_state_key="$TF_STATE_KEY"
TF_VAR_foundation_sha256=$(bash scripts/delivery-scope.sh digest)
export TF_VAR_foundation_sha256
verify_target
failure='Regional API Gateway CloudWatch role missing or invalid.'
gateway_logging
cd infra/terraform-stack/envs/foundation
failure='Foundation init, validation or snapshot refused.'
terraform init -input=false -lockfile=readonly -backend-config="bucket=$TF_STATE_BUCKET" \
  -backend-config="key=$TF_STATE_KEY" -backend-config="region=$TF_STATE_REGION" -backend-config=use_lockfile=true \
  -backend-config=encrypt=true -backend-config="allowed_account_ids=[\"$AWS_ACCOUNT_ID\"]"
terraform validate
snapshot before
if jq -e "length==0" "$work/before.objects"; then console_absent; fi
foundation_inputs() {
  git -C "$GITHUB_WORKSPACE" diff --exit-code HEAD -- infra scripts .github
  find -L . ../../modules "$TF_DATA_DIR" ../../../terraform/test-diagnostic/supply.json -type f ! -name '*.log' -print0 |
    LC_ALL=C sort -z | xargs -0 sha256sum
}
foundation_inputs > "$work/input"
failure='Invalid plan or destructive change.'
rc=0
terraform plan -json -input=false -lock=true -lock-timeout=60s -detailed-exitcode -out="$work/review.tfplan" > "$work/plan.ui" || rc=$?
[[ $rc == 0 || $rc == 2 ]]
[[ -s $work/review.tfplan && $(stat -c %s "$work/review.tfplan") -le 536870912 ]]
seal
plan_counts "$rc" < "$work/plan.ui" >> "$GITHUB_STEP_SUMMARY"
owned_plan
printf 'Foundation %s / plan %s\n' "$TF_VAR_foundation_sha256" "$(cut -d" " -f1 "$work/seal")" >> "$GITHUB_STEP_SUMMARY"
failure='Approval, revision, inputs or state changed.'
(cd "$GITHUB_WORKSPACE" && bash scripts/stack-authority.sh)
snapshot current
if jq -e "length==0" "$work/current.objects"; then console_absent; fi
cmp "$work/before.raw" "$work/current.raw"
cmp "$work/before.meta" "$work/current.meta"
foundation_inputs | cmp "$work/input" -
failure='Apply or post-apply verification failed.'
apply_once
snapshot after
jq -e --slurpfile old "$work/before.objects" '
      . as $after | all($old[0][]|select(.address=="random_password.origin_verify");
        .values.result as $secret | any($after[]; .address=="random_password.origin_verify" and
          .values.result==$secret))' "$work/after.objects"
jq -e --slurpfile prior "$work/before.raw" '.lineage==$prior[0].lineage and .serial>=$prior[0].serial' "$work/after.raw"
jq -e --slurpfile plan "$work/plan.json" '
  (map(.address)|sort)==([$plan[0].resource_changes[]?|select(.mode=="managed")|.address]|sort)' "$work/after.objects"
foundation_ready
echo 'TEST Foundation verified. Application was not deployed.' >> "$GITHUB_STEP_SUMMARY"
