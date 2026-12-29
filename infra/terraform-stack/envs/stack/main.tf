module "target" {
  source           = "../../modules/target"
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

##########################################################
# N-02 closure: CloudFront origin-verification value
#
# Owner Option B ("adelante con lo recomendado", 2026-11-23): the console API
# keeps its native JWT authorizer and gains one fail-closed origin-verification
# header. The value is Terraform-generated here so that no literal exists in
# any file, no tfvars or CI variable carries it, and it lives only in encrypted
# remote state (and in the CloudFront origin configuration it must populate).
# `random_password.result` is sensitive in the provider schema and the value is
# passed through a sensitive variable, so plan/apply output redacts it.
##########################################################

resource "random_password" "origin_verify" {
  length      = 48
  upper       = true
  lower       = true
  numeric     = true
  special     = false # alphanumeric keeps it an RFC 7230 token: safe in a header
  min_upper   = 8
  min_lower   = 8
  min_numeric = 8
}

data "aws_availability_zones" "standard" {
  state = "available"

  filter {
    name   = "zone-type"
    values = ["availability-zone"]
  }
}

locals {
  # The network module requires exactly two; never pad incomplete discovery.
  available_zones = sort(distinct([
    for zone in data.aws_availability_zones.standard.names : zone if can(regex("^${var.aws_region}[a-z]$", zone))
  ]))
}

# Keep both subnet tiers on their original indexes as new zones become available.
resource "terraform_data" "network_zones" {
  input = slice(local.available_zones, 0, min(2, length(local.available_zones)))

  lifecycle {
    ignore_changes = [input]

    postcondition {
      condition     = length(self.input) == 2 && length(setintersection(self.input, local.available_zones)) == 2
      error_message = "Both selected network zones must be distinct and available. Check discovery and state before retrying."
    }
  }
}

module "network" {
  source = "../../modules/network"

  name_prefix             = local.name_prefix
  availability_zones      = terraform_data.network_zones.input
  create_nat_gateways     = false
  flow_log_retention_days = var.log_retention_days
  tags                    = local.common_tags
}

module "data" {
  source = "../../modules/data"

  name_prefix                   = local.name_prefix
  enable_point_in_time_recovery = var.enable_point_in_time_recovery
  journal_ttl_attribute         = var.journal_ttl_attribute
  event_ttl_attribute           = var.event_ttl_attribute
  connections_ttl_attribute     = local.connections_ttl
  enable_event_stream           = local.live_trace
  tags                          = local.common_tags
}

module "identity" {
  source = "../../modules/identity"

  name_prefix          = local.name_prefix
  environment          = var.environment
  aws_account_id       = var.aws_account_id
  state_bucket_arn     = var.state_bucket_arn
  state_key            = var.state_key
  console_bucket_name  = local.console_bucket_name
  github_oidc_subject  = var.github_oidc_subject
  create_oidc_provider = var.create_oidc_provider
  oidc_provider_arn    = var.existing_oidc_provider_arn
  tags                 = local.common_tags
}

module "api" {
  source = "../../modules/api"

  name_prefix         = local.name_prefix
  environment         = var.environment
  lambda_zip          = local.lambda_zip
  api_audience        = local.console_audience
  issuer_url          = local.issuer_url
  api_fqdn            = local.hosts.api
  certificate_arn     = local.test_certificate_arn
  demo_subject        = local.demo_subject
  edge_origin_verify  = random_password.origin_verify.result
  journal_table_name  = module.data.journal_table
  journal_table_arn   = module.data.table_arns["journal"]
  event_table_name    = module.data.event_table
  event_table_arn     = module.data.table_arns["events"]
  registry_table_name = module.data.registry_table
  registry_table_arn  = module.data.table_arns["registry"]
  test_ws_audience    = local.ws_audience
  test_acl_fqdn       = local.hosts.acl
  oidc_ready_id       = terraform_data.keycloak_oidc_ready.id

  guardrail_policy_arn = module.identity.runtime_guardrail_policy_arn
  log_retention_days   = var.log_retention_days
  tags                 = local.common_tags
}

module "console" {
  source            = "../../modules/console"
  environment       = var.environment
  console_client_id = var.environment == "test" ? "console-demo" : local.console_audience

  providers = {
    aws           = aws
    aws.us_east_1 = aws.us_east_1
  }

  name_prefix          = local.name_prefix
  aws_account_id       = var.aws_account_id
  console_fqdn         = local.hosts.console
  console_bucket_name  = local.console_bucket_name
  certificate_arn      = local.viewer_certificate_arn
  http_api_domain_name = module.api.origin_domain_name
  origin_verify_secret = random_password.origin_verify.result
  auth_fqdn            = local.hosts.auth
  ws_fqdn              = local.hosts.ws
  issuer_url           = local.issuer_url
  console_audience     = local.console_audience
  test_release_sha256  = var.test_console_release_sha256
  waf_api_rate_limit   = var.waf_api_rate_limit
  log_retention_days   = var.log_retention_days
  tags                 = local.common_tags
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
    event_table  = module.data.event_table
    event_arn    = module.data.table_arns["events"]
    event_stream = module.data.event_stream_arn
    ttl          = local.connections_ttl
  } : null
  lambda_zip             = local.lambda_zip
  connections_table_name = module.data.connections_table
  connections_table_arn  = module.data.table_arns["connections"]
  guardrail_policy_arn   = module.identity.runtime_guardrail_policy_arn
  log_retention_days     = var.log_retention_days
  tags                   = local.common_tags
}

module "keycloak" {
  source = "../../modules/keycloak"

  name_prefix                = local.name_prefix
  aws_account_id             = var.aws_account_id
  aws_region                 = var.aws_region
  vpc_id                     = module.network.vpc_id
  public_subnet_ids          = module.network.public_subnet_ids
  private_subnet_ids         = module.network.private_subnet_ids
  alb_security_group_id      = module.network.alb_security_group_id
  app_security_group_id      = module.network.app_security_group_id
  db_security_group_id       = module.network.db_security_group_id
  auth_fqdn                  = local.hosts.auth
  certificate_arn            = local.test_certificate_arn
  realm_name                 = local.realm_name
  realm_json                 = local.realm_json
  keycloak_image_digest      = "quay.io/keycloak/keycloak@${local.supply.keycloak.linux_amd64}"
  keycloak_cpu               = var.keycloak_cpu
  keycloak_memory            = var.keycloak_memory
  task_cpu_architecture      = var.keycloak_task_cpu_architecture
  bootstrap_admin_secret_arn = var.bootstrap_admin_secret_arn
  enable_container_insights  = var.enable_container_insights
  waf_rate_limit             = var.waf_login_rate_limit
  create_waf                 = true
  log_retention_days         = var.log_retention_days
  tags                       = local.common_tags
}

resource "terraform_data" "keycloak_oidc_ready" {
  depends_on = [module.keycloak, aws_route53_record.auth_a]

  provisioner "local-exec" {
    interpreter = ["bash", "-c"]
    quiet       = true
    command     = <<-EOT
      set -u
      deadline=$((SECONDS + 540))
      expected_jwks="$ISSUER/protocol/openid-connect/certs"

      fetch_200() {
        local url="$1"
        local response
        response=$(curl -q --silent --proto '=https' --max-redirs 0 \
          --connect-timeout 5 --max-time 10 \
          --write-out $'\n%%{http_code}' "$url" 2>/dev/null) || return 1
        local status
        status=$${response##*$'\n'}
        [ "$status" = "200" ] || return 1
        printf '%s' "$${response%$'\n'*}"
      }

      valid_discovery() {
        printf '%s' "$1" | jq -e --arg issuer "$ISSUER" --arg jwks "$expected_jwks" '
          type == "object" and
          .issuer == $issuer and
          .jwks_uri == $jwks
        ' >/dev/null 2>&1
      }

      valid_jwks() {
        printf '%s' "$1" | jq -e '
          def nonempty:
            if type == "string" then (length > 0 and test("\\S")) else false end;
          def b64url:
            if type == "string" then
              (length > 0 and test("^[A-Za-z0-9_-]+$") and ((length % 4) != 1))
            else false end;
          type == "object" and
          (.keys | type == "array" and length > 0) and
          any(.keys[];
            type == "object" and
            .kty == "RSA" and
            .use == "sig" and
            .alg == "RS256" and
            (.kid | nonempty) and
            (.n | if b64url then length >= 342 else false end) and
            (.e | if b64url then length >= 2 else false end)
          )
        ' >/dev/null 2>&1
      }

      while [ "$SECONDS" -lt "$deadline" ]; do
        discovery=$(fetch_200 "$ISSUER/.well-known/openid-configuration") || discovery=""
        if [ -n "$discovery" ] && valid_discovery "$discovery"; then
          jwks=$(fetch_200 "$expected_jwks") || jwks=""
          if [ -n "$jwks" ] && valid_jwks "$jwks"; then
            printf 'Keycloak OIDC readiness verified.\n'
            exit 0
          fi
        fi
        sleep 5
      done
      printf 'Keycloak OIDC readiness timed out.\n' >&2
      exit 1
    EOT

    environment = {
      ISSUER = local.issuer_url
    }
  }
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

  test_authority       = { registry_arn = module.data.table_arns["registry"] }
  guardrail_policy_arn = module.identity.runtime_guardrail_policy_arn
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

  test_authority       = { registry_arn = module.data.table_arns["registry"] }
  guardrail_policy_arn = module.identity.runtime_guardrail_policy_arn
  log_retention_days   = var.log_retention_days
  tags                 = local.common_tags
}


module "observability" {
  source = "../../modules/observability"

  name_prefix    = local.name_prefix
  alb_arn_suffix = module.keycloak.alb_arn_suffix

  api_ids = {
    console = module.api.api_id
    ws      = module.ws.api_id
  }

  lambda_function_names = toset([
    module.api.lambda_function_name,
    module.ws.notifier_function_name,
    module.ws.authorizer_function_name,
  ])

  dynamodb_table_names = toset(values(module.data.table_names))

  ecs_cluster_name = module.keycloak.cluster_name
  ecs_service_name = module.keycloak.service_name

  alarm_topic_arn = var.alarm_topic_arn
  tags            = local.common_tags
}

# Only public bytes from the verified ZIP enter the private plan. The checkout
# is an independent byte comparison, not a fallback for a missing release.
locals {
  console_assets = "${path.root}/../../console-assets"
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
    tolist(jsondecode(file("${path.root}/../../bundle/console/artifact-manifest.json")).static_files) == sort(tolist(local.console_keys)) &&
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
    prevent_destroy = true

    precondition {
      condition     = local.console_matches
      error_message = "Expected the complete verified console at stable root keys, matching the candidate checkout."
    }
  }

  # Include config.json, optional LIVE integration and grants, even when
  # no function or alias changes in this apply.
  depends_on = [
    module.lambda_package, module.network, module.data, module.identity,
    module.api, module.console, module.ws, module.keycloak,
    module.mtls_acl, module.mtls_processor, module.observability,
    aws_lambda_alias.backend, aws_lambda_permission.backend,
    aws_iam_role_policy.console_dispatch,
    aws_route53_record.console_a, aws_route53_record.console_aaaa,
    aws_route53_record.auth_a, aws_route53_record.ws_a, aws_route53_record.api_a,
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

  lifecycle {
    prevent_destroy = true
  }

  depends_on = [aws_s3_object.console_asset]
}
