variable "aws_account_id" { type = string }
variable "aws_region" { type = string }
variable "environment" { type = string }

locals {
  prefix    = "acq-sim-${var.environment}"
  functions = "arn:aws:lambda:${var.aws_region}:${var.aws_account_id}:function:${local.prefix}-"

  network_grants = [{
    Action    = "lambda:InvokeFunction"
    Condition = { ArnEquals = { "lambda:SourceFunctionArn" = "${local.functions}processor" } }
    Effect    = "Allow"
    Resource  = "${local.functions}network:${var.environment}"
  }]
  issuer_policy = [{
    Action = ["dynamodb:GetItem", "dynamodb:PutItem"]
    Condition = {
      "ForAllValues:StringLike" = { "dynamodb:LeadingKeys" = ["ISSUER#*"] }
      Null                      = { "dynamodb:LeadingKeys" = "false" }
    }
    Effect   = "Allow"
    Resource = "arn:aws:dynamodb:${var.aws_region}:${var.aws_account_id}:table/${local.prefix}-issuer-truth"
  }]
  network_policy = [{
    Action    = "lambda:InvokeFunction"
    Condition = { ArnEquals = { "lambda:SourceFunctionArn" = "${local.functions}network" } }
    Effect    = "Allow"
    Resource  = "${local.functions}issuer:${var.environment}"
  }]
}
