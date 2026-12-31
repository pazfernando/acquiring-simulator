# Only during the lifetime of a fresh TEST database. No secret values in
# Terraform state, plan, task definitions, the realm file or the SSM contract.
locals {
  test_login = var.realm_name == "acq-test" && var.name_prefix == "acq-sim-test"
  passwords = local.test_login ? {
    admin   = "KC_BOOTSTRAP_ADMIN_PASSWORD"
    console = "ACQ_DEMO_PASSWORD"
  } : {}
}

ephemeral "random_password" "login" {
  for_each    = local.passwords
  length      = 40
  special     = false
  min_upper   = 4
  min_lower   = 4
  min_numeric = 4
}

resource "aws_ssm_parameter" "login" {
  for_each         = local.passwords
  name             = "/acq-sim/test/keycloak/${each.key}"
  type             = "SecureString"
  value_wo         = ephemeral.random_password.login[each.key].result
  value_wo_version = 1
}
