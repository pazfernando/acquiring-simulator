# Standalone, provider-free, local only. Never print Terraform's free-form text,
# resource instance keys, source paths, identifiers or stderr.
terraform {
  required_version = "= 1.17.2"
}

variable "delivery_group" {
  type = string
  validation {
    condition     = contains(["application", "foundation"], var.delivery_group)
    error_message = "Expected a TEST delivery group."
  }
}

variable "receipts" { type = string }

locals {
  root     = var.delivery_group == "foundation" ? "foundation" : "stack"
  registry = jsondecode(file("${path.module}/../../envs/${local.root}/ownership.json"))[var.delivery_group]
  # Bound parsing and output independently. Preserve complete errors before
  # a truncated record, but don't infer success from an empty/partial stream.
  encoded = try(filebase64("${var.receipts}/apply.ui"), "")
  ui      = length(local.encoded) <= 5592408 ? try(base64decode(local.encoded), "") : ""
  lines   = compact(split("\n", local.ui))
  records = [for line in local.lines : {
    kind     = try(tostring(jsondecode(line).type), null)
    severity = try(tostring(jsondecode(line).diagnostic.severity), null)
  }]
  errors = [for i, row in local.records : try(jsondecode(local.lines[i]).diagnostic, {}) if row.kind == "diagnostic" && row.severity == "error"]
  incomplete = length(local.lines) == 0 || anytrue([
    for row in local.records : row.kind == null || (row.kind == "diagnostic" && !contains(["error", "warning"], row.severity))
  ])

  categories = {
    "access denied"       = "AccessDenied(Exception)?|UnauthorizedOperation|not authorized to perform"
    "conflict"            = "AlreadyExists|ResourceConflict|ConflictException|ResourceInUse"
    "request rejected"    = "BadRequestException|InvalidParameter|InvalidArgument|ValidationException|MalformedPolicyDocument"
    "not found"           = "NotFoundException|NoSuchEntity|NoSuchBucket"
    "quota or throttling" = "LimitExceeded|Throttling|TooManyRequests"
    "timeout"             = "context deadline exceeded|timeout while waiting"
    "state lock"          = "Error acquiring the state lock|Error releasing the state lock"
    "state persistence"   = "Failed to save state|Error saving state|Failed to persist state"
    "provider failure"    = "Plugin did not respond|Provider produced inconsistent result"
    "condition failed"    = "(pre|post)condition failed"
  }
  samples = [for d in slice(local.errors, 0, min(8, length(local.errors))) : {
    address = try(split("[", d.address)[0], "")
    matches = [for label, pattern in local.categories : label if can(regex(pattern, "${try(d.summary, "")}\n${try(d.detail, "")}"))]
  }]
}

output "apply_failed" {
  value = {
    action     = "Possible partial writes. Reconcile privately before any retry."
    errors     = length(local.errors)
    incomplete = local.incomplete || length(local.errors) == 0
    examples = [for s in local.samples : {
      resource = contains(local.registry, s.address) ? s.address : "withheld"
      category = length(s.matches) == 1 ? s.matches[0] : "undetermined"
    }]
  }
}
