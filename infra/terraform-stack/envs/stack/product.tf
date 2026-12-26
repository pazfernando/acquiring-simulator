output "acl_api_id" { value = module.mtls_acl.api_id }
output "processor_api_id" { value = module.mtls_processor.api_id }
output "acl_role_arn" { value = module.mtls_acl.backend_role }
output "processor_role_arn" { value = module.mtls_processor.backend_role }
output "version_read_arn" { value = "${module.mtls_acl.execution_arn}/v1/GET/version" }
