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

resource "aws_iam_role" "console" {
  name               = "${var.name_prefix}-console-api"
  description        = "Console HTTP API Lambda execution role"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json

  tags = var.tags
}

resource "aws_cloudwatch_log_group" "console" {
  name              = "/aws/lambda/${var.name_prefix}-console-api"
  retention_in_days = var.log_retention_days

  tags = var.tags
}

data "aws_iam_policy_document" "console" {
  statement {
    sid       = "WriteOwnLogs"
    effect    = "Allow"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.console.arn}:*"]
  }

  statement {
    sid       = "ReadTestEvents"
    effect    = "Allow"
    actions   = ["dynamodb:GetItem", "dynamodb:Query"]
    resources = [var.event_table_arn]
  }

  dynamic "statement" {
    for_each = var.environment == "test" ? [var.environment] : []

    content {
      sid       = "CreateTestMandate"
      effect    = "Allow"
      actions   = ["dynamodb:PutItem"]
      resources = [var.registry_table_arn]
      condition {
        test     = "ForAllValues:StringLike"
        variable = "dynamodb:LeadingKeys"
        values   = ["ENV#${var.environment}#MANDATE#*"]
      }
      condition {
        test     = "Null"
        variable = "dynamodb:LeadingKeys"
        values   = ["false"]
      }
    }
  }
}

resource "aws_iam_role_policy" "console" {
  name   = "console-api"
  role   = aws_iam_role.console.id
  policy = data.aws_iam_policy_document.console.json
}

resource "aws_iam_role_policy_attachment" "console_guardrail" {
  role       = aws_iam_role.console.name
  policy_arn = var.guardrail_policy_arn
}

output "console_role_name" { value = aws_iam_role.console.name }

resource "aws_lambda_function" "console" {
  function_name = "${var.name_prefix}-console-api"
  description   = "Console HTTP API for the synthetic acquiring simulator"
  role          = aws_iam_role.console.arn
  handler       = var.handler
  runtime       = var.runtime
  architectures = ["arm64"]
  memory_size   = var.memory_mb
  timeout       = var.timeout_seconds
  filename      = var.lambda_zip.filename
  code_sha256   = var.lambda_zip.code_sha256

  environment {
    variables = merge(var.environment == "test" ? {
      DEMO_SUBJECT     = var.demo_subject
      TEST_ACL_ENABLED = "true"
      VERSION_READER   = var.version_reader
      VERSION_API_ID   = var.version_api_id
      } : {}, {
      TEST_ACL_FQDN              = var.test_acl_fqdn
      WS_API_AUDIENCE            = var.test_ws_audience
      ENVIRONMENT                = var.environment
      JOURNAL_TABLE              = var.journal_table_name
      EVENT_TABLE                = var.event_table_name
      REGISTRY_TABLE             = var.registry_table_name
      OIDC_ISSUER_URL            = var.issuer_url
      OAUTH_AUDIENCE_CONSOLE     = var.api_audience
      REGISTRY_CACHE_TTL_SECONDS = "30"
      HISTORY_TTL_DAYS           = "7"
      # N-02 closure (owner Option B): the boundary check compares the received
      # X-Origin-Verify against this value, byte-exactly and case-sensitively,
      # and fails closed on absent, empty, duplicated or mismatched input. The
      # application must never log the value, its length or a comparison result.
      EDGE_ORIGIN_VERIFY = var.edge_origin_verify
    })
  }

  lifecycle {
    postcondition {
      condition     = self.code_sha256 == var.lambda_zip.code_sha256
      error_message = "Installed code differs from the candidate."
    }
    precondition {
      condition = try(
        length(var.test_acl_fqdn) > 0 && length(trimspace(var.test_ws_audience)) > 0 &&
        var.test_ws_audience != var.api_audience,
        false
      )
      error_message = "Each target requires an ACL identity and a separate observation audience."
    }
  }

  tags = var.tags

  depends_on = [aws_cloudwatch_log_group.console]
}

resource "aws_apigatewayv2_api" "console" {
  name          = "${var.name_prefix}-console-api"
  description   = "Console API, same-origin behind CloudFront"
  protocol_type = "HTTP"

  # N-02 (rev2 Security SEC-I1): the default execute-api host must not remain a
  # second ingress. It bypasses the CloudFront edge WAF rate bound, the response
  # headers policy and the CORS shape. With this flag only the dedicated regional
  # custom domain below is invokable.
  disable_execute_api_endpoint = true

  tags = var.tags
}

# Dedicated regional custom domain used as the CloudFront /api/* origin. It is
# deliberately not the shared execute-api hostname, so the origin trust boundary
# is explicit and can later carry provider-supported mutual TLS or an
# application-level origin-verify header without re-addressing the edge.
resource "aws_apigatewayv2_domain_name" "console" {
  domain_name = var.api_fqdn

  domain_name_configuration {
    certificate_arn = var.certificate_arn
    endpoint_type   = "REGIONAL"
    security_policy = "TLS_1_2"
  }

  tags = var.tags
}

resource "aws_apigatewayv2_api_mapping" "console" {
  api_id      = aws_apigatewayv2_api.console.id
  domain_name = aws_apigatewayv2_domain_name.console.id
  stage       = aws_apigatewayv2_stage.default.id
}

resource "aws_apigatewayv2_authorizer" "jwt" {
  api_id           = aws_apigatewayv2_api.console.id
  name             = "demo-jwt"
  authorizer_type  = "JWT"
  identity_sources = ["$request.header.Authorization"]

  jwt_configuration {
    audience = [var.api_audience]
    issuer   = var.issuer_url
  }

  lifecycle {
    precondition {
      condition     = length(trimspace(var.oidc_ready_id)) > 0
      error_message = "The OIDC discovery and JWKS verification must complete before creating the JWT authorizer."
    }
  }
}

resource "aws_apigatewayv2_integration" "console" {
  api_id                 = aws_apigatewayv2_api.console.id
  integration_type       = "AWS_PROXY"
  integration_uri        = aws_lambda_function.console.invoke_arn
  integration_method     = "POST"
  payload_format_version = "2.0"
  timeout_milliseconds   = 15000
}

resource "aws_apigatewayv2_route" "console_proxy" {
  api_id             = aws_apigatewayv2_api.console.id
  route_key          = "ANY /api/{proxy+}"
  target             = "integrations/${aws_apigatewayv2_integration.console.id}"
  authorization_type = "JWT"
  authorizer_id      = aws_apigatewayv2_authorizer.jwt.id
}

resource "aws_cloudwatch_log_group" "access" {
  name              = "/aws/apigateway/${var.name_prefix}-console-api"
  retention_in_days = var.log_retention_days

  tags = var.tags
}

resource "aws_apigatewayv2_stage" "default" {
  api_id      = aws_apigatewayv2_api.console.id
  name        = "$default"
  auto_deploy = true

  # No Authorization or Sec-WebSocket-Protocol field appears in this format:
  # request headers are never logged for the console API.
  access_log_settings {
    destination_arn = aws_cloudwatch_log_group.access.arn

    format = jsonencode({
      requestId      = "$context.requestId"
      ip             = "$context.identity.sourceIp"
      requestTime    = "$context.requestTime"
      httpMethod     = "$context.httpMethod"
      routeKey       = "$context.routeKey"
      status         = "$context.status"
      protocol       = "$context.protocol"
      responseLength = "$context.responseLength"
      integrationErr = "$context.integrationErrorMessage"
    })
  }

  default_route_settings {
    detailed_metrics_enabled = true
    throttling_burst_limit   = var.throttle_burst_limit
    throttling_rate_limit    = var.throttle_rate_limit
  }

  tags = var.tags
}

resource "aws_lambda_permission" "apigw" {
  statement_id  = "AllowConsoleApiInvoke"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.console.function_name
  principal     = "apigateway.amazonaws.com"
  source_arn    = "${aws_apigatewayv2_api.console.execution_arn}/*/*"
}
