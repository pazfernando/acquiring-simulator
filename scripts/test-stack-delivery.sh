#!/usr/bin/env bash
# Run from the repository root. No checkout, home, service sockets or credentials
# are mounted in the test namespace.
set -euo pipefail
if [[ ${1:-} != inside ]]; then
  mounts=()
  for file in scripts/stack-{checks,authority,remove}.sh scripts/{stack-effects.jq,test-stack-delivery.sh}; do
    mounts+=(--ro-bind "$file" "/src/$file")
  done
  while read -r file; do
    if [[ -L $file ]]; then mounts+=(--symlink "$(readlink "$file")" "/fixture/$file")
    else mounts+=(--ro-bind "$file" "/fixture/$file"); fi
  done < <(git ls-files infra/terraform-stack infra/terraform/{modules,envs/stack,test-diagnostic/supply.json} console-ui)
  exec env -i PATH=/usr/bin:/bin HOME=/tmp CHECKPOINT_DISABLE=1 bwrap --unshare-all --new-session --die-with-parent \
    --ro-bind /usr /usr --symlink usr/bin /bin --symlink usr/lib /lib --symlink usr/lib64 /lib64 \
    --ro-bind "$(readlink -f /usr/bin/awk)" /etc/alternatives/awk \
    --ro-bind "$(command -v terraform)" /tf --ro-bind "$(command -v actionlint)" /lint \
    --ro-bind .github/workflows /src/workflows "${mounts[@]}" --proc /proc --dev /dev --tmpfs /tmp \
    --chdir /tmp bash /src/scripts/test-stack-delivery.sh inside
fi
umask 077
[[ $(awk -F: 'NR>2 {print $1}' /proc/net/dev | xargs) == lo ]]
[[ -z $(find /tmp /src /fixture -type s -print -quit) && $(wc -l < /proc/net/unix) == 1 ]]
/lint /src/workflows/*.yml
for file in /src/scripts/*.sh; do bash -n "$file"; done
for file in /src/workflows/{teardown,terraform}.yml; do
  awk '/^        run: \|$/ {n++; active=1; next} NF && !/^          / {active=0}
       active {print substr($0,11) > ("step-" n)}' "$file"
  for step in step-*; do bash -n "$step"; done
  rm step-*
done
grep -q 'group: acquiring-simulator-test-delivery' /src/workflows/deploy-product.yml
grep -q 'group: acquiring-simulator-prod-delivery' /src/workflows/release-promotion.yml
grep -Fq "inputs.target == 'prod' && 'prod' || 'test' }}-delivery" /src/workflows/teardown.yml
for f in deploy-product release-promotion teardown; do grep -q 'cancel-in-progress: false' "/src/workflows/$f.yml"; done
echo 'isolated syntax, actionlint and writer groups passed'
reject() { if "$@" > rejected 2>&1; then echo "unexpected success: $1"; exit 1; fi; }
mkdir native
(
  cd native
  /tf version -json | jq -e '.terraform_version=="1.17.2"' >/dev/null
  echo 'resource "terraform_data" "probe" { input = "local" }' > main.tf
  /tf init -input=false > log
  /tf plan -lock=true -out=one > log
  /tf show -json one | jq -e '.complete and .resource_changes[0].change.after_unknown.id' >/dev/null
  sha256sum one > digest
  /tf apply -lock=true -input=false one > log
  sha256sum -c digest >/dev/null
  reject /tf apply -input=false one
  /tf plan -out=noop > log
  /tf apply -lock=true -input=false noop > log
  /tf plan -destroy -out=remove > log
  /tf apply -lock=true -input=false remove > log
)
echo 'provider-free saved create, stale rejection, no-op and removal passed'
export TARGET=test OPERATION=INSTALL AWS_REGION=us-east-2 AWS_ACCOUNT_ID=650251690024
export TF_STATE_KEY=env/test/terraform.tfstate TF_STATE_REGION=us-east-1 TF_STATE_BUCKET=acq-sim-tfstate-650251690024-us-east-1-an
export AWS_ROLE_ARN=arn:aws:iam::650251690024:role/github-oidc DNS_ZONE_ID=Z04859459S1V8RXNLR90 BASE_DOMAIN=test.acq-sim.cloudio.click
export TF_VAR_candidate="1:2:$(printf '%064d' 1)"
export GITHUB_WORKSPACE=/tmp RUNNER_TEMP=/tmp GITHUB_STEP_SUMMARY=/tmp/summary
work=/tmp/direct-bundle
mkdir -p "$work/bundle/lambda"
ln -s /src/scripts scripts
source scripts/stack-checks.sh
(
  awk "/^stage='reviewed private root'/{p=1} /^stage='backend and live generation'/{p=0} p" scripts/stack-remove.sh > export-root
  test -s export-root
  git() {
    [[ $1 == archive && $2 == HEAD ]]
    shift 2
    tar -C /fixture --exclude="${MISSING:-none}" -cf - "$@"
  }
  export -f git
  mkdir missing complete
  work=/tmp/missing MISSING=infra/terraform/modules/data/main.tf reject bash -euo pipefail export-root
  work=/tmp/complete bash -euo pipefail export-root >/dev/null
  [[ $(find /tmp/complete/infra/terraform-stack -type l | wc -l) == 23 ]]
)
echo '{"sha256_b64":"zip"}' > "$work/bundle/lambda/artifact-manifest.json"
# Independent target values from envs/stack/lambda.tf, api and ws.
jq -n --arg p "$prefix" '
  ("arn:aws:iam::"+env.AWS_ACCOUNT_ID+":role/"+$p) as $role |
  ("arn:aws:lambda:"+env.AWS_REGION+":"+env.AWS_ACCOUNT_ID+":function:"+$p) as $fn |
  ("arn:aws:kms:"+env.AWS_REGION+":"+env.AWS_ACCOUNT_ID+":key/local") as $key |
  {TEST_ACCOUNT:env.AWS_ACCOUNT_ID} as $common |
  {JOURNAL_TABLE:($p+"journal"),REGISTRY_TABLE:($p+"registry"),EVENT_TABLE:($p+"events")} as $tables |
  {DEMO_SUBJECT:"acq-test-console-demo",OIDC_ISSUER_URL:("https://auth."+env.BASE_DOMAIN+"/realms/acq-test")} as $demo |
  ($demo+{WS_API_AUDIENCE:"acq-test-observation",OAUTH_AUDIENCE_CONSOLE:"acq-test-console"}) as $client |
  ($common+$demo+$tables+{ACL_SUBJECT:($role+"acl"),CONSOLE_SUBJECT:($role+"console-api")}) as $rest |
  {acl:($rest+{BOUNDARY:($p+"acl"),BOOT_INSTANCE_ID:($p+"acl"),SERVICE_DOMAIN:("acl."+env.BASE_DOMAIN),SERVICE_API_ID:"acl",
      VERSION_READER:("arn:aws:sts::"+env.AWS_ACCOUNT_ID+":assumed-role/github-oidc/terraform-test-plan"),
      TEST_ACL_FQDN:("processor."+env.BASE_DOMAIN),ENABLE_LIVE_TRACE:"true"}),
   processor:($rest+{BOUNDARY:($p+"processor"),BOOT_INSTANCE_ID:($p+"processor"),SERVICE_DOMAIN:("processor."+env.BASE_DOMAIN),
      SERVICE_API_ID:"processor",MASTERCARD_FUNCTION:($fn+"network:test"),ISSUER_KEY_ARN:$key}),
   network:($common+{ISSUER_FUNCTION:($fn+"issuer:test")}),
   issuer:($common+{ISSUER_TRUTH_TABLE:($p+"issuer-truth"),ISSUER_KEY_ARN:$key}),
   "console-api":($client+$tables+{TEST_ACL_ENABLED:"true",TEST_ACL_FQDN:("acl."+env.BASE_DOMAIN),
       REGISTRY_CACHE_TTL_SECONDS:"30",HISTORY_TTL_DAYS:"7",EDGE_ORIGIN_VERIFY:"local"}),
   "ws-authorizer":($client+{ALLOWED_ORIGIN:("https://console."+env.BASE_DOMAIN),SUBPROTOCOL_NAME:"bearer"}),
   "ws-notifier":($demo+{CONNECTIONS_TABLE:($p+"connections"),WS_MANAGEMENT_ENDPOINT:("https://ws."+env.BASE_DOMAIN),
       CONNECTIONS_TTL_ATTRIBUTE:"expiresAt",SUBPROTOCOL_NAME:"bearer",EVENT_TABLE:($p+"events"),
       EVENT_STREAM_ARN:("arn:aws:dynamodb:"+env.AWS_REGION+":"+env.AWS_ACCOUNT_ID+":table/"+$p+"events/stream/now")})}' > links
export LINKS="$(cat links)"
export ASSETS
ASSETS=$(find /fixture/console-ui -type f ! -name index.html -printf '%P\n' | jq -Rsc 'split("\n")[:-1]')
declare -rx FIXTURE_ISSUER_SPEC=ECC_NIST_EDWARDS25519
jq -n --arg prefix "$prefix" --arg bucket "$bucket" '
  def make($t;$n;$v): {address:($t+"."+$n),type:$t,mode:"managed",provider_name:"registry.terraform.io/hashicorp/aws",
    change:{actions:["create"],before:null,after:($v+{id:$n}),after_unknown:{arn:true}}};
  {complete:true,errored:false,format_version:"1.2",terraform_version:"1.17.2",
   variables:({environment:env.TARGET,state_key:env.TF_STATE_KEY,aws_account_id:env.AWS_ACCOUNT_ID,
     aws_region:env.AWS_REGION,aws_role_arn:env.AWS_ROLE_ARN,base_domain:env.BASE_DOMAIN,dns_zone_id:env.DNS_ZONE_ID,
     candidate:env.TF_VAR_candidate,state_bucket_arn:("arn:aws:s3:::"+env.TF_STATE_BUCKET)}|map_values({value:.})),
   resource_changes:[({acl:"TestAcl",processor:"TestProcessor",network:"TestNetwork",issuer:"TestIssuer",
     "console-api":"Console","ws-notifier":"WsNotifier","ws-authorizer":"WsConnectAuthorizer"}|to_entries[]|
     .key as $n | ($n|contains("-")|not) as $pub |
     (make("aws_lambda_function";$n;{function_name:($prefix+$n),code_sha256:"zip",arn:("arn:aws:lambda:"+env.AWS_REGION+":"+env.AWS_ACCOUNT_ID+":function:"+$prefix+$n),
     role:("arn:aws:iam::"+env.AWS_ACCOUNT_ID+":role/"+$prefix+$n),handler:("com.acquiring.simulator.adapter.aws."+.value+"Handler::handleRequest"),
     runtime:"java25",publish:$pub,version:"1",last_modified:"then",architectures:["arm64"],environment:[{variables:{ENVIRONMENT:"test"}}],
     timeout:(if $pub then 40 elif $n=="ws-authorizer" then 10 else 15 end),memory_size:(if $n|startswith("ws-") then 512 else 1024 end)}) |
     .address=(if $pub then "aws_lambda_function.backend["+($n|tojson)+"]" elif $n=="console-api" then "module.api.aws_lambda_function.console"
       else "module.ws.aws_lambda_function."+($n|ltrimstr("ws-")) end)),
     make("aws_iam_role";$n;{name:($prefix+$n)}),
     (if $pub then make("aws_lambda_alias";"backend";{function_name:($prefix+$n),name:"test",function_version:"1"})|
       .address+=("["+($n|tojson)+"]") else empty end)),
     (make("aws_cloudfront_distribution";"console";{aliases:["console."+env.BASE_DOMAIN],enabled:true})|
       .address="module.console."+.address|.change.after_unknown.domain_name=true),
     (["api","ws"][] as $m | make("aws_apigatewayv2_api_mapping";(if $m=="api" then "console" else "ws" end);{domain_name:($m+"."+env.BASE_DOMAIN)})|
       .address="module."+$m+"."+.address),
     (make("aws_lambda_event_source_mapping";"events";{event_source_arn:("arn:aws:dynamodb:"+env.AWS_REGION+":"+env.AWS_ACCOUNT_ID+":table/"+$prefix+"events/stream/now"),
       function_name:("arn:aws:lambda:"+env.AWS_REGION+":"+env.AWS_ACCOUNT_ID+":function:"+$prefix+"ws-notifier")}) |
       .address="module.ws."+.address+"[0]"),
     (["journal","events","issuer-truth","registry","connections","assertion-replay"][]|
       make("aws_dynamodb_table";.;{name:($prefix+.),deletion_protection_enabled:true})),
     (make("random_password";"origin_verify";{result:"local"})|.provider_name="registry.terraform.io/hashicorp/random"),
     (make("aws_s3_object";"console_index";{bucket:$bucket,key:"index.html",server_side_encryption:"AES256"})),
     ((env.ASSETS|fromjson)[] as $k | make("aws_s3_object";"console_asset";{bucket:$bucket,key:$k,server_side_encryption:"AES256"}) |
       .index=$k|.address+=("["+($k|tojson)+"]")),
     (make("aws_s3_object";"config";{bucket:$bucket,key:"config.json"})|.address="module.console."+.address),
     (["acl","processor"][] as $n|make("aws_api_gateway_rest_api";"this";{})|
       .address="module.mtls_"+$n+"."+.address|.change.after.id=$n),
     (["ws","api"][] as $n|make("aws_apigatewayv2_api";(if $n=="api" then "console" else "ws" end);{})|
       .address="module."+$n+"."+.address),
     (make("aws_apigatewayv2_authorizer";"connect";{})|.address="module.ws."+.address|.change.after.id="auth"),
     (def permission($a;$n;$sid;$path):
       make("aws_lambda_permission";"backend";{function_name:($prefix+$n),statement_id:$sid,principal:"apigateway.amazonaws.com",
         action:"lambda:InvokeFunction",qualifier:(if $n=="acl" or $n=="processor" then "test" else null end),
         source_arn:("arn:aws:execute-api:"+env.AWS_REGION+":"+env.AWS_ACCOUNT_ID+":"+$path)})|.address=$a;
       permission("aws_lambda_permission.backend[\"acl\"]";"acl";"AllowBackendInvoke";"acl/v1/POST/console/v1/authorizations"),
       permission("aws_lambda_permission.backend[\"processor\"]";"processor";"AllowBackendInvoke";"processor/v1/POST/internal/sim-iso87a/v1/authorizations"),
       permission("aws_lambda_permission.backend[\"version\"]";"acl";"AllowVersionRead";"acl/v1/GET/version"),
       permission("module.api.aws_lambda_permission.apigw";"console-api";"AllowConsoleApiInvoke";"console/*/*"),
       permission("module.ws.aws_lambda_permission.authorizer";"ws-authorizer";"AllowWsAuthorizerInvoke";"ws/authorizers/auth"),
       (["$connect","$disconnect","ready","subscribe","unsubscribe"][] as $k|
         permission("module.ws.aws_lambda_permission.lifecycle["+($k|tojson)+"]";"ws-notifier";"InvokeWsLifecycle-"+($k|ltrimstr("$"));"ws/ws/"+$k))),
     make("aws_s3_bucket";"console";{bucket:$bucket,force_destroy:false}),
     make("aws_kms_key";"issuer";{key_usage:"SIGN_VERIFY",customer_master_key_spec:env.FIXTURE_ISSUER_SPEC,multi_region:false})],
    output_changes:{}} |
  (.resource_changes[]|select(.type=="aws_apigatewayv2_api_mapping")) |=
    (.change.after+=(if .address|startswith("module.ws.") then {api_id:"ws",stage:"ws"} else {api_id:"console",stage:"$default"} end)) |
  (.resource_changes[]|select(.type=="aws_lambda_function").change.after) |=
    (.environment[0].variables+=((env.LINKS|fromjson)[.function_name|ltrimstr($prefix)])) |
  (.resource_changes[]|select(.address=="aws_dynamodb_table.events")) |=
    (.address="module.data.aws_dynamodb_table.this[\"events\"]"|.change.after.stream_arn=(env.LINKS|fromjson)["ws-notifier"].EVENT_STREAM_ARN) |
  (.resource_changes[]|select(.address=="aws_kms_key.issuer").change.after.arn)=(env.LINKS|fromjson).issuer.ISSUER_KEY_ARN |
  def cfg: map((.address|sub("\\[.*$";"")|split(".")|last) as $n |
    {mode,type,name:$n,expressions:{role:{references:["each.value.role"]},
      function_name:{references:[(if .type=="aws_lambda_alias" then "each.value.function_name" else "aws_lambda_function.notifier.arn" end)]},
      function_version:{references:["each.value.version"]},event_source_arn:{references:["var.test_live.event_stream"]},
      api_id:{references:["aws_apigatewayv2_api."+$n+".id"]},domain_name:{references:["aws_apigatewayv2_domain_name."+$n+".id"]}}})|unique_by(.type,.name);
  .configuration.root_module.resources=([.resource_changes[]|select(.address|startswith("module.")|not)]|cfg) |
  reduce ["ws","api","console"][] as $m (.;.configuration.root_module.module_calls[$m].module.resources=
    ([.resource_changes[]|select(.address|startswith("module."+$m+"."))]|cfg)) |
  reduce ["data","mtls_acl","mtls_processor"][] as $m (.;.configuration.root_module.module_calls[$m].module.resources=
    ([.resource_changes[]|select(.address|startswith("module."+$m+"."))]|cfg)) |
  .planned_values.root_module.resources=[.resource_changes[]|{address,type,provider_name,mode}]' > create
jq '.resource_changes[] .change |= (.before=.after|.actions=["no-op"]|.after_unknown={})' create > noop
jq '.resource_changes[0].change|=(.actions=["update"]|.before.code_sha256="prior")' noop > update
jq '.resource_changes[].change|=(.actions=["delete"]|.after=null)' noop > destroy
echo '{}' > "$work/before.json"
cp create "$work/plan.json"
echo private > "$work/review.tfplan"
seal
check() { (set -eo pipefail; inspect) >/dev/null; }
check
(
  export work CANDIDATE_SHA=local CI_RUN_ID=1 GITHUB_REPOSITORY=local PRODUCER_ATTEMPT=1 ARTIFACT_ID=2
  export MANIFEST_SHA256=local ARCHIVE_SHA256=local
  awk '/^          failure=.Plan file is missing/{p=1} p{print substr($0,11)} /^          inspect$/{exit}' \
    /src/workflows/terraform.yml > inspection
  grep -qx inspect inspection
  terraform() { [[ $* == "show -json $work/review.tfplan" ]] && cat "$SHOW"; }
  fail() { exit "$1"; }
  export -f terraform fail
  entry='source scripts/stack-checks.sh; source inspection'
  SHOW=create rc=2 bash -euo pipefail -c "$entry" >/dev/null
  for expr in \
    '(.resource_changes[]|select(.address=="aws_lambda_function.backend[\"network\"]").change.after.environment[0].variables.ISSUER_FUNCTION)|=sub("test-issuer:test";"prod-issuer:prod")' \
    '(.resource_changes[]|select(.address=="aws_lambda_function.backend[\"processor\"]").change.after.environment[0].variables.MASTERCARD_FUNCTION)="other"' \
    '(.resource_changes[]|select(.address=="module.api.aws_lambda_function.console").change.after.environment[0].variables.TEST_ACL_FQDN)="other"' \
    '(.resource_changes[]|select(.address=="aws_lambda_permission.backend[\"version\"]").change.after.source_arn)|=sub(":acl/";":processor/")' \
    '(.resource_changes[]|select(.address=="aws_lambda_permission.backend[\"acl\"]").change.after.source_arn)|=sub("us-east-2";"us-east-1")' \
    '(.resource_changes[]|select(.address=="aws_s3_object.console_index").change.after.key)="other"'; do
    jq "$expr" create > redirected
    SHOW=redirected rc=2 reject bash -euo pipefail -c "$entry"
  done
  jq '(.resource_changes[]|select(.address=="aws_lambda_permission.backend[\"version\"]").change)|=
      (del(.after.source_arn)|.after_unknown.source_arn=true) |
    (.configuration.root_module.resources[]|select(.type=="aws_lambda_permission"))|=
      (.expressions.source_arn.references=["each.value.source","each.value"]|
       .for_each_expression.references=["module.mtls_acl.execution_arn","module.mtls_processor.execution_arn"])' create > computed
  SHOW=computed rc=2 bash -euo pipefail -c "$entry" >/dev/null
  jq '(.resource_changes[]|select(.address=="aws_lambda_function.backend[\"processor\"]").change)|=
      (del(.after.environment[0].variables.SERVICE_API_ID)|.after_unknown.environment=[{variables:{SERVICE_API_ID:true}}]) |
      (.resource_changes[]|select(.address=="module.mtls_processor.aws_api_gateway_rest_api.this").change)|=
      (del(.after.id)|.after_unknown.id=true) |
      (.resource_changes[]|select(.address=="aws_lambda_permission.backend[\"processor\"]").change)|=
      (del(.after.source_arn)|.after_unknown.source_arn=true) |
      (.configuration.root_module.resources[]|select(.type=="aws_lambda_permission"))|=
      (.expressions.source_arn.references=["each.value.source"]|
       .for_each_expression.references=["module.mtls_acl.execution_arn","module.mtls_processor.execution_arn"]) |
      (.configuration.root_module.resources[]|select(.name=="backend" and .type=="aws_lambda_function"))|=
      (.expressions.environment=[{variables:{references:["each.value.env","each.value"]}}]|.for_each_expression.references=["local.backends"])' create > env-computed
  SHOW=env-computed rc=2 bash -euo pipefail -c "$entry" >/dev/null
  (
    # Use the actual private step's fd routing, fail function and inherited ERR trap.
    awk '/^          exec 3>&2 >\/dev\/null 2>&1$/{p=1}
         p{print substr($0,11)}
         p && /^          }$/{p=0; found=1}
         found && /^          trap .*failure.* ERR$/{print substr($0,11);exit}' \
      /src/workflows/terraform.yml > private-step
    grep -q '^trap .*failure.* ERR$' private-step
    entry="source private-step; $entry; touch crossed"
    export rc=2 SHOW=probe GITHUB_STEP_SUMMARY=/tmp/probe-summary
    probe() {
      local expected=$1 label=$2 expr=$3 status=0
      jq 'def processor: .resource_changes[]|select(.change.after_unknown.environment)|.change;
          def backend: .configuration.root_module.resources[]|select(.type=="aws_lambda_function");
          .private="CANARY" | '"$expr" env-computed > probe
      : > "$GITHUB_STEP_SUMMARY"
      rm -f crossed
      bash -Eeu -o pipefail -c "$entry" > annotation 2>&1 || status=$?
      [[ $status == "$expected" ]]
      if (( status )); then
        [[ ! -e crossed ]]
        printf '::error::TEST INSTALL: %s\n' "$label" | cmp -s - annotation
      else
        [[ -f crossed ]]
        [[ ! -s annotation ]]
      fi
      if grep -q CANARY "$GITHUB_STEP_SUMMARY"; then exit 1; fi
    }
    probe 0 '' .
    # A computed destination needs evidence on the exact upstream field.
    for key in SERVICE_API_ID ISSUER_KEY_ARN EVENT_STREAM_ARN EDGE_ORIGIN_VERIFY; do
      setup=.
      case $key in
        SERVICE_API_ID) origin=module.mtls_processor.aws_api_gateway_rest_api.this; field=id ;;
        ISSUER_KEY_ARN) origin=aws_kms_key.issuer; field=arn ;;
        EVENT_STREAM_ARN)
          origin='module.data.aws_dynamodb_table.this["events"]'; field=stream_arn
          setup='(.resource_changes[]|select(.type=="aws_lambda_event_source_mapping").change) |=
            (del(.after.event_source_arn)|.after_unknown.event_source_arn=true) |
            (.configuration.root_module.module_calls.ws.module.resources[]|select(.name=="notifier" and .type=="aws_lambda_function")).expressions.environment=
              [{variables:{references:["var.test_live.event_stream"]}}]' ;;
        EDGE_ORIGIN_VERIFY)
          origin=random_password.origin_verify; field=result
          setup='(.configuration.root_module.module_calls.api.module.resources[]|select(.type=="aws_lambda_function")).expressions.environment=
            [{variables:{references:["var.edge_origin_verify"]}}]' ;;
      esac
      if [[ $key != SERVICE_API_ID ]]; then
        setup+=" | (.resource_changes[]|select(.type==\"aws_lambda_function\" and .change.after.environment[0].variables.$key!=null).change) |=
          (del(.after.environment[0].variables.$key)|.after_unknown.environment[0].variables.$key=true)"
      fi
      setup="def origin: .resource_changes[]|select(.address==$(jq -n --arg a "$origin" '$a'))|.change;
        $setup | del(origin.after.$field) | origin.after_unknown.$field=true"
      probe 0 '' "$setup"
      for mutation in "del(origin.after_unknown.$field)" \
        "origin.after_unknown.$field=false | origin.after.$field=null" \
        "origin.after.$field=\"CANARY\""; do
        probe 1 'Plan effects rejected by policy.' "$setup | $mutation"
      done
    done
    echo 'computed Lambda source evidence passed'
    # Both REST subjects and the ACL function role use mtls_acl.backend_role.
    acl_setup='def acl_role: .resource_changes[]|select(.address=="module.mtls_acl.aws_iam_role.backend")|.change;
      (.resource_changes[],.planned_values.root_module.resources[] | select(.address=="aws_iam_role.acl")).address=
        "module.mtls_acl.aws_iam_role.backend" |
      .configuration.root_module |=
        (.module_calls.mtls_acl.module.resources+=[.resources[]|select(.type=="aws_iam_role" and .name=="acl")|.name="backend"] |
         del(.resources[]|select(.type=="aws_iam_role" and .name=="acl"))) |
      (.resource_changes[]|select(.type=="aws_lambda_function" and .change.after.environment[0].variables.ACL_SUBJECT!=null).change) |=
        (del(.after.environment[0].variables.ACL_SUBJECT)|.after_unknown.environment[0].variables.ACL_SUBJECT=true) |
      (.resource_changes[]|select(.address=="aws_lambda_function.backend[\"acl\"]").change) |=
        (del(.after.role)|.after_unknown.role=true)'
    probe 0 '' "$acl_setup"
    probe 1 'Plan effects rejected by policy.' "$acl_setup |
      (acl_role.after.name, (.resource_changes[]|select(.address==\"aws_iam_role.processor\").change.after.name)) |=
        (if endswith(\"-acl\") then sub(\"-acl$\";\"-processor\") else sub(\"-processor$\";\"-acl\") end)"
    for mutation in 'del(acl_role.after_unknown.arn)' \
      'acl_role.after_unknown.arn=false | acl_role.after.arn=null' \
      'del(acl_role.after_unknown.arn) | acl_role.after.arn="CANARY"' \
      'acl_role.after.arn="CANARY"'; do
      probe 1 'Plan effects rejected by policy.' "$acl_setup | $mutation"
    done
    echo 'computed ACL subject source evidence passed'
    probe 20 'Opaque Lambda environment map; destinations unverifiable.' \
      'processor |= (.after.environment=[{}] | .after_unknown.environment=[{variables:true}])'
    for expr in 'del(.output_changes)' 'processor.after.environment=[]' \
      'processor.after.environment[0].variables="CANARY"' 'processor.after_unknown.environment={}' \
      'processor.after_unknown.environment+=[{}]' 'processor.after_unknown.environment[0].variables=false' \
      'processor.after_unknown.environment[0].variables.SERVICE_API_ID="CANARY"'; do
      probe 21 'Missing or malformed plan evidence.' "$expr"
    done
    for expr in 'del(.configuration)' '.configuration.root_module.resources+=[backend]' \
      'del(backend.expressions.environment[0].variables.references)' \
      'backend.expressions.environment[0].variables.references="each.value.env"' \
      'backend.for_each_expression.references=[null]'; do
      probe 22 'Missing or ambiguous configuration binding.' "$expr"
    done
    for expr in '["delete"]' '["delete","create"]' '["create","delete"]'; do
      probe 1 'Plan effects rejected by policy.' ".resource_changes[0].change.actions=$expr"
    done
    probe 1 'Plan effects rejected by policy.' '.resource_drift=[.resource_changes[0]|.change.actions=["update"]]'
    probe 1 'Plan effects rejected by policy.' '.variables.environment.value="CANARY"'
    probe 1 'Plan inventory not verified.' '.planned_values.root_module.resources[0].address="CANARY"'
    probe 5 'Internal plan evaluator failure.' '.variables="CANARY"'
    for expr in '.output_changes=null' '.output_changes=[]'; do
      probe 4 'Plan structure or consistency checks returned no match.' "$expr"
    done
    manifest="$work/bundle/lambda/artifact-manifest.json"
    mv "$manifest" saved-manifest
    echo '{}' > "$manifest"
    probe 1 'Lambda manifest verification failed.' .
    mv saved-manifest "$manifest"
    jq '{values:{root_module:{resources:[.resource_changes[]|select(.type=="random_password")|
      {address,type,mode,values:(.change.after+{result:"CANARY"})}]}}}' env-computed > "$work/before.json"
    probe 1 'Prior secret continuity not verified.' \
      '(.resource_changes[]|select(.type=="random_password").change)|=(.before=.after|.actions=["no-op"])'
    echo '{}' > "$work/before.json"
    echo 'private inspection statuses, annotations and canary suppression passed'
  )
  # QA-IT-09: inspect the saved-plan representation, before any apply.
  jq 'reduce ["acl","processor"][] as $n (.;
    ("mtls_"+$n) as $m |
    (["deployment","stage"] | map(. as $kind | ("aws_api_gateway_"+.) as $t |
      {address:("module."+$m+"."+$t+".this"),type:$t,name:"this",mode:"managed",
       provider_name:"registry.terraform.io/hashicorp/aws",
       change:{actions:["create"],before:null,after_unknown:{},
         after:({rest_api_id:$n} + (if $kind=="stage" then {stage_name:"v1",deployment_id:("d"+$n)}
                                  else {id:("d"+$n)} end))}})) as $pair |
    .resource_changes+=$pair |
    .planned_values.root_module.resources+=($pair|map({address,type,mode,provider_name})) |
    .configuration.root_module.module_calls[$m].module.resources+=($pair|map({type,name,mode,
      expressions:({rest_api_id:{references:["aws_api_gateway_rest_api.this.id","aws_api_gateway_rest_api.this"]}}+
        (if .type=="aws_api_gateway_stage" then {stage_name:{references:["var.stage_name"]},
          deployment_id:{references:["aws_api_gateway_deployment.this.id","aws_api_gateway_deployment.this"]}}
         else {} end))})))' create > rest
  SHOW=rest rc=2 bash -euo pipefail -c "$entry" >/dev/null
  jq '(.resource_changes[]|select(.address=="module.mtls_processor.aws_api_gateway_deployment.this").change)|=
        (del(.after.id)|.after_unknown.id=true) |
      (.resource_changes[]|select(.address=="module.mtls_processor.aws_api_gateway_stage.this").change)|=
        (del(.after.deployment_id)|.after_unknown.deployment_id=true)' rest > rest-computed
  SHOW=rest-computed rc=2 bash -euo pipefail -c "$entry" >/dev/null
  jq --slurpfile pair rest-computed '
    def links: select(.type|IN("aws_api_gateway_stage","aws_api_gateway_deployment"));
    .configuration.root_module.module_calls.mtls_processor=$pair[0].configuration.root_module.module_calls.mtls_processor |
    .configuration.root_module.module_calls.mtls_acl=$pair[0].configuration.root_module.module_calls.mtls_acl |
    ($pair[0].resource_changes|map(links)) as $links |
    .resource_changes+=$links |
    (.resource_changes[]|links|select(.address|startswith("module.mtls_processor.")).change)|=
      (del(.after.rest_api_id)|.after_unknown.rest_api_id=true) |
    .planned_values.root_module.resources+=($links|map({address,type,mode,provider_name}))' env-computed > rest-api-computed
  SHOW=rest-api-computed rc=2 bash -euo pipefail -c "$entry" >/dev/null
  for link in stage.rest_api_id deployment.rest_api_id stage.deployment_id stage.stage_name; do
    jq --arg t "aws_api_gateway_${link%.*}" --arg k "${link#*.}" '
      (.resource_changes[]|select(.address==("module.mtls_processor."+$t+".this")).change.after[$k])="foreignapi" |
      (.configuration.root_module.module_calls.mtls_processor.module.resources[]|select(.type==$t).expressions[$k])=
        {constant_value:"foreignapi"}' rest > redirected
    SHOW=redirected rc=2 reject bash -euo pipefail -c "$entry"
  done
  jq '(.configuration.root_module.module_calls.mtls_processor.module.resources[]|
    select(.type=="aws_api_gateway_stage").expressions.deployment_id.references)=
      ["aws_api_gateway_deployment.other.id"]' rest-computed > redirected
  SHOW=redirected rc=2 reject bash -euo pipefail -c "$entry"
  for kind in stage deployment; do
    jq --arg t "aws_api_gateway_$kind" '(.configuration.root_module.module_calls.mtls_processor.module.resources[]|
      select(.type==$t).expressions.rest_api_id.references)+=["aws_api_gateway_rest_api.other.id"]' rest-api-computed > redirected
    SHOW=redirected rc=2 reject bash -euo pipefail -c "$entry"
  done
  echo 'REST deployment and stage bindings passed'
  jq '(.configuration.root_module.resources[]|select(.type=="aws_lambda_function").expressions.environment[0].variables.references)=["other.env"]' env-computed > redirected
  SHOW=redirected rc=2 reject bash -euo pipefail -c "$entry"
  jq '(.configuration.root_module.resources[]|select(.type=="aws_lambda_permission").expressions.source_arn.references)=["other.arn"]' computed > redirected
  SHOW=redirected rc=2 reject bash -euo pipefail -c "$entry"
  SHOW=create rc=0 reject bash -euo pipefail -c "$entry"
  jq '.resource_changes[2].change.after.name="prod"' create > redirected
  SHOW=redirected rc=2 reject bash -euo pipefail -c "$entry"
  jq '{values:{root_module:{resources:[.resource_changes[]|.values=.change.before]}}}' noop > "$work/before.json"
  SHOW=noop rc=0 bash -euo pipefail -c "$entry" >/dev/null
  echo '{}' > "$work/before.json"
)
jq '(.resource_changes[]|select(.type=="aws_apigatewayv2_api_mapping").change)|=(del(.after.domain_name)|.after_unknown.domain_name=true) |
  (.resource_changes[]|select(.type=="aws_lambda_event_source_mapping").change)|=(del(.after.function_name)|.after_unknown.function_name=true) |
  .resource_changes[0].change|=(del(.after.role)|.after_unknown.role=true)' create > "$work/plan.json"
check
jq '.configuration.root_module.module_calls.ws.module.resources[].expressions.function_name.references=["other.arn"]' "$work/plan.json" > bad
cp bad "$work/plan.json"
reject bash -euo pipefail -c "$(declare -f inspect hash); work=$work; prefix=$prefix; bucket=$bucket; remove=false; inspect"
for expr in '.resource_changes[0].change.after.role="arn:aws:iam::650251690024:role/acq-sim-prod-acl"' \
  '.resource_changes[2].change.after.name="prod"' '.resource_changes[2].change.after.function_name="acq-sim-prod-acl"' \
  '.resource_changes[0].provider_name="unexpected"' '.resource_changes[0].change.after.handler="other"' '.resource_drift=[{}]' '.complete=false' '.variables.state_key.value="wrong"' \
  '.resource_changes[0].change.after_unknown.function_name=true' '.resource_changes[0].change.actions=["delete","create"]' \
  '.resource_changes[0].change.importing={}' '.resource_changes[0].previous_address="x"' \
  '.resource_changes[-2].change.after.bucket=env.TF_STATE_BUCKET' '.variables.environment.value="prod"'; do
  jq "$expr" create > "$work/plan.json"
  reject bash -euo pipefail -c "$(declare -f inspect hash); work=$work; prefix=$prefix; bucket=$bucket; remove=false; inspect"
done
jq '{values:{root_module:{resources:[.resource_changes[]|.values=.change.before]}}}' noop > "$work/before.json"
for plan in noop update destroy; do
  cp "$plan" "$work/plan.json"
  if [[ $plan == destroy ]]; then remove=true; fi
  check
done
chmod 600 "$work/review.tfplan"
echo changed >> "$work/review.tfplan"
reject sha256sum --check --strict "$work/seal"
terraform() {
  [[ $* == "apply -json -input=false -lock=true -lock-timeout=60s $work/review.tfplan" ]] || exit 5
  echo apply >> calls
  if [[ ${INTERRUPT:-} == yes ]]; then
    echo '{"type":"diagnostic","diagnostic":{"severity":"error","detail":"private"}}'
    return 130
  fi
}
export -f terraform
writer="$(declare -f apply_once); work=$work; exec 3>&2; apply_once"
reject bash -euc "$writer"
[[ ! -e calls ]]
seal
INTERRUPT=yes reject bash -euc "$writer"
grep -q 'error diagnostics: 1' rejected
! grep -q '"detail"' rejected
reject bash -euc "$writer"
[[ $(wc -l < calls) == 1 ]]
rm -d "$work/apply-started"
bash -euc "$writer" >/dev/null
[[ $(wc -l < calls) == 2 ]]
grep -q "$(hash "$work/review.tfplan")" summary
echo 'effect filters: create, update, no-op, delete, drift, unknown, ref/state and integrity cases passed'
(
  aws() {
    case "$1 $2" in
      "s3api get-bucket-acl") jq -n '{Owner:{ID:("a"*64)}}' ;;
      "s3api list-buckets")
        [[ $3 == --prefix && $4 == "$bucket" && ${BAD:-} != denied ]] || return 1
        jq -n '{Owner:{ID:("a"*64)},Buckets:[]} |
          if env.BAD=="owner" then .Owner.ID=("b"*64)
          elif env.BAD=="existing" then .Buckets=[{Name:env.bucket}]
          elif env.BAD=="partial" then .ContinuationToken="more"
          elif env.BAD=="ambiguous" then del(.Buckets) else . end' ;;
      *) exit 1 ;;
    esac
  }
  export -f aws
  export bucket
  for bad in existing denied partial ambiguous owner; do
    BAD=$bad reject bash -euo pipefail -c 'source scripts/stack-checks.sh; console_absent; touch unexpected-write'
    [[ ! -e unexpected-write ]]
  done
  console_absent >/dev/null
)

# Exercise the workflow's installed-generation and readiness entry, including
# post-smoke revision comparison. Only the external service calls are doubles.
(
  export work prefix bucket
  export AWS_ACCESS_KEY_ID=local AWS_SECRET_ACCESS_KEY=local AWS_SESSION_TOKEN=local
  mkdir -p "$work/assets/auth"
  echo home > "$work/assets/index.html"
  echo callback > "$work/assets/auth/callback.html"
  jq -n '{environment:"test",pkce:true,issuer:("https://auth."+env.BASE_DOMAIN+"/realms/acq-test"),mode:"oidc",apiBaseUrl:"/api"}' > config
  jq --slurpfile config config --arg prefix "$prefix" '
    def obj($a;$v): {address:$a,values:$v};
    def grant($n;$sid;$path): {type:"aws_lambda_permission",values:{function_name:($prefix+$n),statement_id:$sid,
      principal:"apigateway.amazonaws.com",action:"lambda:InvokeFunction",source_arn:("arn:aws:execute-api:"+env.AWS_REGION+":"+env.AWS_ACCOUNT_ID+":"+$path),
      qualifier:(if $n=="acl" or $n=="processor" then "test" else null end)}};
    [(.resource_changes[]|.values=.change.before),
      obj("module.keycloak.aws_ecs_task_definition.keycloak";{arn:("arn:aws:ecs:"+env.AWS_REGION+":"+env.AWS_ACCOUNT_ID+":task-definition/"+$prefix+"keycloak:1")}),
      obj("module.console.aws_s3_object.config";{content:($config[0]|tojson)}),
      (["acl","processor"][] as $n|obj("module.mtls_"+$n+".aws_api_gateway_rest_api.this";{id:$n}),
        obj("module.mtls_"+$n+".aws_api_gateway_deployment.this";{id:"deploy"})),
      obj("module.api.aws_apigatewayv2_api.console";{id:"console"}),
      obj("module.ws.aws_apigatewayv2_api.ws";{id:"ws"}),obj("module.ws.aws_apigatewayv2_authorizer.connect";{id:"auth"}),
      grant("acl";"AllowBackendInvoke";"acl/v1/POST/console/v1/authorizations"),
      grant("processor";"AllowBackendInvoke";"processor/v1/POST/internal/sim-iso87a/v1/authorizations"),
      grant("acl";"AllowVersionRead";"acl/v1/GET/version"),grant("console-api";"AllowConsoleApiInvoke";"console/*/*"),
      grant("ws-authorizer";"AllowWsAuthorizerInvoke";"ws/authorizers/auth"),
      (["$connect","$disconnect","ready","subscribe","unsubscribe"][]|grant("ws-notifier";"InvokeWsLifecycle-"+ltrimstr("$");"ws/ws/"+.)),
      (["one","two"][]|{type:"aws_acm_certificate",values:{arn:("arn:aws:acm:us-east-2:"+env.AWS_ACCOUNT_ID+":certificate/"+.)}})] |
      map(select(.address==null or (.type|IN("aws_s3_object","aws_lambda_permission","aws_api_gateway_rest_api","aws_apigatewayv2_api","aws_apigatewayv2_authorizer")|not))) |
      (.[]|select((.address//"")|endswith(".aws_api_gateway_deployment.this")))|=
        (.values.rest_api_id=(.address|split(".")[1]|ltrimstr("mtls_"))) |
      . + [ ["acl","processor"][] as $n |
        ("module.mtls_"+$n+".aws_api_gateway_") as $m |
        obj($m+"stage.this";{rest_api_id:$n,stage_name:"v1",deployment_id:"deploy"}),
        obj($m+"base_path_mapping.this";{domain_name:($n+"."+env.BASE_DOMAIN),stage_name:"v1",api_id:$n}),
        (["proxy", (if $n=="acl" then "version[0]" else empty end)][] as $r |
         {resource_id:$r,rest_api_id:$n,http_method:(if $r=="proxy" then "POST" else "GET" end)} as $link |
         obj($m+"resource."+$r;{id:$r,rest_api_id:$n,path:(if $r=="proxy" then "/{proxy+}" else "/version" end)}),
         (obj($m+"method."+(if $r=="proxy" then "proxy_any" else $r end);$link+{authorization:"AWS_IAM"})|.type="aws_api_gateway_method"),
         (obj($m+"integration."+$r;$link+{type:"AWS_PROXY",integration_http_method:"POST",
            uri:("arn:aws:apigateway:"+env.AWS_REGION+":lambda:path/2015-03-31/functions/arn:aws:lambda:"+
              env.AWS_REGION+":"+env.AWS_ACCOUNT_ID+":function:"+$prefix+$n+":test/invocations")})|.type="aws_api_gateway_integration")) ] |
      (.[]|select(.address=="aws_kms_key.issuer").values)+={arn:("arn:aws:kms:"+env.AWS_REGION+":"+env.AWS_ACCOUNT_ID+":key/local"),policy:"{}"}' noop > "$work/after.objects"
  jq 'map({address,type,provider_name})|sort_by(.address)' "$work/after.objects" > "$work/inventory"
  (
    export TARGET=prod AWS_REGION=us-east-1
    jq 'map(if .type=="aws_lambda_permission" then
      (.values.function_name|=sub("sim-test-";"sim-prod-") |
       .values.source_arn|=sub("us-east-2";"us-east-1") |
       if .values.qualifier=="test" then .values.qualifier="prod" else . end) else . end)' "$work/after.objects" > extra-prod
    jq 'map(select((.values.statement_id//""|startswith("InvokeWsLifecycle-"))|not))' extra-prod > prod
    jq 'map(select(.values.statement_id!="AllowWsAuthorizerInvoke"))' prod > missing-prod
    # Isolate the target-specific predicate; the enclosing generation check
    # also requires an installed release, which PROD cannot currently prove.
    sed '/^def serving(/,$d' /src/scripts/stack-effects.jq > grants.jq
    echo 'grants_ok("acq-sim-prod-")' >> grants.jq
    grants=(jq -e -f grants.jq)
    "${grants[@]}" prod >/dev/null
    reject "${grants[@]}" extra-prod
    reject "${grants[@]}" missing-prod
  )
  key=$(printf 'arn:aws:kms:%s:%s:key/local' "$AWS_REGION" "$AWS_ACCOUNT_ID" | sha256sum | cut -d' ' -f1)
  jq -n --arg k "$key" '{values:{outputs:({console_api_endpoint_disabled:true,console_url:("https://console."+env.BASE_DOMAIN),
    keycloak_service_name:(env.prefix+"keycloak"),acl_role_arn:("arn:aws:iam::"+env.AWS_ACCOUNT_ID+":role/"+env.prefix+"acl"),
    processor_role_arn:("arn:aws:iam::"+env.AWS_ACCOUNT_ID+":role/"+env.prefix+"processor"),
    acl_api_url:("https://acl."+env.BASE_DOMAIN),processor_api_url:("https://processor."+env.BASE_DOMAIN),ws_url:("wss://ws."+env.BASE_DOMAIN),
    issuer_url:("https://auth."+env.BASE_DOMAIN+"/realms/acq-test"),console_api_origin:("api."+env.BASE_DOMAIN),console_bucket_name:env.bucket,
    issuer_key_sha256:$k,console_distribution_id:"console",acl_api_id:"acl",processor_api_id:"processor",
    version_read_arn:("arn:aws:execute-api:"+env.AWS_REGION+":"+env.AWS_ACCOUNT_ID+":acl/v1/GET/version"),
    table_names:(["journal","events","issuer_truth","registry","connections","assertion_replay"]|map({key:.,value:(env.prefix+gsub("_";"-"))})|from_entries)}
    |map_values({value:.}))}}' > after
  cp after "$work/after.json"
  jq --slurpfile a after '.output_changes=($a[0].values.outputs|map_values({after_unknown:true}))' create > "$work/plan.json"
  aws() {
    case "$1 $2" in
      "s3api get-object") cp "previous/$8" "$9"; echo '{"VersionId":"owned"}' ;;
      "lambda list-aliases") jq --arg arn "$4" '{Aliases:[.[]|select(.type=="aws_lambda_function" and .values.arn==$arn and .values.publish)|
         {Name:"test",FunctionVersion:"1"}]}' "$work/after.objects" ;;
      "lambda get-function-configuration")
        jq --arg arn "$4" --arg q "${6:-\$LATEST}" --arg when "$(test ! -e probed || echo after)" '
          .[]|select(.type=="aws_lambda_function" and .values.arn==$arn)|.values|
          {FunctionArn:($arn+(if $q=="$LATEST" then "" else ":"+$q end)),FunctionName:.function_name,Version:$q,State:"Active",CodeSha256:(if env.BAD=="zip" then "other" else .code_sha256 end),
           Handler:.handler,Role:.role,Runtime:.runtime,Timeout:.timeout,MemorySize:.memory_size,Architectures:.architectures,
           Environment:{Variables:.environment[0].variables},PackageType:"Zip",LastModified:"then",
           RevisionId:(if env.BAD=="revision" and $when=="after" then "other" else "revision" end),
           Layers:(if env.BAD=="layer" then [{Arn:"other"}] else [] end)}' "$work/after.objects" ;;
      "lambda get-policy")
        local q=${6:-} fn=${4##*:}
        jq --arg q "$q" --arg fn "$fn" --arg arn "$4${q:+:$q}" '
          [.[]|select(.type=="aws_lambda_permission")|.values|select(.function_name==$fn and
          ((.qualifier//"")==$q or (env.BAD=="base" and $q=="") or (env.BAD=="numeric" and $q=="1")))|
          {Sid:.statement_id,Action:.action,Principal:({Service:.principal}+(if env.BAD=="principal" then {AWS:"other"} else {} end)),
           Resource:(if env.BAD=="resource" then "other" else $arn end),Effect:"Allow",Condition:{ArnLike:{"AWS:SourceArn":.source_arn}}}]|
          {Policy:({Statement:.}|tojson)}' "$work/after.objects" ;;
      "apigateway get-stage") echo '{"stageName":"v1","deploymentId":"deploy"}' ;;
      "apigateway get-export") jq -n --arg n "$4" 'def integration: {"x-amazon-apigateway-integration":{type:"aws_proxy",httpMethod:"POST",
          uri:("arn:aws:apigateway:"+env.AWS_REGION+":lambda:path/2015-03-31/functions/arn:aws:lambda:"+env.AWS_REGION+":"+env.AWS_ACCOUNT_ID+
          ":function:"+env.prefix+$n+":test/invocations")}}; {paths:{"/{proxy+}":{post:integration},"/version":{get:integration}}}' > "${!#}" ;;
      "s3api get-bucket-versioning") echo '{"Status":"Enabled"}' ;;
      "s3api get-public-access-block") echo '{"PublicAccessBlockConfiguration":{"BlockPublicAcls":true,"IgnorePublicAcls":true,"BlockPublicPolicy":true,"RestrictPublicBuckets":true}}' ;;
      "s3api get-bucket-encryption") echo '{"ServerSideEncryptionConfiguration":{"Rules":[{"ApplyServerSideEncryptionByDefault":{"SSEAlgorithm":"AES256"}}]}}' ;;
      "cloudfront get-distribution") jq -n '{Distribution:{Status:"Deployed",DistributionConfig:{Enabled:true,Aliases:{Items:["console."+env.BASE_DOMAIN]}}}}' ;;
      "ecs describe-services") echo '{"failures":[],"services":[{"status":"ACTIVE","runningCount":1,"desiredCount":1}]}' ;;
      "acm describe-certificate") jq -n --arg a "$4" '{Certificate:{CertificateArn:$a,DomainName:("*."+env.BASE_DOMAIN),Status:"ISSUED"}}' ;;
      "kms describe-key") jq -n --arg a "$4" '{KeyMetadata:{Arn:$a,Origin:"AWS_KMS",KeyState:"Enabled",KeyUsage:"SIGN_VERIFY",KeySpec:env.FIXTURE_ISSUER_SPEC,MultiRegion:false}}' ;;
      "kms list-grants") echo '{"Grants":[]}' ;;
      "kms get-key-policy") echo '{"Policy":"{}"}' ;;
      "kms get-public-key") jq -n --arg a "$4" '{KeyId:$a,KeyUsage:"SIGN_VERIFY",KeySpec:env.FIXTURE_ISSUER_SPEC,
          SigningAlgorithms:["ED25519_SHA_512"],PublicKey:("MCowBQYDK2VwAyEA"+("A"*43)+"=")}' ;;
      *) exit 1 ;;
    esac
  }
  curl() {
    case "${!#}" in
      */config.json) cat config ;;
      */openid-configuration) jq -n --arg i "$issuer" '{issuer:$i,jwks_uri:($i+"/protocol/openid-connect/certs"),
        authorization_endpoint:($i+"/protocol/openid-connect/auth"),token_endpoint:($i+"/protocol/openid-connect/token")}' ;;
      */certs) jq -n '{keys:[{kid:"one",use:"sig",alg:"RS256",kty:"RSA",e:"AQAB",n:("A"*342)}]}' ;;
      */version) if [[ $* != *--aws-sigv4* ]]; then echo 403 >&4; return; fi
        cat >/dev/null; touch probed; echo '{"version":"1"}' ;;
      */auth/callback*) cat "$work/assets/auth/callback.html" ;;
      */|*/index.html) cat "$work/assets/index.html" ;;
      *) exit 1 ;;
    esac 4>&1 > "$work/body"
    echo 200
  }
  export -f aws curl
  awk '/^          source .*stack-checks.sh/{src=substr($0,11)} /^          verify_install$/{print src;print substr($0,11)}' /src/workflows/terraform.yml > verify
  test -s verify
  # The old projection has no mapping, authorization or task evidence.
  reject bash -euo pipefail verify
  declare -f aws | sed '1s/^aws /basic_aws /' > basic
  source basic
  export -f basic_aws
  export KC_DIGEST
  KC_DIGEST=$(jq -er .keycloak.linux_amd64 /fixture/infra/terraform/test-diagnostic/supply.json)
  aws() {
    local kc="${prefix}keycloak" ecs="arn:aws:ecs:$AWS_REGION:$AWS_ACCOUNT_ID"
    local def="$ecs:task-definition/$kc:1" task="$ecs:task/$kc/task1"
    case "$1 $2" in
      "apigateway get-base-path-mappings")
        jq -n --arg id "${4%%.*}" '{items:[{basePath:"(none)",restApiId:(if env.BAD=="swap" then "processor" else $id end),stage:"v1"}]}' ;;
      "apigateway get-export")
        basic_aws "$@"
        jq --arg n "$4" '
          if $n=="processor" and env.BAD!="extra" then del(.paths["/version"]) else . end |
          .components.securitySchemes.sigv4={type:"apiKey",in:"header",name:"Authorization","x-amazon-apigateway-authtype":"awsSigv4"} |
          .paths[][].security=[{sigv4:[]}] |
          if env.BAD=="authorizer" then .paths["/{proxy+}"].post["x-amazon-apigateway-authorizer"]={type:"request"}
          elif env.BAD=="open" then .paths["/{proxy+}"].post.security=[]
          elif env.BAD=="method" then .paths["/{proxy+}"].put=.paths["/{proxy+}"].post
          elif env.BAD=="uri" then .paths["/{proxy+}"].post["x-amazon-apigateway-integration"].uri="wrong"
          else . end' "${!#}" > export-json
        mv export-json "${!#}" ;;
      "ecs describe-services")
        basic_aws "$@" | jq --arg d "$def" --arg c "$ecs:cluster/$kc" --arg n "$kc" '
          .services[0]+={clusterArn:$c,serviceName:$n,pendingCount:0,taskDefinition:$d,
            deployments:[{status:"PRIMARY",runningCount:1,taskDefinition:$d,
              rolloutState:(if env.BAD=="rollout" then "FAILED" else "COMPLETED" end)}]}' ;;
      "ecs list-tasks") jq -n --arg t "$task" '{taskArns:[$t]}' ;;
      "ecs describe-tasks")
        jq -n --arg d "$def" --arg c "$ecs:cluster/$kc" --arg t "$task" --arg n "$kc" '
          {failures:[],tasks:[{clusterArn:$c,taskArn:$t,group:("service:"+$n),desiredStatus:"RUNNING",lastStatus:"RUNNING",
            taskDefinitionArn:(if env.BAD=="definition" then "other" else $d end),
            containers:[{name:"keycloak",lastStatus:"RUNNING",image:("quay.io/keycloak/keycloak@"+env.KC_DIGEST),
              imageDigest:(if env.BAD=="image" then "other" else env.KC_DIGEST end)}]}]}' ;;
      *) basic_aws "$@" ;;
    esac
  }
  export -f aws
  bash -euo pipefail verify >/dev/null
  test -f probed
  for bad in revision layer principal resource base numeric zip; do
    rm -f probed
    BAD=$bad reject bash -euo pipefail verify
  done
  export GITHUB_REPOSITORY=pazfernando/acquiring-simulator OLD_SHA=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
  mkdir -p previous/{lambda,console}
  (
    cd previous
    for i in {1..15}; do echo "$i" > "asset$i"; done
    zip -q console/console.zip asset*
    zip -q lambda/lambda.zip asset1
    jq -n --arg l "$(hash lambda/lambda.zip)" --arg c "$(hash console/console.zip)" '
      {packages:{lambda:{sha256:$l},console:{sha256:$c}},repository:env.GITHUB_REPOSITORY,
       source_ref:"refs/heads/main",source_commit:env.OLD_SHA}' > release-manifest.json
    zip -q release.zip release-manifest.json console/console.zip lambda/lambda.zip
  )
  export OLD_MANIFEST OLD_ARCHIVE
  OLD_MANIFEST=$(hash previous/release-manifest.json)
  OLD_ARCHIVE=$(hash previous/release.zip)
  jq --arg code "$(openssl dgst -sha256 -binary previous/lambda/lambda.zip | base64 -w0)" '
    (.[]|select(.type=="aws_lambda_function").values.code_sha256)=$code |
    . + [range(1;16)|{type:"aws_s3_object",values:{key:("asset"+tostring),version_id:"owned"}}]' \
    "$work/after.objects" > "$work/before.objects"
  gh() {
    case "$2" in
      */deploy-product.yml/runs*) jq -n '{workflow_runs:[{id:9,head_sha:env.OLD_SHA,path:".github/workflows/deploy-product.yml",
        repository:{id:1464183820},head_repository:{id:1464183820},run_attempt:1,event:"workflow_run",conclusion:"success",head_branch:"main"}]}' ;;
      */runs/9/jobs*) jq -n '{total_count:1,jobs:[{head_sha:env.OLD_SHA,conclusion:"success",
        name:("TEST INSTALL (PLAN + APPLY, temporary .tflock) / "+env.OLD_SHA+" / CI attempt 1 / 1:2:"+env.OLD_MANIFEST)}]}' ;;
      */runs/1) jq -n '{head_sha:env.OLD_SHA,repository:{id:1464183820},event:"push",head_branch:"main",
        path:".github/workflows/ci.yml",conclusion:"success"}' ;;
      */artifacts/2) jq -n '{name:("bundle-"+env.OLD_SHA+"-1"),expired:false,expires_at:((now+600)|todate),
        workflow_run:{head_sha:env.OLD_SHA,repository_id:1464183820,id:1},digest:("sha256:"+env.OLD_ARCHIVE)}' ;;
      */artifacts/2/zip) cat previous/release.zip ;;
      *) exit 1 ;;
    esac
  }
  export -f gh
  # Use the prior generation for unchanged-function checks.
  prior='source scripts/stack-checks.sh; generation before'
  sed 's/after\.objects/before.objects/g' <<< "$(declare -f aws)" > prior-aws
  declare -f basic_aws | sed 's/after\.objects/before.objects/g' >> prior-aws
  bash -euo pipefail -c "source prior-aws; $prior" >/dev/null
  OLD_MANIFEST=$(printf '%064d' 2) reject bash -euo pipefail -c "source prior-aws; $prior"
  BAD=layer reject bash -euo pipefail -c "source prior-aws; $prior"
  BAD=numeric reject bash -euo pipefail -c "source prior-aws; $prior"
  code=$(openssl dgst -sha256 -binary previous/lambda/lambda.zip | base64 -w0)
  jq -n --arg code "$code" '{sha256_b64:$code}' > "$work/bundle/lambda/artifact-manifest.json"
  jq --arg code "$code" '(.[]|select(.type=="aws_lambda_function").values.code_sha256)=$code' "$work/after.objects" > same
  mv same "$work/after.objects"
  jq '.resource_changes[].change.actions=["no-op"]' "$work/plan.json" > unchanged-plan
  cp unchanged-plan "$work/plan.json"
  bash -euo pipefail verify >/dev/null
  for bad in swap extra authorizer open method uri rollout definition image; do
    BAD=$bad reject bash -euo pipefail verify
  done
  cp "$work/after.objects" original
  # Reuse the service responses below in the full INSTALL rehearsal.
  declare -f basic_aws curl aws | sed 's/^aws /ready_aws /;s|"\$work/after.objects"|"/tmp/serving"|g' > ready-services
  declare -p KC_DIGEST >> ready-services
  jq '(.[]|select(.values.function_name==(env.prefix+"network") and .type=="aws_lambda_function")
    .values.environment[0].variables.ISSUER_FUNCTION)|=sub("test-issuer:test";"prod-issuer:prod")' original > "$work/after.objects"
  reject bash -euo pipefail verify
  cp original "$work/after.objects"
  for role in acl processor; do
    jq --arg role "$role" '.values.outputs[$role+"_role_arn"].value="other"' after > "$work/after.json"
    reject bash -euo pipefail verify
  done
  cp after "$work/after.json"
  TARGET=prod reject bash -euo pipefail -c 'source scripts/stack-checks.sh; prior_release'
  echo changed > "$work/prior-acl-\$LATEST"
  reject bash -euo pipefail verify
  echo revision > "$work/prior-acl-\$LATEST"
  for field in issuer_key_sha256 console_bucket_name table_names; do
    jq --arg f "$field" '.values.outputs[$f].value="other"' after > "$work/after.json"
    reject bash -euo pipefail verify
  done
)
echo 'seven-function readiness, revision continuity, all grant scopes, output bindings and technical smoke passed'

export GITHUB_REPOSITORY=pazfernando/acquiring-simulator GITHUB_REPOSITORY_ID=1464183820 GITHUB_REPOSITORY_OWNER_ID=819418
export GITHUB_RUN_ID=42 GITHUB_REF_PROTECTED=true GITHUB_RUN_ATTEMPT=1 GITHUB_SHA=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
export GITHUB_REF=refs/heads/main GITHUB_EVENT_NAME=workflow_dispatch OPERATION=TEARDOWN
export GITHUB_WORKFLOW_REF="$GITHUB_REPOSITORY/.github/workflows/teardown.yml@$GITHUB_REF"
export CONFIRM='DELETE test ALL DATA NO NEW BACKUPS'
git() { echo "$GITHUB_SHA"; }
aws() { touch /tmp/aws-called; exit 1; }
terraform() { touch /tmp/tf-called; exit 1; }
gh() {
  case $2 in
    */branches/main) jq -n '{protected:true,commit:{sha:env.GITHUB_SHA}}' ;;
    */compare/*) jq -n '{merge_base_commit:{sha:env.GITHUB_SHA},files:[]}' ;;
    */git/ref/tags/*) jq -n '{ref:env.GITHUB_REF,object:{type:"commit",sha:env.GITHUB_SHA}}' ;;
    */git/matching-refs/tags/v*) jq -n '[[{ref:env.GITHUB_REF,object:{type:"commit",sha:(env.MOVED//env.GITHUB_SHA)}}]]' ;;
    */commits/v*|*/contents/*) jq -n '{sha:env.GITHUB_SHA}' ;;
    */rulesets\?*) echo '[[{"id":1,"target":"tag","enforcement":"active"},{"id":2,"target":"tag","enforcement":"active"}]]' ;;
    */rulesets/[12]) jq -n --argjson id "${2##*/}" '{id:$id,target:"tag",enforcement:"active",conditions:{ref_name:{include:["refs/tags/v*"],exclude:[]}}}
      + (if $id==1 then {rules:[{type:"creation"}],bypass_actors:[{bypass_mode:"always"}]}
         else {rules:[{type:"deletion"},{type:"update"}],bypass_actors:[]} end)' ;;
    */actions/runs/42) jq -n '{repository:{id:1464183820},head_repository:{id:1464183820},path:(".github/workflows/"+env.CALLER),
      status:"in_progress",run_attempt:1,event:env.GITHUB_EVENT_NAME,head_sha:env.GITHUB_SHA,created_at:(now|todate)}' ;;
    */environments/test) echo '{"id":2,"name":"test","deployment_branch_policy":{"custom_branch_policies":true},"can_admins_bypass":false,"protection_rules":[{"type":"required_reviewers","prevent_self_review":false,"reviewers":[{"type":"User","reviewer":{"id":4,"type":"User","login":"human"}}]}]}' ;;
    */environments/prod) echo '{"id":3,"name":"prod","deployment_branch_policy":{"custom_branch_policies":true},"can_admins_bypass":false,"protection_rules":[{"type":"required_reviewers","prevent_self_review":false,"reviewers":[{"type":"User","reviewer":{"id":819418,"type":"User","login":"human"}}]}]}' ;;
    */test/deployment-branch-policies*) echo '{"total_count":1,"branch_policies":[{"type":"branch","name":"main"}]}' ;;
    */prod/deployment-branch-policies*) jq -n '{total_count:1,branch_policies:[{type:"tag",name:(env.RULE//"v[0-9]*.[0-9]*.[0-9]*")}]}' ;;
    */runs/41/approvals) echo '[]' ;;
    */runs/41/jobs*) jq -n 'if env.EARLY=="yes" then {total_count:1,jobs:[{name:"candidate",conclusion:"failure",
      steps:[{name:"Require successful protected main CI push completion",conclusion:"failure"}]}]}
      else {total_count:1,jobs:[{name:"TEST INSTALL (PLAN + APPLY, temporary .tflock)",conclusion:(env.WRITER//"skipped")}]} end' ;;
    */approvals) jq -n '[{state:env.REVIEW,user:{type:"User",login:"human",id:(if env.TARGET=="prod" then 819418 else 4 end)},
      comment:env.COMMENT,environments:[{id:(if env.TARGET=="prod" then 3 else 2 end),name:env.TARGET}]}]' ;;
    */permission) echo '{"permission":"write"}' ;;
    */actions/workflows/deploy-product.yml/runs*) jq -n '{total_count:2,workflow_runs:[{id:42},
      {id:41,status:(env.PREVIOUS//"completed"),conclusion:(env.RESULT//"failure"),run_attempt:1}]}' ;;
    */actions/artifacts/2) cat /tmp/direct-bundle/item ;;
    */actions/workflows/*.yml) echo '{"id":8,"state":"active"}' ;;
    */actions/runs/1|*/actions/runs/9) jq -n --arg path "$2" '{workflow_id:8,repository:{id:1464183820},head_repository:{id:1464183820},
      run_attempt:1,head_sha:env.GITHUB_SHA,head_branch:"main",conclusion:"success"}+
      (if ($path|endswith("/9")) then {event:"workflow_run",path:".github/workflows/deploy-product.yml"}
       else {event:"push",path:".github/workflows/ci.yml"} end)' ;;
    *) return 1 ;;
  esac
}
export -f git aws terraform gh
export REVIEW=approved CALLER=teardown.yml
dir=docs/ai-sdlc/work-items/WI-ACQ-PROMOTION-001
awk '/^          bash scripts\/stack-authority.sh preflight/{print substr($0,11)}' /src/workflows/teardown.yml > preflight
test -s preflight
reject bash -e preflight
grep -q 'exclusive writes' rejected
bash scripts/stack-authority.sh
reject bash scripts/stack-remove.sh
grep -q 'target admission' rejected
[[ ! -e aws-called && ! -e tf-called ]]
CONFIRM=wrong reject bash scripts/stack-remove.sh
GITHUB_RUN_ATTEMPT=2 reject bash scripts/stack-remove.sh
GITHUB_REF=refs/heads/other reject bash scripts/stack-remove.sh
TARGET=both reject bash scripts/stack-remove.sh
REVIEW=rejected reject bash scripts/stack-remove.sh
[[ ! -e aws-called && ! -e tf-called ]]
export OPERATION=INSTALL CALLER=deploy-product.yml GITHUB_EVENT_NAME=workflow_run CANDIDATE_SHA="$GITHUB_SHA"
export GITHUB_WORKFLOW_REF="$GITHUB_REPOSITORY/.github/workflows/$CALLER@$GITHUB_REF" CI_RUN_ID=1 ARTIFACT_ID=2 GITHUB_EVENT_PATH=/tmp/event
echo '{"workflow_run":{"run_attempt":1}}' > event
jq -n '{expired:false,expires_at:((now+600)|todate)}' > "$work/item"
awk '/^        run: bash scripts\/stack-authority.sh$/{print substr($0,14)}' /src/workflows/terraform.yml > approval
test -s approval
REVIEW=pending reject bash -e approval
bash -e approval
EARLY=yes bash -e approval
RESULT=success reject bash -e approval
PREVIOUS=in_progress reject bash -e approval
WRITER=failure reject bash -e approval
CANDIDATE_SHA=stale reject bash -e approval
GITHUB_RUN_ATTEMPT=2 reject bash -e approval
[[ ! -e aws-called && ! -e tf-called ]]
(
  export TARGET=prod OPERATION=TEARDOWN CALLER=teardown.yml GITHUB_EVENT_NAME=workflow_dispatch
  export GITHUB_REF=refs/tags/v1.0.0 CONFIRM='DELETE prod ALL DATA NO NEW BACKUPS' AWS_REGION=us-east-1
  export GITHUB_WORKFLOW_REF="$GITHUB_REPOSITORY/.github/workflows/$CALLER@$GITHUB_REF"
  export TF_STATE_KEY=env/production/terraform.tfstate BASE_DOMAIN=prod.acq-sim.cloudio.click
  reject bash -e preflight
  export DNS_ZONE_ID=ZSYNTHETIC
  mkdir -p "$dir"
  printf 'Untrusted review claim\n' > "$dir/trust.md"
  export COMMENT="TEARDOWN prod $GITHUB_REF $GITHUB_SHA 42 1 $TF_VAR_candidate $(hash "$dir/trust.md")"
  reject bash -e preflight
  grep -q 'PROD tag creator' rejected
  MOVED=other reject bash -e preflight
  grep -q 'stale or unprotected' rejected
  for rule in 'v*' '*' 'main'; do
    RULE="$rule" reject bash -e preflight
    grep -q 'Environment or reviewer' rejected
  done
  reject bash scripts/stack-authority.sh
  reject bash scripts/stack-remove.sh
  [[ ! -e aws-called && ! -e tf-called ]]
)
echo 'synthetic PROD admission, duplicate zone, absent consent binding and stale acceptance passed'
(
  # Exercise the actual provider-side exception block with an exact-call double.
  awk "/^stage='table protection release'/{p=1} /^stage='locked removal/{p=0} p" scripts/stack-remove.sh > exceptions
  test -s exceptions
  export work bucket prefix
  objects="$work/table-objects"
  export objects
  sed -n '/^table_identity() {/,/^}/p' scripts/stack-remove.sh > identity
  source identity
  export -f table_identity
  printf '%s\n' "$prefix"{journal,events,issuer-truth,registry} > "$work/tables"
  jq -Rn '[inputs|{type:"aws_dynamodb_table",values:{name:.,arn:("arn:aws:dynamodb:"+env.AWS_REGION+":"+env.AWS_ACCOUNT_ID+":table/"+.)}}]' < "$work/tables" > "$objects"
  export TABLE_ID=12345678-1234-1234-1234-123456789abc
  while read -r table; do echo "$TABLE_ID" > "$work/id-$table"; done < "$work/tables"
  echo '[{"Key":"index.html","VersionId":"version1"},{"Key":"config.json","VersionId":"version2"}]' > "$work/versions"
  aws() {
    case "$*" in
      "dynamodb describe-table --table-name $prefix"*)
        local protected=true id=$TABLE_ID
        if [[ -e unlocked ]] && grep -qx "$4" unlocked; then protected=false; fi
        if [[ ${RECREATED:-} == "$4" ]]; then id=abcdef01-1234-1234-1234-123456789abc; fi
        jq -n --arg n "$4" --arg id "$id" --argjson p "$protected" '{Table:{TableName:$n,TableStatus:"ACTIVE",
          TableId:$id,TableArn:("arn:aws:dynamodb:"+env.AWS_REGION+":"+env.AWS_ACCOUNT_ID+":table/"+$n),DeletionProtectionEnabled:$p}}' ;;
      "dynamodb update-table --table-name $prefix"*' --no-deletion-protection-enabled')
        echo "$4" >> unlocked
        jq -n --arg name "$4" '{TableDescription:{TableName:$name,TableId:env.TABLE_ID,DeletionProtectionEnabled:false}}' ;;
      "dynamodb wait table-exists --table-name $prefix"*) return 0 ;;
      "s3api delete-object --bucket $bucket --expected-bucket-owner $AWS_ACCOUNT_ID --key "*)
        [[ $# == 10 && $9 == --version-id ]]
        printf '%s %s\n' "$8" "${10}" >> removed ;;
      "s3api list-object-versions --bucket $bucket --expected-bucket-owner $AWS_ACCOUNT_ID") echo '{}' ;;
      *) exit 1 ;;
    esac
  }
  unchanged() { [[ ${CHANGED:-} != yes ]]; }
  versions() { cat "$work/versions"; }
  export -f aws unchanged versions
  export OPERATION=TEARDOWN CALLER=teardown.yml GITHUB_EVENT_NAME=workflow_dispatch
  export GITHUB_WORKFLOW_REF="$GITHUB_REPOSITORY/.github/workflows/$CALLER@$GITHUB_REF"
  jq -n '{expired:false,expires_at:((now+600)|todate)}' > "$work/item"
  CHANGED=yes reject bash -euo pipefail exceptions
  [[ ! -e unlocked && ! -e removed ]]
  RECREATED="${prefix}registry" reject bash -euo pipefail exceptions
  [[ ! -e unlocked && ! -e removed ]]
  bash -euo pipefail exceptions >/dev/null
  cmp "$work/tables" unlocked
  printf 'index.html version1\nconfig.json version2\n' | cmp removed -
)
echo 'bounded table and console-version exception block, changed-state refusal and backend exclusion passed'
export GITHUB_ENV=/tmp/env WORKSPACE_ID
WORKSPACE_ID=$(stat -c %d:%i "$work")
awk '/Remove private bundle, backend metadata and logs/{p=1} p && /^        run: \|/{a=1;next}
  a && NF && !/^          /{exit} a{print substr($0,11)}' /src/workflows/terraform.yml > cleanup
bash -eu cleanup
[[ ! -e $work ]]
mkdir "$work"
awk '/Clear session and verify private cleanup/{p=1} p && /^        run: \|/{a=1;next} a{print substr($0,11)}' /src/workflows/teardown.yml > cleanup
bash -eu cleanup
[[ ! -e $work ]]
echo 'exact apply boundary, interruption, retry rejection, diagnostic filtering and both cleanup steps passed'
echo 'offline controls passed: TEST reviewer checks, isolation refusal, PROD denial, confirmations, attempts and refs'

# Run the caller and reusable workflow shell steps in order. Model the native
# wait, checkout, tool setup and federation; never execute an external action.
source ready-services
declare -f gh | sed '1s/^gh /review_api /' > review-api
source review-api
export work prefix bucket
export TRUSTED=true WORKFLOW_REF="$GITHUB_WORKFLOW_REF" EVENT_NAME=workflow_run SOURCE_EVENT=push SOURCE_BRANCH=main
export SOURCE_SHA="$GITHUB_SHA" SOURCE_STATUS=completed SOURCE_CONCLUSION=success SOURCE_RUN=1 SOURCE_ATTEMPT=1
export SOURCE_REPO=1464183820 SOURCE_HEAD_REPO=1464183820 SOURCE_PATH=.github/workflows/ci.yml
export TAG='' TAG_OBJECT='' SELECTED_KEYS=true FLAT_KEYS=false GITHUB_OUTPUT=/tmp/output
for key in AWS_ACCOUNT_ID AWS_REGION AWS_ROLE_ARN TF_STATE_BUCKET TF_STATE_KEY TF_STATE_REGION BASE_DOMAIN DNS_ZONE_ID; do
  export "TEST_$key=${!key}"
done
mkdir -p release/{console,lambda} infra/terraform-stack/{envs/stack,modules/{target,lambda-package}} infra/terraform/test-diagnostic
cp -r /fixture/console-ui .
chmod -R a+rX console-ui
cp /fixture/infra/terraform/test-diagnostic/supply.json infra/terraform/test-diagnostic/
export TF_DATA_DIR="$work/stack-data"
(
  cd console-ui
  find . -type f -printf '%P\n' | LC_ALL=C sort | zip -qX /tmp/release/console/console.zip -@
)
(
  cd release
  unzip -Z1 console/console.zip | jq -Rn '{static_files:[inputs]}' > console/artifact-manifest.json
  mkdir -p com/acquiring/simulator/adapter/aws
  for h in Console WsConnectAuthorizer WsNotifier TestAcl TestProcessor TestNetwork TestIssuer; do
    echo local > "com/acquiring/simulator/adapter/aws/${h}Handler.class"
  done
  zip -qX lambda/lambda.zip com/acquiring/simulator/adapter/aws/*
  jq -n --arg code "$(openssl dgst -sha256 -binary lambda/lambda.zip | base64 -w0)" '{sha256_b64:$code}' > lambda/artifact-manifest.json
  jq -n --arg l "$(hash lambda/lambda.zip)" --arg c "$(hash console/console.zip)" '
    {packages:{lambda:{sha256:$l},console:{sha256:$c}},repository:env.GITHUB_REPOSITORY,source_commit:env.GITHUB_SHA,
     source_ref:env.GITHUB_REF,workflow_run_attempt:"1",workflow_run_id:"1",
     workflow_ref:(env.GITHUB_REPOSITORY+"/.github/workflows/ci.yml@refs/heads/main")}' > release-manifest.json
  zip -qX release.zip console/* lambda/* release-manifest.json
  jq -n --arg sha "$(hash release.zip)" --argjson size "$(stat -c %s release.zip)" '
    {id:2,name:("bundle-"+env.GITHUB_SHA+"-1"),expired:false,expires_at:((now+600)|todate),created_at:(now|todate),
     digest:("sha256:"+$sha),size_in_bytes:$size,workflow_run:{id:1,head_sha:env.GITHUB_SHA,head_branch:"main",
     repository_id:1464183820,head_repository_id:1464183820}}' > item
)
review_api api repos/local/actions/runs/1 | jq '.+{id:1,status:"completed"}|{workflow_run:.}' > event
gh() {
  local path=$2
  [[ $path != --paginate ]] || path=${!#}
  case $path in
    */acquiring-simulator/branches/main)
      if [[ $CASE == stale && -s /tmp/trace ]]; then echo '{"protected":true,"commit":{"sha":"superseded"}}'
      else review_api "$@"; fi ;;
    */actions/runs/42) review_api "$@" | jq '.workflow_id=7' ;;
    */actions/workflows/deploy-product.yml) echo '{"id":7,"path":".github/workflows/deploy-product.yml","state":"active"}' ;;
    */actions/workflows/ci.yml) echo '{"id":8,"path":".github/workflows/ci.yml","state":"active"}' ;;
    */ci.yml/runs*) jq '{total_count:1,workflow_runs:[.workflow_run]}' /tmp/event ;;
    */runs/1) jq .workflow_run /tmp/event ;;
    */runs/1/artifacts*) jq '{total_count:1,artifacts:[.]}' /tmp/release/item ;;
    */artifacts/2) cat /tmp/release/item ;;
    */artifacts/2/zip) cat /tmp/release/release.zip ;;
    */runs/1/jobs*) jq '.created_at as $time | [{total_count:1,jobs:[{id:3,run_id:1,run_attempt:1,head_sha:env.GITHUB_SHA,status:"completed",
      conclusion:"success",name:"Build release artifact (main only)",steps:([ "Store complete release bundle","Verify stored release bundle" ]|
      map({name:.,status:"completed",conclusion:"success",started_at:$time,completed_at:$time}))}]}]' /tmp/release/item ;;
    */deploy-product.yml/runs?event=*) jq -n '{workflow_runs:[{id:9,head_sha:env.GITHUB_SHA,path:".github/workflows/deploy-product.yml",
      repository:{id:1464183820},head_repository:{id:1464183820},run_attempt:1,event:"workflow_run",conclusion:"success",head_branch:"main"}]}' ;;
    */runs/9/jobs*) jq -n '{total_count:1,jobs:[{head_sha:env.GITHUB_SHA,conclusion:"success",
      name:("TEST INSTALL (PLAN + APPLY, temporary .tflock) / "+env.GITHUB_SHA+" / CI attempt 1 / "+env.CANDIDATE)}]}' ;;
    */environments/test) review_api "$@" | jq '.updated_at="2026-12-27T00:00:00Z"' ;;
    */deployment-branch-policies*) if [[ $# == 4 ]]; then review_api "$@" | jq -s .; else review_api "$@"; fi ;;
    users/human) echo '{"type":"User","login":"human","id":4}' ;;
    */permission) echo '{"permission":"write","role_name":"write"}' ;;
    */rules/branches/main) echo '[{"type":"deletion"},{"type":"non_fast_forward"},{"type":"pull_request"}]' ;;
    */approvals) if [[ $REVIEW == absent ]]; then echo '[]'; else review_api "$@"; fi ;;
    *) review_api "$@" ;;
  esac
}

# Join the effect and readiness fixtures into one plan/state inventory.
export DIGEST="$(hash release/release-manifest.json)"
export ACTIONS_ID_TOKEN_REQUEST_URL=synthetic ACTIONS_ID_TOKEN_REQUEST_TOKEN=synthetic
jq --slurpfile live original --slurpfile out after --slurpfile manifest release/lambda/artifact-manifest.json '
  (.resource_changes|map(.address)) as $existing |
  (.resource_changes[]|select(.type=="aws_lambda_function").change.after.code_sha256)=$manifest[0].sha256_b64 |
  (.resource_changes[]|select(.type=="aws_s3_object").change.after.version_id)="owned" |
  (.resource_changes[]|select(.address=="module.console.aws_s3_object.config").change.after.content)=
    ($live[0][]|select(.address=="module.console.aws_s3_object.config").values.content) |
  (.resource_changes[]|select(.type=="aws_kms_key").change.after.policy)="{}" |
  reduce ($live[0][]|select(.type=="aws_acm_certificate" or (.address!=null and (.address as $a|$existing|index($a)==null)))) as $r
    (.; ($r.address//("aws_acm_certificate."+($r.values.arn|split("/")|last))) as $addr |
     ($addr|sub("\\[.*$";"")|split(".")) as $parts |
     (if ($parts|length)==4 then ["module_calls",$parts[1],"module","resources"] else ["resources"] end) as $path |
     .configuration.root_module |= setpath($path;getpath($path)+[{mode:"managed",type:$parts[-2],name:$parts[-1]}]) |
     .resource_changes+=[{address:$addr,type:$parts[-2],provider_name:"registry.terraform.io/hashicorp/aws",mode:"managed",
       index:(if $addr|endswith("[0]") then 0 else null end),change:{actions:["create"],before:null,after_unknown:{},
       after:({id:$addr}+$r.values+(if $r.type=="aws_acm_certificate" then {domain_name:("*."+env.BASE_DOMAIN)} else {} end))}}]) |
  .planned_values.root_module.resources=[.resource_changes[]|{address,type,provider_name,mode,values:.change.after}] |
  .output_changes=($out[0].values.outputs|map_values({actions:["create"],after:.value}))' create > full
jq '.planned_values.root_module.resources' full > serving
jq --slurpfile s serving '.values.root_module.resources=$s[0]' after > installed

aws() {
  [[ -f /tmp/federated ]] || exit 1
  local owner=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
  case "$1 $2" in
    "sts get-caller-identity") jq -n '{Account:env.AWS_ACCOUNT_ID,Arn:("arn:aws:sts::"+env.AWS_ACCOUNT_ID+":assumed-role/github-oidc/terraform-test-plan")}' ;;
    "route53 get-hosted-zone") jq -n '{HostedZone:{Id:("/hostedzone/"+env.DNS_ZONE_ID),Name:env.BASE_DOMAIN,Config:{PrivateZone:false}}}' ;;
    "s3api get-bucket-location") if [[ $* == *--query* ]]; then echo None; else echo '{"LocationConstraint":null}'; fi ;;
    "s3api get-bucket-acl"|"s3api list-buckets")
      if [[ $* == *--query* ]]; then echo "$owner"; else jq -n --arg o "$owner" '{Owner:{ID:$o},Buckets:[]}'; fi ;;
    "s3api head-object") echo '{"ContentLength":100,"ServerSideEncryption":"AES256"}' ;;
    "s3api get-bucket-ownership-controls") echo '{"OwnershipControls":{"Rules":[{"ObjectOwnership":"BucketOwnerEnforced"}]}}' ;;
    "s3api list-object-versions")
      jq '{Versions:[.]}' /tmp/owned-row |
        if [[ -e /tmp/applied && $CASE != noop ]]; then
          jq --slurpfile new /tmp/new-row '.Versions[0].IsLatest=false | .Versions=$new+.Versions'
        else cat; fi ;;
    "s3api get-object")
      if [[ $3 == --bucket ]]; then cp "/fixture/console-ui/$8" "$9"; echo '{"VersionId":"owned"}'; return; fi
      local state=/tmp/empty serial=1
      if [[ $CASE == noop || -e /tmp/applied ]]; then state=/tmp/installed; fi
      if [[ $CASE != noop && -e /tmp/applied ]]; then serial=2; fi
      jq --argjson serial "$serial" '{version:4,lineage:"aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",serial:$serial,
        resources:[.values.root_module.resources[]|{mode,instances:[{attributes:.values}]}]}' "$state" > "${!#}"
      local id=owned
      if [[ $serial == 2 ]]; then id=new; fi
      if [[ ${scenario:-} == versioned-* ]]; then
        local private=YQ==
        if [[ -e /tmp/applied ]]; then
          id=new
          if [[ $scenario != versioned-identical ]]; then private=Yg==; fi
          if [[ $scenario == versioned-advance ]]; then serial=2; fi
        fi
        jq --arg data "$private" --argjson serial "$serial" \
          '.resources[0].instances[0].private=$data | .serial=$serial' "${!#}" > /tmp/version-state
        mv /tmp/version-state "${!#}"
      fi
      jq -n --arg id "$id" --argjson size "$(wc -c < "${!#}")" \
        '{Key:env.TF_STATE_KEY,IsLatest:true,VersionId:$id,ETag:("\""+$id+"\""),Size:$size}' > "/tmp/$id-row"
      jq '{VersionId,ETag,ContentLength:.Size,ServerSideEncryption:"AES256"}' "/tmp/$id-row" ;;
    "acm describe-certificate") ready_aws "$@" | jq '.Certificate.KeyAlgorithm="RSA_2048"' ;;
    *) ready_aws "$@" ;;
  esac
}
git() { if [[ $1 == rev-parse ]]; then echo "$GITHUB_SHA"; else [[ $3 == diff ]]; fi; }
terraform() {
  case "$*" in
    init*) mkdir -p "$TF_DATA_DIR" ;;
    validate*) return 0 ;;
    "plan -input=false -no-color"*) [[ $PWD == */modules/target || $PWD == */modules/lambda-package ]] ;;
    "plan -json -input=false -lock=true -lock-timeout=60s -detailed-exitcode -out=$work/review.tfplan -no-color")
      echo plan >> /tmp/trace
      cp /tmp/proposed "$work/review.tfplan"
      [[ $CASE == noop ]] || return 2 ;;
    "show -json $work/review.tfplan") cat "$work/review.tfplan" ;;
    "show -json "*.raw) if [[ $CASE == noop || -e /tmp/applied ]]; then cat /tmp/installed; else cat /tmp/empty; fi ;;
    "apply -json -input=false -lock=true -lock-timeout=60s $work/review.tfplan")
      echo apply >> /tmp/trace
      cmp /tmp/proposed "$work/review.tfplan" || exit 1
      touch /tmp/applied ;;
    *) exit 1 ;;
  esac
}
declare -f curl | sed '1s/^curl /ready_curl /' > ready-curl
source ready-curl
curl() {
  local asset=${!#}
  asset=${asset#https://console.$BASE_DOMAIN/}
  if [[ -f $work/assets/$asset ]]; then cp "$work/assets/$asset" "$work/body"; echo 200
  else (cd /tmp && ready_curl "$@"); fi
}
export -f review_api gh ready_aws basic_aws aws git terraform curl ready_curl
echo '{"values":{"root_module":{"resources":[]}}}' > empty
# Exercise the same workflow with a never-versioned state bucket. Console
# objects still use the original versioned service double.
declare -f aws gh terraform | sed -E 's/^(aws|gh|terraform) /original_\1 /' > original-services
source original-services
jq '.values.root_module.resources|=map(select(.type=="random_password")) |
  .values.root_module.resources+=[{mode:"data",address:"data.aws_region.current",values:{}}]' installed > password
terraform() {
  if [[ ${scenario:-} == password* && $* == "show -json "*.raw && ! -e /tmp/applied ]]; then
    cat /tmp/password
  else original_terraform "$@"; fi
}
gh() {
  if [[ $2 == */deploy-product.yml/runs?event=* ]]; then
    echo lookup >> /tmp/lookups
    if [[ $scenario == missing ]]; then echo '{"workflow_runs":[]}'; return; fi
  fi
  if [[ $2 == */runs/9/jobs* && $scenario == preview ]]; then
    original_gh "$@" | jq '.jobs[0].name="TEST PLAN"'
  else original_gh "$@"; fi
}
aws() {
  if [[ ${scenario:-} == standard || $1 != s3api || " $* " != *" --bucket $TF_STATE_BUCKET "* ]]; then
    if [[ $1 == s3api && $2 == list-buckets && $3 == --prefix ]]; then echo checked >> /tmp/absence; fi
    original_aws "$@"
    return
  fi
  local state=/tmp/state-fixture
  if [[ $scenario == versioned-* ]]; then
    # A new version can be written even when the plan was a no-op.
    if [[ $2 == list-object-versions ]]; then CASE=create original_aws "$@"
    else original_aws "$@"; fi
    return
  fi
  if [[ $scenario == history* ]]; then
    if [[ $2 == get-object && $* == *'--version-id prior '* ]]; then
      jq '.serial=0' "$work/before.raw" > "${!#}"
      jq -n --argjson size "$(wc -c < "${!#}")" \
        '{VersionId:"prior",ETag:"\"prior\"",ContentLength:$size,ServerSideEncryption:"AES256"} |
          if env.scenario=="history-prior-get" then .ETag="\"wrong\"" else . end'
    elif [[ $2 == list-object-versions ]]; then
      original_aws "$@" | jq --arg phase "$(wc -l < /tmp/trace)" '
        (env.TF_STATE_KEY+".tflock") as $lock |
        if env.scenario=="history-loss" and $phase=="2" then .Versions|=map(select(.IsLatest))
        elif env.scenario=="history" or env.scenario=="history-loss" then .
        else
          .Versions+=[(.Versions[-1]|.IsLatest=false|.VersionId="prior"|.ETag="\"prior\"")] |
          if env.scenario=="history-prior-id" then del(.Versions[-1].VersionId)
          elif $phase=="0" then . else
            .Versions+=[{Key:$lock,IsLatest:false,VersionId:"lock",ETag:"\"lock\"",Size:100}] |
            .DeleteMarkers=[{Key:$lock,IsLatest:true,VersionId:("released"+$phase)}] |
            if env.scenario=="history-preloss" then del(.Versions[-2])
            elif env.scenario=="history-id" then del(.Versions[-2].VersionId)
            elif env.scenario=="history-lock" then del(.Versions[-1].IsLatest)
            elif env.scenario=="history-marker" then del(.DeleteMarkers[0].VersionId)
            elif env.scenario=="history-error" then .Error={Code:"Denied"}
            elif env.scenario=="history-truncated" then .IsTruncated=true
            elif env.scenario=="history-etag" then .Versions[0].ETag="\"other\""
            elif env.scenario=="history-size" then .Versions[0].Size+=1
            elif env.scenario=="history-duplicate" then .Versions+= [.Versions[-2]]
            else . end
          end
        end'
    else original_aws "$@"; fi
    return
  fi
  case $2 in
    get-bucket-versioning)
      case $scenario in
        suspended) echo '{"Status":"Suspended"}' ;;
        unknown) echo '{"Status":"unknown"}' ;;
        malformed) echo '{' ;;
        multiple) echo '{} {}' ;;
        denied) echo '{}'; echo private-error >&2; return 1 ;;
        enabled-null) echo '{"Status":"Enabled"}' ;;
        empty) return 0 ;;
        switched) if [[ -s /tmp/trace ]]; then echo '{"Status":"Enabled"}'; else echo '{}'; fi ;;
        *) echo '{}' ;;
      esac ;;
    head-object)
      original_aws s3api get-object --region "$TF_STATE_REGION" "$state" >/dev/null
      if [[ $scenario == password* && ! -e /tmp/applied ]]; then
        jq --slurpfile p /tmp/password '.resources=[{mode:"managed",instances:[{attributes:$p[0].values.root_module.resources[0].values}]}]' \
          "$state" > "$state.new"
        mv "$state.new" "$state"
      fi
      if [[ $scenario == mutated && -s /tmp/trace || $scenario == same-serial && -e /tmp/applied ]]; then
        echo >> "$state"
      fi
      jq -n --argjson size "$(wc -c < "$state")" '{ETag:"\"tag\"",ContentLength:$size,ServerSideEncryption:"AES256"}' ;;
    get-object)
      if [[ $scenario == enabled-null ]]; then original_aws "$@" | jq '.VersionId="null"'; return; fi
      [[ $* == *'--if-match "tag" '* ]] || return 1
      cp "$state" "${!#}"
      jq -n --argjson size "$(wc -c < "$state")" '{ETag:"\"tag\"",ContentLength:$size,ServerSideEncryption:"AES256",
        VersionId:(if env.scenario=="empty" then null else "null" end)} |
        if env.scenario=="short" then .ContentLength+=1 elif env.scenario=="version" then .VersionId="owned" else . end' ;;
    list-object-versions)
      jq -n --argjson size "$(wc -c < "$state")" --argjson planned "$([[ -s /tmp/trace ]] && echo true || echo false)" '
        {Versions:[{Key:env.TF_STATE_KEY,IsLatest:true,VersionId:"null",Size:$size,ETag:"\"tag\""}]} |
        if env.scenario=="lock" then .Versions+=[{Key:(env.TF_STATE_KEY+".tflock"),IsLatest:true}]
        elif (env.scenario|startswith("never-")) and $planned then
          (env.TF_STATE_KEY+".tflock") as $lock |
          if env.scenario!="never-marker" then .Versions+=[{Key:$lock,IsLatest:false,VersionId:"lock",ETag:"\"lock\"",Size:100}] else . end |
          if env.scenario!="never-version" then .DeleteMarkers=[{Key:$lock,IsLatest:true,VersionId:"released"}] else . end
        elif env.scenario=="duplicate" then .Versions+=.Versions
        elif env.scenario=="deleted" then .DeleteMarkers=[{Key:env.TF_STATE_KEY}]
        elif env.scenario=="truncated" then .IsTruncated=true
        elif env.scenario=="etag" then .Versions[0].ETag="other" else . end' ;;
    *) original_aws "$@" ;;
  esac
}
export -f original_aws original_gh original_terraform aws gh terraform
(
  touch federated
  mkdir "$work"
  export CASE=create
  for scenario in suspended unknown malformed multiple denied short version enabled-null lock duplicate deleted truncated etag; do
    export scenario
    reject bash -euo pipefail -c 'source scripts/stack-checks.sh; snapshot before'
  done
  export scenario=empty
  TARGET=prod reject bash -euo pipefail -c 'source scripts/stack-checks.sh; snapshot before'
  OPERATION=TEARDOWN reject bash -euo pipefail -c 'source scripts/stack-checks.sh; snapshot before'
  rm -rf "$work" federated
)
echo 'state mode, read, version, lock, listing and scope refusals passed'
mkdir steps
awk '
  /^      - / {active=0; dir="."; key=($2~/^&/?substr($2,2):++n)
    if ($2~/^\*/) print substr($2,2)}
  /^        uses: aws-actions\// {print "federate"}
  /^        if: always\(\)/ {print key > "cleanup-steps"}
  /^        working-directory:/ {dir=($NF=="*stack"?"infra/terraform-stack/envs/stack":$NF)}
  /^        run: / {print key; file="steps/"key; print "cd "dir > file; active=($2=="|")
    if (!active) print substr($0,14) >> file; next}
  NF && !/^          / {active=0}
  active {print substr($0,11) >> file}
' /src/workflows/{deploy-product,terraform}.yml > sequence
[[ $(grep -cx '    environment: test' /src/workflows/terraform.yml) == 1 ]]
grep -q '^    needs: admission$' /src/workflows/terraform.yml
for trial in absent rejected unsafe stale create noop create:history create:history-loss create:empty create:password noop:unversioned \
  create:never-{version,marker,both} create:history-{released,preloss,id,lock,marker,error,truncated,etag,size,duplicate} \
  create:history-prior-{id,get} \
  noop:versioned-{identical,advance,private} \
  noop:preview noop:missing create:denied create:mutated create:switched noop:same-serial create:password-change; do
  CASE=${trial%%:*}
  export scenario=standard
  if [[ $trial == *:* ]]; then scenario=${trial#*:}; fi
  : > lookups
  : > absence
  export CASE REVIEW=approved
  unset AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN CANDIDATE ARCHIVE_SHA256 MANIFEST_SHA256 CI_RUN_ID ARTIFACT_ID PRODUCER_ATTEMPT
  [[ $CASE != absent && $CASE != rejected ]] || REVIEW=$CASE
  [[ ! -e $work ]]
  rm -f probed applied federated output
  : > trace
  : > summary
  jq '.variables.candidate.value=("1:2:"+env.DIGEST) |
    if env.CASE=="noop" then (.resource_changes[].change|=(.before=.after|.actions=["no-op"]|.after_unknown={})) |
      .output_changes[].actions=["no-op"]
    elif env.CASE=="unsafe" then .resource_changes[0].change.actions=["delete","create"] else . end' \
    full > proposed
  if [[ $scenario == password* ]]; then
    jq '(.resource_changes[]|select(.type=="random_password").change)|=
      (.actions=["no-op"]|.after_unknown={}|if env.scenario=="password-change" then .after.result="changed" else . end|.before=.after)' \
      proposed > adjusted
    mv adjusted proposed
  fi
  failed=''
  while read -r step; do
    if [[ $step == federate ]]; then
      touch federated
      export AWS_ACCESS_KEY_ID=local AWS_SECRET_ACCESS_KEY=local AWS_SESSION_TOKEN=local
      continue
    fi
    : > "$GITHUB_ENV"
    if ! bash -eo pipefail "steps/$step" > step-log 2>&1; then failed=$step; break; fi
    while IFS= read -r entry; do export "$entry"; done < "$GITHUB_ENV"
    if [[ -f output ]]; then
      export CANDIDATE="$(sed -n 's/^candidate=//p' output)" WORKSPACE_ID="$(sed -n 's/^identity=//p' output)"
    fi
  done < sequence
  echo "INSTALL $trial: ${failed:-completed}"
  if [[ -n $failed ]]; then
    while read -r step; do bash -eo pipefail "steps/$step"; done < cleanup-steps
  fi
  [[ ! -e $work ]]
  case $scenario in
    empty|password) [[ ! -s lookups && $(wc -l < absence) == 2 ]] ;;
    unversioned) [[ $(wc -l < lookups) == 2 ]] ;;
    preview|missing) [[ -n $failed && ! -s trace && ! -e applied ]]
      grep -q 'Prior successful TEST INSTALL or immutable release missing or invalid' step-log
      continue ;;
    denied) [[ -n $failed && ! -s trace && ! -e applied ]]
      grep -qx '::error::TEST INSTALL: S3 state or backend verification failed.' step-log
      continue ;;
    mutated|switched|password-change) [[ -n $failed && $(cat trace) == plan && ! -e applied ]]; continue ;;
    same-serial|history-loss) [[ -n $failed && -e applied && ! -e probed ]]; continue ;;
    versioned-private) [[ -n $failed && $(cat trace) == $'plan\napply' && -e applied && ! -e probed ]]
      grep -q 'Apply or resulting state continuity not verified' step-log
      continue ;;
    history-released) ;;
    history-prior-id|history-prior-get) [[ -n $failed && ! -s trace && ! -e applied ]]; continue ;;
    never-*|history-*) [[ -n $failed && $(cat trace) == plan && ! -e applied ]]; continue ;;
  esac
  case $CASE in
    absent|rejected) [[ $failed == authority && ! -e federated && ! -s trace ]] ;;
    unsafe) grep -qx inspect "steps/$failed"; grep -q 'replace 1' summary; [[ $(cat trace) == plan && ! -e applied ]] ;;
    stale) [[ $failed == live_controls && $(cat trace) == plan && ! -e applied ]] ;;
    *) [[ -z $failed && $(cat trace) == $'plan\napply' && -e probed && ! -e $work ]]
       [[ $(grep -Fc "$(hash proposed)" summary) == 2 ]]
       grep -q 'TEST DEPLOYED' summary ;;
  esac
  [[ ! -e $work ]]
done
