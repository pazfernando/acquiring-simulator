locals {
  outputs = { for k, v in local.state.outputs : k => v.value }
  exports = { for n in keys(local.methods) : n => try(jsondecode(file("${local.d}/routes-${n}")), null) }
  routes = {
    acl       = { "/console/v1/authorizations" = "post", "/version" = "get" }
    processor = { "/internal/sim-iso87a/v1/authorizations" = "post" }
  }
  mapping    = { for n in keys(local.methods) : n => try(jsondecode(file("${local.d}/mapping-${n}")), null) }
  stage_info = { for n in keys(local.methods) : n => try(jsondecode(file("${local.d}/stage-${n}")), null) }
  config     = try(jsondecode(file("${local.d}/config")), null)
  discovery  = try(jsondecode(file("${local.d}/discovery.json")), null)
}
# Separate from the pass/fail gate. Never print an upstream body or raw status.
locals {
  probe_status = try(regex("^[1-5][0-9]{2}$", file("${local.d}/version.status")), "UNKNOWN")
  probe_reason = try(regex("^(ACL|PROCESSOR)_(TRANSPORT|HTTP_[1-5][0-9]{2})$", jsondecode(file("${local.d}/version")).error), [])
}

output "probe_summary" {
  value = var.phase == "after" ? "TEST integration: GET /version HTTP ${local.probe_status} ${join("_", local.probe_reason)}\n" : "Not probed"
}

output "verified_serving" {
  value = true
  precondition {
    condition = !(local.prior && !var.lookup) || try(
      alltrue([for path in local.assets : filesha256("${local.d}/prior-${sha256(path)}") == filesha256("${local.d}/asset-${sha256(path)}") &&
    jsondecode(file("${local.d}/metadata-${sha256(path)}")).VersionId == one([for o in local.objects : o.values.version_id if o.type == "aws_s3_object" && o.values.key == path])]), false)
    error_message = "Previous release assets not verified."
  }
  precondition {
    condition = var.lookup || var.phase != "installed" || try(
      local.outputs.console_api_endpoint_disabled && local.outputs.console_url == "https://console.${local.domain}" &&
      local.outputs.acl_api_url == "https://acl.${local.domain}" && local.outputs.processor_api_url == "https://processor.${local.domain}" &&
      local.outputs.ws_url == "wss://ws.${local.domain}" && local.outputs.issuer_url == local.contract.issuer &&
      local.outputs.console_api_origin == "api.${local.domain}" && local.outputs.console_bucket_name == local.contract.bucket &&
      local.outputs.issuer_key_sha256 == sha256(local.issuer.arn) && !can(local.outputs.deploy_role_arn) &&
      local.outputs.table_names == local.contract.data.table_names && local.outputs.console_distribution_id == local.contract.distribution &&
      local.outputs.version_read_arn == "${local.api}${local.methods.acl}/v1/GET/version" &&
      alltrue([for k, v in jsondecode(file("${local.d}/plan.json")).output_changes : try(v.after_unknown == true, false) || try(v.after == lookup(local.outputs, k, null), false)]) &&
      alltrue([for n, id in local.methods :
        local.outputs["${n}_api_id"] == id && local.outputs["${n}_role_arn"] == "${local.role}${n}" &&
        !can(local.mapping[n].position) && one(local.mapping[n].items) == { basePath = "(none)", restApiId = id, stage = "v1" } &&
        local.stage_info[n].stageName == "v1" && length(try(local.stage_info[n].canarySettings, {})) == 0 &&
        local.stage_info[n].deploymentId == local.objects["module.mtls_${n}.aws_api_gateway_deployment.this"].values.id &&
        keys(local.exports[n].components.securitySchemes) == ["sigv4"] &&
        local.exports[n].components.securitySchemes.sigv4.type == "apiKey" && local.exports[n].components.securitySchemes.sigv4.in == "header" &&
        local.exports[n].components.securitySchemes.sigv4.name == "Authorization" &&
        local.exports[n].components.securitySchemes.sigv4["x-amazon-apigateway-authtype"] == "awsSigv4" &&
        !strcontains(jsonencode(local.exports[n]), "x-amazon-apigateway-authorizer") &&
        keys(local.exports[n].paths) == keys(local.routes[n]) &&
        alltrue([for path, method in local.routes[n] :
          setsubtract(keys(local.exports[n].paths[path]), ["parameters"]) == toset([method]) &&
          local.exports[n].paths[path][method].security == [{ sigv4 = [] }] &&
          alltrue([for i in [local.exports[n].paths[path][method]["x-amazon-apigateway-integration"]] :
            i.type == "aws_proxy" && i.httpMethod == "POST" && !can(i.credentials) &&
          i.uri == "arn:aws:apigateway:${local.region}:lambda:path/2015-03-31/functions/${local.lambda}${path == "/version" ? "console-api" : "${n}:test"}/invocations"])
        ])
    ]), false)
    error_message = "Unexpected outputs, live routing or API authorization."
  }
  precondition {
    condition = var.lookup || var.phase != "after" || try(
      alltrue([for path in local.assets :
      file("${local.d}/status-${replace(path, "/", "-")}.status") == "200" && filesha256("${local.d}/http/${path}") == filesha256("${local.d}/assets/${path}")]) &&
      file("${local.d}/index.status") == "200" && filesha256("${local.d}/index") == filesha256("${local.d}/assets/index.html") &&
      file("${local.d}/callback.status") == "200" && filesha256("${local.d}/callback") == filesha256("${local.d}/assets/auth/callback.html") &&
      file("${local.d}/config.status") == "200" && local.config == jsondecode(local.objects["module.console.aws_s3_object.config"].values.content) &&
      local.config.environment == "test" && local.config.pkce && local.config.issuer == local.contract.issuer &&
      local.config.mode == "oidc" && local.config.apiBaseUrl == "/api" &&
      local.discovery.authorization_endpoint == "${local.contract.issuer}/protocol/openid-connect/auth" &&
      local.discovery.token_endpoint == "${local.contract.issuer}/protocol/openid-connect/token" &&
      length(distinct(jsondecode(file("${local.d}/jwks.json")).keys[*].kid)) == length(jsondecode(file("${local.d}/jwks.json")).keys) &&
      contains(["401", "403"], file("${local.d}/anonymous.status")) && file("${local.d}/version.status") == "200" &&
    jsondecode(file("${local.d}/version")) == { version = local.funcs.acl.version, processor = local.funcs.processor.version }, false)
    error_message = "Console, OIDC, anonymous denial or signed version smoke failed."
  }
}
