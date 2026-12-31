locals {
  function_prefix = "arn:aws:lambda:${var.aws_region}:${var.aws_account_id}:function:${local.name_prefix}-"
  account_root    = "arn:aws:iam::${var.aws_account_id}:root"
  issuer_curve    = "ECC_NIST_EDWARDS25519"
}

resource "aws_iam_role_policy" "console_dispatch" {
  name = "${var.environment}-console-dispatch"
  role = module.api.console_role_name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "execute-api:Invoke"
      Resource  = "${module.mtls_acl.execution_arn}/v1/POST/console/v1/authorizations"
      Condition = { ArnEquals = { "lambda:SourceFunctionArn" = "${local.function_prefix}console-api" } }
    }]
  })
}

resource "aws_iam_role_policy" "acl_authorize" {
  name = "${var.environment}-acl-authorize"
  role = module.mtls_acl.backend_name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "execute-api:Invoke"
      Resource  = "${module.mtls_processor.execution_arn}/v1/POST/internal/sim-iso87a/v1/authorizations"
      Condition = { ArnEquals = { "lambda:SourceFunctionArn" = "${local.function_prefix}acl" } }
    }]
  })
}

resource "aws_kms_key" "issuer" {
  depends_on               = [module.mtls_acl, module.mtls_processor]
  description              = "${upper(var.environment)} Operation A issuer decisions"
  key_usage                = "SIGN_VERIFY"
  customer_master_key_spec = local.issuer_curve
  multi_region             = false
  enable_key_rotation      = false
  tags                     = local.common_tags
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "ManageWithoutSigning"
        Effect    = "Allow"
        Principal = { AWS = local.account_root }
        Action    = ["kms:DescribeKey", "kms:GetKeyPolicy", "kms:PutKeyPolicy", "kms:ListResourceTags", "kms:TagResource", "kms:UntagResource", "kms:GetPublicKey", "kms:ListGrants"]
        Resource  = "*"
      },
      {
        # The AWS provider reads rotation status on create and refresh, even
        # for asymmetric keys. This grants no rotation or signing capability.
        Sid       = "DeliveryReadRotationStatus"
        Effect    = "Allow"
        Principal = { AWS = var.aws_role_arn }
        Action    = "kms:GetKeyRotationStatus"
        Resource  = "*"
      },
      {
        # In a KMS key policy "*" means this key only. Keep the default
        # KMS waiting period; do not delegate deletion through account root.
        Sid       = "DeliveryScheduleIssuerDeletion"
        Effect    = "Allow"
        Principal = { AWS = var.aws_role_arn }
        Action    = "kms:ScheduleKeyDeletion"
        Resource  = "*"
      },
      {
        Sid       = "IssuerOnly"
        Effect    = "Allow"
        Principal = { AWS = "arn:aws:iam::${var.aws_account_id}:role/${local.name_prefix}-issuer" }
        Action    = "kms:Sign"
        Resource  = "*"
        Condition = { StringEquals = { "kms:SigningAlgorithm" = "ED25519_SHA_512" } }
      },
      {
        Sid       = "VerifyLocally"
        Effect    = "Allow"
        Principal = { AWS = "arn:aws:iam::${var.aws_account_id}:role/${local.name_prefix}-processor" }
        Action    = "kms:GetPublicKey"
        Resource  = "*"
      }
    ]
  })
}

# SourceFunctionArn belongs on the execution role, not the KMS resource policy.
resource "aws_iam_role_policy" "issuer_source" {
  name = "${var.environment}-issuer-source"
  role = module.mtls_acl.producer_name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Deny"
      Action    = "kms:Sign"
      Resource  = aws_kms_key.issuer.arn
      Condition = { ArnNotEquals = { "lambda:SourceFunctionArn" = "${local.function_prefix}issuer" } }
    }]
  })
}

output "issuer_key_sha256" {
  value = sha256(aws_kms_key.issuer.arn)
}
