module "lambda_package" {
  source    = "../../modules/lambda-package"
  bundle    = local.release_bundle
  candidate = var.candidate
}

locals {
  lambda_zip   = module.lambda_package.package.zip
  manifest     = module.lambda_package.package.manifest
  verified_zip = local.manifest.sha256_b64 != null
}

# STS omits IAM paths. Match the selected account, role name and plan session.
data "aws_caller_identity" "delivery" {
  lifecycle {
    precondition {
      condition     = filesha256(local.supply_path) == "6d0f6247a6a6f88d0a1631773ea7019dd20c6677b380afdb38b73388bf4197ae"
      error_message = "Unreviewed Keycloak or LIVE supply pins."
    }
    postcondition {
      condition     = self.account_id == var.aws_account_id && self.arn == local.plan_caller_arn
      error_message = "Wrong Terraform caller for this environment."
    }
  }
}

locals {
  assumed_role    = "arn:aws:sts::${var.aws_account_id}:assumed-role/${basename(var.aws_role_arn)}"
  plan_caller_arn = "${local.assumed_role}/terraform-${var.environment}-plan"

  # Integration URIs cannot depend on the functions: those require REST API IDs.
  backend_uri = {
    for name in ["acl", "processor"] : name =>
    "arn:aws:apigateway:${var.aws_region}:lambda:path/2015-03-31/functions/${local.function_prefix}${name}:${var.environment}/invocations"
  }
  common_service_env = {
    ENVIRONMENT  = var.environment
    TEST_ACCOUNT = var.aws_account_id
  }
  rest_env = merge(local.common_service_env, {
    REGISTRY_TABLE  = local.foundation.data.table_names["registry"]
    JOURNAL_TABLE   = local.foundation.data.table_names["journal"]
    EVENT_TABLE     = local.foundation.data.table_names["events"]
    CONSOLE_SUBJECT = "arn:aws:iam::${var.aws_account_id}:role/${local.name_prefix}-console-api"
    ACL_SUBJECT     = module.mtls_acl.backend_role
    OIDC_ISSUER_URL = local.issuer_url
  }, local.demo_subject == null ? {} : { DEMO_SUBJECT = local.demo_subject })
  backends = {
    acl = {
      handler = "TestAclHandler"
      role    = module.mtls_acl.backend_role
      env = merge(local.rest_env, {
        BOUNDARY          = "${local.name_prefix}-acl"
        BOOT_INSTANCE_ID  = "${local.name_prefix}-acl"
        SERVICE_DOMAIN    = local.hosts.acl
        SERVICE_API_ID    = module.mtls_acl.api_id
        TEST_ACL_FQDN     = local.hosts.processor
        ENABLE_LIVE_TRACE = tostring(local.live_trace)
      })
    }
    processor = {
      handler = "TestProcessorHandler"
      role    = module.mtls_processor.backend_role
      env = merge(local.rest_env, {
        BOUNDARY            = "${local.name_prefix}-processor"
        BOOT_INSTANCE_ID    = "${local.name_prefix}-processor"
        SERVICE_DOMAIN      = local.hosts.processor
        SERVICE_API_ID      = module.mtls_processor.api_id
        MASTERCARD_FUNCTION = "${local.function_prefix}network:${var.environment}"
        ISSUER_KEY_ARN      = aws_kms_key.issuer.arn
      })
    }
    network = {
      handler = "TestNetworkHandler"
      role    = module.mtls_processor.producer_role
      env = merge(local.common_service_env, {
        ISSUER_FUNCTION = "${local.function_prefix}issuer:${var.environment}"
      })
    }
    issuer = {
      handler = "TestIssuerHandler"
      role    = module.mtls_acl.producer_role
      env = merge(local.common_service_env, {
        ISSUER_KEY_ARN     = aws_kms_key.issuer.arn
        ISSUER_TRUTH_TABLE = local.foundation.data.table_names["issuer_truth"]
      })
    }
  }
}

resource "aws_lambda_function" "backend" {
  for_each      = local.backends
  function_name = "${local.name_prefix}-${each.key}"
  role          = each.value.role
  handler       = "com.acquiring.simulator.adapter.aws.${each.value.handler}::handleRequest"
  runtime       = "java25"
  architectures = ["arm64"]
  memory_size   = 1024
  timeout       = 40
  filename      = local.lambda_zip.filename
  code_sha256   = local.lambda_zip.code_sha256
  publish       = true
  tags          = local.common_tags

  environment {
    variables = each.value.env
  }

  lifecycle {
    postcondition {
      condition     = local.verified_zip && self.code_sha256 == local.manifest.sha256_b64
      error_message = "Installed backend code differs from the candidate."
    }
  }

  depends_on = [data.aws_caller_identity.delivery, aws_iam_role_policy.issuer_source, aws_iam_role_policy.acl_authorize]
}

resource "aws_lambda_alias" "backend" {
  for_each         = aws_lambda_function.backend
  name             = var.environment
  function_name    = each.value.function_name
  function_version = each.value.version
}

resource "aws_lambda_permission" "backend" {
  for_each = {
    acl = {
      backend = "acl"
      sid     = "AllowBackendInvoke"
      source  = "${module.mtls_acl.execution_arn}/v1/POST/console/v1/authorizations"
    }
    processor = {
      backend = "processor"
      sid     = "AllowBackendInvoke"
      source  = "${module.mtls_processor.execution_arn}/v1/POST/internal/sim-iso87a/v1/authorizations"
    }
  }
  statement_id  = each.value.sid
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_alias.backend[each.value.backend].function_name
  qualifier     = aws_lambda_alias.backend[each.value.backend].name
  principal     = "apigateway.amazonaws.com"
  source_arn    = each.value.source
}

resource "aws_lambda_permission" "version" {
  statement_id  = "AllowVersionRead"
  action        = "lambda:InvokeFunction"
  function_name = module.api.lambda_function_name
  principal     = "apigateway.amazonaws.com"
  source_arn    = "${module.mtls_acl.execution_arn}/v1/GET/version"
}
