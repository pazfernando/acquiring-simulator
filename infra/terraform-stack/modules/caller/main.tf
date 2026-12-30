# GitHub expression equality is case-insensitive. Check exact strings before admission.
terraform {
  required_version = "= 1.17.2"
}
variable "repository" { type = string }
variable "repository_id" { type = string }
variable "owner_id" { type = string }
variable "ref" { type = string }
variable "protected" { type = string }
variable "target" { type = string }
variable "workflow_ref" { type = string }
variable "attempt" { type = string }
variable "revision" { type = string }
variable "selected" { type = string }
variable "candidate" { type = string }
variable "tag" { type = string }
variable "tag_object" { type = string }
variable "event" { type = string }
variable "event_path" { type = string }

locals {
  payload = try(jsondecode(file(var.event_path)), null)
  source  = try(local.payload.workflow_run, null)
  run     = split(":", var.candidate)[0]
}

output "authorized" {
  value = true
  precondition {
    condition = try(
      var.repository == "pazfernando/acquiring-simulator" && var.repository_id == "1464183820" &&
      var.owner_id == "819418" && var.ref == "refs/heads/main" && var.protected == "true" &&
      var.target == "test" && var.tag == "" && var.tag_object == "" && var.attempt == "1" &&
      var.workflow_ref == "${var.repository}/.github/workflows/deploy-product.yml@refs/heads/main" &&
      var.revision == var.selected && can(regex("^[a-f0-9]{40}$", var.revision)) &&
      can(regex("^[1-9][0-9]*:[1-9][0-9]*:[a-f0-9]{64}$", var.candidate)) &&
      (var.event == "workflow_dispatch" ?
        local.payload.inputs.ci_run == local.run && can(regex("^[1-9][0-9]*$", local.payload.inputs.ci_attempt)) :
        var.event == "workflow_run" && local.source.head_sha == var.revision &&
        local.source.id == tonumber(local.run) && local.source.run_attempt > 0 &&
    local.source.run_attempt == floor(local.source.run_attempt)), false)
    error_message = "Promotion admission rejected: caller, target or event binding invalid."
  }
}
