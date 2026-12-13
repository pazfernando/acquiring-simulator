output "state_bucket_name" {
  description = "Bucket to pass as TF_STATE_BUCKET / -backend-config=bucket."
  value       = aws_s3_bucket.state.id
}

output "state_bucket_arn" {
  description = "ARN of the state bucket, for the deploy role policy."
  value       = aws_s3_bucket.state.arn
}

output "aws_region" {
  description = "Region of the state bucket."
  value       = var.aws_region
}

output "backend_config_hint" {
  description = "Non-secret backend configuration to pass to terraform init. Key and environment come from the environment input set."
  value = {
    bucket       = aws_s3_bucket.state.id
    region       = var.aws_region
    encrypt      = true
    use_lockfile = true
  }
}
