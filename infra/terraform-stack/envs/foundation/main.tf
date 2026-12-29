module "target" {
  source           = "../../modules/target"
  delivery_group   = "foundation"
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

##########################################################
# N-02 closure: CloudFront origin-verification value
#
# Owner Option B ("adelante con lo recomendado", 2026-11-23): the console API
# keeps its native JWT authorizer and gains one fail-closed origin-verification
# header. The value is Terraform-generated here so that no literal exists in
# any file, no tfvars or CI variable carries it, and the handoff uses a dedicated
# SecureString; both states and the origin/consumer configurations are sensitive.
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
  http_api_domain_name = local.hosts.api
  origin_verify_secret = random_password.origin_verify.result
  auth_fqdn            = local.hosts.auth
  ws_fqdn              = local.hosts.ws
  issuer_url           = local.issuer_url
  console_audience     = local.console_audience
  test_release_sha256  = null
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

module "observability" {
  source = "../../modules/shared-alarms"

  name_prefix    = local.name_prefix
  alb_arn_suffix = module.keycloak.alb_arn_suffix


  dynamodb_table_names = toset(values(module.data.table_names))

  ecs_cluster_name = module.keycloak.cluster_name
  ecs_service_name = module.keycloak.service_name

  alarm_topic_arn = var.alarm_topic_arn
  tags            = local.common_tags
}
