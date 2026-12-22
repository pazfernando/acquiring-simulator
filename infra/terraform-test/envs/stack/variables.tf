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

variable "availability_zones" {
  description = "Two AZs in aws_region. Deployment input."
  type        = list(string)
}

variable "dns_zone_id" { type = string }

variable "state_bucket_arn" {
  description = "ARN of the fresh SSE-S3 Terraform state bucket."
  type        = string
}

variable "state_key" {
  description = "Exact default workspace key configured in the backend."
  type        = string
}

variable "legacy_state_bucket_names" {
  description = "Base: reviewed historical state bucket inventory; confirm absence before supplying an empty set. Isolated TEST: known exclusions only; empty means none known."
  type        = set(string)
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
