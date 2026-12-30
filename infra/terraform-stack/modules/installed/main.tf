terraform {
  required_version = "= 1.17.2"
}

variable "receipts" { type = string }
variable "phase" { type = string }

locals {
  d      = var.receipts
  runs   = jsondecode(file("${local.d}/success.json")).workflow_runs
  recent = slice(local.runs, 0, min(5, length(local.runs)))
  pages  = [for i, r in local.recent : try(jsondecode(file("${local.d}/success-${i}")), null)]
  installs = flatten([for i, r in local.recent : [
    for job in try(local.pages[i].jobs, []) : {
      run       = r
      candidate = element(reverse(split(" / ", job.name)), 0)
      job       = job
    } if strcontains(job.name, "TEST INSTALL (PLAN + APPLY") && job.conclusion == "success"
  ]])
  last     = try(local.installs[0], null)
  parts    = try(split(":", local.last.candidate), [])
  ci       = try(jsondecode(file("${local.d}/prior-ci")), null)
  artifact = try(jsondecode(file("${local.d}/prior-artifact")), null)
  manifest = try(jsondecode(file("${local.d}/prior-manifest")), null)
}
output "fields" {
  value = var.phase == "list" ? join("", [for i, r in local.recent : "id${i}=${r.id}\n"]) : try("run=${local.parts[0]}\nartifact=${local.parts[1]}\n", "")
  precondition {
    condition     = length(local.recent) > 0 && alltrue([for r in local.recent : r.id > 0 && r.id == floor(r.id)])
    error_message = "No previous successful deployment evidence."
  }
  precondition {
    condition = var.phase == "list" || try(
      alltrue([for p in local.pages : p.total_count == length(p.jobs)]) &&
      local.last.run.path == ".github/workflows/deploy-product.yml" && local.last.run.repository.id == 1464183820 &&
      local.last.run.head_repository.id == 1464183820 && local.last.run.run_attempt == 1 && local.last.run.head_branch == "main" &&
      contains(["workflow_run", "workflow_dispatch"], local.last.run.event) && local.last.run.conclusion == "success" &&
      local.last.run.head_sha == local.last.job.head_sha && local.last.job.run_id == local.last.run.id &&
      length([for x in local.installs : x if x.run.id == local.last.run.id]) == 1 &&
      strcontains(local.last.job.name, "TEST INSTALL (PLAN + APPLY, temporary .tflock) / ${local.last.run.head_sha} / CI attempt ") &&
    can(regex("^[1-9][0-9]*:[1-9][0-9]*:[a-f0-9]{64}$", local.last.candidate)), false)
    error_message = "Cannot identify the last installed generation unambiguously."
  }
  precondition {
    condition = !contains(["download", "package"], var.phase) || try(
      local.ci.head_sha == local.last.run.head_sha && local.ci.id == tonumber(local.parts[0]) && local.ci.repository.id == 1464183820 &&
      local.ci.event == "push" && local.ci.head_branch == "main" && local.ci.path == ".github/workflows/ci.yml" && local.ci.conclusion == "success" &&
      local.artifact.id == tonumber(local.parts[1]) && local.artifact.name == "bundle-${local.ci.head_sha}-${local.ci.id}" &&
      !local.artifact.expired && timecmp(local.artifact.expires_at, plantimestamp()) > 0 &&
      local.artifact.workflow_run.id == local.ci.id && local.artifact.workflow_run.repository_id == 1464183820 &&
    local.artifact.workflow_run.head_sha == local.ci.head_sha && local.artifact.digest == "sha256:${filesha256("${local.d}/prior.zip")}", false)
    error_message = "Previous release expired, changed or invalid."
  }
  precondition {
    condition = var.phase != "package" || try(
      filesha256("${local.d}/prior-manifest") == local.parts[2] &&
      local.manifest.source_commit == local.ci.head_sha && local.manifest.source_ref == "refs/heads/main" &&
      local.manifest.repository == "pazfernando/acquiring-simulator" &&
      local.manifest.packages.console.sha256 == filesha256("${local.d}/prior-console") &&
      local.manifest.packages.lambda.sha256 == filesha256("${local.d}/prior-lambda") &&
    sort(split("\n", trimspace(file("${local.d}/prior-files")))) == sort(tolist(fileset("${path.module}/../../../../console-ui", "**"))), false)
    error_message = "Installed manifest, package or console inventory mismatch."
  }
}
