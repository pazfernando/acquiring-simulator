locals {
  oidc_provider_arn = var.create_oidc_provider ? aws_iam_openid_connect_provider.github[0].arn : var.oidc_provider_arn
  deploy_role_name  = "${var.name_prefix}-github-deploy-sse-s3"
  deploy_role_arn   = "arn:aws:iam::${var.aws_account_id}:role/${local.deploy_role_name}"
  state_object_arn  = "${var.state_bucket_arn}/${var.state_key}"
  console_arn       = "arn:aws:s3:::${var.console_bucket_name}"
  artifact_arn      = "arn:aws:s3:::${var.release_artifact_bucket_name}"
}

resource "aws_iam_openid_connect_provider" "github" {
  count = var.create_oidc_provider ? 1 : 0

  url            = "https://token.actions.githubusercontent.com"
  client_id_list = [var.github_oidc_audience]

  tags = merge(var.tags, { "Name" = "${var.name_prefix}-github-oidc" })
}

data "aws_iam_policy_document" "deploy_assume" {
  statement {
    sid     = "GitHubActionsExactSubject"
    effect  = "Allow"
    actions = ["sts:AssumeRoleWithWebIdentity"]

    principals {
      type        = "Federated"
      identifiers = [local.oidc_provider_arn]
    }

    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:aud"
      values   = [var.github_oidc_audience]
    }

    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:sub"
      values   = [var.github_oidc_subject]
    }
  }
}

resource "aws_iam_role" "deploy" {
  name                 = local.deploy_role_name
  description          = "GitHub Actions OIDC deploy role for ${var.name_prefix}; exact subject, no long-lived keys"
  assume_role_policy   = data.aws_iam_policy_document.deploy_assume.json
  max_session_duration = 3600

  # A legacy stack must stop on replacement, never repurpose its deploy identity.
  lifecycle {
    prevent_destroy = true
    precondition {
      condition = length(toset([var.state_bucket_arn, local.console_arn, local.artifact_arn])) == 3 && alltrue([
        for uri in var.truststore_uris : "arn:aws:s3:::${split("/", uri)[2]}" != var.state_bucket_arn
      ])
      error_message = "The fresh state bucket must be separate from publication and truststore buckets, and publication buckets must be distinct."
    }
  }

  tags = var.tags
}

data "aws_iam_policy_document" "state" {
  statement {
    sid       = "ReadStateBucketMetadata"
    effect    = "Allow"
    actions   = ["s3:GetBucketLocation", "s3:GetBucketVersioning", "s3:GetEncryptionConfiguration"]
    resources = [var.state_bucket_arn]
  }

  statement {
    sid       = "ListDefaultBackend"
    effect    = "Allow"
    actions   = ["s3:ListBucket"]
    resources = [var.state_bucket_arn]

    condition {
      test     = "StringEquals"
      variable = "s3:prefix"
      values   = ["env:/"]
    }
  }

  statement {
    sid       = "ReadAndWriteState"
    effect    = "Allow"
    actions   = ["s3:GetObject", "s3:GetObjectVersion", "s3:PutObject"]
    resources = [local.state_object_arn]
  }

  statement {
    sid       = "ManageStateLockAndReservation"
    effect    = "Allow"
    actions   = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"]
    resources = ["${local.state_object_arn}.tflock", "${local.state_object_arn}.test-release"]
  }
}

data "aws_iam_policy_document" "deploy" {
  statement {
    sid    = "ReadCallerIdentity"
    effect = "Allow"
    actions = [
      "sts:GetCallerIdentity",
    ]
    resources = ["*"]
  }

  statement {
    sid       = "ManageConsoleBucket"
    effect    = "Allow"
    actions   = ["s3:*"]
    resources = [local.console_arn]
  }

  statement {
    sid       = "ReadArtifactBucketVersioning"
    effect    = "Allow"
    actions   = ["s3:GetBucketVersioning"]
    resources = [local.artifact_arn]
  }

  statement {
    sid       = "PublishApplicationReleases"
    effect    = "Allow"
    actions   = ["s3:GetObject", "s3:GetObjectVersion", "s3:PutObject"]
    resources = ["${local.artifact_arn}/releases/${var.environment}/*", "${local.console_arn}/releases/${var.environment}/*"]
  }

  statement {
    sid       = "ReadPinnedTruststores"
    effect    = "Allow"
    actions   = ["s3:GetObject", "s3:GetObjectVersion"]
    resources = [for uri in var.truststore_uris : replace(uri, "s3://", "arn:aws:s3:::")]
  }

  dynamic "statement" {
    for_each = length(var.legacy_state_bucket_names) > 0 ? [var.legacy_state_bucket_names] : []
    content {
      sid       = "DenyHistoricalStateAccess"
      effect    = "Deny"
      actions   = ["s3:*"]
      resources = flatten([for bucket in statement.value : ["arn:aws:s3:::${bucket}", "arn:aws:s3:::${bucket}/*"]])
    }
  }

  statement {
    sid       = "DenyDirectKmsAccess"
    effect    = "Deny"
    actions   = ["kms:*"]
    resources = ["*"]
  }

  statement {
    sid         = "ProtectDeployIdentities"
    effect      = "Deny"
    not_actions = ["iam:Get*", "iam:List*"]
    resources = [
      "arn:aws:iam::${var.aws_account_id}:role/acq-sim-*-github-deploy",
      "arn:aws:iam::${var.aws_account_id}:policy/acq-sim-*-github-deploy",
      local.deploy_role_arn,
      "arn:aws:iam::${var.aws_account_id}:policy/${local.deploy_role_name}",
      "arn:aws:iam::${var.aws_account_id}:policy/${local.deploy_role_name}-state",
    ]
  }

  # Resource creation for the authored module set. Resource "*" is unavoidable
  # for create/list APIs that do not accept an ARN scope; the guardrail denies
  # privilege-escalation and account-level actions, and the role is scoped to
  # this account by the provider's allowed_account_ids.
  statement {
    sid    = "SimulatorServiceManagement"
    effect = "Allow"
    actions = [
      "acm:*",
      "apigateway:*",
      "application-autoscaling:*",
      "cloudfront:*",
      "cloudwatch:*",
      "dynamodb:*",
      "ec2:*",
      "ecr:*",
      "ecs:*",
      "elasticloadbalancing:*",
      "es:*",
      "iam:Get*",
      "iam:List*",
      "lambda:*",
      "logs:*",
      "rds:*",
      "route53:*",
      "secretsmanager:CreateSecret",
      "secretsmanager:DescribeSecret",
      "secretsmanager:GetResourcePolicy",
      "secretsmanager:PutResourcePolicy",
      "secretsmanager:TagResource",
      "ssm:AddTagsToResource",
      "ssm:DescribeParameters",
      "ssm:GetParameter",
      "ssm:GetParameters",
      "ssm:GetParametersByPath",
      "ssm:PutParameter",
      "tag:*",
      "wafv2:*",
    ]
    resources = ["*"]
  }

  statement {
    sid    = "ManagePrefixedIamRoles"
    effect = "Allow"
    actions = [
      "iam:CreateRole",
      "iam:DeleteRole",
      "iam:GetRole",
      "iam:GetRolePolicy",
      "iam:ListRolePolicies",
      "iam:PutRolePolicy",
      "iam:DeleteRolePolicy",
      "iam:AttachRolePolicy",
      "iam:DetachRolePolicy",
      "iam:ListAttachedRolePolicies",
      "iam:TagRole",
      "iam:UntagRole",
      "iam:UpdateAssumeRolePolicy",
      "iam:UpdateRole",
      "iam:UpdateRoleDescription",
      "iam:CreateInstanceProfile",
      "iam:DeleteInstanceProfile",
      "iam:GetInstanceProfile",
      "iam:AddRoleToInstanceProfile",
      "iam:RemoveRoleFromInstanceProfile",
    ]
    resources = [
      "arn:aws:iam::${var.aws_account_id}:role/${var.name_prefix}-*",
      "arn:aws:iam::${var.aws_account_id}:instance-profile/${var.name_prefix}-*",
    ]
  }

  statement {
    sid    = "ManagePrefixedIamPolicies"
    effect = "Allow"
    actions = [
      "iam:CreatePolicy",
      "iam:DeletePolicy",
      "iam:GetPolicy",
      "iam:GetPolicyVersion",
      "iam:ListPolicyVersions",
      "iam:CreatePolicyVersion",
      "iam:DeletePolicyVersion",
      "iam:ListEntitiesForPolicy",
      "iam:TagPolicy",
      "iam:UntagPolicy",
    ]
    resources = ["arn:aws:iam::${var.aws_account_id}:policy/${var.name_prefix}-*"]
  }

  statement {
    sid       = "PassOnlyRuntimeRoles"
    effect    = "Allow"
    actions   = ["iam:PassRole"]
    resources = ["arn:aws:iam::${var.aws_account_id}:role/${var.name_prefix}-*"]

    condition {
      test     = "StringEquals"
      variable = "iam:PassedToService"
      values = [
        "lambda.amazonaws.com",
        "ecs-tasks.amazonaws.com",
        "apigateway.amazonaws.com",
      ]
    }
  }

  # The existing test pipeline role manages only the idle sweep's rule and
  # state machine. Their execution roles cannot be assumed by the pipeline.
  dynamic "statement" {
    for_each = var.name_prefix == "acq-sim-test" ? {
      ManageIdleSchedule = {
        arn = "arn:aws:events:us-east-2:${var.aws_account_id}:rule/${var.name_prefix}-ws-idle"
        actions = ["events:DescribeRule", "events:PutRule", "events:ListTargetsByRule",
        "events:PutTargets", "events:ListTagsForResource", "events:TagResource", "events:UntagResource"]
      }
      ManageIdleSweeps = {
        arn = "arn:aws:states:us-east-2:${var.aws_account_id}:stateMachine:${var.name_prefix}-ws-idle"
        actions = ["states:DescribeStateMachine", "states:CreateStateMachine", "states:UpdateStateMachine",
        "states:ListTagsForResource", "states:TagResource", "states:UntagResource"]
      }
    } : {}
    content {
      sid       = statement.key
      effect    = "Allow"
      actions   = statement.value.actions
      resources = [statement.value.arn]
    }
  }

  dynamic "statement" {
    for_each = var.name_prefix == "acq-sim-test" ? toset(["events", "states"]) : toset([])
    content {
      effect    = "Allow"
      actions   = ["iam:PassRole"]
      resources = ["arn:aws:iam::${var.aws_account_id}:role/${var.name_prefix}-ws-idle-${statement.value}"]
      condition {
        test     = "StringEquals"
        variable = "iam:PassedToService"
        values   = ["${statement.value}.amazonaws.com"]
      }
    }
  }

  statement {
    sid    = "DenyAccountAndIdentityEscalation"
    effect = "Deny"
    actions = [
      "account:*",
      "aws-portal:*",
      "iam:CreateUser",
      "iam:CreateAccessKey",
      "iam:CreateLoginProfile",
      "iam:AttachUserPolicy",
      "iam:PutUserPolicy",
      "iam:UpdateAccountPasswordPolicy",
      "organizations:*",
      "sso:*",
      "sso-admin:*",
      "sts:AssumeRole",
    ]
    resources = ["*"]
  }

  statement {
    sid       = "DenyStateBucketDeletion"
    effect    = "Deny"
    actions   = ["s3:DeleteBucket"]
    resources = [var.state_bucket_arn]
  }
}

resource "aws_iam_policy" "deploy" {
  name        = local.deploy_role_name
  description = "Least-privilege Terraform deploy policy for ${var.name_prefix}"
  policy      = data.aws_iam_policy_document.deploy.json

  lifecycle {
    prevent_destroy = true
  }

  tags = var.tags
}

resource "aws_iam_role_policy_attachment" "deploy" {
  role       = aws_iam_role.deploy.name
  policy_arn = aws_iam_policy.deploy.arn

  lifecycle {
    prevent_destroy = true
  }
}

# Separate document keeps exact long object ARNs out of the application policy.
resource "aws_iam_policy" "state" {
  name   = "${local.deploy_role_name}-state"
  policy = data.aws_iam_policy_document.state.json
  tags   = var.tags
}

resource "aws_iam_role_policy_attachment" "state" {
  role       = aws_iam_role.deploy.name
  policy_arn = aws_iam_policy.state.arn
}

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
