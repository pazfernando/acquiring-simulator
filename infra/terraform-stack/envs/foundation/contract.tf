resource "aws_ssm_parameter" "origin" {
  name  = "/acq-sim/test/foundation/origin"
  type  = "SecureString"
  value = random_password.origin_verify.result
  lifecycle { prevent_destroy = true }
}

resource "aws_ssm_parameter" "contract" {
  name = "/acq-sim/test/foundation/v1"
  type = "String"
  depends_on = [
    module.network, module.data, module.identity, module.keycloak, module.observability,
    module.console, aws_ssm_parameter.origin, aws_route53_record.console_a, aws_route53_record.console_aaaa
  ]
  value = jsonencode({
    version      = 1
    digest       = var.foundation_sha256
    account      = data.aws_caller_identity.delivery.account_id
    region       = var.aws_region
    zone         = var.dns_zone_id
    issuer       = local.issuer_url
    ready        = terraform_data.keycloak_oidc_ready.id
    certificate  = local.test_certificate_arn
    viewer       = local.viewer_certificate_arn
    bucket       = module.console.console_bucket_name
    distribution = module.console.distribution_id
    guardrail    = module.identity.runtime_guardrail_policy_arn
    task         = module.keycloak.task_definition_arn
    data = {
      table_names      = module.data.table_names
      table_arns       = module.data.table_arns
      event_stream_arn = module.data.event_stream_arn
    }
  })
  lifecycle { prevent_destroy = true }
}
