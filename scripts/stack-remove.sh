#!/usr/bin/env bash
set -Eeuo pipefail
umask 077
exec 3>&2 >/dev/null 2>&1
stage='target admission'
trap 'echo "::error::TEARDOWN stopped: $stage. Reconcile possible writes, pending effects, locks and surviving protections privately." >&3; exit 1' ERR TERM INT
work="$RUNNER_TEMP/direct-bundle"
[[ $OPERATION == TEARDOWN && -d $work && ! -L $work ]]
bash scripts/stack-authority.sh
source scripts/stack-checks.sh
export TF_DATA_DIR="$work/data"
export TF_VAR_environment="$TARGET" TF_VAR_base_domain="$BASE_DOMAIN"
export TF_VAR_aws_region="$AWS_REGION" TF_VAR_aws_account_id="$AWS_ACCOUNT_ID" TF_VAR_aws_role_arn="$AWS_ROLE_ARN"
export TF_VAR_state_bucket_arn="arn:aws:s3:::$TF_STATE_BUCKET" TF_VAR_state_key="$TF_STATE_KEY" TF_VAR_dns_zone_id="$DNS_ZONE_ID"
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
[[ $(grep -hEc '^[ ]*prevent_destroy += true$' main.tf certificate.tf iam.tf | paste -sd,) == 2,3,1 ]]
sed -i '/^[ ]*prevent_destroy += true$/d' main.tf certificate.tf iam.tf

stage='matching protected CI bundle'
# Planning inputs only. A successful INSTALL is neither required nor inferred.
api="repos/$GITHUB_REPOSITORY/actions"
run=$(gh api "$api/workflows/ci.yml/runs?branch=main&event=push&head_sha=$GITHUB_SHA" |
  jq -er 'select(.total_count==1 and (.workflow_runs|length)==1)|.workflow_runs[0]|
    select(.path==".github/workflows/ci.yml" and .event=="push" and .head_branch=="main" and
      .head_sha==env.GITHUB_SHA and .repository.id==1464183820 and .head_repository.id==1464183820 and
      .status=="completed" and .conclusion=="success")|.id|numbers|select(.>0 and .==floor)')
name="bundle-$GITHUB_SHA-$run"
gh api "$api/runs/$run/artifacts?name=$name" |
  jq -e --arg name "$name" --argjson run "$run" '
    select(.total_count==1 and (.artifacts|length)==1)|.artifacts[0]|
    select(.name==$name and .expired==false and (.expires_at|fromdate)>now and
      (.size_in_bytes>0 and .size_in_bytes<=536870912) and
      (.workflow_run|.id==$run and .head_sha==env.GITHUB_SHA and .head_branch=="main" and
        .repository_id==1464183820 and .head_repository_id==1464183820))' > "$work/item"
id=$(jq -er '.id|numbers|select(.>0 and .==floor)' "$work/item")
(
  cd "$work"
  ulimit -f 524288
  gh api "$api/artifacts/$id/zip" > release.zip
  jq -e --arg digest "sha256:$(hash release.zip)" --argjson size "$(stat -c %s release.zip)" \
    '.digest==$digest and .size_in_bytes==$size' item
  producer=$(gh api --paginate --slurp "$api/runs/$run/jobs?filter=all&per_page=100" |
    jq -er --argjson run "$run" --slurpfile item item '
      def green: .status=="completed" and .conclusion=="success";
      ($item[0].created_at|fromdate) as $time |
      [.[].jobs[]|select(.run_id==$run and .head_sha==env.GITHUB_SHA and green and
        .name=="Build release artifact (main only)" and
        any(.steps[]; .name=="Store complete release bundle" and green and
          (.started_at|fromdate)<=$time and (.completed_at|fromdate)>=$time) and
        any(.steps[]; .name=="Verify stored release bundle" and green))] |
      select(length==1)|.[0].run_attempt|numbers|select(.>0 and .==floor)')
  mkdir bundle bundle/{console,lambda}
  for file in release-manifest.json console/{artifact-manifest.json,console.zip} lambda/{artifact-manifest.json,lambda.zip}; do
    unzip -p release.zip "$file" > "bundle/$file"
    test -s "bundle/$file"
  done
  jq -es --arg run "$run" --arg producer "$producer" 'length==1 and (.[0]|
    .workflow_run_id==$run and .workflow_run_attempt==$producer and
    .source_commit==env.GITHUB_SHA and .source_ref=="refs/heads/main" and
    .repository==env.GITHUB_REPOSITORY and .workflow_ref==env.GITHUB_REPOSITORY+"/.github/workflows/ci.yml@refs/heads/main")' \
    bundle/release-manifest.json
)
manifest=$(hash "$work/bundle/release-manifest.json")
export TF_VAR_candidate="$run:$id:$manifest"
ln -sT "$work/bundle" ../../bundle
ln -sT "$work/console-ui" ../../console-assets

check_backend() {
  verify_target
  state_api get-public-access-block | jq -e '.PublicAccessBlockConfiguration |
    all(.BlockPublicAcls,.IgnorePublicAcls,.BlockPublicPolicy,.RestrictPublicBuckets; .==true)'
  state_api head-object --key "$TF_STATE_KEY" | jq -e '
    (.ContentLength|type=="number" and .>0) and .DeleteMarker!=true and
    (.ServerSideEncryption|IN("AES256","aws:kms"))'
}
stage='target or existing backend'
check_backend
terraform init -input=false -lockfile=readonly -backend-config="bucket=$TF_STATE_BUCKET" \
  -backend-config="key=$TF_STATE_KEY" -backend-config="region=$TF_STATE_REGION" \
  -backend-config=use_lockfile=true -backend-config=encrypt=true -backend-config="allowed_account_ids=[\"$AWS_ACCOUNT_ID\"]"

stage='locked destroy plan'
rc=0
terraform plan -destroy -refresh=true -input=false -json -lock=true -lock-timeout=60s -detailed-exitcode \
  -out="$work/review.tfplan" > "$work/plan.ui" || rc=$?
case $rc in
  0) echo 'No changes in selected state. This does not establish erasure.' >> "$GITHUB_STEP_SUMMARY"; exit 0 ;;
  2) seal ;;
  *) echo "::error::Terraform destroy plan failed (exit $rc)." >&3; exit 1 ;;
esac
stage='final authorization and target verification'
(cd "$GITHUB_WORKSPACE" && bash scripts/stack-authority.sh)
check_backend
stage='locked destroy apply; changes may be partial'
echo 'Protected tables or object versions may remain. Key deletion may be pending. No erasure guarantee.' >> "$GITHUB_STEP_SUMMARY"
apply_once
