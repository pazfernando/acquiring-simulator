# Provider-free settings contract, also used by the stack. No deployment trust.
terraform {
  required_version = "= 1.17.2"
}

variable "environment" {
  type = string
  validation {
    condition     = contains(["test", "prod"], var.environment)
    error_message = "Expected test or prod."
  }
}

variable "aws_account_id" {
  type = string
  validation {
    condition     = can(regex("^[0-9]{12}$", var.aws_account_id))
    error_message = "Invalid AWS account."
  }
}

variable "aws_region" {
  type = string
  validation {
    condition     = var.aws_region == (var.environment == "test" ? "us-east-2" : "us-east-1")
    error_message = "Expected us-east-2 for TEST or us-east-1 for PROD."
  }
}

variable "aws_role_arn" { type = string }

variable "base_domain" { type = string }

variable "dns_zone_id" { type = string }

variable "state_bucket_arn" { type = string }

variable "delivery_group" {
  type = string
  validation {
    condition     = contains(["foundation", "application"], var.delivery_group)
    error_message = "Expected foundation or application."
  }
}

variable "state_region" { type = string }

variable "state_key" { type = string }

# Optional only for offline settings checks and child module calls. The delivery
# workflow passes private AWS CLI JSON receipts to this provider-free module.
variable "caller_file" {
  type    = string
  default = null
}

variable "backend_receipts" {
  type    = string
  default = null
}

locals {
  caller = try(jsondecode(file(var.caller_file)), null)

  proof = {
    for key in ["zone", "gateway", "location", "owner", "acl", "enc", "pab", "own", "head"] :
    key => try(jsondecode(file("${var.backend_receipts}/${key}.json")), null)
  }
  encryption = try(local.proof.enc.ServerSideEncryptionConfiguration.Rules, [])
  ownership  = try(local.proof.own.OwnershipControls.Rules, [])
  blocks     = try(local.proof.pab.PublicAccessBlockConfiguration, null)
  head       = local.proof.head
}

# Publish only the logical name, never the Environment settings.
output "environment" {
  value = var.environment

  # GitHub string comparisons ignore case. Bind the exact TEST values here.
  precondition {
    condition = var.environment != "test" || (
      var.aws_account_id == "650251690024" &&
      var.base_domain == "test.acq-sim.cloudio.click" &&
      var.dns_zone_id == "Z04859459S1V8RXNLR90" &&
      var.state_region == "us-east-1" &&
      var.state_key == "env/test/${var.delivery_group}/terraform.tfstate" &&
      var.aws_role_arn == "arn:aws:iam::650251690024:role/github-oidc-${var.delivery_group}"
    )
    error_message = "Wrong TEST account, domain, zone, backend region or mismatched writer and state."
  }

  precondition {
    condition     = can(regex("^arn:aws:iam::${var.aws_account_id}:role/([A-Za-z0-9+=,.@_-]+/)*[A-Za-z0-9+=,.@_-]{1,64}$", var.aws_role_arn))
    error_message = "Expected an IAM role in the selected account."
  }

  precondition {
    condition = (
      length(var.base_domain) <= 243 && !strcontains(var.base_domain, "execute-api") &&
      !can(regex("[.][0-9]+$", var.base_domain)) &&
      can(regex("^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?([.][a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$", var.base_domain))
    )
    error_message = "Invalid base domain for the six service hosts."
  }

  precondition {
    condition     = can(regex("^Z[A-Z0-9]{1,32}$", var.dns_zone_id))
    error_message = "Expected a Route 53 hosted zone ID."
  }

  precondition {
    condition = (
      can(regex("^arn:aws:s3:::[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$", var.state_bucket_arn)) &&
      !strcontains(var.state_bucket_arn, "..") &&
      !can(regex("^arn:aws:s3:::acq-sim-(test|prod)-console-[0-9]{12}-${var.aws_region}$", var.state_bucket_arn)) &&
      (var.environment != "test" || var.state_bucket_arn == "arn:aws:s3:::acq-sim-tfstate-650251690024-us-east-1-an")
    )
    error_message = "Invalid state bucket or wrong target. TEST retains its external bucket."
  }

  precondition {
    condition = var.environment == "test" ? contains(["env/test/foundation/terraform.tfstate", "env/test/application/terraform.tfstate"], var.state_key) : (
      length("${var.state_key}.tflock") <= 1024 &&
      alltrue([
        for segment in split("/", var.state_key) :
        can(regex("^[A-Za-z0-9_.-]+$", segment)) &&
        !contains([".", "..", "test"], lower(segment)) && !endswith(lower(segment), ".tflock")
      ])
    )
    error_message = "Expected the scoped TEST key or a distinct state key outside the TEST namespace, not a lock path."
  }

  precondition {
    condition = var.caller_file == null ? var.backend_receipts == null : try(
      local.caller.Account == var.aws_account_id &&
      local.caller.Arn == "arn:aws:sts::${var.aws_account_id}:assumed-role/${basename(var.aws_role_arn)}/terraform-${var.environment}-plan",
      false
    )
    error_message = "Unexpected STS account, role or session. No backend access permitted."
  }

  precondition {
    condition = var.backend_receipts == null || try(
      local.proof.zone.id == "/hostedzone/${var.dns_zone_id}" &&
      local.proof.zone.private == false &&
      lower(trimsuffix(local.proof.zone.name, ".")) == var.base_domain,
      false
    )
    error_message = "Expected the public TEST hosted zone with its exact ID and base domain."
  }

  precondition {
    condition = var.backend_receipts == null || try(
      can(regex("^arn:aws:iam::${var.aws_account_id}:role/[A-Za-z0-9+=,.@_/-]+$", local.proof.gateway.cloudwatchRoleArn)),
      false
    )
    error_message = "Missing or invalid regional API Gateway CloudWatch Logs role."
  }

  precondition {
    condition = var.backend_receipts == null || try(
      local.proof.location.LocationConstraint == null &&
      can(regex("^[a-f0-9]{64}$", local.proof.owner.id)) &&
      local.proof.owner.id == local.proof.acl.id &&
      can(local.encryption[0]) && alltrue([
        for rule in local.encryption : contains(["AES256", "aws:kms"], rule.ApplyServerSideEncryptionByDefault.SSEAlgorithm)
      ]) &&
      can(local.ownership[0]) && alltrue([
        for rule in local.ownership : rule.ObjectOwnership == "BucketOwnerEnforced"
      ]) &&
      local.blocks.BlockPublicAcls == true && local.blocks.IgnorePublicAcls == true &&
      local.blocks.BlockPublicPolicy == true && local.blocks.RestrictPublicBuckets == true &&
      local.head.ContentLength > 0 && local.head.ContentLength == floor(local.head.ContentLength) &&
      contains(["AES256", "aws:kms"], local.head.ServerSideEncryption) &&
      try(local.head.DeleteMarker == false, true) && !can(local.head.Error),
      false
    )
    error_message = "Expected private, owner-enforced encrypted TEST storage in us-east-1 and a nonempty encrypted state."
  }
}
