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

variable "state_key" { type = string }

# Publish only the logical name, never the Environment settings.
output "environment" {
  value = var.environment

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
}
