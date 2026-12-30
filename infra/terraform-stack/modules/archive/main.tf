terraform {
  required_version = "= 1.17.2"
}

variable "receipts" { type = string }
variable "phase" { type = string }
variable "producer" { type = string }
variable "revision" { type = string }
variable "candidate" {
  type    = string
  default = ""
}

locals {
  d         = var.receipts
  item      = jsondecode(file("${local.d}/item"))
  listed    = one(jsondecode(file("${local.d}/artifacts.json")).artifacts)
  archive   = filesha256("${local.d}/release.zip")
  size      = tonumber(trimspace(file("${local.d}/archive.size")))
  manifest  = "${local.d}/bundle/release-manifest.json"
  release   = try(jsondecode(file(local.manifest)), null)
  candidate = try("${local.item.workflow_run.id}:${local.item.id}:${filesha256(local.manifest)}", "")
  files     = ["console/artifact-manifest.json", "console/console.zip", "lambda/artifact-manifest.json", "lambda/lambda.zip", "release-manifest.json"]
  members   = { for kind in ["release", "console", "lambda"] : kind => try([for row in split("\n", trimspace(file("${local.d}/${kind}.list"))) : regexall("[^[:space:]]+", row)], []) }
  console   = sort(tolist(fileset("${path.module}/../../../../console-ui", "**")))
  handlers  = ["Console", "WsConnectAuthorizer", "WsNotifier", "TestAcl", "TestProcessor", "TestNetwork", "TestIssuer"]
}
output "fields" {
  value = var.phase == "bundle" ? "candidate=${local.candidate}\n" : ""
  precondition {
    condition = try(contains(["download", "inventory", "bundle"], var.phase) && local.item == local.listed &&
      local.item.expired == false && timecmp(local.item.expires_at, plantimestamp()) > 0 &&
    local.item.digest == "sha256:${local.archive}" && local.item.size_in_bytes == local.size && local.size > 0 && local.size <= 536870912, false)
    error_message = "Archive digest, size or live metadata mismatch."
  }
  precondition {
    condition = var.phase == "download" || try(
      sort([for row in local.members.release : row[9]]) == tolist(local.files) &&
      alltrue([for row in local.members.release : length(row) == 10 && can(regex("^[-?]", row[0])) && tonumber(row[3]) > 0 && can(regex("^[bt]", row[4]))]) &&
    sum([for row in local.members.release : tonumber(row[3])]) <= 536870912, false)
    error_message = "Unexpected archive member, type, duplicate or expanded size."
  }
  precondition {
    condition = var.phase != "bundle" || try(
      local.release.source_commit == var.revision && local.release.source_ref == "refs/heads/main" &&
      local.release.repository == "pazfernando/acquiring-simulator" && local.release.workflow_ref == "pazfernando/acquiring-simulator/.github/workflows/ci.yml@refs/heads/main" &&
      local.release.workflow_run_id == tostring(local.item.workflow_run.id) && local.release.workflow_run_attempt == var.producer &&
      (var.candidate == "" || local.candidate == var.candidate) &&
      tonumber(trimspace(file("${local.d}/lambda.size"))) <= 52428800 &&
      sum([for row in local.members.lambda : tonumber(row[3])]) < 262144000 &&
      alltrue([for name in local.handlers : length([for row in local.members.lambda : row if row[9] == "com/acquiring/simulator/adapter/aws/${name}Handler.class"]) == 1]) &&
      length(local.console) == 15 && tolist([for row in local.members.console : row[9]]) == local.console &&
      alltrue([for row in local.members.console : row[0] == "-rw-r--r--" && length(row) == 10 && tonumber(row[3]) > 0 && tonumber(row[3]) <= 5242880]) &&
    tolist(jsondecode(file("${local.d}/bundle/console/artifact-manifest.json")).static_files) == local.console, false)
    error_message = "Manifest, producer, Lambda handlers, size limits or console inventory invalid."
  }
}
