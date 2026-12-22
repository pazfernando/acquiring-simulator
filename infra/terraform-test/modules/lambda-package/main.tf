# Same package contract for Actions and the stack. No infrastructure or providers.
terraform {
  required_version = "= 1.17.2"
}

variable "candidate" {
  type = string
  validation {
    condition     = can(regex("^[1-9][0-9]*:[1-9][0-9]*:[a-f0-9]{64}$", var.candidate))
    error_message = "Expected CI run, artifact ID and release manifest SHA-256."
  }
}

variable "bundle" {
  type = string
}

locals {
  release_manifest = "${var.bundle}/release-manifest.json"
  lambda_manifest  = "${var.bundle}/lambda/artifact-manifest.json"
  zip_path         = "${var.bundle}/lambda/lambda.zip"
  lambda_zip = {
    filename    = local.zip_path
    code_sha256 = try(filebase64sha256(local.zip_path), null)
  }
  package  = try(jsondecode(file(local.release_manifest)).packages.lambda, null)
  manifest = try(jsondecode(file(local.lambda_manifest)), null)
  verified_zip = try(
    filesha256(local.release_manifest) == split(":", var.candidate)[2] &&
    local.lambda_zip.code_sha256 != null &&
    local.package.path == "lambda/lambda.zip" &&
    local.package.manifest_path == "lambda/artifact-manifest.json" &&
    local.package.manifest_sha256 == filesha256(local.lambda_manifest) &&
    local.package.sha256 == local.manifest.sha256 &&
    local.manifest.sha256 == filesha256(local.lambda_zip.filename) &&
    local.manifest.sha256_b64 == local.lambda_zip.code_sha256,
    false
  )
}

output "package" {
  value = {
    zip      = local.lambda_zip
    manifest = { sha256_b64 = try(local.manifest.sha256_b64, null) }
  }

  precondition {
    condition     = local.verified_zip
    error_message = "The selected release manifest or Lambda ZIP is missing or does not match the verified release manifests."
  }
}
