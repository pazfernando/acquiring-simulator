terraform {
  required_version = "= 1.17.2"
}
variable "receipts" { type = string }
variable "delivery_group" { type = string }
variable "operation" { type = string }
variable "phase" { type = string }
variable "state_key" { type = string }
variable "state_bucket_arn" { type = string }
variable "aws_account_id" { type = string }
variable "aws_region" { type = string }

locals {
  d          = var.receipts
  foundation = var.delivery_group == "foundation"
  teardown   = var.operation == "teardown"
  root       = local.foundation ? "foundation" : "stack"
  bucket     = "acq-sim-test-console-${var.aws_account_id}-${var.aws_region}"
  registry   = jsondecode(file("${path.module}/../../envs/${local.root}/ownership.json"))[var.delivery_group]
  stage      = contains(["plan", "previous", "collision"], var.phase) ? "before" : var.phase
  key        = var.state_key
  state      = { for phase in ["before", "current", "after"] : phase => try(jsondecode(file("${local.d}/${phase}.raw")), null) }
  s          = local.state[local.stage]
  raw        = "${local.d}/${local.stage}.raw"
  meta       = jsondecode(file("${local.raw}.meta"))
  head       = jsondecode(file("${local.d}/head.json"))
  history    = jsondecode(file("${local.raw}.history"))
  versions   = [for v in local.history.Versions : v if v.Key == local.key]
  old        = try([for v in jsondecode(file("${local.d}/before.raw.history")).Versions : v if v.Key == local.key], [])
  rows       = concat(local.history.Versions, try(local.history.DeleteMarkers, []))
  versioned  = try(jsondecode(file("${local.d}/versioning.json")).Status == "Enabled", false)
  inventory = { for phase, state in local.state : phase => { for item in flatten([for r in try(state.resources, []) : [
    for i in r.instances : {
      address = "${try("${r.module}.", "")}${r.type}.${r.name}${try("[${jsonencode(i.index_key)}]", "")}"
      attrs   = i.attributes
    }
  ] if r.mode == "managed"]) : item.address => item.attrs } }
  objects = local.inventory[local.stage]
  empty   = length(local.objects) == 0
  origin_preserved = !can(local.inventory.before["random_password.origin_verify"]) || try(
  local.inventory.before["random_password.origin_verify"].result == local.objects["random_password.origin_verify"].result, false)
  plan            = try(jsondecode(file("${local.d}/plan.json")), null)
  changes         = try([for c in local.plan.resource_changes : c if c.mode == "managed"], [])
  writes          = anytrue([for c in local.changes : join(",", c.change.actions) != "no-op"])
  deleting_bucket = anytrue([for c in local.changes : c.address == "module.console.aws_s3_bucket.console" && join(",", c.change.actions) == "delete"])
  prior           = try(jsondecode(file("${local.d}/prior.raw")), null)
  prior_meta      = try(jsondecode(file("${local.d}/prior.meta")), null)
  app             = try(jsondecode(file("${local.d}/application.raw")), null)
  listing         = try(jsondecode(file("${local.d}/application.list")), null)
  console         = try(jsondecode(file("${local.d}/collision.json")), null)
  size            = tonumber(trimspace(file("${local.raw}.size")))
}

output "fields" {
  value = join("\n", [
    "empty=${local.empty}", "previous=${try(local.versions[1].VersionId, "")}",
    "delete_bucket=${local.deleting_bucket}", "writes=${local.writes}", "check_issuer=${local.check_issuer}", ""
  ])
  precondition {
    condition = try(contains(["before", "previous", "collision", "plan", "current", "after"], var.phase) &&
      local.key == "env/test/terraform.tfstate-${var.delivery_group}" &&
      (local.versioned || (var.operation == "install" && contains(["", "{}"], trimspace(file("${local.d}/versioning.json"))))) &&
      local.meta.ServerSideEncryption == "AES256" && local.meta.ContentLength == local.size && local.size > 0 &&
      local.meta.ETag == local.head.ETag && local.head.ContentLength == local.size &&
      try(local.meta.VersionId, "null") == try(local.head.VersionId, "null") &&
      !try(local.meta.DeleteMarker, false) && !can(local.meta.Error) &&
      !try(local.history.IsTruncated, false) && !can(local.history.Error) &&
      alltrue([for k in ["NextToken", "NextKeyMarker", "NextVersionIdMarker"] : try(local.history[k], null) == null]) &&
      try(local.history.Name, trimprefix(var.state_bucket_arn, "arn:aws:s3:::")) == trimprefix(var.state_bucket_arn, "arn:aws:s3:::") &&
      try(local.history.Prefix, local.key) == local.key && length(try(local.history.CommonPrefixes, [])) == 0 &&
      alltrue([for row in local.rows : startswith(row.Key, local.key) && can(regex("^[A-Za-z0-9._+=/-]+$", row.VersionId)) &&
      contains([true, false], row.IsLatest) && !can(row.Error) && !(row.Key == "${local.key}.tflock" && row.IsLatest && can(row.Size))]) &&
      length(distinct([for row in local.rows : jsonencode([row.Key, row.VersionId])])) == length(local.rows) &&
      alltrue([for k in distinct(local.rows[*].Key) : length([for row in local.rows : row if row.Key == k && row.IsLatest]) == 1]) &&
      alltrue([for row in try(local.history.DeleteMarkers, []) : row.Key != local.key && local.versioned]) &&
      alltrue([for row in local.history.Versions : row.Size >= 0 && row.Size == floor(row.Size) && length(row.ETag) > 2 &&
      (local.versioned || (row.VersionId == "null" && row.IsLatest && row.Key != "${local.key}.tflock"))]) &&
      local.versions[0].IsLatest && local.versions[0].Size == local.size && local.versions[0].ETag == local.meta.ETag &&
    local.versions[0].VersionId == try(local.meta.VersionId, "null") && (local.versioned == (local.versions[0].VersionId != "null")), false)
    error_message = "State object, encryption, lock or version history not verified."
  }
  precondition {
    condition = try(local.s.version == 4 && can(regex("^[a-f0-9]{8}(-[a-f0-9]{4}){3}-[a-f0-9]{12}$", local.s.lineage)) &&
      local.s.serial >= 0 && local.s.serial == floor(local.s.serial) && can(concat([], local.s.resources)) &&
      alltrue([for r in local.s.resources : contains(["managed", "data"], r.mode) && can(concat([], r.instances)) &&
        alltrue([for i in r.instances : try(i.deposed, null) == null && can(keys(i.attributes)) &&
          (try(i.status, null) == null || (
            try(i.status, null) == "tainted" && local.check_issuer && r.mode == "managed" &&
            r.type == "aws_kms_key" && r.name == "issuer" && !can(r.module) &&
            length(r.instances) == 1 && !can(i.index_key)
      ))])]) &&
    alltrue([for a in keys(local.objects) : contains(local.registry, split("[", a)[0])]), false)
    error_message = "Invalid or foreign managed inventory."
  }
  precondition {
    condition = var.phase != "previous" || try(local.prior_meta.VersionId == local.versions[1].VersionId &&
      local.prior_meta.ServerSideEncryption == "AES256" && local.prior_meta.ETag == local.versions[1].ETag &&
      local.prior_meta.ContentLength == local.versions[1].Size && local.prior_meta.ContentLength == tonumber(trimspace(file("${local.d}/prior.size"))) &&
      !try(local.prior_meta.DeleteMarker, false) && !can(local.prior_meta.Error) &&
      local.prior.version == 4 && local.prior.lineage == local.s.lineage && local.prior.serial >= 0 && local.prior.serial == floor(local.prior.serial) &&
    (local.s.serial > local.prior.serial || local.s == local.prior), false)
    error_message = "Prior version or state lineage is inconsistent."
  }
  precondition {
    condition = var.phase != "plan" || try(
      tonumber(trimspace(file("${local.d}/plan.size"))) > 0 && tonumber(trimspace(file("${local.d}/plan.size"))) <= 536870912 &&
      local.plan.errored == false && local.plan.complete == true && length(try(local.plan.deferred_changes, [])) == 0 &&
      (can(concat([], local.plan.resource_changes)) || (local.teardown && local.empty && local.plan.applyable == false && !can(local.plan.resource_changes))) && length(distinct(local.changes[*].address)) == length(local.changes) &&
      alltrue([for c in try(local.plan.resource_changes, []) : c.mode == "data" ? contains(["read", "no-op"], one(c.change.actions)) :
        c.mode == "managed" && contains(local.registry, split("[", c.address)[0]) && try(c.previous_address, null) == null &&
        try(c.change.importing, null) == null && contains(local.teardown ? ["delete", "no-op"] : ["create", "update", "no-op"], one(c.change.actions)) &&
      (!local.teardown || c.address != "module.console.aws_s3_bucket.console" || c.change.before.bucket == local.bucket)]) &&
    alltrue([for drift in try(local.plan.resource_drift, []) : drift.mode != "managed" || join(",", drift.change.actions) == "no-op"]), false)
    error_message = "Incomplete, drifted, oversized, destructive or cross-group plan."
  }
  precondition {
    condition = var.phase != "current" || try(filesha256(local.raw) == filesha256("${local.d}/before.raw") &&
    jsondecode(file("${local.d}/before.raw.meta")) == local.meta && local.old == local.versions, false)
    error_message = "State or version changed after planning."
  }
  precondition {
    condition = var.phase != "after" || try(local.s.lineage == local.state.before.lineage &&
      local.versioned == (local.old[0].VersionId != "null") &&
      (local.s.serial > local.state.before.serial || (!local.writes && filesha256(local.raw) == filesha256("${local.d}/before.raw"))) &&
      (!local.versioned || alltrue([for v in local.old : contains(local.versions[*].VersionId, v.VersionId)])) &&
      (local.teardown ? local.empty : sort(keys(local.objects)) == sort(local.changes[*].address)) &&
    (local.teardown || local.origin_preserved), false)
    error_message = "Post-apply state lineage, serial, history, origin or inventory mismatch."
  }
  precondition {
    condition = !(local.teardown && local.foundation && contains(["before", "current"], var.phase)) || try(
      local.listing.IsTruncated == false && !can(local.listing.NextToken) &&
      one(local.listing.Contents).Key == "env/test/terraform.tfstate-application" &&
      jsondecode(file("${local.d}/application.meta")).ServerSideEncryption == "AES256" &&
      local.app.version == 4 && local.app.lineage != local.s.lineage && length(local.app.lineage) > 0 &&
      local.app.serial >= 0 && can(concat([], local.app.resources)) &&
    alltrue([for r in local.app.resources : r.mode == "data" || (r.mode == "managed" && length(concat([], r.instances)) == 0)]), false)
    error_message = "Application must be empty and unlocked before removing Foundation."
  }
  precondition {
    condition = var.phase != "collision" || try(local.teardown ? (
      local.console.Name == local.bucket && local.console.IsTruncated == false &&
      alltrue([for k in ["NextToken", "NextKeyMarker", "NextVersionIdMarker"] : try(local.console[k], null) == null]) &&
      alltrue([for k in ["Versions", "DeleteMarkers", "CommonPrefixes"] : length(try(local.console[k], [])) == 0])
      ) : local.foundation ? (
      length(concat([], local.console.Buckets)) == 0 && local.console.Owner.ID == jsondecode(file("${local.d}/acl.json")).id &&
      can(regex("^[0-9a-f]{64}$", local.console.Owner.ID)) && !try(local.console.IsTruncated, false) &&
      !can(local.console.ContinuationToken) && !can(local.console.NextToken)
    ) : local.console.IsTruncated == false && local.console.KeyCount == 0 && length(try(local.console.Contents, [])) == 0, false)
    error_message = "Console absence or empty bucket history not established."
  }
}
