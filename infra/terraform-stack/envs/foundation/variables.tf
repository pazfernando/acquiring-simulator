variable "aws_account_id" { type = string }
variable "aws_region" { type = string }
variable "aws_role_arn" { type = string }

variable "environment" {
  description = "Environment name. Appears in resource names, the realm and the OIDC subject. Deployment input."
  type        = string

  validation {
    condition     = contains(["test", "prod"], var.environment)
    error_message = "Expected test or prod."
  }
}

variable "dns_zone_id" { type = string }

variable "state_bucket_arn" {
  description = "ARN of the fresh SSE-S3 Terraform state bucket."
  type        = string
}

variable "state_key" {
  validation {
    condition     = var.environment == "test" && var.state_key == "env/test/foundation/terraform.tfstate" && var.aws_role_arn == "arn:aws:iam::650251690024:role/github-oidc-foundation"
    error_message = "Only the pinned TEST foundation state and writer are enabled."
  }
  description = "Exact default workspace key configured in the backend."
  type        = string
}

variable "github_oidc_subject" {
  description = "Exact OIDC subject GitHub emits for this repository/environment. No wildcard."
  type        = string

  validation {
    condition     = length(var.github_oidc_subject) > 0 && !strcontains(var.github_oidc_subject, "*")
    error_message = "github_oidc_subject must be the exact subject string; wildcards are rejected."
  }
}

variable "create_oidc_provider" {
  description = "Create the GitHub OIDC provider in this account."
  type        = bool
  default     = true
}

variable "existing_oidc_provider_arn" {
  description = "Existing GitHub OIDC provider ARN when create_oidc_provider is false."
  type        = string
  default     = null
}

variable "tags" {
  description = "Additional tags."
  type        = map(string)
  default     = {}
}

variable "foundation_sha256" {
  type = string
  validation {
    condition     = can(regex("^[a-f0-9]{64}$", var.foundation_sha256))
    error_message = "Expected the reviewed Foundation tree fingerprint."
  }
}
