# Destroy never applies an updated key policy before deleting the key.
# Require the regional owner's existing grant; the job cannot grant itself access.
variable "teardown_confirmation" {
  type    = string
  default = ""
}

variable "verify_issuer" {
  type    = bool
  default = false
}

locals {
  issuer_curve   = "ECC_NIST_EDWARDS25519"
  issuer_address = "aws_kms_key.issuer"
  check_issuer   = local.teardown && var.delivery_group == "application" && contains(keys(local.objects), local.issuer_address)
  issuer_id      = try(local.objects[local.issuer_address].id, "")
  issuer_arn     = try("arn:aws:kms:${var.aws_region}:${var.aws_account_id}:key/${local.issuer_id}", "")
  issuer_role    = "arn:aws:iam::${var.aws_account_id}:role/github-oidc"

  # The AWS provider may have saved only the UUID before its first read failed.
  issuer_meta    = try(jsondecode(file("${local.d}/issuer-${local.stage}.json")).KeyMetadata, null)
  issuer_grants  = try(jsondecode(file("${local.d}/grants-${local.stage}.json")).Grants, null)
  issuer_policy  = try(jsondecode(jsondecode(file("${local.d}/policy-${local.stage}.json")).Policy).Statement, [])
  issuer_changes = [for c in local.changes : c if c.address == local.issuer_address]
}

output "issuer_request" {
  sensitive = true
  value     = local.check_issuer ? jsonencode({ KeyId = local.issuer_arn }) : null

  precondition {
    condition = !local.check_issuer || try(
      var.teardown_confirmation == "DELETE test application ALL DATA NO NEW BACKUPS" &&
      var.aws_account_id == "650251690024" && var.aws_region == "us-east-2" &&
      var.state_key == "env/test/terraform.tfstate-application" &&
      can(regex("^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$", local.issuer_id)) &&
    coalesce(try(local.objects[local.issuer_address].arn, null), local.issuer_arn) == local.issuer_arn, false)
    error_message = "Expected the confirmed TEST Application issuer key identity."
  }

  precondition {
    condition = !(var.verify_issuer || (local.check_issuer && var.phase == "plan")) || try(
      local.check_issuer && local.issuer_meta.Arn == local.issuer_arn && local.issuer_meta.KeyId == local.issuer_id &&
      local.issuer_meta.KeyManager == "CUSTOMER" && local.issuer_meta.KeyState == "Enabled" &&
      local.issuer_meta.Description == "TEST Operation A issuer decisions" &&
      local.issuer_meta.KeyUsage == "SIGN_VERIFY" && local.issuer_meta.Origin == "AWS_KMS" &&
      local.issuer_meta.KeySpec == local.issuer_curve && local.issuer_meta.MultiRegion == false &&
      length(concat([], local.issuer_grants)) == 0 &&
      alltrue([for action in ["kms:GetKeyRotationStatus", "kms:ScheduleKeyDeletion"] :
        length([for s in local.issuer_policy : s if s.Effect == "Allow" && s.Resource == "*" &&
        s.Principal == { AWS = local.issuer_role } && s.Action == action && !can(s.Condition)]) == 1
    ]) && !anytrue([for s in local.issuer_policy : s.Effect == "Deny"]), false)
    error_message = "Issuer identity, grants or key policy not verified. Stop before destruction and review the operator procedure."
  }

  precondition {
    condition = !(local.check_issuer && var.phase == "plan") || try(
      one(local.issuer_changes).change.actions == ["delete"] &&
      one(local.issuer_changes).change.before.id == local.issuer_id &&
    one(local.issuer_changes).change.before.arn == local.issuer_arn, false)
    error_message = "Application teardown must delete the exact refreshed TEST issuer key from state."
  }
}
