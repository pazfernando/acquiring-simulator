variable "console_fqdn" {
  description = "Public console FQDN, for example console.<domain>. Deployment input."
  type        = string

  validation {
    condition     = can(regex("^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$", var.console_fqdn))
    error_message = "console_fqdn must be a lowercase FQDN."
  }
}

variable "console_bucket_name" {
  description = "Globally unique private S3 bucket for the SPA. Deployment input."
  type        = string
}

variable "ws_fqdn" {
  description = "WebSocket FQDN, used in CSP and config.json."
  type        = string
}

variable "issuer_url" {
  description = "Full realm issuer URL, for example https://auth.<domain>/realms/acq-<env>."
  type        = string
}

variable "console_client_id" {
  description = "Public OIDC client id for the SPA (no secret exists)."
  type        = string
  default     = "console-demo"
}

variable "console_audience" {
  description = "Console API audience value."
  type        = string
}

variable "ws_subprotocol" {
  description = "Subprotocol name that carries the WebSocket bearer token."
  type        = string
  default     = "bearer"
}

variable "tags" {
  description = "Common tags."
  type        = map(string)
  default     = {}
}
variable "test_oidc" {
  description = "Hosted test login configuration. Null preserves the existing non-test configuration."
  type = object({
    subject     = string
    ws_audience = string
    live_context = optional(object({
      acquirerRef = string
      merchantRef = string
      terminalRef = string
      currency    = string
    }))
  })
  default = null
}

variable "environment" { type = string }
