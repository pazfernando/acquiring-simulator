# INSTALL only: verify serving state, never a destroy plan.
def known: type=="string" and length>0;
def backend: IN("acl","processor","issuer","network");
def handler: {acl:"TestAcl",issuer:"TestIssuer",network:"TestNetwork",processor:"TestProcessor",
  "ws-authorizer":"WsConnectAuthorizer","ws-notifier":"WsNotifier","console-api":"Console"}[.];
def fnaddr:
  if backend then "aws_lambda_function.backend["+tojson+"]"
  elif .=="console-api" then "module.api.aws_lambda_function.console"
  else "module.ws.aws_lambda_function."+ltrimstr("ws-") end;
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
$inventory==true and type=="array" and serving($prefix)
