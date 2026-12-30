# Exact scope of the lifecycle-only JSON override for normal operations.
locals {
  protected_instances = {
    aws_s3_object = ["console_asset", "console_index"]
    aws_kms_key   = ["issuer"]
  }
}
