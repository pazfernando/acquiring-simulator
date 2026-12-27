# Input is terraform show -json, not the streaming UI. $before is the
# provider-decoded *unrefreshed* snapshot; a missing object is never adopted.
def resources: recurse(.child_modules[]?) | .resources[]? | select(.mode=="managed");
def clean: length==0 or (length==1 and .[0].address=="random_password.origin_verify");
def known: type=="string" and length>0;
def stable($fields):
  .change as $c | all($fields[]; . as $k |
    $c.before[$k]!=null and $c.after[$k]==$c.before[$k] and
    ([$c.after_unknown[$k]|..|select(.==true)]|length==0));
def update($zip;$bucket):
  .change as $c |
  (if .type=="aws_lambda_function" then
     stable(["function_name","arn","role","handler","runtime","architectures","environment","timeout","memory_size"]) and
     $c.after.code_sha256==$zip
   elif .type=="aws_lambda_alias" then stable(["name","function_name","arn"]) and $c.after.name==env.TARGET
   elif .type=="aws_s3_object" then stable(["bucket","key","server_side_encryption"]) and
     $c.after.bucket==$bucket and ($c.after.content_base64|known)
   else false end) and (
  (if .type=="aws_lambda_function" then ["code_sha256","last_modified","version","qualified_arn","qualified_invoke_arn","source_code_size","signing_job_arn","signing_profile_version_arn","source_code_hash"]
   elif .type=="aws_lambda_alias" then ["function_version"]
   else ["content_base64","etag","version_id","checksum_sha256","checksum_sha1","checksum_crc32","checksum_crc32c","checksum_crc64nvme"] end) as $allowed |
  all((($c.before+$c.after+$c.after_unknown)|keys[]) ; . as $k |
    ($allowed|index($k))!=null or ($c.before[$k]==$c.after[$k] and ([$c.after_unknown[$k]|..|select(.==true)]|length==0))));
def backend: IN("acl","processor","issuer","network");
def handler: {acl:"TestAcl",issuer:"TestIssuer",network:"TestNetwork",processor:"TestProcessor",
  "ws-authorizer":"WsConnectAuthorizer","ws-notifier":"WsNotifier","console-api":"Console"}[.];
def fnaddr:
  if backend then "aws_lambda_function.backend["+tojson+"]"
  elif .=="console-api" then "module.api.aws_lambda_function.console"
  else "module.ws.aws_lambda_function."+ltrimstr("ws-") end;
# TEST INSTALL diagnostics are exit codes only. Never pass plan data to halt_error.
def installing: env.TARGET=="test" and env.OPERATION=="INSTALL" and $ARGS.named.remove==false;
def invalid: "" | halt_error(21);
def unbound: "" | halt_error(22);
def binding(f): if installing then try f catch unbound else f end;
def refs(f):
  binding(f) |
  if installing and (type!="array" or length==0 or any(.[];known|not)) then unbound else . end;
def config($root):
  (.address|sub("\\[.*$";"")|split(".")) as $a |
  binding(
    (if $a[0]=="module" and ($a|length)==4 then $root.module_calls[$a[1]].module
     elif ($a|length)==2 then $root else error("unreviewed module") end) |
    if installing and (.resources|type!="array") then unbound else . end |
    [.resources[]|select(.mode=="managed" and .type==$a[-2] and .name==$a[-1])] |
    if length==1 then .[0] else error("unbound configuration") end);
def ref($cfg;$key;$path):
  refs($cfg.expressions[$key].references//[]) as $refs |
  ($refs|index($path))!=null and all($refs[];.==$path or .==($path|split(".")|.[0:-1]|join(".")));
def bound($cfg;$key;$expected;$path):
  if .change.after_unknown[$key]==true then
    .change.actions==["create"] and .change.after[$key]==null and ref($cfg;$key;$path)
  else ($expected|known) and (if .change.actions==["delete"] then .change.before else .change.after end)[$key]==$expected end;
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
def environment_ok($n;$prefix;$objects;$unknown;$managed):
  # A null lookup alone cannot distinguish a computed field from absent evidence.
  def computed($address;$field):
    $objects[$address]!=null and $objects[$address][$field]==null and
    (if installing then any($managed[]; .address==$address and .change.after_unknown[$field]==true)
     else true end);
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
  . as $vars | ($unknown//{}) as $u |
  (if $vars.ISSUER_KEY_ARN!=null then ($vars.ISSUER_KEY_ARN|startswith("arn:aws:kms:"+regional+"key/")) else true end) and
  (if $vars.EVENT_STREAM_ARN!=null then ($vars.EVENT_STREAM_ARN|startswith("arn:aws:dynamodb:"+regional+"table/"+$prefix+"events/stream/")) else true end) and
  (($vars+$u)|keys)==($expected|keys) and
  all($expected|keys[]; . as $k |
    if $u[$k]==true then $vars[$k]==null and
      (if $k=="ACL_SUBJECT" then
         if installing then "module.mtls_acl.aws_iam_role.backend" as $acl |
           $objects[$acl].name==($prefix+"acl") and computed($acl;"arn")
         else true end
       elif $k=="SERVICE_API_ID" then computed(apiaddr($n);"id")
       elif $k=="ISSUER_KEY_ARN" then computed("aws_kms_key.issuer";"arn")
       elif $k=="EVENT_STREAM_ARN" then computed("module.data.aws_dynamodb_table.this[\"events\"]";"stream_arn")
       elif $k=="EDGE_ORIGIN_VERIFY" then computed("random_password.origin_verify";"result")
       else false end)
    else ($expected[$k]|known) and $vars[$k]==$expected[$k] end);

def opaque: "" | halt_error(20);
def output_ref($call;$key;$path):
  ref({expressions: {value:$call.module.outputs[$key].expression}};"value";$path);

# The reviewed checkout supplies the local expression Terraform omits.
# Require evidence for every dynamic input, with at least one pending value.
def opaque_sources($root;$managed;$prefix;$n):
  def source($addr;$type;$field;identity;resolved):
    [$managed[]|select(.address==$addr)] |
    if length!=1 then opaque else .[0] end |
    .change.after_unknown as $mask |
    if .type!=$type or .provider_name!=("registry.terraform.io/hashicorp/"+($type|split("_")[0])) or
       .change.actions!=["create"] or .change.before!=null or
       (.change.after | with_entries(select($mask[.key]==null or $mask[.key]==false)) | identity | not) then opaque
    elif .change.after_unknown[$field]==true and .change.after[$field]==null then true
    elif ((.change.after_unknown|has($field)|not) or .change.after_unknown[$field]==false) and
         (.change.after[$field]|known and resolved) then false
    else opaque end;
  $root.module_calls as $calls |
  [(select($n|IN("acl","processor")) |
     if $calls["mtls_"+$n].module.outputs.api_id!=null and
        output_ref($calls["mtls_"+$n];"api_id";"aws_api_gateway_rest_api.this.id") and
        output_ref($calls.mtls_acl;"backend_role";"aws_iam_role.backend.arn") then
       source(apiaddr($n);"aws_api_gateway_rest_api";"id";
         .name==($prefix+$n+"-mtls") and .disable_execute_api_endpoint==true;test("^[a-z0-9]+$")),
       source("module.mtls_acl.aws_iam_role.backend";"aws_iam_role";"arn";.name==($prefix+"acl");.==role($prefix+"acl"))
     else opaque end),
   (select($n|IN("issuer","processor")) |
     source("aws_kms_key.issuer";"aws_kms_key";"arn";.description=="TEST Operation A issuer decisions";
       startswith("arn:aws:kms:"+regional+"key/"))),
   (select($n=="console-api") |
     if ref($calls.api;"edge_origin_verify";"random_password.origin_verify.result") then
       source("random_password.origin_verify";"random_password";"result";.length==48 and .special==false;false)
     else opaque end),
   (select($n=="ws-notifier") |
     "aws_dynamodb_table.this[\"events\"]" as $table |
     if (refs($calls.ws.expressions.test_live.references)|index("module.data.event_stream_arn")!=null and
         (. - ["local.live_trace","module.data.event_table","module.data","module.data.table_arns",
               "module.data.table_arns[\"events\"]","module.data.event_stream_arn","local.connections_ttl"])==[]) and
        (refs($calls.data.module.outputs.event_stream_arn.expression.references)|
          index($table+".stream_arn")!=null and (. - [$table+".stream_arn",$table,"aws_dynamodb_table.this"])==[]) then
       source("module.data."+$table;"aws_dynamodb_table";"stream_arn";
         .name==($prefix+"events") and .stream_enabled==true and .stream_view_type=="KEYS_ONLY";false)
     else opaque end)] | any;

def environment_mask($v):
  def block: type=="array" and length==1 and (.[0]|type=="object");
  if installing|not then .change.after_unknown.environment[0].variables//{}
  else
    .change.after_unknown as $mask |
    if ($v.environment|block|not) or
       (($mask|has("environment")) and ($mask.environment|block|not)) then invalid
    else ($mask.environment[0]//{}) as $env |
      (if $env|has("variables") then $env.variables else {} end) as $u |
      if $u==true then
        if $v.environment[0].variables==null and .change.actions==["create"] then true else opaque end
      elif ($u|type!="object") or ($v.environment[0].variables|type!="object") or
           any($u[];type!="boolean") or
           any($v.environment[0].variables[]; .!=null and type!="string") then invalid
      else $u end
    end
  end;

def pending($managed;$addr;$field):
  any($managed[];.address==$addr and .change.actions==["create"] and
    .change.after[$field]==null and .change.after_unknown[$field]==true);
def roleaddr:
  {acl:"module.mtls_acl.aws_iam_role.backend",processor:"module.mtls_processor.aws_iam_role.backend",
   network:"module.mtls_processor.aws_iam_role.producer",issuer:"module.mtls_acl.aws_iam_role.producer",
   "console-api":"module.api.aws_iam_role.console","ws-notifier":"module.ws.aws_iam_role.notifier",
   "ws-authorizer":"module.ws.aws_iam_role.authorizer"}[.];
def permission($root;$cfg;$v;$n;$objects;$managed):
  (if ($n|backend) then
     [apiaddr($n),(if $v.statement_id=="AllowVersionRead" then "/v1/GET/version"
       elif $n=="acl" then "/v1/POST/console/v1/authorizations" else "/v1/POST/internal/sim-iso87a/v1/authorizations" end)]
   elif $n=="console-api" then [api,"/*/*"]
   elif $n=="ws-authorizer" then [ws,"/authorizers/"+$objects[auth].id]
   else .address as $a | [routes[]|select($a==("module.ws.aws_lambda_permission.lifecycle["+tojson+"]") and
       $v.statement_id==("InvokeWsLifecycle-"+ltrimstr("$")))] |
       if length==1 then [ws,"/ws/"+.[0]] elif installing then unbound else error("lifecycle") end end) as $dest |
  if .change.after_unknown.source_arn==true then
    .change.actions==["create"] and $v.source_arn==null and $objects[$dest[0]]!=null and
    (if installing then
       pending($managed;$dest[0];"execution_arn") and
       (($objects[$dest[0]].id|known) or pending($managed;$dest[0];"id")) and
       (if ($n|backend) then output_ref($root.module_calls["mtls_"+$n];"execution_arn";"aws_api_gateway_rest_api.this.execution_arn")
        elif $n=="console-api" then $objects[api].protocol_type=="HTTP"
        else $objects[ws].protocol_type=="WEBSOCKET" and
          ($n!="ws-authorizer" or ($objects[auth].id|known) or pending($managed;auth;"id")) end)
     else true end) and
    (if ($n|backend) then ref($cfg;"source_arn";"each.value.source") and
       (refs($cfg.for_each_expression.references)|index("module.mtls_"+$n+".execution_arn")!=null and
        all(.[];test("^module\\.mtls_(acl|processor)(\\.execution_arn)?$")))
     elif $n=="console-api" then ref($cfg;"source_arn";"aws_apigatewayv2_api.console.execution_arn")
     else refs($cfg.expressions.source_arn.references) as $r |
       (["aws_apigatewayv2_api.ws.execution_arn"]+
         (if $n=="ws-authorizer" then ["aws_apigatewayv2_authorizer.connect.id"] else ["each.key","var.stage_name"] end)) as $refs |
       ($refs-$r)==[] and ($r-$refs-["aws_apigatewayv2_api.ws","aws_apigatewayv2_authorizer.connect","each"])==[] end)
  else ($objects[$dest[0]].id|known) and ($n!="ws-authorizer" or ($objects[auth].id|known)) and
    $v.source_arn==("arn:aws:execute-api:"+regional+$objects[$dest[0]].id+$dest[1]) end;
def scoped($root;$managed;$objects;$prefix;$zip;$bucket;$remove):
  "ECC_NIST_EDWARDS25519" as $issuer_spec |
  config($root) as $cfg |
  .type as $t | (if $remove then .change.before else .change.after end) as $v |
  ($v|type=="object") and $cfg.type==$t and
  .provider_name==(if $t=="terraform_data" then "terraform.io/builtin/terraform"
    else "registry.terraform.io/hashicorp/"+($t|split("_")[0]) end) and
  (if $remove then true else
    .change.after_unknown as $unknown |
    (if installing and .address=="module.keycloak.aws_lb.keycloak" and $t=="aws_lb" and $unknown.zone_id==true then
       $root.module_calls.keycloak as $kc |
       ([$root.resources[]|select(.mode=="managed" and .type=="aws_route53_record" and .name=="auth_a")]) as $dns |
       $objects["aws_route53_record.auth_a"] as $record |
       .change.actions==["create"] and $v.zone_id==null and $v.name==($prefix+"kc") and $v.load_balancer_type=="application" and
       $record.name==("auth."+env.BASE_DOMAIN) and $record.type=="A" and
       all($record.alias[]?; .zone_id==null and (.name==null or .name==$v.dns_name)) and
       output_ref($kc;"alb_zone_id";"aws_lb.keycloak.zone_id") and output_ref($kc;"alb_dns_name";"aws_lb.keycloak.dns_name") and
       ($dns|length==1) and ($dns[0].expressions.alias|length==1) and
       ref({expressions:$dns[0].expressions.alias[0]};"zone_id";"module.keycloak.alb_zone_id") and
       ref({expressions:$dns[0].expressions.alias[0]};"name";"module.keycloak.alb_dns_name")
     else ([$unknown.zone_id|..|select(.==true)]|length==0) end) and
    all(["code_sha256","key","deletion_protection_enabled","deletion_protection",
         "skip_final_snapshot","allow_overwrite","force_destroy","key_usage","customer_master_key_spec","multi_region",
         (if $t!="aws_lambda_event_source_mapping" then "function_name" else empty end),
         (if ($t|IN("aws_cloudfront_distribution","aws_apigatewayv2_api_mapping")|not) then "domain_name" else empty end)][];
      . as $k | ([$unknown[$k]|..|select(.==true)]|length==0)) end) and
  (if $v.tags.environment? then $v.tags.environment==env.TARGET else true end) and
  (if $t=="aws_route53_record" then $v.zone_id==env.DNS_ZONE_ID and $v.allow_overwrite==false and
      (($v.name|type=="string" and endswith("."+env.BASE_DOMAIN)) or
       ($remove==false and .address=="aws_route53_record.validation[0]" and .change.actions==["create"]))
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
      $api!=null and bound($cfg;"rest_api_id";$api.id;"aws_api_gateway_rest_api.this.id") and
      (if $t=="aws_api_gateway_stage" then
         $v.stage_name=="v1" and .change.after_unknown.stage_name!=true and
         $deployment!=null and bound($cfg;"deployment_id";$deployment.id;"aws_api_gateway_deployment.this.id")
       else true end)
   elif $t=="aws_api_gateway_base_path_mapping" then
      (.address|split(".")[1]|ltrimstr("mtls_")) as $n |
      ($n|IN("acl","processor")) and ($v.base_path//"")=="" and
      $v.domain_name==($n+"."+env.BASE_DOMAIN) and $v.stage_name=="v1" and
      bound($cfg;"api_id";$objects[apiaddr($n)].id;"aws_api_gateway_rest_api.this.id")
   elif ($t|IN("aws_api_gateway_method","aws_api_gateway_integration")) then
      (.address|split(".")[1]|ltrimstr("mtls_")) as $n |
      ($n|IN("acl","processor")) and
      bound($cfg;"rest_api_id";$objects[apiaddr($n)].id;"aws_api_gateway_rest_api.this.id") and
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
       elif installing then unbound else error("mapping") end) as $m |
      ref($cfg;"domain_name";"aws_apigatewayv2_domain_name."+$m[1]+".id") and
      ref($cfg;"api_id";"aws_apigatewayv2_api."+$m[1]+".id") and
      bound($cfg;"api_id";$objects[if $m[0]=="ws" then ws else api end].id;"aws_apigatewayv2_api."+$m[1]+".id") and
      ($v.api_mapping_key//"")=="" and
      (if $m[0]=="ws" then bound($cfg;"stage";"ws";"aws_apigatewayv2_stage.ws.id")
       else bound($cfg;"stage";"$default";"aws_apigatewayv2_stage.default.id") end) and
      ($v.domain_name==($m[0]+"."+env.BASE_DOMAIN) or
        (.change.actions==["create"] and .change.after_unknown.domain_name==true and $v.domain_name==null))
   elif $t=="aws_apigatewayv2_domain_name" then
      $v.domain_name==((if $cfg.name=="ws" then "ws." else "api." end)+env.BASE_DOMAIN)
   elif $t=="aws_lambda_event_source_mapping" then env.TARGET=="test" and .address=="module.ws.aws_lambda_event_source_mapping.events[0]" and
      ref($cfg;"function_name";"aws_lambda_function.notifier.arn") and ref($cfg;"event_source_arn";"var.test_live.event_stream") and
      (if .change.after_unknown.event_source_arn==true then .change.actions==["create"] and $v.event_source_arn==null
       else ($v.event_source_arn|startswith("arn:aws:dynamodb:"+env.AWS_REGION+":"+env.AWS_ACCOUNT_ID+":table/"+$prefix+"events/stream/")) end) and
      ($v.function_name==("arn:aws:lambda:"+env.AWS_REGION+":"+env.AWS_ACCOUNT_ID+":function:"+$prefix+"ws-notifier") or
       (.change.actions==["create"] and .change.after_unknown.function_name==true and $v.function_name==null))
   elif $t=="aws_lambda_function" then
      ($v.function_name|ltrimstr($prefix)) as $n |
      .address==($n|fnaddr) and $v.function_name==($prefix+$n) and $v.code_sha256==$zip and
      ($v.arn==("arn:aws:lambda:"+regional+"function:"+$v.function_name) or
       (.change.actions==["create"] and .change.after_unknown.arn==true and $v.arn==null)) and
      environment_mask($v) as $u |
      ($v.environment|length==1) and
      (if installing and $u==true then
         if opaque_sources($root;$managed;$prefix;$n) then true else opaque end
       else ($v.environment[0].variables|environment_ok($n;$prefix;$objects;$u;$managed)) end) and
      (if ($u|any(..;.==true)) then .change.actions==["create"] and
         (if installing and (binding($cfg.expressions.environment)|type!="array" or length!=1) then unbound
          elif ($n|backend) then ref({expressions:$cfg.expressions.environment[0]};"variables";"each.value.env") and
           refs($cfg.for_each_expression.references)==["local.backends"]
         elif $n=="console-api" then ($u==true or ($u|keys)==["EDGE_ORIGIN_VERIFY"]) and
            (refs($cfg.expressions.environment[0].variables.references)|index("var.edge_origin_verify")!=null)
         else $n=="ws-notifier" and ($u==true or ($u|keys)==["EVENT_STREAM_ARN"]) and
            (refs($cfg.expressions.environment[0].variables.references)|index("var.test_live.event_stream")!=null) end)
       else true end) and
      $v.handler==("com.acquiring.simulator.adapter.aws."+($n|handler)+"Handler::handleRequest") and
      $v.runtime=="java25" and $v.architectures==["arm64"] and ($v.layers//[])==[] and
      $v.publish==($n|backend) and $v.memory_size==(if ($n|startswith("ws-")) then 512 else 1024 end) and
      $v.timeout==(if ($n|backend) then 40 elif $n=="ws-authorizer" then 10 else 15 end) and
      ([$managed[]|select(.type=="aws_iam_role" and
         (if $remove then .change.before else .change.after end).name==$v.function_name)]|length==1) and
      (if .change.after_unknown.role==true then .change.actions==["create"] and $v.role==null and
        (if installing then ($n|roleaddr) as $addr |
          $objects[$addr].name==$v.function_name and pending($managed;$addr;"arn")
         else true end) and
        (if ($n|backend) then ref($cfg;"role";"each.value.role")
         else ref($cfg;"role";"aws_iam_role."+$cfg.name+".arn") end)
       else $v.role==("arn:aws:iam::"+env.AWS_ACCOUNT_ID+":role/"+$v.function_name) end)
   elif $t=="aws_lambda_alias" then ($v.function_name|ltrimstr($prefix)) as $n |
      ($n|backend) and $v.function_name==($prefix+$n) and $v.name==env.TARGET and
      .address==("aws_lambda_alias.backend["+($n|tojson)+"]") and ($v.routing_config//[])==[] and
      ref($cfg;"function_name";"each.value.function_name") and ref($cfg;"function_version";"each.value.version") and
      (if .change.after_unknown.function_version==true then .change.actions!=["no-op"] and $v.function_version==null and
         (if installing then refs($cfg.for_each_expression.references)==["aws_lambda_function.backend"] and
           any($managed[];.address==($n|fnaddr) and .change.after.publish==true and
             .change.after.version==null and .change.after_unknown.version==true and .change.actions!=["no-op"])
          else true end)
       else ($v.function_version|test("^[1-9][0-9]*$")) and any($managed[];.address==($n|fnaddr) and
         (if $remove then .change.before else .change.after end).version==$v.function_version) end)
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
      permission($root;$cfg;$v;$n;$objects;$managed)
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
      ($v.bucket==$bucket or
      ($remove==false and .change.actions==["create"] and .change.after_unknown.bucket==true and
      (if (.address|startswith("module.console.aws_s3_")) then ref($cfg;"bucket";"aws_s3_bucket.console.id")
       else (.address|startswith("aws_s3_object.console_")) and ref($cfg;"bucket";"module.console.console_bucket_name") end)))
   else ($t|IN("aws_route53_zone","aws_iam_openid_connect_provider","aws_s3_bucket_object","aws_iam_user")|not) end);
def effects($before;$zip;$prefix;$bucket;$remove):
.configuration.root_module as $root |
[$before[0].values.root_module|resources] as $old |
(.resource_changes|map(select(.mode=="managed"))) as $managed |
($managed|map({key:.address,value:(if $remove then .change.before else .change.after end)})|from_entries) as $objects |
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
 ([$managed[]|select(.type=="aws_lambda_function")|(if $remove then .change.before else .change.after end).function_name]|sort)==
  (["acl","processor","issuer","network","console-api","ws-authorizer","ws-notifier"]|map($prefix+.)|sort) and
 ([$managed[]|select(.type=="aws_dynamodb_table")|(if $remove then .change.before else .change.after end).name]|sort)==
   (["journal","events","issuer-truth","registry","connections","assertion-replay"]|map($prefix+.)|sort) and
 ([$managed[]|select(.type=="aws_kms_key")]|length==1) and
 ([$managed[]|select(.type=="aws_s3_bucket")]|length==1) and
 ([$managed[]|select(.type=="aws_s3_object")]|length==16) and
 all(.resource_changes[];
   (has("previous_address") or has("deposed") or (.change|has("importing"))|not) and
   (if .mode=="data" then (.change.actions==["read"] or .change.actions==["no-op"] or ($remove and .change.actions==["delete"]))
    elif .mode=="managed" then
      . as $r | scoped($root;$managed;$objects;$prefix;$zip;$bucket;$remove) and
      (if .change.before!=null then any($old[]; .address==$r.address and .type==$r.type and .values.id==$r.change.before.id and (.values.id|known)) else true end) and
      (if $remove then .change.actions==["delete"] and .change.after==null
       elif .change.actions==["create"] then .change.before==null and ($old|clean)
       elif .change.actions==["no-op"] then .change.before==.change.after and .change.before!=null
       elif .change.actions==["update"] then ($old|clean|not) and update($zip;$bucket)
       else false end)
    else false end)) and
 all(.output_changes[]; if $remove then .actions==["delete"] or .actions==["no-op"]
   else .actions==["create"] or .actions==["no-op"] end));

def serving($prefix):
  (map(select(.address!=null)|{key:.address,value:.values})|from_entries) as $objects |
  grants_ok($prefix) and
  all(.[]|select(.type=="aws_lambda_function"); .values as $v |
    ($v.function_name|ltrimstr($prefix)) as $n |
    .address==($n|fnaddr) and $v.handler==("com.acquiring.simulator.adapter.aws."+($n|handler)+"Handler::handleRequest") and
    $v.publish==($n|backend) and $v.timeout==(if ($n|backend) then 40 elif $n=="ws-authorizer" then 10 else 15 end) and
    $v.memory_size==(if ($n|startswith("ws-")) then 512 else 1024 end) and
    ($v.environment|length==1) and ($v.environment[0].variables|environment_ok($n;$prefix;$objects;{};[]))) and
  ([.[]|select(.type=="aws_lambda_function")]|length==7);

# Default invocation always inspects a plan. The other input is a decoded
# state inventory, never a plan or a source of mode selection.
$ARGS.named as $args |
if $args.inventory==true then type=="array" and serving($args.prefix)
elif installing and (type!="object" or (.output_changes|type!="object") or
  (.resource_changes|type!="array") or
  any(.resource_changes[]; .mode=="managed" and .change.actions!=["delete"] and
    (.change.after_unknown|type!="object"))) then invalid
else type=="object" and ($args.before|length==1) and ($args.remove|type=="boolean") and
  effects($args.before;$args.zip;$args.prefix;$args.bucket;$args.remove)
end
