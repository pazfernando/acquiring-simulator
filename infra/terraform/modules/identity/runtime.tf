# Guardrail attached to runtime roles. It makes the SR2-02 shape explicit:
# an invocation outside a Lambda execution context, or from another account,
# is denied rather than merely absent from an allow list.
data "aws_iam_policy_document" "runtime_guardrail" {
  statement {
    sid       = "DenyInvokeOutsideFunctionContext"
    effect    = "Deny"
    actions   = ["lambda:InvokeFunction"]
    resources = ["*"]

    condition {
      test     = "Null"
      variable = "lambda:SourceFunctionArn"
      values   = ["true"]
    }
  }

  statement {
    sid       = "DenyCrossAccountAccess"
    effect    = "Deny"
    actions   = ["*"]
    resources = ["*"]

    condition {
      test     = "StringNotEquals"
      variable = "aws:PrincipalAccount"
      values   = [var.aws_account_id]
    }
  }

  statement {
    sid       = "DenySecurityServiceTampering"
    effect    = "Deny"
    actions   = ["cloudtrail:StopLogging", "cloudtrail:DeleteTrail", "guardduty:DeleteDetector"]
    resources = ["*"]
  }
}

resource "aws_iam_policy" "runtime_guardrail" {
  name        = "${var.name_prefix}-runtime-guardrail"
  description = "Explicit-deny guardrail for simulator runtime roles"
  policy      = data.aws_iam_policy_document.runtime_guardrail.json

  tags = var.tags
}

output "runtime_guardrail_policy_arn" {
  description = "Policy ARN to attach to every runtime execution role."
  value       = aws_iam_policy.runtime_guardrail.arn
}
