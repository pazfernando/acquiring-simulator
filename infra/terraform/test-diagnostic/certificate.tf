variable "base_domain" { type = string }
variable "existing_certificate" { type = string }

resource "aws_acm_certificate" "test" {
  count             = var.existing_certificate == null ? 1 : 0
  domain_name       = "*.${var.base_domain}"
  validation_method = "DNS"
  lifecycle { prevent_destroy = true }
}

resource "aws_route53_record" "validation" {
  count           = length(aws_acm_certificate.test)
  zone_id         = var.dns_zone_id
  name            = one(aws_acm_certificate.test[0].domain_validation_options).resource_record_name
  type            = "CNAME"
  records         = [one(aws_acm_certificate.test[0].domain_validation_options).resource_record_value]
  ttl             = 60
  allow_overwrite = false
}

resource "aws_acm_certificate_validation" "test" {
  count                   = length(aws_acm_certificate.test)
  certificate_arn         = aws_acm_certificate.test[0].arn
  validation_record_fqdns = [aws_route53_record.validation[0].fqdn]
}

locals {
  test_certificate_arn = var.existing_certificate != null ? var.existing_certificate : aws_acm_certificate_validation.test[0].certificate_arn
}

output "test_certificate_arn" {
  value = local.test_certificate_arn
}
