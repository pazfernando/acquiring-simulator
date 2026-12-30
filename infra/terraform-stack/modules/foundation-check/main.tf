terraform {
  required_version = "= 1.17.2"
}
variable "receipts" { type = string }
variable "aws_account_id" { type = string }
variable "aws_region" { type = string }
variable "base_domain" { type = string }
variable "dns_zone_id" { type = string }
variable "foundation_sha256" { type = string }
variable "phase" { type = string }

locals {
  d = var.receipts
  data = { for name in ["contract", "origin", "service", "tasks", "task", "cf", "regional", "viewer", "version", "blocks", "encryption", "gateway"] :
  name => try(jsondecode(file("${local.d}/${name}.json")), null) }
  c          = jsondecode(local.data.contract.Parameter.Value)
  domain     = var.base_domain
  account    = var.aws_account_id
  region     = var.aws_region
  prefix     = "acq-sim-test-"
  arn        = "arn:aws:ecs:${local.region}:${local.account}"
  cluster    = "${local.prefix}keycloak"
  service    = try(one(local.data.service.services), null)
  task       = try(one(local.data.task.tasks), null)
  task_id    = try(one(local.data.tasks.taskArns), "")
  deployment = try(one(local.service.deployments), null)
  containers = try({ for c in local.task.containers : c.name => c }, {})
  image      = jsondecode(file("${path.module}/../../../terraform/test-diagnostic/supply.json")).keycloak.linux_amd64
  tables     = { for k in ["journal", "events", "issuer_truth", "registry", "connections", "assertion_replay"] : k => "${local.prefix}${replace(k, "_", "-")}" }
  live       = { for k, v in local.tables : k => try(jsondecode(file("${local.d}/table-${k}")).Table, null) }
}
output "fields" {
  value = "certificate=${local.c.certificate}\nviewer=${local.c.viewer}\ndistribution=${local.c.distribution}\ntask=${local.task_id}\n"
  precondition {
    condition = try(local.data.contract.Parameter.Type == "String" && local.c.version == 1 &&
      local.c.digest == var.foundation_sha256 && local.c.account == local.account && local.c.zone == var.dns_zone_id &&
      local.c.region == local.region && local.c.issuer == "https://auth.${local.domain}/realms/acq-test" &&
      local.c.bucket == "${local.prefix}console-${local.account}-${local.region}" &&
      local.c.guardrail == "arn:aws:iam::${local.account}:policy/${local.prefix}runtime-guardrail" &&
      can(regex("^[A-Z0-9]+$", local.c.distribution)) && length(local.c.ready) > 0 &&
      can(regex("^${local.arn}:task-definition/${local.cluster}:[1-9][0-9]*$", local.c.task)) &&
      can(regex("^${local.arn}:task/${local.cluster}/[A-Za-z0-9-]+$", local.task_id)) &&
      !can(local.data.tasks.nextToken) &&
      can(regex("^arn:aws:acm:us-east-2:${local.account}:certificate/[a-f0-9-]+$", local.c.certificate)) &&
      can(regex("^arn:aws:acm:us-east-1:${local.account}:certificate/[a-f0-9-]+$", local.c.viewer)) &&
      local.c.data.table_names == local.tables &&
      local.c.data.table_arns == { for k, v in local.tables : k => "arn:aws:dynamodb:${local.region}:${local.account}:table/${v}" } &&
      local.data.origin.Parameter.Type == "SecureString" && can(regex("^[A-Za-z0-9]{48}$", local.data.origin.Parameter.Value)) &&
    can(regex("^arn:aws:iam::${local.account}:role/[A-Za-z0-9+=,.@_/-]+$", local.data.gateway.cloudwatchRoleArn)), false)
    error_message = "Wrong Foundation, logging role, service, distribution, certificate or origin."
  }
  precondition {
    condition = var.phase == "read" || try(
      alltrue([for n in ["contract", "origin"] : jsondecode(file("${local.d}/${n}.baseline")).Parameter.Value == local.data[n].Parameter.Value]) &&
      alltrue([for k in ["regional", "viewer"] : local.data[k].Certificate.Status == "ISSUED" &&
        local.data[k].Certificate.CertificateArn == (k == "viewer" ? local.c.viewer : local.c.certificate) &&
      local.data[k].Certificate.DomainName == "*.${local.domain}" && contains(["RSA_2048", "RSA-2048", "EC_prime256v1"], local.data[k].Certificate.KeyAlgorithm)]) &&
      alltrue([for k, v in local.live : v.TableStatus == "ACTIVE" && v.TableName == local.tables[k]]) &&
      local.live.events.StreamSpecification.StreamEnabled && local.live.events.LatestStreamArn == local.c.data.event_stream_arn &&
      startswith(local.live.events.LatestStreamArn, "${local.c.data.table_arns.events}/stream/") &&
      local.data.version.Status == "Enabled" &&
      alltrue([for k in ["BlockPublicAcls", "IgnorePublicAcls", "BlockPublicPolicy", "RestrictPublicBuckets"] : local.data.blocks.PublicAccessBlockConfiguration[k] == true]) &&
      one(local.data.encryption.ServerSideEncryptionConfiguration.Rules).ApplyServerSideEncryptionByDefault.SSEAlgorithm == "AES256" &&
      local.data.cf.Distribution.Status == "Deployed" && local.data.cf.Distribution.DistributionConfig.Enabled &&
    local.data.cf.Distribution.DistributionConfig.Aliases.Items == ["console.${local.domain}"], false)
    error_message = "Changed contract or unavailable Foundation dependencies."
  }
  precondition {
    condition = var.phase == "read" || try(
      length(concat([], local.data.service.failures)) == 0 && length(concat([], local.data.task.failures)) == 0 &&
      local.service.clusterArn == "${local.arn}:cluster/${local.cluster}" && local.service.serviceName == local.cluster &&
      local.service.status == "ACTIVE" && local.service.runningCount == 1 && local.service.desiredCount == 1 && local.service.pendingCount == 0 &&
      local.service.taskDefinition == local.c.task && local.deployment.status == "PRIMARY" && local.deployment.rolloutState == "COMPLETED" &&
      local.deployment.taskDefinition == local.c.task && local.deployment.runningCount == 1 &&
      local.task.taskArn == local.task_id && local.task.clusterArn == local.service.clusterArn && local.task.group == "service:${local.cluster}" &&
      local.task.taskDefinitionArn == local.c.task && local.task.lastStatus == "RUNNING" && local.task.desiredStatus == "RUNNING" &&
      keys(local.containers) == ["keycloak", "realm-import"] && local.containers.keycloak.lastStatus == "RUNNING" &&
      local.containers.realm-import.lastStatus == "STOPPED" && local.containers.realm-import.exitCode == 0 &&
    alltrue([for c in local.containers : c.image == "quay.io/keycloak/keycloak@${local.image}" && c.imageDigest == local.image]), false)
    error_message = "Realm initialization or pinned Keycloak service not verified."
  }
}
