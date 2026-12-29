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

resource "aws_route53_record" "ws_a" {
  zone_id = data.aws_route53_zone.public.zone_id
  name    = local.hosts.ws
  type    = "A"

  alias {
    name                   = module.ws.target_domain_name
    zone_id                = module.ws.hosted_zone_id
    evaluate_target_health = false
  }
}

resource "aws_route53_record" "api_a" {
  zone_id = data.aws_route53_zone.public.zone_id
  name    = local.hosts.api
  type    = "A"

  alias {
    name                   = module.api.regional_domain_name
    zone_id                = module.api.regional_zone_id
    evaluate_target_health = false
  }
}

resource "aws_route53_record" "acl_a" {
  zone_id = data.aws_route53_zone.public.zone_id
  name    = local.hosts.acl
  type    = "A"

  alias {
    name                   = module.mtls_acl.regional_domain_name
    zone_id                = module.mtls_acl.regional_zone_id
    evaluate_target_health = false
  }
}

resource "aws_route53_record" "processor_a" {
  zone_id = data.aws_route53_zone.public.zone_id
  name    = local.hosts.processor
  type    = "A"

  alias {
    name                   = module.mtls_processor.regional_domain_name
    zone_id                = module.mtls_processor.regional_zone_id
    evaluate_target_health = false
  }
}
