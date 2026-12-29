variable "name_prefix" {
  type = string
}

variable "api_ids" {
  description = "Map of human label to API Gateway API id (HTTP and WebSocket)."
  type        = map(string)
  default     = {}
}

variable "lambda_function_names" {
  description = "Lambda functions to alarm on errors and throttles."
  type        = set(string)
  default     = []
}

variable "alarm_topic_arn" {
  description = "Optional SNS topic ARN for alarm actions. No contact is invented; without it alarms are visible but silent."
  type        = string
  default     = null
}

variable "tags" {
  type    = map(string)
  default = {}
}
