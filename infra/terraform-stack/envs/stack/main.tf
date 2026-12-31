module "target" {
  source           = "../../modules/target"
  delivery_group   = "application"
  oidc_dir         = var.teardown_confirmation == "" ? var.delivery_dir : null
  state_region     = "us-east-1"
  environment      = var.environment
  aws_account_id   = var.aws_account_id
  aws_role_arn     = var.aws_role_arn
  aws_region       = var.aws_region
  state_bucket_arn = var.state_bucket_arn
  state_key        = var.state_key
  base_domain      = var.base_domain
  dns_zone_id      = var.dns_zone_id
}

locals {
  name_prefix         = "acq-sim-${module.target.environment}"
  realm_name          = "acq-${module.target.environment}"
  hosts               = { for service in ["console", "auth", "ws", "api", "acl", "processor"] : service => "${service}.${var.base_domain}" }
  console_bucket_name = "${local.name_prefix}-console-${var.aws_account_id}-${var.aws_region}"
  console_audience    = "${local.realm_name}-console"
  ws_audience         = "${local.realm_name}-observation"
  demo_subject        = var.environment == "test" ? "${local.realm_name}-console-demo" : null
  issuer_url          = "https://${local.hosts.auth}/realms/${local.realm_name}"

  supply_path     = "${path.root}/../../../terraform/test-diagnostic/supply.json"
  supply          = jsondecode(file(local.supply_path))
  live_trace      = var.environment == "test" && local.supply.live
  connections_ttl = local.live_trace ? "expiresAt" : null

  common_tags = merge(
    {
      "app"        = "acquiring-simulator"
      "managed-by" = "terraform"
    },
    var.tags,
    { environment = var.environment },
  )
}

module "api" {
  version_reader = local.plan_caller_arn
  version_api_id = module.mtls_acl.api_id
  source         = "../../modules/api"

  name_prefix         = local.name_prefix
  environment         = var.environment
  lambda_zip          = local.lambda_zip
  api_audience        = local.console_audience
  issuer_url          = local.issuer_url
  api_fqdn            = local.hosts.api
  certificate_arn     = local.test_certificate_arn
  demo_subject        = local.demo_subject
  edge_origin_verify  = data.aws_ssm_parameter.origin.value
  journal_table_name  = local.foundation.data.table_names["journal"]
  journal_table_arn   = local.foundation.data.table_arns["journal"]
  event_table_name    = local.foundation.data.table_names["events"]
  event_table_arn     = local.foundation.data.table_arns["events"]
  registry_table_name = local.foundation.data.table_names["registry"]
  registry_table_arn  = local.foundation.data.table_arns["registry"]
  test_ws_audience    = local.ws_audience
  test_acl_fqdn       = local.hosts.acl
  oidc_ready_id       = (var.teardown_confirmation != "" || module.target.verified_receipts == true) ? local.foundation.ready : ""

  guardrail_policy_arn = local.foundation.guardrail
  log_retention_days   = var.log_retention_days
  tags                 = local.common_tags
}

module "console" {
  source            = "../../modules/config"
  environment       = var.environment
  console_client_id = var.environment == "test" ? "console-demo" : local.console_audience


  console_fqdn        = local.hosts.console
  console_bucket_name = local.foundation.bucket
  ws_fqdn             = local.hosts.ws
  issuer_url          = local.issuer_url
  console_audience    = local.console_audience
  tags                = local.common_tags
  test_oidc = {
    subject     = local.demo_subject
    ws_audience = local.ws_audience
    live_context = local.live_trace ? {
      acquirerRef = "ACQ-SIM-001"
      merchantRef = "MERCH-SIM-001"
      terminalRef = "TERM-SIM-001"
      currency    = "USD"
    } : null
  }
}

module "ws" {
  source      = "../../modules/ws"
  environment = var.environment

  name_prefix     = local.name_prefix
  aws_region      = var.aws_region
  aws_account_id  = var.aws_account_id
  ws_fqdn         = local.hosts.ws
  certificate_arn = local.test_certificate_arn
  ws_api_audience = local.ws_audience
  demo_subject    = local.demo_subject
  allowed_origin  = "https://${local.hosts.console}"
  test_authority = {
    issuer_url       = local.issuer_url
    console_audience = local.console_audience
  }
  test_live = local.live_trace ? {
    event_table  = local.foundation.data.table_names["events"]
    event_arn    = local.foundation.data.table_arns["events"]
    event_stream = local.foundation.data.event_stream_arn
    ttl          = local.connections_ttl
  } : null
  lambda_zip             = local.lambda_zip
  connections_table_name = local.foundation.data.table_names["connections"]
  connections_table_arn  = local.foundation.data.table_arns["connections"]
  guardrail_policy_arn   = local.foundation.guardrail
  log_retention_days     = var.log_retention_days
  tags                   = local.common_tags
}

module "mtls_acl" {
  source         = "../../modules/mtls"
  aws_region     = var.aws_region
  environment    = var.environment
  aws_account_id = var.aws_account_id

  name_prefix               = "${local.name_prefix}-acl"
  api_fqdn                  = local.hosts.acl
  certificate_arn           = local.test_certificate_arn
  backend_lambda_invoke_arn = local.backend_uri["acl"]

  test_authority       = { registry_arn = local.foundation.data.table_arns["registry"] }
  guardrail_policy_arn = local.foundation.guardrail
  log_retention_days   = var.log_retention_days
  tags                 = local.common_tags
}

module "mtls_processor" {
  source         = "../../modules/mtls"
  aws_region     = var.aws_region
  environment    = var.environment
  aws_account_id = var.aws_account_id

  name_prefix               = "${local.name_prefix}-processor"
  api_fqdn                  = local.hosts.processor
  certificate_arn           = local.test_certificate_arn
  backend_lambda_invoke_arn = local.backend_uri["processor"]

  test_authority       = { registry_arn = local.foundation.data.table_arns["registry"] }
  guardrail_policy_arn = local.foundation.guardrail
  log_retention_days   = var.log_retention_days
  tags                 = local.common_tags
}


module "observability" {
  source = "../../modules/observability"

  name_prefix = local.name_prefix

  api_ids = {
    console = module.api.api_id
    ws      = module.ws.api_id
  }

  lambda_function_names = toset([
    module.api.lambda_function_name,
    module.ws.notifier_function_name,
    module.ws.authorizer_function_name,
  ])



  alarm_topic_arn = var.alarm_topic_arn
  tags            = local.common_tags
}

# Only public bytes from the verified ZIP enter the private plan. The checkout
# is an independent byte comparison, not a fallback for a missing release.
locals {
  release_bundle = "${var.delivery_dir}/bundle"
  console_assets = var.teardown_confirmation == "" ? "${var.delivery_dir}/assets" : "${var.delivery_dir}/console-ui"
  console_types = {
    "auth/callback.html"            = "text/html; charset=utf-8"
    "js/app.js"                     = "text/javascript; charset=utf-8"
    "js/form.js"                    = "text/javascript; charset=utf-8"
    "js/live-trace.js"              = "text/javascript; charset=utf-8"
    "js/render.js"                  = "text/javascript; charset=utf-8"
    "js/server-history.js"          = "text/javascript; charset=utf-8"
    "js/session-history.js"         = "text/javascript; charset=utf-8"
    "js/token/callback-page.js"     = "text/javascript; charset=utf-8"
    "js/token/dev-stub-provider.js" = "text/javascript; charset=utf-8"
    "js/token/oidc-browser-flow.js" = "text/javascript; charset=utf-8"
    "js/token/oidc-callback.js"     = "text/javascript; charset=utf-8"
    "js/token/oidc-issuer.js"       = "text/javascript; charset=utf-8"
    "js/token/oidc-pkce-client.js"  = "text/javascript; charset=utf-8"
    "styles.css"                    = "text/css; charset=utf-8"
  }
  console_keys = setunion(keys(local.console_types), ["index.html"])
  console_bytes = {
    for key in local.console_keys : key => try(filebase64("${local.console_assets}/${key}"), null)
  }
  console_matches = try(
    var.test_console_release_sha256 == null &&
    fileset(local.console_assets, "**") == local.console_keys &&
    tolist(jsondecode(file("${local.release_bundle}/console/artifact-manifest.json")).static_files) == sort(tolist(local.console_keys)) &&
    alltrue([
      for key, bytes in local.console_bytes :
      bytes != "" && bytes == filebase64("${path.root}/../../../../console-ui/${key}")
    ]),
    false
  )
}

resource "aws_s3_object" "console_asset" {
  for_each = local.console_types

  bucket                 = module.console.console_bucket_name
  key                    = each.key
  content_base64         = local.console_bytes[each.key]
  content_type           = each.value
  cache_control          = "no-store"
  server_side_encryption = "AES256"
  checksum_algorithm     = "SHA256"

  lifecycle {
    precondition {
      condition     = local.console_matches
      error_message = "Expected the complete verified console at stable root keys, matching the candidate checkout."
    }
  }

  # Include config.json, optional LIVE integration and grants, even when
  # no function or alias changes in this apply.
  depends_on = [
    module.lambda_package,
    module.api, module.console, module.ws,
    module.mtls_acl, module.mtls_processor, module.observability,
    aws_lambda_alias.backend, aws_lambda_permission.backend, aws_lambda_permission.version,
    aws_iam_role_policy.console_dispatch,

    aws_route53_record.ws_a, aws_route53_record.api_a,
    aws_route53_record.acl_a, aws_route53_record.processor_a,
  ]
}

resource "aws_s3_object" "console_index" {
  bucket                 = module.console.console_bucket_name
  key                    = "index.html"
  content_base64         = local.console_bytes["index.html"]
  content_type           = "text/html; charset=utf-8"
  cache_control          = "no-store"
  server_side_encryption = "AES256"
  checksum_algorithm     = "SHA256"

  depends_on = [aws_s3_object.console_asset]
}
