data "aws_route53_zone" "public" {
  zone_id      = var.dns_zone_id
  private_zone = false

  lifecycle {
    precondition {
      condition     = can(regex("^Z[A-Z0-9]{1,32}$", var.dns_zone_id))
      error_message = "A hosted zone ID is required for a scoped lookup."
    }
    postcondition {
      condition = (
        self.zone_id == var.dns_zone_id && self.private_zone == false &&
        lower(trimsuffix(self.name, ".")) == var.base_domain &&
        var.base_domain == "${var.environment}.acq-sim.cloudio.click"
      )
      error_message = "The selected ID must identify the public hosted zone for the selected environment's base domain."
    }
  }
}

locals {
  # Fixed, documented CloudFront alias hosted-zone id.
  cloudfront_hosted_zone_id = "Z2FDTNDATAQYW2"
}

resource "aws_route53_record" "console_a" {
  zone_id = data.aws_route53_zone.public.zone_id
  name    = local.hosts.console
  type    = "A"

  alias {
    name                   = module.console.distribution_domain_name
    zone_id                = local.cloudfront_hosted_zone_id
    evaluate_target_health = false
  }
}

resource "aws_route53_record" "console_aaaa" {
  zone_id = data.aws_route53_zone.public.zone_id
  name    = local.hosts.console
  type    = "AAAA"

  alias {
    name                   = module.console.distribution_domain_name
    zone_id                = local.cloudfront_hosted_zone_id
    evaluate_target_health = false
  }
}

resource "aws_route53_record" "auth_a" {
  zone_id = data.aws_route53_zone.public.zone_id
  name    = local.hosts.auth
  type    = "A"

  alias {
    name                   = module.keycloak.alb_dns_name
    zone_id                = module.keycloak.alb_zone_id
    evaluate_target_health = true
  }
}
