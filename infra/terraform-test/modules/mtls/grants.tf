variable "aws_account_id" { type = string }

locals {
  network_grants = [{ "Action" : "lambda:InvokeFunction", "Condition" : { "ArnEquals" : { "lambda:SourceFunctionArn" : "arn:aws:lambda:us-east-2:${var.aws_account_id}:function:acq-sim-test-processor" } }, "Effect" : "Allow", "Resource" : "arn:aws:lambda:us-east-2:${var.aws_account_id}:function:acq-sim-test-network:test" }]
  issuer_policy  = [{ "Action" : ["dynamodb:GetItem", "dynamodb:PutItem"], "Condition" : { "ForAllValues:StringLike" : { "dynamodb:LeadingKeys" : ["ISSUER#*"] }, "Null" : { "dynamodb:LeadingKeys" : "false" } }, "Effect" : "Allow", "Resource" : "arn:aws:dynamodb:us-east-2:${var.aws_account_id}:table/acq-sim-test-issuer-truth" }]
  network_policy = [{ "Action" : "lambda:InvokeFunction", "Condition" : { "ArnEquals" : { "lambda:SourceFunctionArn" : "arn:aws:lambda:us-east-2:${var.aws_account_id}:function:acq-sim-test-network" } }, "Effect" : "Allow", "Resource" : "arn:aws:lambda:us-east-2:${var.aws_account_id}:function:acq-sim-test-issuer:test" }]
}
