# Provider-free, local evidence only. No AWS, state or release writes.
terraform {
  required_version = "= 1.17.2"
}

variable "candidate" {
  type    = string
  default = ""
}
variable "revision" { type = string }
variable "checkout" { type = string }
variable "ci_run" { type = string }
variable "ci_attempt" { type = string }
variable "receipts" { type = string }

locals {
  workflow = try(jsondecode(file("${var.receipts}/ci-workflow.json")), null)
  run      = try(jsondecode(file("${var.receipts}/ci-run.json")), null)
  listing  = try(jsondecode(file("${var.receipts}/artifacts.json")), null)
  artifact = try(one(local.listing.artifacts), null)
  pages    = try(jsondecode(file("${var.receipts}/ci-jobs.json")), null)
  jobs     = try(flatten([for page in local.pages : page.jobs]), [])
  store    = "Store complete release bundle"
  verify   = "Verify stored release bundle"
  producer = try(one([for job in local.jobs : job if(
    job.name == "Build release artifact (main only)" &&
    anytrue([for step in try(job.steps, []) : step.name == local.store && step.conclusion != "skipped"])
  )]), null)
  steps = try([for step in local.producer.steps : step if contains([local.store, local.verify], step.name)], [])
  main  = try(jsondecode(file("${var.receipts}/../admission-main.json")), null)
}

output "verified_upload" {
  value = true

  precondition {
    condition = try(
      can(regex("^[a-f0-9]{40}$", var.revision)) &&
      var.checkout == var.revision && local.main.protected == true && local.main.commit.sha == var.revision &&
      (var.candidate == "" || (can(regex("^[1-9][0-9]*:[1-9][0-9]*:[a-f0-9]{64}$", var.candidate)) && split(":", var.candidate)[0] == var.ci_run)) &&
      can(regex("^[1-9][0-9]*$", var.ci_attempt)) &&
      local.workflow.path == ".github/workflows/ci.yml" && local.workflow.state == "active" &&
      local.workflow.id > 0 && local.workflow.id == floor(local.workflow.id) &&
      local.run.id == tonumber(var.ci_run) && local.run.run_attempt == tonumber(var.ci_attempt) &&
      local.run.workflow_id == local.workflow.id && local.run.path == local.workflow.path &&
      local.run.repository.id == 1464183820 && local.run.head_repository.id == 1464183820 &&
      local.run.head_branch == "main" && local.run.event == "push" && local.run.head_sha == var.revision &&
      local.run.status == "completed" && local.run.conclusion == "success", false
    )
    error_message = "The protected checkout and selected successful CI attempt must match."
  }

  precondition {
    condition = try(
      local.listing.total_count == 1 && local.artifact.id > 0 && local.artifact.id == floor(local.artifact.id) && (var.candidate == "" || try(local.artifact.id == tonumber(split(":", var.candidate)[1]), false)) &&
      local.artifact.name == "bundle-${var.revision}-${var.ci_run}" && local.artifact.expired == false &&
      timecmp(local.artifact.expires_at, plantimestamp()) > 0 &&
      local.artifact.size_in_bytes > 0 && local.artifact.size_in_bytes <= 536870912 &&
      local.artifact.size_in_bytes == floor(local.artifact.size_in_bytes) &&
      can(regex("^sha256:[a-f0-9]{64}$", local.artifact.digest)) &&
      local.artifact.workflow_run.id == local.run.id && local.artifact.workflow_run.head_sha == var.revision &&
      local.artifact.workflow_run.head_branch == "main" &&
      local.artifact.workflow_run.repository_id == 1464183820 &&
      local.artifact.workflow_run.head_repository_id == 1464183820, false
    )
    error_message = "Expected a unique, unexpired CI artifact within the release size limit."
  }

  precondition {
    condition = try(
      can(concat([], local.pages)) && length(local.pages) > 0 && length(local.jobs) > 0 &&
      alltrue([for page in local.pages : can(concat([], page.jobs)) && page.total_count == length(local.jobs)]) &&
      length(distinct(local.jobs[*].id)) == length(local.jobs) &&
      local.producer.run_id == local.run.id && local.producer.head_sha == var.revision &&
      local.producer.status == "completed" && local.producer.conclusion == "success" &&
      local.producer.run_attempt > 0 && local.producer.run_attempt == floor(local.producer.run_attempt) &&
      local.producer.run_attempt <= local.run.run_attempt &&
      length(local.steps) == 2 && local.steps[0].name == local.store && local.steps[1].name == local.verify &&
      alltrue([for step in local.steps : step.status == "completed" && step.conclusion == "success"]) &&
      timecmp(local.steps[0].started_at, local.artifact.created_at) <= 0 &&
      timecmp(local.artifact.created_at, local.steps[0].completed_at) <= 0, false
    )
    error_message = "Missing, incomplete or ambiguous evidence for the original verified upload."
  }
}
