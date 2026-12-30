terraform {
  required_version = "= 1.17.2"
}
variable "receipts" { type = string }
variable "phase" { type = string }
variable "operation" { type = string }
variable "delivery_group" { type = string }
variable "revision" { type = string }
variable "candidate" {
  type    = string
  default = ""
}
locals {
  d           = var.receipts
  root        = abspath("${path.module}/../../../..")
  cfg         = var.delivery_group == "foundation" ? "foundation" : "stack"
  directories = ["${local.root}/infra/terraform-stack/envs/${local.cfg}", "${local.root}/infra/terraform-stack/modules", "${local.root}/infra/terraform/modules", "${local.d}/data", "${local.d}/bundle", "${local.d}/assets"]
  inputs      = sha256(jsonencode([for dir in local.directories : { for path in fileset(dir, "**") : path => filesha256("${dir}/${path}") if !endswith(path, ".log") }]))
  foundation  = filesha256("${local.d}/foundation.tree")
  events      = try([for line in split("\n", trimspace(file("${local.d}/plan.ui"))) : jsondecode(line).changes if jsondecode(line).type == "change_summary"], [])
  effects     = try([for c in jsondecode(file("${local.d}/plan.json")).resource_changes : one(c.change.actions) if c.mode == "managed"], [])
  counts      = try(one(local.events), null)
  plan        = try(filesha256("${local.d}/review.tfplan"), "")
  summary     = try("TEST ${var.operation} / ${var.delivery_group} / ${var.revision} / ${var.candidate} / add ${local.counts.add}, change ${local.counts.change}, remove ${local.counts.remove} / plan SHA-256 ${local.plan}\n", "")
}
output "fields" {
  value = var.phase == "source" ? "digest=${local.foundation}\n" : var.phase == "summary" ? local.summary : "signature=${local.inputs}\n"
  precondition {
    condition     = local.foundation != sha256("") && length(local.foundation) == 64 && contains(["source", "inputs", "summary"], var.phase)
    error_message = "Missing protected Foundation tree."
  }
  precondition {
    condition = var.phase != "summary" || try(length(local.plan) == 64 && length(local.summary) > 0 && length(local.summary) < 4096 &&
      local.counts.operation == "plan" && alltrue([for n in [local.counts.add, local.counts.change, local.counts.remove] : n == tonumber(n) && n >= 0 && n == floor(n)]) &&
      local.counts.add == length([for action in local.effects : action if action == "create"]) &&
      local.counts.change == length([for action in local.effects : action if action == "update"]) &&
      local.counts.remove == length([for action in local.effects : action if action == "delete"]) &&
    (var.operation == "teardown" ? local.counts.add == 0 && local.counts.change == 0 : local.counts.remove == 0), false)
    error_message = "Invalid plan summary or forbidden destructive change."
  }
}
