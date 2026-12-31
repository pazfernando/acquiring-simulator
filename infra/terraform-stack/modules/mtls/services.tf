locals {
  test_processor = var.name_prefix == "${local.prefix}-processor"
  registry       = var.test_authority.registry_arn
  journal        = trimsuffix(local.registry, "registry")
  service_policy = {
    Version = "2012-10-17"
    Statement = concat([
      {
        Effect   = "Allow"
        Action   = "dynamodb:GetItem"
        Resource = local.registry
        Condition = {
          "ForAllValues:StringLike" = { "dynamodb:LeadingKeys" = concat([
            "ENV#${var.environment}#MANDATE#*"
          ], local.test_processor ? ["ENV#${var.environment}#C2#*"] : ["ENV#${var.environment}#PROOF#*"]) }
          Null = { "dynamodb:LeadingKeys" = "false" }
        }
      },
      {
        Effect   = "Allow"
        Action   = "dynamodb:PutItem"
        Resource = local.registry
        Condition = {
          "ForAllValues:StringLike" = { "dynamodb:LeadingKeys" = local.test_processor ? ["ENV#${var.environment}#SEND#*", "ENV#${var.environment}#PROOF#*"] : ["ENV#${var.environment}#C2#*"] }
          Null                      = { "dynamodb:LeadingKeys" = "false" }
        }
      },
      {
        Effect   = "Allow"
        Action   = "dynamodb:GetItem"
        Resource = ["${local.journal}journal", "${local.journal}events"]
        Condition = {
          "ForAllValues:StringLike" = { "dynamodb:LeadingKeys" = concat(["AUTH#*", "ENV#${var.environment}#*", "EVID#${var.environment}#*"],
          local.test_processor ? [] : ["BIZ#*"]) }
          Null = { "dynamodb:LeadingKeys" = "false" }
        }
      },
      {
        Effect   = "Allow"
        Action   = ["dynamodb:PutItem", "dynamodb:ConditionCheckItem"]
        Resource = ["${local.journal}journal", "${local.journal}events"]
        Condition = {
          StringEquals = { "dynamodb:EnclosingOperation" = "TransactWriteItems" }
          "ForAllValues:StringLike" = { "dynamodb:LeadingKeys" = [
            "AUTH#*", "ENV#${var.environment}#*", local.test_processor ? "EVID#${var.environment}#*" : "BIZ#*"
          ] }
          Null = { "dynamodb:LeadingKeys" = "false" }
        }
      },
      {
        Effect   = "Allow"
        Action   = "dynamodb:PutItem"
        Resource = "${local.journal}journal"
        Condition = {
          "ForAllValues:StringLike" = { "dynamodb:LeadingKeys" = [local.test_processor ? "EVIDQ#${var.environment}#*" : "REJ#*"] }
          Null                      = { "dynamodb:LeadingKeys" = "false" }
        }
      }
      ], local.test_processor ? [] : [{
        Effect   = "Allow"
        Action   = "dynamodb:ConditionCheckItem"
        Resource = local.registry
        Condition = {
          StringEquals = { "dynamodb:EnclosingOperation" = "TransactWriteItems" }
          "ForAllValues:StringLike" = { "dynamodb:LeadingKeys" = [
            "ENV#${var.environment}#MANDATE#*"
          ] }
          Null = { "dynamodb:LeadingKeys" = "false" }
        }
    }], [for grant in local.network_grants : grant if local.test_processor])
  }
}

resource "aws_iam_role" "backend" {
  name               = var.name_prefix
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json
  tags               = var.tags
}

resource "aws_iam_role_policy" "backend" {
  name   = "${var.environment}-service"
  role   = aws_iam_role.backend.id
  policy = jsonencode(local.service_policy)
}

resource "aws_iam_role_policy_attachment" "backend_guardrail" {
  role       = aws_iam_role.backend.name
  policy_arn = var.guardrail_policy_arn
}

output "backend_role" {
  value = aws_iam_role.backend.arn
}

# One private runtime per module instance. No API resources or service grants.
resource "aws_iam_role" "producer" {
  name               = local.test_processor ? "${local.prefix}-network" : "${local.prefix}-issuer"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json
  tags               = var.tags
}

resource "aws_iam_role_policy" "producer" {
  name = "${var.environment}-evidence"
  role = aws_iam_role.producer.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat([for grant in local.network_policy : grant if local.test_processor],
    [for grant in local.issuer_policy : grant if !local.test_processor])
  })
}

resource "aws_iam_role_policy_attachment" "producer_guardrail" {
  role       = aws_iam_role.producer.name
  policy_arn = var.guardrail_policy_arn
}

output "backend_name" { value = aws_iam_role.backend.name }
output "producer_name" { value = aws_iam_role.producer.name }
output "producer_role" { value = aws_iam_role.producer.arn }

# The ACL domain's signed version read starts at Console to exercise both POSTs.
resource "aws_api_gateway_resource" "version" {
  count       = local.test_processor ? 0 : 1
  rest_api_id = aws_api_gateway_rest_api.this.id
  parent_id   = aws_api_gateway_rest_api.this.root_resource_id
  path_part   = "version"
}

resource "aws_api_gateway_method" "version" {
  count         = local.test_processor ? 0 : 1
  rest_api_id   = aws_api_gateway_rest_api.this.id
  resource_id   = aws_api_gateway_resource.version[0].id
  http_method   = "GET"
  authorization = "AWS_IAM"
}

resource "aws_api_gateway_integration" "version" {
  count                   = local.test_processor ? 0 : 1
  rest_api_id             = aws_api_gateway_rest_api.this.id
  resource_id             = aws_api_gateway_resource.version[0].id
  http_method             = aws_api_gateway_method.version[0].http_method
  integration_http_method = "POST"
  type                    = "AWS_PROXY"
  uri                     = "arn:aws:apigateway:${var.aws_region}:lambda:path/2015-03-31/functions/${local.functions}console-api/invocations"
}
