variable "base_domain" { type = string }

data "aws_ssm_parameter" "contract" {
  name            = "/acq-sim/test/foundation/v1"
  with_decryption = false
  lifecycle {
    postcondition {
      condition = try(alltrue([
        jsondecode(self.value).version == 1,
        jsondecode(self.value).digest == var.foundation_sha256,
        jsondecode(self.value).account == var.aws_account_id,
        jsondecode(self.value).region == var.aws_region,
        jsondecode(self.value).zone == var.dns_zone_id,
        jsondecode(self.value).issuer == local.issuer_url,
        jsondecode(self.value).bucket == local.console_bucket_name,
        length(jsondecode(self.value).ready) > 0
      ]), false)
      error_message = "Missing or incompatible TEST Foundation. Provision the reviewed Foundation first."
    }
  }
}

data "aws_ssm_parameter" "origin" {
  name            = "/acq-sim/test/foundation/origin"
  with_decryption = true
}

locals {
  foundation           = jsondecode(nonsensitive(data.aws_ssm_parameter.contract.value))
  test_certificate_arn = local.foundation.certificate
}
output "test_certificate_arn" { value = local.test_certificate_arn }
output "viewer_certificate_arn" { value = local.foundation.viewer }
