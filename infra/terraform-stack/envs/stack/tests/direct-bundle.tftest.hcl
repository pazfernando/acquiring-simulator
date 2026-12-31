# Offline Application fixture. TEST identifiers are pinned by module.target.
# The staged bundle and candidate must come from the same synthetic build.
mock_provider "aws" {
  mock_data "aws_caller_identity" {
    defaults = {
      account_id = "650251690024"
      arn        = "arn:aws:sts::650251690024:assumed-role/github-oidc/terraform-test-plan"
    }
  }
  mock_data "aws_route53_zone" {
    defaults = { name = "test.acq-sim.cloudio.click" }
  }
  mock_data "aws_iam_policy_document" {
    defaults = { json = "{}" }
  }
}
mock_provider "random" {}

# Read the same SSM interface as Application, not a module in Foundation.
override_data {
  target = data.aws_ssm_parameter.contract
  values = {
    value = <<-JSON
      {
        "version": 1,
        "digest": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        "region": "us-east-2",
        "account": "650251690024",
        "zone": "Z04859459S1V8RXNLR90",
        "issuer": "https://auth.test.acq-sim.cloudio.click/realms/acq-test",
        "bucket": "acq-sim-test-console-650251690024-us-east-2",
        "certificate": "arn:aws:acm:us-east-2:650251690024:certificate/11111111-1111-4111-b111-111111111111",
        "viewer": "arn:aws:acm:us-east-1:650251690024:certificate/22222222-2222-4222-b222-222222222222",
        "guardrail": "arn:aws:iam::650251690024:policy/acq-sim-test-runtime-guardrail",
        "task": "arn:aws:ecs:us-east-2:650251690024:task-definition/acq-sim-test-keycloak:1",
        "ready": "ok",
        "distribution": "MOCK",
        "data": {
          "table_names": {
            "journal": "acq-sim-test-journal",
            "events": "acq-sim-test-events",
            "registry": "acq-sim-test-registry",
            "issuer_truth": "acq-sim-test-issuer-truth",
            "assertion_replay": "acq-sim-test-assertion-replay",
            "connections": "acq-sim-test-connections"
          },
          "table_arns": {
            "journal": "arn:aws:dynamodb:us-east-2:650251690024:table/acq-sim-test-journal",
            "events": "arn:aws:dynamodb:us-east-2:650251690024:table/acq-sim-test-events",
            "registry": "arn:aws:dynamodb:us-east-2:650251690024:table/acq-sim-test-registry",
            "issuer_truth": "arn:aws:dynamodb:us-east-2:650251690024:table/acq-sim-test-issuer-truth",
            "assertion_replay": "arn:aws:dynamodb:us-east-2:650251690024:table/acq-sim-test-assertion-replay",
            "connections": "arn:aws:dynamodb:us-east-2:650251690024:table/acq-sim-test-connections"
          },
          "event_stream_arn": "arn:aws:dynamodb:us-east-2:650251690024:table/acq-sim-test-events/stream/fixture"
        }
      }
    JSON
  }
}

override_data {
  target = data.aws_ssm_parameter.origin
  values = { value = "xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx" }
}

variables {
  environment       = "test"
  aws_account_id    = "650251690024"
  aws_role_arn      = "arn:aws:iam::650251690024:role/github-oidc"
  aws_region        = "us-east-2"
  base_domain       = "test.acq-sim.cloudio.click"
  dns_zone_id       = "Z04859459S1V8RXNLR90"
  foundation_sha256 = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
  state_bucket_arn  = "arn:aws:s3:::acq-sim-tfstate-650251690024-us-east-1-an"
  state_key         = "env/test/terraform.tfstate-application"
}

run "direct_bundle" {
  command = plan

  assert {
    condition = !aws_kms_key.issuer.enable_key_rotation && [
      for s in jsondecode(aws_kms_key.issuer.policy).Statement : s.Principal.AWS
      if s.Effect == "Allow" && s.Action == "kms:GetKeyRotationStatus" && s.Resource == "*"
      ] == [var.aws_role_arn] && [
      for s in jsondecode(aws_kms_key.issuer.policy).Statement : s.Principal.AWS
      if s.Effect == "Allow" && contains(flatten([s.Action]), "kms:Sign")
    ] == ["arn:aws:iam::${var.aws_account_id}:role/acq-sim-test-issuer"]
    error_message = "Only the delivery role should read rotation status; signing remains issuer-only."
  }

  assert {
    condition = [for s in jsondecode(aws_kms_key.issuer.policy).Statement : s
      if contains(flatten([s.Action]), "kms:ScheduleKeyDeletion")
      ] == [{
        Sid       = "DeliveryScheduleIssuerDeletion"
        Effect    = "Allow"
        Principal = { AWS = var.aws_role_arn }
        Action    = "kms:ScheduleKeyDeletion"
        Resource  = "*"
    }]
    error_message = "Scheduling deletion must be delegated only to the pinned TEST writer on this key."
  }

  assert {
    condition = local.verified_zip && length(aws_lambda_function.backend) == 4 && alltrue([
      for fn in aws_lambda_function.backend :
      fn.filename == "${var.delivery_dir}/bundle/lambda/lambda.zip" &&
      fn.code_sha256 == local.manifest.sha256_b64
    ])
    error_message = "Terraform must consume the unchanged Lambda ZIP from the verified bundle."
  }
}
