variable "console_audience" {
  description = "Console API audience (resource-server identifier). Deployment input."
  type        = string
}



variable "ws_audience" {
  description = "WebSocket API audience."
  type        = string
}

variable "demo_subject" {
  description = "The single demo subject shared by the HTTP and WebSocket authorizers."
  type        = string
}





variable "acl_backend_lambda_invoke_arn" {
  description = "Invoke ARN of the ACL backend Lambda."
  type        = string
}

variable "acl_backend_lambda_name" {
  description = "Name of the ACL backend Lambda."
  type        = string
}

variable "processor_backend_lambda_invoke_arn" {
  description = "Invoke ARN of the processor backend Lambda (ISO C2 boundary)."
  type        = string
}

variable "processor_backend_lambda_name" {
  description = "Name of the processor backend Lambda."
  type        = string
}





variable "keycloak_image_digest" {
  description = "Keycloak image pinned by digest (@sha256:...). Deployment input."
  type        = string
}

variable "bootstrap_admin_secret_arn" {
  description = "Optional Secrets Manager ARN with one-time bootstrap admin credentials (JSON username/password)."
  type        = string
  default     = null
}

variable "keycloak_cpu" {
  description = "Keycloak Fargate CPU units (technical proposal)."
  type        = number
  default     = 1024
}

variable "keycloak_memory" {
  description = "Keycloak Fargate memory MiB (technical proposal)."
  type        = number
  default     = 2048
}

variable "keycloak_task_cpu_architecture" {
  description = "Keycloak image architecture."
  type        = string
  default     = "X86_64"
}

variable "aurora_engine_version" {
  description = "Aurora PostgreSQL engine version (major pin by default)."
  type        = string
  default     = "17"
}

variable "db_min_acu" {
  description = "Aurora Serverless v2 minimum ACU (technical proposal)."
  type        = number
  default     = 0.5
}

variable "db_max_acu" {
  description = "Aurora Serverless v2 maximum ACU (technical proposal)."
  type        = number
  default     = 2
}

variable "enable_point_in_time_recovery" {
  description = "DynamoDB PITR on journal/event/registry. Technical choice; not an owner durability promise."
  type        = bool
  default     = false
}

variable "enable_container_insights" {
  description = "ECS Container Insights (additional cost)."
  type        = bool
  default     = false
}

variable "waf_api_rate_limit" {
  description = "Console /api/* rate limit per IP per 5 minutes."
  type        = number
  default     = 100
}

variable "waf_login_rate_limit" {
  description = "Issuer /realms/* rate limit per IP per 5 minutes."
  type        = number
  default     = 20
}

variable "journal_ttl_attribute" {
  description = "Optional DynamoDB TTL attribute for the journal (NV-05 mapping unresolved; null disables TTL)."
  type        = string
  default     = null
}

variable "event_ttl_attribute" {
  description = "Optional DynamoDB TTL attribute for the event table (NV-05; null disables TTL)."
  type        = string
  default     = null
}

variable "connections_ttl_attribute" {
  description = "Optional DynamoDB TTL attribute for connection records (null disables TTL)."
  type        = string
  default     = null
}

variable "log_retention_days" {
  description = "Log retention (owner direction: one week)."
  type        = number
  default     = 7

  validation {
    condition     = var.log_retention_days == 7
    error_message = "The approved functional/log retention window is seven days."
  }
}

variable "alarm_topic_arn" {
  description = "Optional SNS topic for alarm actions. No contact is invented."
  type        = string
  default     = null
}



variable "enable_test_live_trace" {
  description = "Opt-in test WebSocket routes and EVENT stream; requires separate hosted verification."
  type        = bool
  default     = false
}

variable "test_live_demo_context" {
  description = "Synthetic demo terminal represented by the current test mandate."
  type = object({
    acquirerRef = string
    merchantRef = string
    terminalRef = string
    currency    = string
  })
  default = null
}

variable "test_console_release_sha256" {
  description = "Digest of a verified staged console release. Injected by the test release planner."
  type        = string
  default     = null

  validation {
    condition     = var.test_console_release_sha256 == null || can(regex("^[a-f0-9]{64}$", var.test_console_release_sha256))
    error_message = "The test release digest must be a lowercase SHA-256."
  }
}
