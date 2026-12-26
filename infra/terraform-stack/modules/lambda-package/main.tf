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
  release          = try(jsondecode(file(local.release_manifest)), null)

  # Only the fixed package names below select files, never manifest contents.
  packages = {
    for kind in ["lambda", "console"] : kind => {
      entry    = try(local.release.packages[kind], null)
      manifest = try(jsondecode(file("${var.bundle}/${kind}/artifact-manifest.json")), null)
      zip = {
        filename    = "${var.bundle}/${kind}/${kind}.zip"
        code_sha256 = try(filebase64sha256("${var.bundle}/${kind}/${kind}.zip"), null)
      }
    }
  }

  verified = try(
    filesha256(local.release_manifest) == split(":", var.candidate)[2] &&
    alltrue([
      for kind, pkg in local.packages :
      pkg.entry.path == "${kind}/${kind}.zip" &&
      pkg.entry.manifest_path == "${kind}/artifact-manifest.json" &&
      pkg.entry.manifest_sha256 == filesha256("${var.bundle}/${kind}/artifact-manifest.json") &&
      pkg.manifest.kind == kind && pkg.manifest.artifact == "${kind}.zip" &&
      pkg.entry.sha256 == pkg.manifest.sha256 &&
      pkg.manifest.sha256 == filesha256(pkg.zip.filename) &&
      pkg.zip.code_sha256 != null && pkg.manifest.sha256_b64 == pkg.zip.code_sha256
    ]),
    false
  )
}

output "package" {
  value = {
    zip      = local.packages.lambda.zip
    manifest = { sha256_b64 = try(local.packages.lambda.manifest.sha256_b64, null) }
  }

  precondition {
    condition     = local.verified
    error_message = "The release manifest, Lambda or console package is missing or does not match the selected candidate."
  }
}
