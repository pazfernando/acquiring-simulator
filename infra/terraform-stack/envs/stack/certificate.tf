variable "base_domain" { type = string }

# Keep the existing [0] addresses even when ACM's response is unknown.
resource "aws_acm_certificate" "test" {
  count             = 1
  domain_name       = "*.${var.base_domain}"
  validation_method = "DNS"
  lifecycle {
    create_before_destroy = true
    prevent_destroy       = true
  }
}

resource "aws_acm_certificate" "viewer" {
  provider          = aws.us_east_1
  count             = 1
  domain_name       = "*.${var.base_domain}"
  validation_method = "DNS"
  lifecycle {
    create_before_destroy = true
    prevent_destroy       = true
  }
}

locals {
  # ACM uses the same wildcard challenge across regions in one account.
  options = [
    one(aws_acm_certificate.test[0].domain_validation_options),
    one(aws_acm_certificate.viewer[0].domain_validation_options)
  ]
  challenges = [for option in local.options : {
    domain = try(option.domain_name, null)
    type   = try(option.resource_record_type, null)
    name   = try(lower(trimsuffix(option.resource_record_name, ".")), null)
    value  = try(trimsuffix(option.resource_record_value, "."), null)
  }]
  challenge = local.challenges[0]
}

resource "aws_route53_record" "validation" {
  count           = 1
  zone_id         = data.aws_route53_zone.public.zone_id
  name            = local.challenge.name
  type            = "CNAME"
  records         = [local.challenge.value]
  ttl             = 60
  allow_overwrite = false

  lifecycle {
    prevent_destroy = true
    precondition {
      condition = (
        local.challenge == local.challenges[1] &&
        local.challenge.domain == "*.${var.base_domain}" &&
        local.challenge.type == "CNAME" &&
        try(length(local.challenge.name) <= 253, false) &&
        can(regex("^_[a-f0-9]{32}\\.", local.challenge.name)) &&
        try(substr(local.challenge.name, 34, -1), null) == var.base_domain &&
        try(length(local.challenge.value) <= 253, false) &&
        can(regex("^_[a-f0-9]{32}(\\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)*\\.acm-validations\\.aws$", local.challenge.value))
      )
      error_message = "Both regional certificates must supply the same complete ACM wildcard CNAME for the selected domain."
    }
  }
}

resource "aws_acm_certificate_validation" "test" {
  count                   = 1
  certificate_arn         = aws_acm_certificate.test[0].arn
  validation_record_fqdns = [aws_route53_record.validation[0].fqdn]
}

resource "aws_acm_certificate_validation" "viewer" {
  provider                = aws.us_east_1
  count                   = 1
  certificate_arn         = aws_acm_certificate.viewer[0].arn
  validation_record_fqdns = [aws_route53_record.validation[0].fqdn]
}

locals {
  test_certificate_arn   = aws_acm_certificate_validation.test[0].certificate_arn
  viewer_certificate_arn = aws_acm_certificate_validation.viewer[0].certificate_arn
}

output "test_certificate_arn" {
  value = local.test_certificate_arn
}

output "viewer_certificate_arn" {
  value = local.viewer_certificate_arn
}
