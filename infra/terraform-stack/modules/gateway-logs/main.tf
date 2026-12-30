terraform {
  required_version = "= 1.17.2"
}

variable "receipts" { type = string }
variable "phase" { type = string }
variable "environment" { type = string }
variable "operation" { type = string }
variable "delivery_group" { type = string }
variable "aws_account_id" { type = string }
variable "aws_region" { type = string }

locals {
  d       = var.receipts
  caller  = try(jsondecode(file("${local.d}/logging-caller.json")), null)
  gateway = try(jsondecode(file("${local.d}/logging-gateway.json")), null)
  created = try(jsondecode(file("${local.d}/logging-created.json")).Role, null)
  current = try(jsondecode(file("${local.d}/logging-current.json")).Role, null)
  grants  = try(jsondecode(file("${local.d}/logging-attached.json")), null)
  name    = "acq-sim-test-apigateway-logs"
  arn     = "arn:aws:iam::650251690024:role/${local.name}"
  policy  = "arn:aws:iam::aws:policy/service-role/AmazonAPIGatewayPushToCloudWatchLogs"
  trust   = jsondecode(file("${path.module}/trust.json"))

  approved = try(var.environment == "test" && var.delivery_group == "foundation" && var.operation == "foundation" &&
    var.aws_region == "us-east-2" && var.aws_account_id == "650251690024" && local.caller.Account == var.aws_account_id &&
    local.caller.Arn == "arn:aws:sts::650251690024:assumed-role/github-oidc/terraform-test-plan" &&
  contains(["detect", "create", "attach", "bind", "verify"], var.phase), false)

  # Only an authentic-looking GetAccount response can establish absence.
  # Reject alternate spellings and partial or malformed responses.
  # contains([null, ""], null) is unknown at plan time in Terraform 1.17.2.
  regional_role = try(local.gateway.cloudwatchRoleArn, null)
  unset         = local.regional_role == null || local.regional_role == ""
  configured    = can(regex("^arn:aws:iam::${var.aws_account_id}:role/([A-Za-z0-9+=,.@_-]+/)*[A-Za-z0-9+=,.@_-]{1,64}$", local.regional_role))
  valid_response = try(
    alltrue([for field in ["rateLimit", "burstLimit"] :
      local.gateway.throttleSettings[field] == tonumber(local.gateway.throttleSettings[field]) &&
      local.gateway.throttleSettings[field] >= 0
    ]) && !can(local.gateway.Error) &&
    alltrue([for key in keys(local.gateway) : lower(key) != "cloudwatchrolearn" || key == "cloudwatchRoleArn"]),
    false
  )
  regional = local.valid_response && (
    var.phase == "detect" ? (local.unset || local.configured) :
    var.phase == "verify" ? local.regional_role == local.arn : local.unset
  )

  same_role = try(local.created.Arn == local.arn && local.created.RoleName == local.name &&
    length(local.created.RoleId) > 0 && local.created.RoleId == local.current.RoleId &&
    local.current.RoleName == local.name && local.current.Arn == local.arn &&
  local.current.AssumeRolePolicyDocument == local.trust, false)
  exact_policy = try(one(local.grants.AttachedPolicies).PolicyArn == local.policy &&
  !try(local.grants.IsTruncated, false) && !can(local.grants.Marker) && !can(local.grants.NextToken), false)
}

output "verified" {
  value = true
  precondition {
    condition     = local.approved && local.regional
    error_message = "Regional logging: wrong caller, target, malformed response or unexpected existing setting."
  }
  precondition {
    condition     = contains(["detect", "create"], var.phase) || local.same_role
    error_message = "Regional logging: role identity or service trust mismatch."
  }
  precondition {
    condition     = !contains(["bind", "verify"], var.phase) || local.exact_policy
    error_message = "Regional logging: expected only the API Gateway CloudWatch Logs policy."
  }
}

# The detection job exports only a closed decision, never the AWS receipts.
output "decision" {
  value = var.phase == "detect" ? "status=${local.unset ? "missing" : "configured"}\n" : null
}
