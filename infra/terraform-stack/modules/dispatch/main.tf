terraform {
  required_version = "= 1.17.2"
}

variable "receipts" { type = string }
locals {
  result = jsondecode(file("${var.receipts}/live-ci.json"))
  run    = one(local.result.workflow_runs)
}
output "fields" {
  value = "run=${local.run.id}\n"
  precondition {
    condition     = local.result.total_count == 1 && local.run.id > 0 && local.run.id == floor(local.run.id)
    error_message = "Expected one CI run."
  }
}
