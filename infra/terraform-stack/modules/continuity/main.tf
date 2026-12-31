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

  # GitHub can leave the literal SHA expression in the display name of a
  # cancelled reusable job. Bind identity to the API records, not that label.
  foundation_jobs = [
    "infrastructure / foundation / TEST Foundation / CHECK LOGGING + DEPLOY IF CONFIGURED / ",
    "infrastructure / foundation / TEST Foundation / CREATE SHARED API GATEWAY LOG ROLE IN us-east-2 + DEPLOY / ",
  ]
  waiting_jobs = concat([
    "infrastructure / foundation",
    "infrastructure / application",
    "infrastructure / application / TEST INSTALL (PLAN + APPLY, temporary .tflock) / ${var.revision} / CI attempt ${try(local.event.inputs.ci_attempt, "")} / ${var.candidate}",
    ], flatten([for prefix in local.foundation_jobs : [
      "${prefix}${var.revision}", "${prefix}$${{ github.sha }}"
  ]]))
  # Only the candidate and read-only admissions may have run. GitHub reports
  # runner 0/"" for a waiting job, null/null for one never queued. Require
  # explicit evidence: missing fields are not evidence of an unused runner.
  cancelled_safe = { for i, h in local.histories : i => try(
    length(distinct([for j in h.jobs : j.id])) == h.total_count &&
    length(distinct([for j in h.jobs : j.name])) == h.total_count &&
    one([for j in h.jobs : j if j.name == "candidate"]).conclusion == "success" &&
    anytrue([for j in h.jobs : j.conclusion == "cancelled" && contains(local.waiting_jobs, j.name)]) &&
    alltrue([for j in h.jobs :
      j.run_id == local.other[tonumber(i)].id && j.run_attempt == 1 && j.head_sha == var.revision &&
      j.status == "completed" && j.id > 0 && j.id == floor(j.id) && (
        contains(["candidate", "infrastructure / foundation / admission / check", "infrastructure / application / admission"], j.name) ?
        j.conclusion == "success" :
        (j.name == "infrastructure / reject" ? j.conclusion == "skipped" :
          contains(local.waiting_jobs, j.name) && contains(["cancelled", "skipped"], j.conclusion)
          ) && length(concat([], j.steps)) == 0 && (
          (j.runner_id == null && j.runner_name == null) || (j.runner_id == 0 && j.runner_name == "")
        )
      )
    ]), false) if try(local.other[tonumber(i)].conclusion, null) == "cancelled"
  }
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
      length(distinct([for r in local.other : r.id])) == length(local.other) &&
      alltrue([for r in local.other : r.status == "completed" && r.run_attempt == 1 && r.id > 0 && r.id == floor(r.id) &&
        (r.conclusion == "cancelled" ? (
          local.run.event == "workflow_dispatch" && r.head_sha == var.revision && r.head_branch == "main" &&
          r.workflow_id == local.run.workflow_id && r.path == ".github/workflows/deploy-product.yml" &&
          r.repository.id == 1464183820 && r.head_repository.id == 1464183820 &&
          contains(["workflow_run", "workflow_dispatch"], r.event)
        ) : contains(["success", "failure"], r.conclusion))
    ]), false)
    error_message = "Concurrent, ambiguous or excessive TEST delivery attempts."
  }
  precondition {
    condition = var.phase == "list" || try(alltrue([for i, h in local.histories :
      length(concat([], jsondecode(file("${local.d}/approvals-${i}")))) == 0 && h.total_count == length(concat([], h.jobs)) &&
      (local.other[tonumber(i)].conclusion == "cancelled" ? local.cancelled_safe[i] : (
        (length([for j in h.jobs : j if strcontains(j.name, "TEST INSTALL (PLAN + APPLY")]) == 1 ||
        anytrue([for j in h.jobs : j.name == "candidate" && contains(["success", "failure"], j.conclusion)])) &&
        alltrue([for j in h.jobs : strcontains(j.name, "TEST INSTALL (PLAN + APPLY") ?
          j.conclusion == "skipped" && length(try(j.steps, [])) == 0 :
          (j.name == "candidate" || j.conclusion == "skipped" || startswith(j.name, "infrastructure / application / admission") ||
        startswith(j.name, "infrastructure / foundation / admission") || startswith(j.name, "infrastructure / admission") || startswith(j.name, "infrastructure / static"))])
      ))
    ]), false)
    error_message = "Earlier writer approval or possible effects require reconciliation."
  }
  precondition {
    # The read-only candidate job has no Environment. Its preflight is not
    # authorization: both writer checks still require the pinned Environment.
    condition = var.phase == "list" || (var.phase == "preflight" && var.operation == "install" && local.run.event == "workflow_dispatch") || try(
      jsondecode(file("${local.d}/environment")) == jsondecode(file("${local.d}/../admission-environment.json")) &&
    (var.operation != "foundation" || filesha256("${local.d}/ci-baseline") == filesha256("${local.d}/../admission-runs.json")), false)
    error_message = "The approved Environment or Foundation CI changed."
  }
}
