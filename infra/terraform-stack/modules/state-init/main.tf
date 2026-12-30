terraform {
  required_version = "= 1.17.2"
}

variable "receipts" { type = string }
variable "phase" { type = string }
variable "environment" { type = string }
variable "operation" { type = string }
variable "delivery_group" { type = string }
variable "state_key" { type = string }
variable "state_region" { type = string }
variable "state_bucket_arn" { type = string }
variable "aws_account_id" { type = string }

locals {
  d      = var.receipts
  bucket = "acq-sim-tfstate-650251690024-us-east-1-an"
  base   = "env/test/terraform.tfstate"
  groups = ["foundation", "application"]
  caller = jsondecode(file("${local.d}/caller.json"))
  # One row per key is enough to distinguish current state from absence.
  # A truncated nonempty result can NEVER authorize a write.
  probe = { for g in local.groups : g => jsondecode(file("${local.d}/${g}.probe")) }
  valid = alltrue([for g, p in local.probe : try(
    p.Name == local.bucket && p.Prefix == "${local.base}-${g}" && p.MaxKeys == 1 &&
    contains([true, false], p.IsTruncated) && !can(p.Error) &&
    alltrue([for field in ["KeyMarker", "VersionIdMarker", "Delimiter", "NextToken"] : try(p[field], "") == ""]) &&
    length(try(p.CommonPrefixes, [])) == 0 && length(try(p.DeleteMarkers, [])) == 0 &&
  can(concat([], try(p.Versions, []))), false)])
  fresh = alltrue([for g, p in local.probe : try(
    p.IsTruncated == false && length(try(p.Versions, [])) == 0 &&
  !can(p.NextKeyMarker) && !can(p.NextVersionIdMarker), false)])
  existing = alltrue([for g, p in local.probe : try(
    one(p.Versions).Key == "${local.base}-${g}" && one(p.Versions).IsLatest == true &&
  one(p.Versions).Size > 0 && length(one(p.Versions).VersionId) > 0 && one(p.Versions).VersionId != "null", false)])
  # Full prefix check only on first install. No lock, previous group
  # version, delete marker or unknown sibling is eligible for bootstrap.
  history    = try(jsondecode(file("${local.d}/base.history")), null)
  prior      = try(one(local.history.Versions), null)
  has_legacy = try(length(local.history.Versions) > 0, false)
  pristine = try(local.history.Name == local.bucket && local.history.Prefix == local.base &&
    local.history.IsTruncated == false && local.history.MaxKeys > 0 && !can(local.history.Error) &&
    alltrue([for field in ["KeyMarker", "VersionIdMarker", "Delimiter", "NextToken", "NextKeyMarker", "NextVersionIdMarker"] : try(local.history[field], "") == ""]) &&
    length(try(local.history.CommonPrefixes, [])) == 0 && length(try(local.history.DeleteMarkers, [])) == 0 &&
    can(concat([], try(local.history.Versions, []))) &&
    (local.has_legacy ? local.prior.Key == local.base && local.prior.IsLatest == true && local.prior.Size > 0 &&
  length(local.prior.ETag) > 2 && length(local.prior.VersionId) > 0 : true), false)
  legacy = try(jsondecode(file("${local.d}/legacy.raw")), null)
  meta   = try(jsondecode(file("${local.d}/legacy.meta")), null)
  safe_legacy = !local.has_legacy || try(
    local.meta.ETag == local.prior.ETag && local.meta.ContentLength == local.prior.Size &&
    try(local.meta.VersionId, "null") == local.prior.VersionId && local.meta.ServerSideEncryption == "AES256" &&
    !try(local.meta.DeleteMarker, false) && !can(local.meta.Error) &&
    local.legacy.version == 4 && length(local.legacy.lineage) > 0 && can(concat([], local.legacy.resources)) &&
  alltrue([for r in local.legacy.resources : r.mode == "data" || (r.mode == "managed" && length(r.instances) == 0)]), false)
  seed = { for g in local.groups : g => try(jsondecode(file("${local.d}/${g}.seed")), null) }
  put  = { for g in local.groups : g => try(jsondecode(file("${local.d}/${g}.put")), null) }
  read = { for g in local.groups : g => try(jsondecode(file("${local.d}/${g}.read")), null) }
}

output "fields" {
  value = "fresh=${local.fresh}\nlegacy=${local.has_legacy}\n"
  precondition {
    condition = try(var.environment == "test" && var.operation == "foundation" && var.delivery_group == "foundation" &&
      var.state_region == "us-east-1" && var.state_key == "${local.base}-foundation" &&
      var.state_bucket_arn == "arn:aws:s3:::${local.bucket}" && var.aws_account_id == "650251690024" &&
      local.caller.Account == var.aws_account_id && local.caller.Arn == "arn:aws:sts::650251690024:assumed-role/github-oidc/terraform-test-plan" &&
      contains(["probe", "history", "prepare", "verify"], var.phase) && local.valid &&
    (local.fresh || (var.phase == "probe" && local.existing)), false)
    error_message = "Invalid target, incomplete state pair or inconclusive state history. Do not recreate state."
  }
  precondition {
    condition     = var.phase == "probe" || local.pristine
    error_message = "TEST bootstrap blocked by history, a lock or an incomplete listing."
  }
  precondition {
    condition = !contains(["prepare", "verify"], var.phase) || try(local.safe_legacy &&
      local.seed.foundation.lineage != local.seed.application.lineage &&
      alltrue([for g, s in local.seed : s.version == 4 && s.terraform_version == "1.17.2" && s.serial >= 0 &&
        length(s.resources) == 0 && can(concat([], s.resources)) && s.outputs == {} &&
        can(regex("^[a-f0-9]{8}(-[a-f0-9]{4}){3}-[a-f0-9]{12}$", s.lineage)) &&
    s.lineage != try(local.legacy.lineage, null)]), false)
    error_message = "Legacy inventory is not empty or the new empty states lack independent lineages."
  }
  precondition {
    condition = var.phase != "verify" || try(alltrue([for g, p in local.put :
      p.ServerSideEncryption == "AES256" && local.read[g].ServerSideEncryption == "AES256" &&
      length(p.VersionId) > 0 && p.VersionId != "null" && p.VersionId == local.read[g].VersionId &&
      p.ETag == local.read[g].ETag && !can(p.Error) && !can(local.read[g].Error) &&
    filesha256("${local.d}/${g}.seed") == filesha256("${local.d}/${g}.returned")]), false)
    error_message = "Initial TEST state readback does not match the conditional write."
  }
}
