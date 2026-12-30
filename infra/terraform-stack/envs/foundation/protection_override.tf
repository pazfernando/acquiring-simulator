# Exact scope of the lifecycle-only JSON override for normal operations.
locals {
  protected_instances = {
    aws_acm_certificate = ["test", "viewer"]
    aws_route53_record  = ["validation"]
    aws_ssm_parameter   = ["origin", "contract"]
  }
}
