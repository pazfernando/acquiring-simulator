variable "candidate" {
  type = string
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

variable "test_console_release_sha256" {
  description = "Digest of a verified staged console release. Injected by the test release planner."
  type        = string
  default     = null

  validation {
    condition     = var.test_console_release_sha256 == null || can(regex("^[a-f0-9]{64}$", var.test_console_release_sha256))
    error_message = "The test release digest must be a lowercase SHA-256."
  }
}
