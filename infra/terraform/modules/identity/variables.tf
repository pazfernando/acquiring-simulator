variable "name_prefix" {
  description = "Prefix for role and policy names."
  type        = string
}

variable "environment" {
  description = "Environment used in the reviewed publication prefix."
  type        = string
}

variable "aws_account_id" {
  description = "Account that owns the resources."
  type        = string
}

variable "state_bucket_arn" {
  description = "ARN of the fresh SSE-S3 Terraform state bucket."
  type        = string
  nullable    = false

  validation {
    condition     = can(regex("^arn:aws:s3:::[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$", var.state_bucket_arn))
    error_message = "Use a literal S3 bucket ARN."
  }
}

variable "state_key" {
  description = "Exact default workspace state key; also used to derive the lock and reservation keys."
  type        = string
  nullable    = false

  validation {
    # The allowed characters are single-byte UTF-8.
    condition = can(regex("^[A-Za-z0-9_.-]+(/[A-Za-z0-9_.-]+)*$", var.state_key)) && (
      length("${var.state_key}.test-release") <= 1024 &&
      !endswith(var.state_key, ".tflock") && !endswith(var.state_key, ".test-release") &&
      length(setintersection(toset(split("/", var.state_key)), toset([".", ".."]))) == 0
    )
    error_message = "Use a literal state key whose release reservation fits in 1024 bytes."
  }
}

variable "console_bucket_name" {
  description = "Reviewed console publication bucket."
  type        = string
  nullable    = false

  validation {
    condition     = can(regex("^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$", var.console_bucket_name))
    error_message = "Use a literal console bucket name."
  }
}

variable "release_artifact_bucket_name" {
  description = "Reviewed artifact publication bucket."
  type        = string
  nullable    = false

  validation {
    condition     = can(regex("^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$", var.release_artifact_bucket_name))
    error_message = "Use a literal artifact bucket name."
  }
}

variable "truststore_uris" {
  description = "Exact reviewed truststore object URIs."
  type        = set(string)
  nullable    = false

  validation {
    condition     = length(var.truststore_uris) > 0 && alltrue([for uri in var.truststore_uris : can(regex("^s3://[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]/[A-Za-z0-9_.+/-]+$", uri))])
    error_message = "Use literal truststore object URIs without policy metacharacters."
  }
}

variable "legacy_state_bucket_names" {
  description = "Reviewed historical state bucket inventory, explicitly supplied even when empty."
  type        = set(string)
  nullable    = false

  validation {
    condition = alltrue([for bucket in var.legacy_state_bucket_names : can(regex("^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$", bucket))]) && (
      length(setintersection(var.legacy_state_bucket_names, toset(concat([
        trimprefix(var.state_bucket_arn, "arn:aws:s3:::"),
        var.console_bucket_name, var.release_artifact_bucket_name,
      ], [for uri in var.truststore_uris : split("/", uri)[2]])))) == 0
    )
    error_message = "Historical state buckets must be literal names and must not overlap any fresh or application bucket."
  }
}

variable "github_oidc_subject" {
  description = "Exact OIDC subject GitHub emits for this repository and environment (classic or immutable form). No wildcard is accepted."
  type        = string

  validation {
    condition     = length(var.github_oidc_subject) > 0 && !strcontains(var.github_oidc_subject, "*")
    error_message = "github_oidc_subject must be the exact subject string; wildcards are rejected."
  }
}

variable "github_oidc_audience" {
  description = "OIDC audience for STS."
  type        = string
  default     = "sts.amazonaws.com"
}

variable "create_oidc_provider" {
  description = "Create the GitHub OIDC provider. Set false only when it already exists in the account and its ARN is supplied."
  type        = bool
  default     = true
}

variable "oidc_provider_arn" {
  description = "Existing GitHub OIDC provider ARN. Required when create_oidc_provider is false."
  type        = string
  default     = null
}

variable "tags" {
  description = "Common tags."
  type        = map(string)
  default     = {}
}
