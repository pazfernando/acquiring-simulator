output "issuer_url" {
  value = local.issuer_url
}

output "console_distribution_id" {
  value = module.console.distribution_id
}

output "console_bucket_name" {
  value = module.console.console_bucket_name
}

output "deploy_role_arn" {
  description = "Value for the GitHub environment variable AWS_ROLE_ARN."
  value       = module.identity.deploy_role_arn
}

output "table_names" {
  value = module.data.table_names
}

output "keycloak_alb_dns_name" {
  value = module.keycloak.alb_dns_name
}

output "keycloak_service_name" {
  value = module.keycloak.service_name
}

output "alarm_names" {
  value = module.observability.alarm_names
}
