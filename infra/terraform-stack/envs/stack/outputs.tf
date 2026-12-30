output "console_url" {
  description = "Public console URL (after DNS propagation)."
  value       = "https://${local.hosts.console}"
}

output "issuer_url" {
  value = local.issuer_url
}

output "ws_url" {
  value = "wss://${local.hosts.ws}"
}

output "acl_api_url" {
  value = "https://${local.hosts.acl}"
}

output "processor_api_url" {
  value = "https://${local.hosts.processor}"
}

output "console_api_origin" {
  description = "Dedicated regional custom domain used as the CloudFront /api/* origin. The default execute-api endpoint is disabled (N-02)."
  value       = module.api.origin_domain_name
}

output "console_api_endpoint_disabled" {
  description = "Confirms the console HTTP API default execute-api endpoint is disabled; it must never be used as an origin."
  value       = module.api.api_endpoint_disabled
}

output "console_distribution_id" {
  value = local.foundation.distribution
}

output "console_bucket_name" {
  value = module.console.console_bucket_name
}

output "table_names" {
  value = local.foundation.data.table_names
}

output "alarm_names" {
  value = module.observability.alarm_names
}
