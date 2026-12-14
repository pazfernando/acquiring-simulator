# Private, unsaved test preview. Keep addresses identical to the stack.
variable "aws_account_id" { type = string }
variable "environment" { default = "test" }
variable "aws_region" { type = string }
variable "availability_zones" { type = list(string) }
variable "connections_ttl_attribute" { type = string }
variable "dns_zone_id" { type = string }

locals {
  name_prefix = "acq-sim-test"
  common_tags = {
    app          = "acquiring-simulator"
    environment  = "test"
    "managed-by" = "terraform"
  }
}

module "network" {
  source                  = "../../modules/network"
  name_prefix             = local.name_prefix
  availability_zones      = var.availability_zones
  create_nat_gateways     = false
  flow_log_retention_days = 7
  tags                    = local.common_tags
}

module "data" {
  source                    = "../../modules/data"
  name_prefix               = local.name_prefix
  connections_ttl_attribute = var.connections_ttl_attribute
  enable_event_stream       = false
  tags                      = local.common_tags
}
