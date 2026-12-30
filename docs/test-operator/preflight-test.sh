#!/usr/bin/env bash
# Operator only. Read-only inventory, not a deployment step or authorization.
# Does not fetch state bodies, credentials, secret values or OIDC tokens.
set +x
set -euo pipefail
export AWS_PAGER="" AWS_CLI_AUTO_PROMPT=off AWS_IGNORE_CONFIGURED_ENDPOINT_URLS=true
account=650251690024
bucket=acq-sim-tfstate-650251690024-us-east-1-an
issuer=token.actions.githubusercontent.com
region=us-east-2
command -v jq >/dev/null && command -v aws >/dev/null || { echo 'NEED aws-cli-v2 + jq'; exit 1; }
aws --version 2>&1 | grep -q '^aws-cli/2\.' || { echo 'NEED aws-cli-v2'; exit 1; }
call() {
  aws --profile Demos2024 --region "$region" --no-cli-pager --output json "$@"
}
# No raw errors in the report. Absence is never inferred from AccessDenied.
read_json() {
  local response
  if response=$(call "$@" 2>&1); then
    if [[ -z $response ]]; then echo '{}'; else printf '%s\n' "$response"; fi
    return
  fi
  case "$response" in
    *'An error occurred (NoSuchEntity) when calling the GetRole operation:'*|\
    *'An error occurred (NoSuchEntity) when calling the GetOpenIDConnectProvider operation:'*|\
    *'An error occurred (NoSuchLifecycleConfiguration) when calling the GetBucketLifecycleConfiguration operation:'*|\
    *'An error occurred (NoSuchBucketPolicy) when calling the GetBucketPolicy operation:'*) echo '{"missing":true}' ;;
    *) echo '{"unknown":true}' ;;
  esac
}
report() {
  local label=$1 filter=$2 result
  shift 2
  result=$(read_json "$@" | jq -cer "if .unknown then \"UNKNOWN\" elif .missing then \"ABSENT\" else ($filter) end" 2>/dev/null) || result=UNKNOWN
  printf '%s=%s\n' "$label" "$result"
}
if ! call sts get-caller-identity 2>/dev/null | jq -e --arg a "$account" '
  .Account==$a and (.Arn|startswith("arn:aws:") and (contains(":assumed-role/github-oidc")|not))' >/dev/null 2>&1; then
  echo 'STOP: check Demos2024 login, account and independent operator identity'; exit 1
fi
echo account=EXPECTED
report zone '.HostedZone | if .Name=="test.acq-sim.cloudio.click." and .Config.PrivateZone==false then "PUBLIC_EXPECTED" else "CHECK" end' route53 get-hosted-zone --id Z04859459S1V8RXNLR90
report gateway 'if (.cloudwatchRoleArn//"")=="" then "UNSET" elif (.cloudwatchRoleArn|startswith("arn:aws:iam::650251690024:role/")) then "SET" else "CHECK" end' apigateway get-account
report oidc 'if (.ClientIDList|index("sts.amazonaws.com"))!=null then "AUDIENCE_PRESENT" else "CHECK" end' iam get-open-id-connect-provider --open-id-connect-provider-arn "arn:aws:iam::$account:oidc-provider/$issuer"
role=github-oidc
report shared.role 'if .Role.Arn=="arn:aws:iam::650251690024:role/github-oidc" then "PRESENT" else "CHECK_PATH" end' iam get-role --role-name "$role"
report shared.trust '[
  .Role.AssumeRolePolicyDocument.Statement[]|select(.Effect=="Allow")|
  select(.Principal.Federated=="arn:aws:iam::650251690024:oidc-provider/token.actions.githubusercontent.com" and
    .Action=="sts:AssumeRoleWithWebIdentity" and
    .Condition.StringEquals["token.actions.githubusercontent.com:aud"]=="sts.amazonaws.com" and
    .Condition.StringEquals["token.actions.githubusercontent.com:sub"]=="repo:pazfernando@819418/acquiring-simulator@1464183820:environment:test")
  ]|if length==1 then "TEST_MATCH" else "REVIEW" end' iam get-role --role-name "$role"
report shared.managed_policies '.AttachedPolicies|arrays|{count:length,broad:any(.[];.PolicyName=="PowerUserAccess" or .PolicyName=="AdministratorAccess")}' iam list-attached-role-policies --role-name "$role"
report shared.inline_policies '.PolicyNames|arrays|length' iam list-role-policies --role-name "$role"
for region in us-east-2 us-east-1; do
  report "$region.tagged_test_resources" '.ResourceTagMappingList|arrays|length' resourcegroupstaggingapi get-resources --tag-filters Key=environment,Values=test Key=app,Values=acquiring-simulator
done
region=us-east-1
s3=(--bucket "$bucket" --expected-bucket-owner "$account")
report backend.region 'if .LocationConstraint==null then "us-east-1" else "CHECK" end' s3api get-bucket-location "${s3[@]}"
report backend.versioning 'if .Status=="Enabled" then "ENABLED" else "CHECK" end' s3api get-bucket-versioning "${s3[@]}"
report backend.sse 'if [.ServerSideEncryptionConfiguration.Rules[].ApplyServerSideEncryptionByDefault.SSEAlgorithm]==["AES256"] then "AES256" else "CHECK" end' s3api get-bucket-encryption "${s3[@]}"
report backend.private '.PublicAccessBlockConfiguration|if .BlockPublicAcls and .BlockPublicPolicy and .IgnorePublicAcls and .RestrictPublicBuckets then "BLOCKED" else "CHECK" end' s3api get-public-access-block "${s3[@]}"
report backend.owner 'if [.OwnershipControls.Rules[].ObjectOwnership]==["BucketOwnerEnforced"] then "ENFORCED" else "CHECK" end' s3api get-bucket-ownership-controls "${s3[@]}"
report backend.lifecycle '.Rules|arrays|length' s3api get-bucket-lifecycle-configuration "${s3[@]}"
report backend.principal_filter '[.Policy|fromjson|.Statement[]|select(.Sid=="DenyPrincipalsOutsideTheApprovedSet")|.Condition.StringNotEquals["aws:PrincipalArn"]]|if length==1 and (.[0]|type)=="array" then .[0]|{shared:(index("arn:aws:iam::650251690024:role/github-oidc")!=null)} else "REVIEW" end' s3api get-bucket-policy "${s3[@]}"
for group in legacy foundation application; do
  key="env/test/terraform.tfstate-$group"
  if [[ $group == legacy ]]; then key=env/test/terraform.tfstate; fi
  summary=$(read_json s3api list-object-versions "${s3[@]}" --prefix "$key" --no-paginate |
    jq -ce --arg k "$key" '
      if .unknown or .IsTruncated!=false or .NextKeyMarker!=null or .NextVersionIdMarker!=null then "UNKNOWN"
      else [(.Versions//[])[]|select(.Key==$k)] as $v |
        {versions:($v|length),current:any($v[];.IsLatest),markers:([(.DeleteMarkers//[])[]|select(.Key==$k)]|length),
         locked:any((.Versions//[])[];.Key==($k+".tflock") and .IsLatest)} end' 2>/dev/null) || summary=UNKNOWN
  printf '%s.state=%s\n' "$group" "$summary"
  if [[ $summary == *'"current":true'* ]]; then
    report "$group.head" 'if .ServerSideEncryption=="AES256" and .ContentLength>0 and (.VersionId//"null")!="null" then "VERSIONED_AES256" else "CHECK" end' s3api head-object "${s3[@]}" --key "$key"
  fi
done
echo 'Inventory only. UNKNOWN, a lock or prior state requires private review; no permission to deploy.'
