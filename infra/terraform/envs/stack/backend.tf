# Partial S3 backend. Bucket, key and region are supplied per environment with
# -backend-config (or TF_CLI_ARGS_init), never committed here.
#
# A fresh bucket is created by infra/terraform/bootstrap-sse-s3 before the first
# init of this root. use_lockfile requires Terraform >= 1.10; this root pins
# 1.17.2.
terraform {
  backend "s3" {
    encrypt      = true
    use_lockfile = true
  }
}
