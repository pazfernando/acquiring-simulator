# STS omits IAM paths. Match the selected account, role name and plan session.
data "aws_caller_identity" "delivery" {
  lifecycle {
    precondition {
      condition     = filesha256(local.supply_path) == "6d0f6247a6a6f88d0a1631773ea7019dd20c6677b380afdb38b73388bf4197ae"
      error_message = "Unreviewed Keycloak or LIVE supply pins."
    }
    postcondition {
      condition     = self.account_id == var.aws_account_id && self.arn == local.plan_caller_arn
      error_message = "Wrong Terraform caller for this environment."
    }
  }
}

locals {
  assumed_role    = "arn:aws:sts::${var.aws_account_id}:assumed-role/${basename(var.aws_role_arn)}"
  plan_caller_arn = "${local.assumed_role}/terraform-${var.environment}-plan"

}
