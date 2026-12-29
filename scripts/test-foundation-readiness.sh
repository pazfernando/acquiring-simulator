#!/usr/bin/env bash
# Exercise the real preflight. Only the network clients are doubles.
set -euo pipefail
umask 077
export TARGET=test OPERATION=INSTALL AWS_REGION=us-east-2 AWS_ACCOUNT_ID=650251690024
export DNS_ZONE_ID=Z04859459S1V8RXNLR90 BASE_DOMAIN=test.acq-sim.cloudio.click
export TF_VAR_foundation_sha256=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
source scripts/stack-checks.sh
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
export work bucket prefix
export kc=acq-sim-test-keycloak
export ecs_arn="arn:aws:ecs:$AWS_REGION:$AWS_ACCOUNT_ID"
export task_def="$ecs_arn:task-definition/$kc:1"
export task_arn="$ecs_arn:task/$kc/mock"
export image_sha
image_sha=$(jq -er .keycloak.linux_amd64 infra/terraform/test-diagnostic/supply.json)
export oidc="https://auth.$BASE_DOMAIN/realms/acq-test"
export stream="arn:aws:dynamodb:$AWS_REGION:$AWS_ACCOUNT_ID:table/acq-sim-test-events/stream/fixture"
jq -n '
  (["journal","events","issuer_truth","registry","connections","assertion_replay"] |
    map({key:.,value:(env.prefix+gsub("_";"-"))})|from_entries) as $tables |
  {version:1,digest:env.TF_VAR_foundation_sha256,region:env.AWS_REGION,account:env.AWS_ACCOUNT_ID,
   zone:env.DNS_ZONE_ID,issuer:env.oidc,bucket:env.bucket,
   certificate:"arn:aws:acm:us-east-2:650251690024:certificate/regional",
   viewer:"arn:aws:acm:us-east-1:650251690024:certificate/viewer",
   guardrail:"arn:aws:iam::650251690024:policy/acq-sim-test-runtime-guardrail",
   task:env.task_def,ready:"ok",distribution:"cf",
   data:{table_names:$tables,event_stream_arn:env.stream,
         table_arns:($tables|map_values("arn:aws:dynamodb:us-east-2:650251690024:table/"+.))}}' > "$work/valid"
aws() {
  case "$1 $2" in
    'apigateway get-account')
      [[ $4 == us-east-2 ]]
      jq -n '{cloudwatchRoleArn:(if env.bad=="logging" then null else "arn:aws:iam::650251690024:role/demo-logs" end)}' ;;
    'ssm get-parameter')
      case "$4" in
        /acq-sim/test/foundation/v1)
          [[ $bad != missing ]] || return 1
          jq 'if env.bad=="policy" then .guardrail+="other" elif env.bad=="digest" then .digest="bad" else . end |
            {Parameter:{Type:"String",Value:tojson}}' "$work/valid" ;;
        /acq-sim/test/foundation/origin)
          [[ $5 == --with-decryption ]]
          jq -n '{Parameter:{Type:"SecureString", Value:((if env.bad=="rotation" then "z" else "x" end)*48)}}' ;;
        *) return 90 ;;
      esac ;;
    'acm describe-certificate')
      jq -n --arg arn "$4" '{Certificate:{CertificateArn:$arn,Status:(if env.bad=="cert" then "EXPIRED" else "ISSUED" end),
        DomainName:("*."+env.BASE_DOMAIN),KeyAlgorithm:"RSA_2048"}}' ;;
    'dynamodb describe-table')
      jq -n --arg t "$4" '{Table:{TableStatus:"ACTIVE",TableName:$t,StreamSpecification:{StreamEnabled:true},
        LatestStreamArn:(if env.bad=="stream" then "stale" else env.stream end)}}' ;;
    's3api head-bucket') [[ $4 == "$bucket" && $6 == "$AWS_ACCOUNT_ID" ]] ;;
    's3api get-bucket-versioning') echo '{"Status":"Enabled"}' ;;
    's3api get-public-access-block')
      jq -n '{PublicAccessBlockConfiguration:{BlockPublicAcls:true,IgnorePublicAcls:true,BlockPublicPolicy:true,RestrictPublicBuckets:(env.bad!="public")}}' ;;
    's3api get-bucket-encryption') echo '{"ServerSideEncryptionConfiguration":{"Rules":[{"ApplyServerSideEncryptionByDefault":{"SSEAlgorithm":"AES256"}}]}}' ;;
    'cloudfront get-distribution')
      jq -n '{Distribution:{Status:"Deployed",DistributionConfig:{Enabled:true,Aliases:{Items:[("console."+env.BASE_DOMAIN)]}}}}' ;;
    'ecs describe-services')
      jq -n '{failures:[],services:[{clusterArn:(env.ecs_arn+":cluster/"+env.kc),serviceName:env.kc,
        status:"ACTIVE",runningCount:1,desiredCount:1,pendingCount:0,taskDefinition:env.task_def,deployments:[{
        status:"PRIMARY",rolloutState:(if env.bad=="ecs" then "FAILED" else "COMPLETED" end),taskDefinition:env.task_def,runningCount:1}]}]}' ;;
    'ecs list-tasks') jq -n '{taskArns:[env.task_arn]}' ;;
    'ecs describe-tasks')
      jq -n '{failures:[],tasks:[{taskArn:env.task_arn,clusterArn:(env.ecs_arn+":cluster/"+env.kc),group:("service:"+env.kc),
        taskDefinitionArn:env.task_def,lastStatus:"RUNNING",desiredStatus:"RUNNING",containers:[{name:"keycloak",lastStatus:"RUNNING",
        image:("quay.io/keycloak/keycloak@"+env.image_sha),imageDigest:(if env.bad=="image" then "other" else env.image_sha end)}]}]}' ;;
    *) return 91 ;;
  esac
}
curl() {
  case "${!#}" in
    "$oidc/.well-known/openid-configuration")
      jq -nc '{issuer:(if env.bad=="issuer" then "other" else env.oidc end),jwks_uri:(env.oidc+"/protocol/openid-connect/certs")}' ;;
    "$oidc/protocol/openid-connect/certs")
      jq -nc '{keys:[{kid:"k1",kty:"RSA",use:(if env.bad=="sign" then "enc" else "sig" end),
         alg:"RS256",n:("a"*342),e:(if env.bad=="exponent" then "" else "AQAB" end)}]}' ;;
    *) return 92 ;;
  esac
  if [[ $bad == redirect ]]; then printf 302; else printf 200; fi
}
export -f aws curl
check='source scripts/stack-checks.sh; foundation_ready; touch "$work/reached"'
bad=ok bash -euo pipefail -c "$check" >/dev/null
test -f "$work/reached"
rm "$work/reached"
for failure in logging missing policy digest rotation cert stream public ecs image issuer sign exponent redirect; do
  if bad=$failure bash -euo pipefail -c "$check" >"$work/out" 2>"$work/err"; then
    echo "Unexpectedly accepted $failure" >&2
    exit 1
  fi
  [[ ! -e $work/reached ]]
  if grep -Eq 'compile error|command not found|unbound variable|syntax error' "$work/err"; then exit 1; fi
done
echo '15 readiness cases passed (including both API Gateway and Keycloak failures)'
