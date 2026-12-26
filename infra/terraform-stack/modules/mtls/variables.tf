variable "name_prefix" {
  description = "Prefix for resource names (for example acl or processor)."
  type        = string
}

variable "api_fqdn" {
  description = "mTLS custom-domain FQDN for this boundary. Deployment input."
  type        = string

  validation {
    condition     = can(regex("^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$", var.api_fqdn))
    error_message = "api_fqdn must be a lowercase FQDN."
  }
}

variable "certificate_arn" {
  description = "Regional ACM certificate ARN (us-east-2) for the mTLS custom domain."
  type        = string
}

variable "backend_lambda_invoke_arn" {
  description = "Invoke ARN of the backend Lambda that implements this service boundary."
  type        = string
}

variable "stage_name" {
  description = "API stage name."
  type        = string
  default     = "v1"
}

variable "throttle_burst_limit" {
  description = "REST stage burst limit (proposal)."
  type        = number
  default     = 20
}

variable "throttle_rate_limit" {
  description = "REST stage steady-state rate limit per second (proposal)."
  type        = number
  default     = 10
}

variable "guardrail_policy_arn" {
  description = "Explicit-deny guardrail policy from the identity module."
  type        = string
}

variable "log_retention_days" {
  description = "Retention for authorizer and access logs."
  type        = number
  default     = 7
}

variable "tags" {
  description = "Common tags."
  type        = map(string)
  default     = {}
}
variable "test_authority" { type = object({ registry_arn = string }) }

