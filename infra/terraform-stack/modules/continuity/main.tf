terraform {
  required_version = "= 1.17.2"
}
variable "receipts" { type = string }
variable "operation" { type = string }
variable "revision" { type = string }
variable "run_id" { type = string }
variable "phase" { type = string }
variable "candidate" {
  type    = string
  default = ""
}
variable "event_path" { type = string }
locals {
  d         = var.receipts
  run       = jsondecode(file("${local.d}/../admission-run.json"))
  writers   = try(jsondecode(file("${local.d}/writers.json")), null)
  other     = try([for r in local.writers.workflow_runs : r if tostring(r.id) != var.run_id], [])
  histories = { for i, r in local.other : tostring(i) => try(jsondecode(file("${local.d}/jobs-${i}")), null) }
  event     = jsondecode(file(var.event_path))
  source    = try(local.event.workflow_run, null)
  parts     = split(":", var.candidate)
}
output "fields" {
  value = join("", [for i, r in local.other : "other${i}=${r.id}\n"])
  precondition {
    condition = try(timecmp(local.run.created_at, plantimestamp()) <= 0 && timecmp(local.run.created_at, timeadd(plantimestamp(), "-2h")) > 0 &&
      local.run.head_sha == var.revision && terraform.workspace == "default" &&
      (var.operation != "install" || try(
        can(regex("^[1-9][0-9]*:[1-9][0-9]*:[a-f0-9]{64}$", var.candidate)) &&
        (local.run.event == "workflow_dispatch" ? local.event.inputs.ci_run == local.parts[0] && can(regex("^[1-9][0-9]*$", local.event.inputs.ci_attempt)) :
    local.source.head_sha == var.revision && tostring(local.source.id) == local.parts[0] && local.source.run_attempt > 0 && local.source.run_attempt == floor(local.source.run_attempt)), false)), false)
    error_message = "Invalid candidate binding, workspace or dispatch age."
  }
  # A bounded fan-out is deliberate. Never infer absence from a truncated page.
  precondition {
    condition = var.operation != "install" || try(local.writers.total_count == length(local.writers.workflow_runs) &&
      length(local.other) <= 4 && length(local.other) + 1 == local.writers.total_count &&
    alltrue([for r in local.other : r.status == "completed" && contains(["success", "failure"], r.conclusion) && r.run_attempt == 1 && r.id > 0 && r.id == floor(r.id)]), false)
    error_message = "Concurrent, ambiguous or excessive TEST delivery attempts."
  }
  precondition {
    condition = var.phase == "list" || try(alltrue([for i, h in local.histories :
      length(concat([], jsondecode(file("${local.d}/approvals-${i}")))) == 0 && h.total_count == length(h.jobs) &&
      (length([for j in h.jobs : j if strcontains(j.name, "TEST INSTALL (PLAN + APPLY")]) == 1 ||
      anytrue([for j in h.jobs : j.name == "candidate" && contains(["success", "failure"], j.conclusion)])) &&
      alltrue([for j in h.jobs : strcontains(j.name, "TEST INSTALL (PLAN + APPLY") ?
        j.conclusion == "skipped" && length(try(j.steps, [])) == 0 :
        (j.name == "candidate" || j.conclusion == "skipped" || startswith(j.name, "infrastructure / application / admission") ||
      startswith(j.name, "infrastructure / foundation / admission") || startswith(j.name, "infrastructure / admission") || startswith(j.name, "infrastructure / static"))])
    ]), false)
    error_message = "Earlier writer approval or possible effects require reconciliation."
  }
  precondition {
    condition = var.phase == "list" || try(
      jsondecode(file("${local.d}/environment")) == jsondecode(file("${local.d}/../admission-environment.json")) &&
    (var.operation != "foundation" || filesha256("${local.d}/ci-baseline") == filesha256("${local.d}/../admission-runs.json")), false)
    error_message = "The approved Environment or Foundation CI changed."
  }
}
