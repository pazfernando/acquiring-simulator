terraform {
  required_version = "= 1.17.2"
}

variable "receipts" { type = string }
variable "phase" { type = string }
variable "aws_account_id" { type = string }
variable "aws_region" { type = string }
variable "aws_role_arn" { type = string }
variable "base_domain" { type = string }
locals {
  # Public KMS algorithm identifier, pinned independently of the live key.
  issuer_curve = "ECC_NIST_EDWARDS25519"
  d            = var.receipts
  prior        = contains(["before", "current"], var.phase)
  stage        = local.prior ? "before" : "after"
  state        = jsondecode(file("${local.d}/${local.stage}.raw"))
  objects = { for i in flatten([for r in local.state.resources : [for i in r.instances : {
    address = "${try("${r.module}.", "")}${r.type}.${r.name}${try("[${jsonencode(i.index_key)}]", "")}"
    values  = i.attributes
    type    = r.type
  }] if r.mode == "managed"]) : i.address => i }
  contract      = jsondecode(jsondecode(file("${local.d}/contract.json")).Parameter.Value)
  root          = "${path.module}/../../../../console-ui"
  assets        = fileset(local.root, "**")
  prefix        = "acq-sim-test-"
  account       = var.aws_account_id
  region        = var.aws_region
  domain        = var.base_domain
  role          = "arn:aws:iam::${local.account}:role/${local.prefix}"
  lambda        = "arn:aws:lambda:${local.region}:${local.account}:function:${local.prefix}"
  api           = "arn:aws:execute-api:${local.region}:${local.account}:"
  issuer        = local.objects["aws_kms_key.issuer"].values
  backends      = ["acl", "processor", "network", "issuer"]
  handlers      = { acl = "TestAcl", processor = "TestProcessor", network = "TestNetwork", issuer = "TestIssuer", console-api = "Console", ws-authorizer = "WsConnectAuthorizer", ws-notifier = "WsNotifier" }
  funcs         = { for addr, i in local.objects : trimprefix(i.values.function_name, local.prefix) => i.values if i.type == "aws_lambda_function" }
  lambda_digest = local.prior ? filebase64sha256("${local.d}/prior-lambda") : filebase64sha256("${local.d}/bundle/lambda/lambda.zip")
  aliases       = { for addr, i in local.objects : trimprefix(i.values.function_name, local.prefix) => i.values if i.type == "aws_lambda_alias" }
  permissions   = [for addr, i in local.objects : i.values if i.type == "aws_lambda_permission"]
  methods       = { for n in ["acl", "processor"] : n => local.objects["module.mtls_${n}.aws_api_gateway_rest_api.this"].values.id }
  console       = local.objects["module.api.aws_apigatewayv2_api.console"].values.id
  ws            = local.objects["module.ws.aws_apigatewayv2_api.ws"].values.id
  authorizer    = local.objects["module.ws.aws_apigatewayv2_authorizer.connect"].values.id
  grants = merge({
    AllowBackendInvoke_acl                = ["acl", "test", "${local.methods.acl}/v1/POST/console/v1/authorizations"]
    AllowBackendInvoke_processor          = ["processor", "test", "${local.methods.processor}/v1/POST/internal/sim-iso87a/v1/authorizations"]
    AllowVersionRead_console-api          = ["console-api", "", "${local.methods.acl}/v1/GET/version"]
    AllowConsoleApiInvoke_console-api     = ["console-api", "", "${local.console}/*/*"]
    AllowWsAuthorizerInvoke_ws-authorizer = ["ws-authorizer", "", "${local.ws}/authorizers/${local.authorizer}"]
    }, { for r in ["$connect", "$disconnect", "ready", "subscribe", "unsubscribe"] :
  "InvokeWsLifecycle-${trimprefix(r, "$")}_ws-notifier" => ["ws-notifier", "", "${local.ws}/ws/${r}"] })
  versions = merge({ for n in keys(local.handlers) : n => { name = n, q = "" } }, { for n in local.backends : "${n}-version" => { name = n, q = local.funcs[n].version } })
  scopes   = merge(local.versions, { for n in local.backends : "${n}-alias" => { name = n, q = "test" } })
  rules = { for k, s in local.scopes : k => { for a, p in local.grants : split("_", a)[0] => {
    Sid       = split("_", a)[0], Effect = "Allow", Principal = { Service = "apigateway.amazonaws.com" }, Action = "lambda:InvokeFunction"
    Resource  = "${local.lambda}${s.name}${s.q == "" ? "" : ":${s.q}"}"
    Condition = { ArnLike = { "AWS:SourceArn" = "${local.api}${p[2]}" } }
  } if p[0] == s.name && p[1] == s.q } }
  live         = { for k, v in local.versions : k => try(jsondecode(file("${local.d}/live-${k}")), null) }
  policies     = { for k, s in local.scopes : k => try(jsondecode(jsondecode(file("${local.d}/policy-${k}")).Policy).Statement, null) }
  live_aliases = { for n in keys(local.handlers) : n => try(jsondecode(file("${local.d}/aliases-${n}")).Aliases, null) }
  current      = { for n in keys(local.handlers) : n => try(one([for c in jsondecode(file("${local.d}/plan.json")).resource_changes : c if c.type == "aws_lambda_function" && c.change.after.function_name == "${local.prefix}${n}"]), null) }
  key          = try(jsondecode(file("${local.d}/key")).KeyMetadata, null)
  pub          = try(jsondecode(file("${local.d}/public")), null)
}
output "fields" {
  value = join("", concat(["issuer_key_arn=${local.issuer.arn}\n"], [for n in local.backends : "${n}=${local.funcs[n].version}\n"], [for n, id in local.methods : "${n}_id=${id}\n"]))
  precondition {
    condition = try(can(regex("^arn:aws:kms:${local.region}:${local.account}:key/[a-f0-9-]+$", local.issuer.arn)) &&
      alltrue([for id in values(local.methods) : can(regex("^[a-z0-9]+$", id))]) &&
      keys(local.funcs) == keys(local.handlers) && sort(keys(local.aliases)) == sort(local.backends) &&
      alltrue([for n, f in local.funcs :
        f.arn == "${local.lambda}${n}" && f.role == "${local.role}${n}" && f.runtime == "java25" && f.architectures == ["arm64"] &&
        length(coalesce(f.layers, [])) == 0 && f.code_sha256 == local.lambda_digest &&
        f.handler == "com.acquiring.simulator.adapter.aws.${local.handlers[n]}Handler::handleRequest" &&
        f.publish == contains(local.backends, n) && f.memory_size == (startswith(n, "ws-") ? 512 : 1024) &&
        f.timeout == (f.publish ? 40 : n == "ws-authorizer" ? 10 : 15) && one(f.environment).variables == local.environment[n] &&
      (f.publish ? can(regex("^[1-9][0-9]*$", f.version)) && local.aliases[n].name == "test" && local.aliases[n].function_version == f.version : true)]) &&
      length(distinct(concat(values(local.methods), [local.ws, local.console]))) == 4 &&
      { for p in local.permissions : "${p.statement_id}_${trimprefix(p.function_name, local.prefix)}" => [
        trimprefix(p.function_name, local.prefix), p.qualifier == null ? "" : p.qualifier, trimprefix(p.source_arn, local.api)
      ] if p.action == "lambda:InvokeFunction" && p.principal == "apigateway.amazonaws.com" && startswith(p.source_arn, local.api) } == local.grants &&
    length(local.permissions) == length(local.grants), false)
    error_message = "Function inventory, code, version, grants, handler or environment mismatch."
  }
  precondition {
    condition = var.lookup || try(
      local.key.Arn == local.issuer.arn && local.key.Origin == "AWS_KMS" && local.key.KeyState == "Enabled" && local.key.KeyUsage == "SIGN_VERIFY" &&
      local.key.KeySpec == local.issuer_curve && local.key.MultiRegion == false &&
      length(concat([], jsondecode(file("${local.d}/grants")).Grants)) == 0 && local.pub.KeyId == local.issuer.arn && local.pub.KeyUsage == "SIGN_VERIFY" &&
      local.pub.KeySpec == local.key.KeySpec && contains(local.pub.SigningAlgorithms, "ED25519_SHA_512") &&
      can(regex("^MCowBQYDK2VwAyEA[A-Za-z0-9+/]{43}=$", local.pub.PublicKey)) &&
    jsondecode(jsondecode(file("${local.d}/keypolicy")).Policy) == jsondecode(local.issuer.policy), false)
    error_message = "Issuer key, grants or policy mismatch."
  }
  precondition {
    condition = var.lookup || try(
      alltrue([for n, a in local.live_aliases : contains(local.backends, n) ? (
      one(a).Name == "test" && one(a).FunctionVersion == local.funcs[n].version && length(try(one(a).RoutingConfig.AdditionalVersionWeights, {})) == 0) : length(concat([], a)) == 0]) &&
      alltrue([for k, rules in local.rules : length(rules) == 0 ? (
        local.policies[k] == null && startswith(file("${local.d}/policy-${k}.err"), "An error occurred (ResourceNotFoundException) when calling the GetPolicy operation:")) :
      { for rule in local.policies[k] : rule.Sid => rule } == rules]) &&
      alltrue([for k, s in local.versions : alltrue([for live in [local.live[k]] :
        live.State == "Active" && try(live.LastUpdateStatus, "Successful") == "Successful" && live.FunctionName == "${local.prefix}${s.name}" &&
        live.Version == (s.q == "" ? "$LATEST" : s.q) && live.CodeSha256 == local.lambda_digest && live.Runtime == "java25" &&
        live.FunctionArn == "${local.lambda}${s.name}${s.q == "" ? "" : ":${s.q}"}" && live.Role == "${local.role}${s.name}" &&
        live.Handler == local.funcs[s.name].handler && live.Architectures == ["arm64"] && live.MemorySize == local.funcs[s.name].memory_size &&
        live.Timeout == local.funcs[s.name].timeout && live.Environment.Variables == local.environment[s.name] && !can(live.Environment.Error) &&
        length(try(live.Layers, [])) == 0 && length(try(live.FileSystemConfigs, [])) == 0 && try(live.VpcConfig.VpcId, "") == "" &&
        try(live.DeadLetterConfig.TargetArn, "") == "" && live.PackageType == "Zip" && length(live.RevisionId) > 0 &&
        (s.q != "" || live.LastModified == local.funcs[s.name].last_modified) &&
        (var.phase == "before" ? true : var.phase == "installed" ? try(
          one(local.current[s.name].change.actions) == "no-op" ? (live.RevisionId == jsondecode(file("${local.d}/before-${k}")).RevisionId &&
          alltrue([for field in ["version", "code_sha256", "last_modified"] : local.current[s.name].change.before[field] == local.funcs[s.name][field]])) :
          !fileexists("${local.d}/before-${k}") || (s.q == "" && live.RevisionId != try(jsondecode(file("${local.d}/before-${k}")).RevisionId, "")), false) :
        live.RevisionId == jsondecode(file("${local.d}/${var.phase == "current" ? "before" : "installed"}-${k}")).RevisionId)
    ])]), false)
    error_message = "Live policies, aliases, versions, credentials or revision continuity failed."
  }
}

variable "lookup" {
  type    = bool
  default = false
}
