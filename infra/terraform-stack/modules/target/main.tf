# Provider-free settings contract, also used by the stack. No deployment trust.
terraform {
  required_version = "= 1.17.2"
}

variable "environment" {
  type = string
  validation {
    condition     = contains(["test", "prod"], var.environment)
    error_message = "Expected test or prod."
  }
}

variable "aws_account_id" {
  type = string
  validation {
    condition     = can(regex("^[0-9]{12}$", var.aws_account_id))
    error_message = "Invalid AWS account."
  }
}

variable "aws_region" {
  type = string
  validation {
    condition     = var.aws_region == (var.environment == "test" ? "us-east-2" : "us-east-1")
    error_message = "Expected us-east-2 for TEST or us-east-1 for PROD."
  }
}

variable "aws_role_arn" { type = string }

variable "base_domain" { type = string }

variable "dns_zone_id" { type = string }

variable "state_bucket_arn" { type = string }

variable "delivery_group" {
  type = string
  validation {
    condition     = contains(["foundation", "application"], var.delivery_group)
    error_message = "Expected foundation or application."
  }
}

variable "state_region" { type = string }

variable "state_key" { type = string }

# Optional only for offline settings checks and child module calls. The delivery
# workflow passes private AWS CLI JSON receipts to this provider-free module.
variable "caller_file" {
  type    = string
  default = null
}

# Foundation checks the regional prerequisite without reading Application
# storage. Application checks the same field in its full receipt set.
variable "gateway_file" {
  type    = string
  default = null
}

variable "backend_receipts" {
  type    = string
  default = null
}

# Additional bucket-only preflight. The normal backend gate still requires
# the actual encrypted object after bootstrap, before every init and apply.
variable "initial_storage_check" {
  type    = bool
  default = false
}

locals {
  caller       = try(jsondecode(file(var.caller_file)), null)
  gateway_path = var.backend_receipts == null ? var.gateway_file : "${var.backend_receipts}/gateway.json"
  gateway      = try(jsondecode(file(local.gateway_path)), null)
  # Only a complete GetAccount response can indicate an unassigned role.
  # This distinction is diagnostic only; neither case grants backend access.
  gateway_role = try(local.gateway.cloudwatchRoleArn, null)
  gateway_unset = try(
    local.gateway.throttleSettings.rateLimit >= 0 && local.gateway.throttleSettings.burstLimit >= 0 &&
    !can(local.gateway.Error) && !can(local.gateway.cloudWatchRoleArn) &&
    (local.gateway_role == null || local.gateway_role == ""), false
  )

  proof = {
    for key in ["zone", "location", "owner", "acl", "enc", "pab", "own", "head", "versioning"] :
    key => try(jsondecode(file("${var.backend_receipts}/${key}.json")), null)
  }
  encryption = try(local.proof.enc.ServerSideEncryptionConfiguration.Rules, [])
  ownership  = try(local.proof.own.OwnershipControls.Rules, [])
  blocks     = try(local.proof.pab.PublicAccessBlockConfiguration, null)
  head       = local.proof.head
}

# Publish only the logical name, never the Environment settings.
output "environment" {
  value = var.environment

  # GitHub string comparisons ignore case. Bind the exact TEST values here.
  precondition {
    condition = var.environment != "test" || (
      var.aws_account_id == "650251690024" &&
      var.base_domain == "test.acq-sim.cloudio.click" &&
      var.dns_zone_id == "Z04859459S1V8RXNLR90" &&
      var.state_region == "us-east-1" &&
      var.state_key == "env/test/terraform.tfstate-${var.delivery_group}" &&
      var.aws_role_arn == "arn:aws:iam::650251690024:role/github-oidc"
    )
    error_message = "Wrong TEST account, domain, zone, backend region or mismatched writer and state."
  }

  precondition {
    condition     = can(regex("^arn:aws:iam::${var.aws_account_id}:role/([A-Za-z0-9+=,.@_-]+/)*[A-Za-z0-9+=,.@_-]{1,64}$", var.aws_role_arn))
    error_message = "Expected an IAM role in the selected account."
  }

  precondition {
    condition = (
      length(var.base_domain) <= 243 && !strcontains(var.base_domain, "execute-api") &&
      !can(regex("[.][0-9]+$", var.base_domain)) &&
      can(regex("^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?([.][a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$", var.base_domain))
    )
    error_message = "Invalid base domain for the six service hosts."
  }

  precondition {
    condition     = can(regex("^Z[A-Z0-9]{1,32}$", var.dns_zone_id))
    error_message = "Expected a Route 53 hosted zone ID."
  }

  precondition {
    condition = (
      can(regex("^arn:aws:s3:::[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$", var.state_bucket_arn)) &&
      !strcontains(var.state_bucket_arn, "..") &&
      !can(regex("^arn:aws:s3:::acq-sim-(test|prod)-console-[0-9]{12}-${var.aws_region}$", var.state_bucket_arn)) &&
      (var.environment != "test" || var.state_bucket_arn == "arn:aws:s3:::acq-sim-tfstate-650251690024-us-east-1-an")
    )
    error_message = "Invalid state bucket or wrong target. TEST retains its external bucket."
  }

  precondition {
    condition = var.environment == "test" ? contains(["env/test/terraform.tfstate-foundation", "env/test/terraform.tfstate-application"], var.state_key) : (
      length("${var.state_key}.tflock") <= 1024 &&
      alltrue([
        for segment in split("/", var.state_key) :
        can(regex("^[A-Za-z0-9_.-]+$", segment)) &&
        !contains([".", "..", "test"], lower(segment)) && !endswith(lower(segment), ".tflock")
      ])
    )
    error_message = "Expected the scoped TEST key or a distinct state key outside the TEST namespace, not a lock path."
  }

  precondition {
    condition = var.caller_file == null ? local.gateway_path == null : try(
      local.caller.Account == var.aws_account_id &&
      local.caller.Arn == "arn:aws:sts::${var.aws_account_id}:assumed-role/${basename(var.aws_role_arn)}/terraform-${var.environment}-plan",
      false
    )
    error_message = "TARGET_STS_REJECTED: Unexpected STS account, role or session. No backend access permitted."
  }

  precondition {
    condition = var.backend_receipts == null || try(
      local.proof.zone.id == "/hostedzone/${var.dns_zone_id}" &&
      local.proof.zone.private == false &&
      lower(trimsuffix(local.proof.zone.name, ".")) == var.base_domain,
      false
    )
    error_message = "Expected the public TEST hosted zone with its exact ID and base domain."
  }

  precondition {
    condition = local.gateway_path == null ? (var.delivery_group != "foundation" || var.caller_file == null) : try(
      can(regex("^arn:aws:iam::${var.aws_account_id}:role/[A-Za-z0-9+=,.@_/-]+$", local.gateway.cloudwatchRoleArn)),
      false
    )
    error_message = "${local.gateway_unset ? "TARGET_LOGS_UNSET" : "TARGET_LOGS_INVALID"}: Missing or invalid regional API Gateway CloudWatch Logs role."
  }

  precondition {
    condition = var.backend_receipts == null || try(
      local.proof.location.LocationConstraint == null &&
      # Every S3 call is bound to the expected account. Foundation needs
      # version history, not account-wide ListBuckets or Application access.
      (var.delivery_group == "foundation" ? local.proof.versioning.Status == "Enabled" : (
        can(regex("^[a-f0-9]{64}$", local.proof.owner.id)) &&
        local.proof.owner.id == local.proof.acl.id
      )) &&
      length(local.encryption) == 1 &&
      local.encryption[0].ApplyServerSideEncryptionByDefault.SSEAlgorithm == "AES256" &&
      local.ownership == [{ ObjectOwnership = "BucketOwnerEnforced" }] &&
      local.blocks.BlockPublicAcls == true && local.blocks.IgnorePublicAcls == true &&
      local.blocks.BlockPublicPolicy == true && local.blocks.RestrictPublicBuckets == true &&
      (var.initial_storage_check ? (
        var.environment == "test" && var.delivery_group == "foundation" && var.caller_file != null
        ) : (
        local.head.ContentLength > 0 && local.head.ContentLength == floor(local.head.ContentLength) &&
        local.head.ServerSideEncryption == "AES256" &&
        (!can(local.head.DeleteMarker) || try(local.head.DeleteMarker == false, false)) && !can(local.head.Error)
      )),
      false
    )
    error_message = "Expected private, owner-enforced SSE-S3 (AES256) TEST storage in us-east-1, a nonempty SSE-S3 state and versioning for Foundation."
  }
}

# Only used by provider-free diagnostics after failed preflight/init/validate.
# Do not output input substrings, paths, line numbers or provider text.
variable "initialization_log" {
  type    = string
  default = null
}

locals {
  init_encoded = try(filebase64(var.initialization_log), "")
  init_bytes   = length(local.init_encoded) / 4 * 3 - length(regexall("=", local.init_encoded))
  init_text    = local.init_bytes > 0 && local.init_bytes <= 65536 ? try(base64decode(local.init_encoded), "") : ""
  init_labels = {
    "STS identity rejected; verify the account, role and session"                          = "(?m)^TARGET_STS_REJECTED:"
    "API Gateway logging role unset; review the Foundation detection and approval"         = "(?m)^TARGET_LOGS_UNSET:"
    "API Gateway logging role or receipt invalid; inspect privately and do not replace it" = "(?m)^TARGET_LOGS_INVALID:"
    "state lock acquisition failed"                                                        = "Error acquiring the state lock"
    "access denied"                                                                        = "AccessDenied|Access Denied|access denied"
    "provider installation failed"                                                         = "Failed to install provider"
    "storage exhausted"                                                                    = "no space left on device"
  }
  init_matches = [for label, pattern in local.init_labels : label if can(regex(pattern, local.init_text))]
}

output "initialization_cause" {
  value = var.initialization_log == null ? null : (
    length(local.init_matches) == 1 ? local.init_matches[0] : "cause undetermined"
  )
}

# These inputs belong to the standalone provider-free checks only. Neither
# product root supplies them. Never publish a review document or signing key.
# A missing regional role requires one extra protected Foundation job.
variable "gateway_setup" {
  type    = bool
  default = false
}

variable "foundation_first" {
  type    = bool
  default = false
}

variable "review_dir" {
  type    = string
  default = null
}

variable "release_dir" {
  type    = string
  default = null
}

variable "oidc_dir" {
  type    = string
  default = null
}

variable "reviewed_sha" {
  type    = string
  default = null
}

variable "reviewed_event" {
  type    = string
  default = null
}

locals {
  reviews = try(jsondecode(file("${var.review_dir}/live-reviews.json")), null)
  policy  = try(jsondecode(file("${var.review_dir}/live-policy.json")), null)
  rule    = try(one([for r in local.policy.protection_rules : r if r.type == "required_reviewers"]), null)

  release = {
    for name in ["item", "live-artifact.json", "live-ci.json", "ci-workflow.json", "live-main.json"] :
    name => try(jsondecode(file("${var.release_dir}/${name}")), null)
  }
  artifact = local.release["live-artifact.json"]
  branch   = local.release["live-main.json"]
  ci       = try(one(local.release["live-ci.json"].workflow_runs), null)
  event    = try(jsondecode(file(var.reviewed_event)), null)
  run_id   = try(tostring(local.event.workflow_run.id), local.event.inputs.ci_run, null)
  attempt  = try(tostring(local.event.workflow_run.run_attempt), local.event.inputs.ci_attempt, null)

  issuer    = "https://auth.${var.base_domain}/realms/acq-test"
  discovery = try(jsondecode(file("${var.oidc_dir}/discovery.json")), null)
  jwks      = try(jsondecode(file("${var.oidc_dir}/jwks.json")), null)
}

output "verified_receipts" {
  value = var.review_dir != null || var.release_dir != null || var.oidc_dir != null ? true : null

  precondition {
    condition = var.review_dir == null || try(
      var.environment == "test" &&
      local.reviews == jsondecode(file("${var.review_dir}/reviews")) &&
      local.policy == jsondecode(file("${var.review_dir}/environment")) &&
      local.policy.name == "test" && local.policy.can_admins_bypass == false &&
      local.policy.deployment_branch_policy.custom_branch_policies == true &&
      local.rule.prevent_self_review == false &&
      (!var.foundation_first || var.delivery_group == "application") &&
      (!var.gateway_setup || var.delivery_group == "foundation" || var.foundation_first) &&
      length(local.reviews) == 1 + (var.foundation_first ? 1 : 0) + (var.gateway_setup ? 1 : 0) &&
      alltrue([for review in local.reviews :
        review.state == "approved" &&
        one(review.environments).id == local.policy.id &&
        one(review.environments).name == "test" &&
        local.policy.id > 0 && local.policy.id == floor(local.policy.id) &&
        review.user.type == "User" &&
        review.user.id > 0 && review.user.id == floor(review.user.id) &&
        can(regex("^[A-Za-z0-9-]+$", review.user.login)) &&
        length([for member in local.rule.reviewers : member if(
          member.type == "User" && member.reviewer.type == "User" &&
          member.reviewer.id == review.user.id && member.reviewer.login == review.user.login
      )]) == 1]), false
    )
    error_message = "TEST approval is missing, changed or not attributable to an eligible reviewer."
  }

  precondition {
    condition = var.release_dir == null || try(
      var.environment == "test" && var.delivery_group == "application" &&
      can(regex("^[a-f0-9]{40}$", var.reviewed_sha)) &&
      local.branch.protected == true && local.branch.commit.sha == var.reviewed_sha &&
      local.release["live-ci.json"].total_count == 1 &&
      can(regex("^[1-9][0-9]*$", local.run_id)) && can(regex("^[1-9][0-9]*$", local.attempt)) &&
      local.ci.id == tonumber(local.run_id) && local.ci.run_attempt == tonumber(local.attempt) &&
      local.ci.workflow_id == local.release["ci-workflow.json"].id &&
      local.ci.path == ".github/workflows/ci.yml" && local.ci.event == "push" &&
      local.ci.repository.id == 1464183820 && local.ci.head_repository.id == 1464183820 &&
      local.ci.head_branch == "main" && local.ci.head_sha == var.reviewed_sha &&
      local.ci.status == "completed" && local.ci.conclusion == "success" &&
      local.artifact == local.release.item && local.artifact.expired == false &&
      timecmp(local.artifact.expires_at, plantimestamp()) > 0 &&
      local.artifact.workflow_run.id == local.ci.id &&
      local.artifact.workflow_run.head_sha == var.reviewed_sha &&
      local.artifact.name == "bundle-${var.reviewed_sha}-${local.run_id}" &&
      local.artifact.digest == "sha256:${filesha256("${var.release_dir}/release.zip")}", false
    )
    error_message = "TEST protected tip, CI attempt or original release archive is no longer verified."
  }

  precondition {
    condition = var.oidc_dir == null || try(
      var.environment == "test" &&
      file("${var.oidc_dir}/discovery.status") == "200" &&
      local.discovery.issuer == local.issuer &&
      local.discovery.jwks_uri == "${local.issuer}/protocol/openid-connect/certs", false
    )
    error_message = "TEST Keycloak discovery must respond directly with HTTP 200 and the pinned issuer and JWKS URI."
  }

  precondition {
    condition = var.oidc_dir == null || try(
      file("${var.oidc_dir}/jwks.status") == "200" &&
      startswith(jsonencode(local.jwks.keys), "[") &&
      anytrue([for key in local.jwks.keys : try(
        key.kty == "RSA" && key.use == "sig" && key.alg == "RS256" &&
        key.kid == tostring(key.kid) && length(trimspace(key.kid)) > 0 &&
        key.n == tostring(key.n) && can(regex("^[A-Za-z0-9_-]{342,683}$", key.n)) &&
        length(key.n) % 4 != 1 && key.e == "AQAB", false
      )]), false
    )
    error_message = "TEST Keycloak JWKS must respond directly with HTTP 200 and a usable RSA signing key."
  }
}
