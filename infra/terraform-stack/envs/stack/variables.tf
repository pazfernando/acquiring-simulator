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

# Set by the approved job, never a dispatch input. Use the same directory
# for the sealed plan, verified bundle and private console files.
variable "delivery_dir" {
  type     = string
  nullable = false

  validation {
    condition = (
      can(regex("^/([A-Za-z0-9_.-]+/)+direct-bundle$", var.delivery_dir)) &&
      abspath(var.delivery_dir) == var.delivery_dir
    )
    error_message = "Expected the absolute private runner directory for the reviewed release."
  }
}

# Default to an invalid policy if the reviewed scope is missing.
locals {
  protected_instances = {}
  protection_file     = "${path.root}/protection_override.tf.json"
  protection_policy = {
    resource = {
      for kind, names in local.protected_instances : kind => {
        for name in names : name => { lifecycle = { prevent_destroy = true } }
      }
    }
  }
}

# An incomplete checkout is not a teardown authorization. The selected group
# must match both the literal confirmation and the absence of its override.
variable "teardown_confirmation" {
  type     = string
  default  = ""
  nullable = false

  validation {
    condition = length(local.protected_instances) > 0 && (
      var.teardown_confirmation == "" ?
      try(jsondecode(file(local.protection_file)) == local.protection_policy, false) :
      var.teardown_confirmation == "DELETE test application ALL DATA NO NEW BACKUPS" &&
      !fileexists(local.protection_file)
    )
    error_message = "Expected the reviewed application lifecycle protections or the exact TEST teardown selection."
  }
}
