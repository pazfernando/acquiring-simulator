# Partial S3 backend. Bucket, key and region are supplied per environment with
# -backend-config (or TF_CLI_ARGS_init), never committed here.
#
# The test bucket already exists and is managed outside this stack and workflow.
# use_lockfile requires Terraform >= 1.10; this root pins 1.17.2.
terraform {
  backend "s3" {
    encrypt      = true
    use_lockfile = true
  }
}
