# Artifact compatibility only. No backend, real target settings or credentials.
mock_provider "aws" {
  mock_data "aws_caller_identity" {
    defaults = { arn = "arn:aws:sts::123456789012:assumed-role/mock/terraform-stack-plan" }
  }
  mock_data "aws_iam_policy_document" {
    defaults = { json = "{}" }
  }
}
mock_provider "aws" {
  alias = "us_east_1"
}
mock_provider "random" {}

# No real or generated realm in the package check.
override_module {
  target  = module.keycloak
  outputs = { alb_dns_name = "mock.demo.invalid", alb_zone_id = "ZMOCK" }
}

variables {
  environment               = "test"
  aws_account_id            = "123456789012"
  availability_zones        = ["us-east-2a", "us-east-2b"]
  base_domain               = "demo.invalid"
  console_fqdn              = "console.demo.invalid"
  auth_fqdn                 = "auth.demo.invalid"
  ws_fqdn                   = "ws.demo.invalid"
  api_fqdn                  = "api.demo.invalid"
  acl_fqdn                  = "acl.demo.invalid"
  processor_fqdn            = "processor.demo.invalid"
  dns_zone_id               = "ZMOCK"
  console_bucket_name       = "mock-console"
  state_bucket_arn          = "arn:aws:s3:::mock-state"
  state_key                 = "mock.tfstate"
  legacy_state_bucket_names = []
  console_audience          = "mock-console"
  ws_audience               = "mock-ws"
  demo_subject              = "mock-presenter"
  keycloak_image_digest     = "mock"
  existing_certificate      = "arn:aws:acm:us-east-2:123456789012:certificate/mock"
  viewer_certificate        = "arn:aws:acm:us-east-1:123456789012:certificate/mock"
  external_validation       = null
  reused_challenge          = null
}

run "direct_bundle" {
  command = plan

  assert {
    condition = local.verified_zip && length(aws_lambda_function.backend) == 4 && alltrue([
      for fn in aws_lambda_function.backend :
      fn.filename == "${path.root}/../../bundle/lambda/lambda.zip" &&
      fn.code_sha256 == local.manifest.sha256_b64
    ])
    error_message = "Terraform must consume the unchanged Lambda ZIP from the verified bundle."
  }
}
