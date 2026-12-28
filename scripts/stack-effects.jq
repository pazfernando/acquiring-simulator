# Input is terraform show -json, not the streaming UI. $before is the
# provider-decoded *unrefreshed* snapshot; a missing object is never adopted.
def resources: recurse(.child_modules[]?) | .resources[]? | select(.mode=="managed");
def known: type=="string" and length>0;
def backend: IN("acl","processor","issuer","network");
def handler: {acl:"TestAcl",issuer:"TestIssuer",network:"TestNetwork",processor:"TestProcessor",
  "ws-authorizer":"WsConnectAuthorizer","ws-notifier":"WsNotifier","console-api":"Console"}[.];
def fnaddr:
  if backend then "aws_lambda_function.backend["+tojson+"]"
  elif .=="console-api" then "module.api.aws_lambda_function.console"
  else "module.ws.aws_lambda_function."+ltrimstr("ws-") end;
def config($root):
  (.address|sub("\\[.*$";"")|split(".")) as $a |
    (if $a[0]=="module" and ($a|length)==4 then $root.module_calls[$a[1]].module
     elif ($a|length)==2 then $root else error("unreviewed module") end) |
    [.resources[]|select(.mode=="managed" and .type==$a[-2] and .name==$a[-1])] |
    if length==1 then .[0] else error("unbound configuration") end;
def ref($cfg;$key;$path):
  ($cfg.expressions[$key].references//[]) as $refs |
  ($refs|index($path))!=null and all($refs[];.==$path or .==($path|split(".")|.[0:-1]|join(".")));
def bound($key;$expected):
  .change.after_unknown[$key]!=true and ($expected|known) and .change.before[$key]==$expected;
def regional: env.AWS_REGION+":"+env.AWS_ACCOUNT_ID+":";
def role($name): "arn:aws:iam::"+env.AWS_ACCOUNT_ID+":role/"+$name;
def apiaddr($n): "module.mtls_"+$n+".aws_api_gateway_rest_api.this";
def api: "module.api.aws_apigatewayv2_api.console";
def ws: "module.ws.aws_apigatewayv2_api.ws";
def auth: "module.ws.aws_apigatewayv2_authorizer.connect";
def routes: if env.TARGET=="test" then ["$connect","$disconnect","ready","subscribe","unsubscribe"] else [] end;
def grants_ok($prefix):
  def id($a): [.[]|select(.address==$a)|.values.id]|select(length==1)|.[0]|select(test("^[a-z0-9]+$"));
  def source($a): "arn:aws:execute-api:"+regional+id($a);
  source(apiaddr("acl")) as $acl | source(apiaddr("processor")) as $processor |
  source(api) as $console | source(ws) as $ws | id(auth) as $authorizer |
  ([$acl,$processor,$console,$ws]|unique|length==4) and
  ([.[]|select(.type=="aws_lambda_permission")|.values|
    [.function_name,.statement_id,(.qualifier//""),.source_arn]]|sort)==
  ([[$prefix+"acl","AllowBackendInvoke",env.TARGET,$acl+"/v1/POST/console/v1/authorizations"],
    [$prefix+"acl","AllowVersionRead",env.TARGET,$acl+"/v1/GET/version"],
    [$prefix+"processor","AllowBackendInvoke",env.TARGET,$processor+"/v1/POST/internal/sim-iso87a/v1/authorizations"],
    [$prefix+"console-api","AllowConsoleApiInvoke","",$console+"/*/*"],
    [$prefix+"ws-authorizer","AllowWsAuthorizerInvoke","",$ws+"/authorizers/"+$authorizer],
    (routes[]|[$prefix+"ws-notifier","InvokeWsLifecycle-"+ltrimstr("$"),"",$ws+"/ws/"+.])]|sort);

# Compare visible maps, including partially computed leaves and resolved state.
def environment_ok($n;$prefix;$objects):
  ("acq-"+env.TARGET) as $realm |
  ("arn:aws:lambda:"+regional+"function:"+$prefix) as $fn |
  {ENVIRONMENT:env.TARGET} as $base |
  {OIDC_ISSUER_URL:("https://auth."+env.BASE_DOMAIN+"/realms/"+$realm)} as $oidc |
  {REGISTRY_TABLE:($prefix+"registry"),JOURNAL_TABLE:($prefix+"journal"),EVENT_TABLE:($prefix+"events")} as $tables |
  (if env.TARGET=="test" then {DEMO_SUBJECT:($realm+"-console-demo")} else {} end) as $demo |
  ($base + (if ($n|backend) then {TEST_ACCOUNT:env.AWS_ACCOUNT_ID} else {} end) +
    (if $n=="network" then {ISSUER_FUNCTION:($fn+"issuer:"+env.TARGET)}
     elif $n=="issuer" then {ISSUER_TRUTH_TABLE:($prefix+"issuer-truth"),ISSUER_KEY_ARN:$objects["aws_kms_key.issuer"].arn}
     elif ($n|IN("acl","processor")) then
       $tables+$demo+$oidc+{BOUNDARY:($prefix+$n),BOOT_INSTANCE_ID:($prefix+$n),SERVICE_DOMAIN:($n+"."+env.BASE_DOMAIN),
         SERVICE_API_ID:$objects[apiaddr($n)].id,CONSOLE_SUBJECT:role($prefix+"console-api"),ACL_SUBJECT:role($prefix+"acl")}+
       (if $n=="acl" then {TEST_ACL_FQDN:("processor."+env.BASE_DOMAIN),ENABLE_LIVE_TRACE:(env.TARGET=="test"|tostring),
         VERSION_READER:("arn:aws:sts::"+env.AWS_ACCOUNT_ID+":assumed-role/"+(env.AWS_ROLE_ARN|split("/")|last)+"/terraform-"+env.TARGET+"-plan")}
        else {MASTERCARD_FUNCTION:($fn+"network:"+env.TARGET),ISSUER_KEY_ARN:$objects["aws_kms_key.issuer"].arn} end)
     elif $n=="ws-notifier" then
       {CONNECTIONS_TABLE:($prefix+"connections"),WS_MANAGEMENT_ENDPOINT:("https://ws."+env.BASE_DOMAIN)}+
       (if env.TARGET=="test" then $demo+$oidc+{CONNECTIONS_TTL_ATTRIBUTE:"expiresAt",SUBPROTOCOL_NAME:"bearer",
         EVENT_TABLE:($prefix+"events"),EVENT_STREAM_ARN:$objects["module.data.aws_dynamodb_table.this[\"events\"]"].stream_arn} else {} end)
     else $oidc+$demo+{WS_API_AUDIENCE:($realm+"-observation"),OAUTH_AUDIENCE_CONSOLE:($realm+"-console")}+
       (if $n=="ws-authorizer" then {ALLOWED_ORIGIN:("https://console."+env.BASE_DOMAIN),SUBPROTOCOL_NAME:"bearer"}
        else $tables+{TEST_ACL_FQDN:("acl."+env.BASE_DOMAIN),REGISTRY_CACHE_TTL_SECONDS:"30",HISTORY_TTL_DAYS:"7",
          EDGE_ORIGIN_VERIFY:$objects["random_password.origin_verify"].result}+
          (if env.TARGET=="test" then {TEST_ACL_ENABLED:"true"} else {} end) end)
     end)) as $expected |
  . as $vars |
  (if $vars.ISSUER_KEY_ARN!=null then ($vars.ISSUER_KEY_ARN|startswith("arn:aws:kms:"+regional+"key/")) else true end) and
  (if $vars.EVENT_STREAM_ARN!=null then ($vars.EVENT_STREAM_ARN|startswith("arn:aws:dynamodb:"+regional+"table/"+$prefix+"events/stream/")) else true end) and
  ($vars|keys)==($expected|keys) and
  all($expected|keys[]; . as $k |
    ($expected[$k]|known) and $vars[$k]==$expected[$k]);

def permission($v;$n;$objects):
  (if ($n|backend) then
     [apiaddr($n),(if $v.statement_id=="AllowVersionRead" then "/v1/GET/version"
       elif $n=="acl" then "/v1/POST/console/v1/authorizations" else "/v1/POST/internal/sim-iso87a/v1/authorizations" end)]
   elif $n=="console-api" then [api,"/*/*"]
   elif $n=="ws-authorizer" then [ws,"/authorizers/"+$objects[auth].id]
   else .address as $a | [routes[]|select($a==("module.ws.aws_lambda_permission.lifecycle["+tojson+"]") and
       $v.statement_id==("InvokeWsLifecycle-"+ltrimstr("$")))] |
       if length==1 then [ws,"/ws/"+.[0]] else error("lifecycle") end end) as $dest |
  .change.after_unknown.source_arn!=true and
  ($objects[$dest[0]].id|known) and ($n!="ws-authorizer" or ($objects[auth].id|known)) and
    $v.source_arn==("arn:aws:execute-api:"+regional+$objects[$dest[0]].id+$dest[1]);
def scoped($root;$managed;$objects;$prefix;$zip;$bucket):
  "ECC_NIST_EDWARDS25519" as $issuer_spec |
  config($root) as $cfg |
  .type as $t | .change.before as $v |
  ($v|type=="object") and $cfg.type==$t and
  .provider_name==(if $t=="terraform_data" then "terraform.io/builtin/terraform"
    else "registry.terraform.io/hashicorp/"+($t|split("_")[0]) end) and
  (if $v.tags.environment? then $v.tags.environment==env.TARGET else true end) and
  (if $t=="aws_route53_record" then $v.zone_id==env.DNS_ZONE_ID and $v.allow_overwrite==false and
      ($v.name|type=="string" and endswith("."+env.BASE_DOMAIN))
   elif $t=="aws_acm_certificate" then $v.domain_name==("*."+env.BASE_DOMAIN)
   elif $t=="aws_kms_key" then .address=="aws_kms_key.issuer" and $v.key_usage=="SIGN_VERIFY" and
      $v.customer_master_key_spec==$issuer_spec and $v.multi_region==false
   elif $t=="aws_dynamodb_table" then ($v.name|startswith($prefix)) and
      ($v.deletion_protection_enabled==true or $v.name==($prefix+"connections") or $v.name==($prefix+"assertion-replay"))
   elif $t=="aws_rds_cluster" then $v.cluster_identifier==($prefix+"keycloak") and $v.skip_final_snapshot==true and $v.deletion_protection==false
   elif $t=="aws_cloudfront_distribution" then .address=="module.console.aws_cloudfront_distribution.console" and
      $v.aliases==["console."+env.BASE_DOMAIN] and $v.enabled==true
   elif ($t|IN("aws_api_gateway_deployment","aws_api_gateway_stage")) then
      (.address|split(".")[1]) as $module |
      ("module."+$module+".") as $base |
      $objects[$base+"aws_api_gateway_rest_api.this"] as $api |
      $objects[$base+"aws_api_gateway_deployment.this"] as $deployment |
      ($module|IN("mtls_acl","mtls_processor")) and .address==($base+$t+".this") and
      $api!=null and bound("rest_api_id";$api.id) and
      (if $t=="aws_api_gateway_stage" then
         $v.stage_name=="v1" and .change.after_unknown.stage_name!=true and
         $deployment!=null and bound("deployment_id";$deployment.id)
       else true end)
   elif $t=="aws_api_gateway_base_path_mapping" then
      (.address|split(".")[1]|ltrimstr("mtls_")) as $n |
      ($n|IN("acl","processor")) and ($v.base_path//"")=="" and
      $v.domain_name==($n+"."+env.BASE_DOMAIN) and $v.stage_name=="v1" and
      bound("api_id";$objects[apiaddr($n)].id)
   elif ($t|IN("aws_api_gateway_method","aws_api_gateway_integration")) then
      (.address|split(".")[1]|ltrimstr("mtls_")) as $n |
      ($n|IN("acl","processor")) and
      bound("rest_api_id";$objects[apiaddr($n)].id) and
      (if $cfg.name=="version" then $n=="acl" and .index==0 and $v.http_method=="GET"
       else $v.http_method=="POST" and $cfg.name==(if $t=="aws_api_gateway_method" then "proxy_any" else "proxy" end) end) and
      (if $t=="aws_api_gateway_method" then $v.authorization=="AWS_IAM" and ($v.authorizer_id//"")==""
       else $v.type=="AWS_PROXY" and $v.integration_http_method=="POST" and ($v.credentials//"")=="" and
        $v.uri==("arn:aws:apigateway:"+env.AWS_REGION+":lambda:path/2015-03-31/functions/arn:aws:lambda:"+
          regional+"function:"+$prefix+$n+":"+env.TARGET+"/invocations") end)
   elif $t=="aws_api_gateway_authorizer" then false
   elif $t=="aws_apigatewayv2_api_mapping" then
      (if .address=="module.ws.aws_apigatewayv2_api_mapping.ws" then ["ws","ws"]
       elif .address=="module.api.aws_apigatewayv2_api_mapping.console" then ["api","console"]
       else error("mapping") end) as $m |
      ref($cfg;"domain_name";"aws_apigatewayv2_domain_name."+$m[1]+".id") and
      ref($cfg;"api_id";"aws_apigatewayv2_api."+$m[1]+".id") and
      bound("api_id";$objects[if $m[0]=="ws" then ws else api end].id) and
      ($v.api_mapping_key//"")=="" and
      (if $m[0]=="ws" then bound("stage";"ws")
       else bound("stage";"$default") end) and
      $v.domain_name==($m[0]+"."+env.BASE_DOMAIN)
   elif $t=="aws_apigatewayv2_domain_name" then
      $v.domain_name==((if $cfg.name=="ws" then "ws." else "api." end)+env.BASE_DOMAIN)
   elif $t=="aws_lambda_event_source_mapping" then env.TARGET=="test" and .address=="module.ws.aws_lambda_event_source_mapping.events[0]" and
      ref($cfg;"function_name";"aws_lambda_function.notifier.arn") and ref($cfg;"event_source_arn";"var.test_live.event_stream") and
      .change.after_unknown.event_source_arn!=true and
      ($v.event_source_arn|startswith("arn:aws:dynamodb:"+env.AWS_REGION+":"+env.AWS_ACCOUNT_ID+":table/"+$prefix+"events/stream/")) and
      $v.function_name==("arn:aws:lambda:"+env.AWS_REGION+":"+env.AWS_ACCOUNT_ID+":function:"+$prefix+"ws-notifier")
   elif $t=="aws_lambda_function" then
      ($v.function_name|ltrimstr($prefix)) as $n |
      .address==($n|fnaddr) and $v.function_name==($prefix+$n) and $v.code_sha256==$zip and
      $v.arn==("arn:aws:lambda:"+regional+"function:"+$v.function_name) and
      (.change.after_unknown.environment[0].variables//{}) as $u |
      ($v.environment|length==1) and
      ($v.environment[0].variables|environment_ok($n;$prefix;$objects)) and
      ($u|any(..;.==true)|not) and
      $v.handler==("com.acquiring.simulator.adapter.aws."+($n|handler)+"Handler::handleRequest") and
      $v.runtime=="java25" and $v.architectures==["arm64"] and ($v.layers//[])==[] and
      $v.publish==($n|backend) and $v.memory_size==(if ($n|startswith("ws-")) then 512 else 1024 end) and
      $v.timeout==(if ($n|backend) then 40 elif $n=="ws-authorizer" then 10 else 15 end) and
      ([$managed[]|select(.type=="aws_iam_role" and
         .change.before.name==$v.function_name)]|length==1) and
      .change.after_unknown.role!=true and $v.role==("arn:aws:iam::"+env.AWS_ACCOUNT_ID+":role/"+$v.function_name)
   elif $t=="aws_lambda_alias" then ($v.function_name|ltrimstr($prefix)) as $n |
      ($n|backend) and $v.function_name==($prefix+$n) and $v.name==env.TARGET and
      .address==("aws_lambda_alias.backend["+($n|tojson)+"]") and ($v.routing_config//[])==[] and
      ref($cfg;"function_name";"each.value.function_name") and ref($cfg;"function_version";"each.value.version") and
      (if .change.after_unknown.function_version==true then $v.function_version==null
       else ($v.function_version|test("^[1-9][0-9]*$")) and any($managed[];.address==($n|fnaddr) and
         .change.before.version==$v.function_version) end)
   elif $t=="aws_lambda_permission" then $v.principal=="apigateway.amazonaws.com" and $v.action=="lambda:InvokeFunction" and
      .change.after_unknown.qualifier!=true and ($v.function_name|startswith($prefix)) and
      ($v.function_name|ltrimstr($prefix)) as $n |
      (if .address=="aws_lambda_permission.backend[\"version\"]" then $n=="acl" and $v.statement_id=="AllowVersionRead"
       elif .address=="module.api.aws_lambda_permission.apigw" then $n=="console-api" and $v.statement_id=="AllowConsoleApiInvoke"
       elif .address=="module.ws.aws_lambda_permission.authorizer" then $n=="ws-authorizer" and $v.statement_id=="AllowWsAuthorizerInvoke"
       elif (.address|startswith("module.ws.aws_lambda_permission.lifecycle[")) then $n=="ws-notifier" and
         ($v.statement_id|test("^InvokeWsLifecycle-(connect|disconnect|ready|subscribe|unsubscribe)$"))
       else ($n|IN("acl","processor")) and .address==("aws_lambda_permission.backend["+($n|tojson)+"]") and
         $v.statement_id=="AllowBackendInvoke" end) and
      (if ($n|backend) then $v.qualifier==env.TARGET else $v.qualifier==null end) and
      permission($v;$n;$objects)
   elif $t=="aws_iam_role" then ($v.name|startswith($prefix))
   elif $t=="aws_s3_bucket" then $v.bucket==$bucket and $v.force_destroy==false
   elif ($t|startswith("aws_s3_")) then
      (if $t!="aws_s3_object" then true
       elif .address=="module.console.aws_s3_object.config" then $v.key=="config.json"
       elif .address=="aws_s3_object.console_index" then $v.key=="index.html"
       else ($v.key|IN("auth/callback.html","styles.css","js/app.js","js/form.js","js/live-trace.js","js/render.js",
         "js/server-history.js","js/session-history.js","js/token/callback-page.js","js/token/dev-stub-provider.js",
         "js/token/oidc-browser-flow.js","js/token/oidc-callback.js","js/token/oidc-issuer.js","js/token/oidc-pkce-client.js")) and
         .index==$v.key and .address==("aws_s3_object.console_asset["+($v.key|tojson)+"]") end) and
      $v.bucket==$bucket
   else ($t|IN("aws_route53_zone","aws_iam_openid_connect_provider","aws_s3_bucket_object","aws_iam_user")|not) end);
def effects($before;$zip;$prefix;$bucket):
.configuration.root_module as $root |
[$before[0].values.root_module|resources] as $old |
(.resource_changes|map(select(.mode=="managed"))) as $managed |
($managed|map({key:.address,value:.change.before})|from_entries) as $objects |
(.complete==true and .errored==false and (.format_version|startswith("1.")) and
 .terraform_version=="1.17.2" and ((has("resource_drift")|not) or .resource_drift==[]) and
 (.deferred_changes//[])==[] and (.action_invocations//[])==[] and (.import_changes//[])==[] and
 .variables.environment.value==env.TARGET and .variables.state_key.value==env.TF_STATE_KEY and
 .variables.aws_account_id.value==env.AWS_ACCOUNT_ID and .variables.aws_region.value==env.AWS_REGION and
 .variables.aws_role_arn.value==env.AWS_ROLE_ARN and .variables.base_domain.value==env.BASE_DOMAIN and
 .variables.dns_zone_id.value==env.DNS_ZONE_ID and .variables.candidate.value==env.TF_VAR_candidate and
 .variables.state_bucket_arn.value==("arn:aws:s3:::"+env.TF_STATE_BUCKET) and
 ((.resource_changes|map(.address))|length==(unique|length)) and
 ([$managed[]|select(.type=="aws_lambda_alias")]|length==4) and
 ([$managed[]|select(.type=="aws_lambda_permission")]|length==(5+(routes|length))) and
 ([$managed[]|select(.change.before!=null)|.address]|sort)==($old|map(.address)|sort) and
 ([$managed[]|select(.type=="aws_lambda_function")|.change.before.function_name]|sort)==
  (["acl","processor","issuer","network","console-api","ws-authorizer","ws-notifier"]|map($prefix+.)|sort) and
 ([$managed[]|select(.type=="aws_dynamodb_table")|.change.before.name]|sort)==
   (["journal","events","issuer-truth","registry","connections","assertion-replay"]|map($prefix+.)|sort) and
 ([$managed[]|select(.type=="aws_kms_key")]|length==1) and
 ([$managed[]|select(.type=="aws_s3_bucket")]|length==1) and
 ([$managed[]|select(.type=="aws_s3_object")]|length==16) and
 all(.resource_changes[];
   (has("previous_address") or has("deposed") or (.change|has("importing"))|not) and
   (if .mode=="data" then (.change.actions==["read"] or .change.actions==["no-op"] or .change.actions==["delete"])
    elif .mode=="managed" then
      . as $r | scoped($root;$managed;$objects;$prefix;$zip;$bucket) and
      (if .change.before!=null then any($old[]; .address==$r.address and .type==$r.type and .values.id==$r.change.before.id and (.values.id|known)) else true end) and
      .change.actions==["delete"] and .change.after==null
    else false end)) and
 all(.output_changes[]; .actions==["delete"] or .actions==["no-op"]));

def serving($prefix):
  (map(select(.address!=null)|{key:.address,value:.values})|from_entries) as $objects |
  grants_ok($prefix) and
  all(.[]|select(.type=="aws_lambda_function"); .values as $v |
    ($v.function_name|ltrimstr($prefix)) as $n |
    .address==($n|fnaddr) and $v.handler==("com.acquiring.simulator.adapter.aws."+($n|handler)+"Handler::handleRequest") and
    $v.publish==($n|backend) and $v.timeout==(if ($n|backend) then 40 elif $n=="ws-authorizer" then 10 else 15 end) and
    $v.memory_size==(if ($n|startswith("ws-")) then 512 else 1024 end) and
    ($v.environment|length==1) and ($v.environment[0].variables|environment_ok($n;$prefix;$objects))) and
  ([.[]|select(.type=="aws_lambda_function")]|length==7);

# Default invocation always inspects a plan. The other input is a decoded
# state inventory, never a plan or a source of mode selection.
$ARGS.named as $args |
if $args.inventory==true then type=="array" and serving($args.prefix)
else type=="object" and ($args.before|length==1) and $args.remove==true and
  effects($args.before;$args.zip;$args.prefix;$args.bucket)
end
