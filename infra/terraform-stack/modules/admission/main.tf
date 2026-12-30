# Read-only TEST policy check. No backend, providers, resources or saved plan.
terraform {
  required_version = "= 1.17.2"
}

variable "receipts" { type = string }
variable "policy_commit" { type = string }
variable "revision" { type = string }
variable "run_id" { type = string }
variable "attempt" { type = string }
variable "event" { type = string }
variable "target" { type = string }
variable "selected_keys" { type = bool }
variable "flat_keys" { type = bool }

# Application uses the workflow_run or manual-resume caller gate. Manual
# infrastructure operations must additionally bind the workflow and consent.
variable "operation" {
  type    = string
  default = "install"
}

variable "delivery_group" {
  type    = string
  default = "application"
}

variable "trigger_run" {
  type    = string
  default = ""
}
variable "trigger_attempt" {
  type    = string
  default = ""
}

variable "workflow_ref" {
  type    = string
  default = ""
}

variable "confirmation" {
  type      = string
  default   = ""
  sensitive = true
}

locals {
  evidence = {
    for key in ["run", "workflow", "environment", "collaborators", "policies", "rules", "main", "ci", "runs"] :
    key => try(jsondecode(file("${var.receipts}/admission-${key}.json")), null)
  }
  run      = local.evidence.run
  workflow = local.evidence.workflow
  policy   = local.evidence.environment
  branch   = local.evidence.main
  path = lookup({
    install    = ".github/workflows/deploy-product.yml"
    foundation = ".github/workflows/deploy-product.yml"
    teardown   = ".github/workflows/teardown.yml"
  }, var.operation, "")
  ci_run = try(one(local.evidence.runs.workflow_runs), null)

  rule = try(one([for r in local.policy.protection_rules : r if r.type == "required_reviewers"]), null)
  # The paginated collaborators response binds GitHub identity and effective
  # push permission together. Ambiguous IDs fail rather than selecting a row.
  members = try({ for user in flatten(local.evidence.collaborators) : tostring(user.id) => user }, null)
  reviewers = try([for entry in local.rule.reviewers : {
    kind    = entry.type
    user    = entry.reviewer
    account = local.members[tostring(entry.reviewer.id)]
  }], null)
}

output "admitted" {
  value = true

  precondition {
    condition = var.operation == "install" ? (
      var.delivery_group == "application" && var.confirmation == ""
      ) : try(
      contains(["foundation", "teardown"], var.operation) &&
      contains(["foundation", "application"], var.delivery_group) &&
      (var.operation == "foundation" || var.event == "workflow_dispatch") && terraform.workspace == "default" &&
      var.workflow_ref == "pazfernando/acquiring-simulator/${local.path}@refs/heads/main" &&
      timecmp(local.run.created_at, plantimestamp()) <= 0 &&
      timecmp(local.run.created_at, timeadd(plantimestamp(), "-2h")) > 0 &&
      (var.operation == "teardown" ?
        var.confirmation == "DELETE test ${var.delivery_group} ALL DATA NO NEW BACKUPS" :
        var.delivery_group == "foundation" && var.confirmation == "" &&
        var.trigger_run == tostring(local.ci_run.id) && var.trigger_attempt == tostring(local.ci_run.run_attempt)
      ), false
    )
    error_message = "Invalid TEST operation, workflow, dispatch age, group or teardown confirmation."
  }

  # Application has its own producer checks; Foundation never reads a bundle.
  precondition {
    condition = var.delivery_group != "foundation" || try(
      local.evidence.ci.state == "active" && local.evidence.ci.path == ".github/workflows/ci.yml" &&
      local.evidence.ci.id > 0 && local.evidence.ci.id == floor(local.evidence.ci.id) &&
      local.evidence.runs.total_count == 1 &&
      local.ci_run.workflow_id == local.evidence.ci.id && local.ci_run.path == local.evidence.ci.path &&
      local.ci_run.id > 0 && local.ci_run.id == floor(local.ci_run.id) &&
      local.ci_run.run_attempt > 0 && local.ci_run.run_attempt == floor(local.ci_run.run_attempt) &&
      local.ci_run.repository.id == 1464183820 && local.ci_run.head_repository.id == 1464183820 &&
      local.ci_run.event == "push" && local.ci_run.head_branch == "main" && local.ci_run.head_sha == var.revision &&
      local.ci_run.status == "completed" && local.ci_run.conclusion == "success", false
    )
    error_message = "Foundation requires exactly one successful main push CI run at the protected revision."
  }

  precondition {
    condition = try(
      var.target == "test" && var.selected_keys && !var.flat_keys &&
      can(regex("^[0-9a-f]{40}$", var.revision)) && var.policy_commit == var.revision &&
      can(regex("^[1-9][0-9]*$", var.run_id)) && var.attempt == "1" &&
      contains(["workflow_run", "workflow_dispatch"], var.event) &&
      local.run.id == tonumber(var.run_id) && local.run.run_attempt == 1 &&
      local.run.repository.id == 1464183820 && local.run.head_repository.id == 1464183820 &&
      local.run.event == var.event && local.run.path == local.path &&
      local.run.head_sha == var.revision && local.run.status == "in_progress" &&
      local.workflow.id > 0 && local.workflow.id == floor(local.workflow.id) &&
      local.workflow.id == local.run.workflow_id && local.workflow.state == "active" &&
      local.workflow.path == local.path, false
    )
    error_message = "Invalid TEST variables, deployment run or caller workflow."
  }

  precondition {
    condition = try(
      local.policy.name == "test" && local.policy.id > 0 && local.policy.id == floor(local.policy.id) &&
      local.policy.can_admins_bypass == false && local.policy.deployment_branch_policy.custom_branch_policies == true &&
      can(regex("^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$", local.policy.updated_at)) &&
      can(formatdate("YYYY", local.policy.updated_at)) &&
      can(concat([], local.policy.protection_rules)) && local.rule.prevent_self_review == false &&
      can(concat([], local.rule.reviewers)) &&
      length(local.reviewers) > 0 && length(distinct(local.reviewers[*].user.id)) == length(local.reviewers) &&
      length(local.evidence.collaborators) > 0 &&
      alltrue([for page in local.evidence.collaborators : can(concat([], page))]) &&
      alltrue([for entry in local.reviewers :
        entry.kind == "User" && entry.user.type == "User" && entry.account.type == "User" &&
        entry.user.id > 0 && entry.user.id == floor(entry.user.id) && entry.account.id == entry.user.id &&
        can(regex("^[A-Za-z0-9]([A-Za-z0-9-]{0,37}[A-Za-z0-9])?$", entry.user.login)) &&
        entry.account.login == entry.user.login && entry.account.permissions.push == true &&
        contains(["admin", "maintain", "write"], entry.account.role_name)
      ]), false
    )
    error_message = "TEST environment or eligible reviewer identity and permissions not verified."
  }

  precondition {
    condition = try(
      local.branch.protected == true && local.branch.commit.sha == var.revision &&
      local.evidence.policies.total_count == 1 && one(local.evidence.policies.branch_policies).type == "branch" &&
      one(local.evidence.policies.branch_policies).name == "main" &&
      alltrue([for required in ["deletion", "non_fast_forward", "pull_request"] :
        contains(local.evidence.rules[*].type, required)
      ]), false
    )
    error_message = "TEST requires the exact protected main revision, branch policy and review rules."
  }
}
