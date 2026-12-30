terraform {
  required_version = "= 1.17.2"
}

variable "receipts" { type = string }
variable "revision" { type = string }
variable "event" { type = string }
variable "operation" { type = string }
variable "event_path" { type = string }
variable "trusted" { type = bool }
variable "workflow_ref" { type = string }

locals {
  teardown    = var.operation == "teardown"
  caller      = local.teardown ? "teardown" : "deploy-product"
  repo        = "pazfernando/acquiring-simulator"
  request     = jsondecode(file(var.event_path))
  branch      = jsondecode(file("${var.receipts}/../admission-main.json"))
  workflow    = jsondecode(file("${var.receipts}/ci-workflow.json"))
  runs        = jsondecode(file("${var.receipts}/live-ci.json"))
  ci          = one(local.runs.workflow_runs)
  source      = try(local.request.workflow_run, null)
  jobs        = jsondecode(file("${var.receipts}/scope.json"))
  scope       = try(one([for job in local.jobs.jobs : job if job.name == "Delivery scope" && job.head_sha == var.revision && job.conclusion == "success"]), null)
  flags       = { for group in ["Application", "Foundation"] : group => try(one([for step in local.scope.steps : step.conclusion if step.name == "${group} changed"]), null) }
  foundation  = local.flags.Foundation == "success"
  application = local.flags.Application == "success"
  selected    = local.teardown || local.application
}

output "fields" {
  value = "run=${local.ci.id}\nattempt=${local.ci.run_attempt}\nselected=${local.selected}\nfoundation=${local.foundation}\napplication=${local.application}\n"
  precondition {
    condition = try(var.trusted && contains(["install", "teardown"], var.operation) &&
      var.workflow_ref == "${local.repo}/.github/workflows/${local.caller}.yml@refs/heads/main" &&
      local.branch.protected && local.branch.commit.sha == var.revision && can(regex("^[a-f0-9]{40}$", var.revision)) &&
      local.runs.total_count == 1 && local.workflow.path == ".github/workflows/ci.yml" && local.workflow.state == "active" &&
      local.ci.workflow_id == local.workflow.id && local.ci.path == local.workflow.path &&
      local.ci.repository.id == 1464183820 && local.ci.head_repository.id == 1464183820 &&
      local.ci.head_sha == var.revision && local.ci.head_branch == "main" && local.ci.event == "push" &&
      local.ci.status == "completed" && local.ci.conclusion == "success" &&
      alltrue([for id in [local.ci.id, local.ci.run_attempt, local.workflow.id] : id == floor(id) && id > 0]) &&
      (var.event == "workflow_dispatch" ? (local.teardown || try(
        local.request.inputs.ci_run == tostring(local.ci.id) && local.request.inputs.ci_attempt == tostring(local.ci.run_attempt), false)) :
        !local.teardown && var.event == "workflow_run" && alltrue([for k in ["id", "run_attempt", "path", "head_sha", "head_branch", "event", "status", "conclusion"] : local.source[k] == local.ci[k]]) &&
    local.source.repository.id == 1464183820 && local.source.head_repository.id == 1464183820), false)
    error_message = "Untrusted dispatch or CI completion, stale tip or ambiguous run."
  }
  precondition {
    condition = local.teardown || try(local.jobs.total_count == length(local.jobs.jobs) && local.scope.run_id == local.ci.id &&
    alltrue([for flag in values(local.flags) : contains(["success", "skipped"], flag)]), false)
    error_message = "CI scope is incomplete or ambiguous."
  }
}
