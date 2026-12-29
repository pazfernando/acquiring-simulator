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
    condition     = var.environment == "test" && var.state_key == "env/test/application/terraform.tfstate" && var.aws_role_arn == "arn:aws:iam::650251690024:role/github-oidc-application"
    error_message = "Only the pinned TEST application state and writer are enabled."
  }
  description = "Exact default workspace key configured in the backend."
  type        = string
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
