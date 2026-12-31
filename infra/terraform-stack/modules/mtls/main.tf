data "aws_iam_policy_document" "lambda_assume" {
  statement {
    effect  = "Allow"
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

resource "aws_api_gateway_rest_api" "this" {
  name        = "${var.name_prefix}-mtls"
  description = "IAM boundary for ${var.name_prefix}"

  endpoint_configuration {
    types = ["REGIONAL"]
  }

  # The default execute-api endpoint is not an admissible ingress for a
  # certificate-bound boundary.
  binary_media_types           = local.test_processor ? ["application/octet-stream"] : []
  disable_execute_api_endpoint = true

  tags = var.tags
}

# Literal resources: the deployed method, IAM grant, Lambda source ARN and
# REST event must agree on the entire path. Never widen to POST/*.
resource "aws_api_gateway_resource" "channel" {
  rest_api_id = aws_api_gateway_rest_api.this.id
  parent_id   = aws_api_gateway_rest_api.this.root_resource_id
  path_part   = local.test_processor ? "internal" : "console"
}

resource "aws_api_gateway_resource" "profile" {
  count       = local.test_processor ? 1 : 0
  rest_api_id = aws_api_gateway_rest_api.this.id
  parent_id   = aws_api_gateway_resource.channel.id
  path_part   = "sim-iso87a"
}

resource "aws_api_gateway_resource" "revision" {
  rest_api_id = aws_api_gateway_rest_api.this.id
  parent_id   = local.test_processor ? aws_api_gateway_resource.profile[0].id : aws_api_gateway_resource.channel.id
  path_part   = "v1"
}

resource "aws_api_gateway_resource" "proxy" {
  rest_api_id = aws_api_gateway_rest_api.this.id
  parent_id   = aws_api_gateway_resource.revision.id
  path_part   = "authorizations"
}

resource "aws_api_gateway_method" "proxy_any" {
  rest_api_id   = aws_api_gateway_rest_api.this.id
  resource_id   = aws_api_gateway_resource.proxy.id
  http_method   = "POST"
  authorization = "AWS_IAM"
}

resource "aws_api_gateway_integration" "proxy" {
  rest_api_id             = aws_api_gateway_rest_api.this.id
  resource_id             = aws_api_gateway_resource.proxy.id
  http_method             = aws_api_gateway_method.proxy_any.http_method
  integration_http_method = "POST"
  type                    = "AWS_PROXY"
  uri                     = var.backend_lambda_invoke_arn
  timeout_milliseconds    = 29000
}

resource "aws_cloudwatch_log_group" "access" {
  name              = "/aws/apigateway/${var.name_prefix}-mtls"
  retention_in_days = var.log_retention_days

  tags = var.tags
}

resource "aws_api_gateway_deployment" "this" {
  rest_api_id = aws_api_gateway_rest_api.this.id

  triggers = {
    redeployment = sha1(jsonencode([
      aws_api_gateway_resource.proxy.id,
      aws_api_gateway_method.proxy_any.id,
      aws_api_gateway_integration.proxy.id,
      aws_api_gateway_integration.version[*].id,
      aws_api_gateway_integration.version[*].uri,
      aws_api_gateway_rest_api.this.binary_media_types,
      aws_api_gateway_method.proxy_any.authorization,
      aws_api_gateway_integration.proxy.uri,
    ]))
  }

  lifecycle {
    create_before_destroy = true
  }
}

resource "aws_api_gateway_stage" "this" {
  rest_api_id   = aws_api_gateway_rest_api.this.id
  deployment_id = aws_api_gateway_deployment.this.id
  stage_name    = var.stage_name

  # No Authorization header is included in the access-log format.
  access_log_settings {
    destination_arn = aws_cloudwatch_log_group.access.arn

    format = jsonencode({
      requestId      = "$context.requestId"
      ip             = "$context.identity.sourceIp"
      requestTime    = "$context.requestTime"
      httpMethod     = "$context.httpMethod"
      resourcePath   = "$context.resourcePath"
      status         = "$context.status"
      responseLength = "$context.responseLength"
      errorMessage   = "$context.error.message"
      responseType   = "$context.error.responseType"
      invokeStatus   = "$context.integration.integrationStatus"
      functionStatus = "$context.integration.status"
    })
  }

  tags = var.tags
}

resource "aws_api_gateway_method_settings" "this" {
  rest_api_id = aws_api_gateway_rest_api.this.id
  stage_name  = aws_api_gateway_stage.this.stage_name
  method_path = "*/*"

  settings {
    throttling_burst_limit = var.throttle_burst_limit
    throttling_rate_limit  = var.throttle_rate_limit
    metrics_enabled        = true
  }
}




resource "aws_api_gateway_domain_name" "this" {
  domain_name              = var.api_fqdn
  regional_certificate_arn = var.certificate_arn
  security_policy          = "TLS_1_2"

  endpoint_configuration {
    types = ["REGIONAL"]
  }


  tags = var.tags
}

resource "aws_api_gateway_base_path_mapping" "this" {
  api_id      = aws_api_gateway_rest_api.this.id
  stage_name  = aws_api_gateway_stage.this.stage_name
  domain_name = aws_api_gateway_domain_name.this.domain_name
}
