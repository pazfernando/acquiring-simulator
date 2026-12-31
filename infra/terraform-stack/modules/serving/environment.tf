locals {
  base    = { ENVIRONMENT = "test" }
  backend = merge(local.base, { TEST_ACCOUNT = local.account })
  oidc    = merge(local.base, { OIDC_ISSUER_URL = local.contract.issuer, DEMO_SUBJECT = "acq-test-console-demo" })
  web     = merge(local.oidc, { WS_API_AUDIENCE = "acq-test-observation", OAUTH_AUDIENCE_CONSOLE = "acq-test-console" })
  tables  = { REGISTRY_TABLE = "acq-sim-test-registry", JOURNAL_TABLE = "acq-sim-test-journal", EVENT_TABLE = "acq-sim-test-events" }
  rest = { for n, id in local.methods : n => merge(local.backend, local.tables, local.oidc, {
    CONSOLE_SUBJECT  = "${local.role}console-api", ACL_SUBJECT = "${local.role}acl", BOUNDARY = "${local.prefix}${n}",
    BOOT_INSTANCE_ID = "${local.prefix}${n}", SERVICE_DOMAIN = "${n}.${local.domain}", SERVICE_API_ID = id
  }) }
  environment = {
    acl = merge(local.rest.acl, {
      TEST_ACL_FQDN = "processor.${local.domain}", ENABLE_LIVE_TRACE = "true"
    })
    processor = merge(local.rest.processor, { MASTERCARD_FUNCTION = "${local.lambda}network:test", ISSUER_KEY_ARN = local.issuer.arn })
    issuer    = merge(local.backend, { ISSUER_TRUTH_TABLE = "acq-sim-test-issuer-truth", ISSUER_KEY_ARN = local.issuer.arn })
    network   = merge(local.backend, { ISSUER_FUNCTION = "${local.lambda}issuer:test" })
    ws-notifier = merge(local.oidc, {
      CONNECTIONS_TABLE         = "acq-sim-test-connections", WS_MANAGEMENT_ENDPOINT = "https://ws.${local.domain}"
      CONNECTIONS_TTL_ATTRIBUTE = "expiresAt", SUBPROTOCOL_NAME = "bearer", EVENT_TABLE = local.tables.EVENT_TABLE
      EVENT_STREAM_ARN          = local.contract.data.event_stream_arn
    })
    ws-authorizer = merge(local.web, { ALLOWED_ORIGIN = "https://console.${local.domain}", SUBPROTOCOL_NAME = "bearer" })
    console-api = merge(local.web, local.tables, {
      VERSION_READER     = "arn:aws:sts::${local.account}:assumed-role/${basename(var.aws_role_arn)}/terraform-test-plan"
      VERSION_API_ID     = local.methods.acl
      TEST_ACL_FQDN      = "acl.${local.domain}", REGISTRY_CACHE_TTL_SECONDS = "30", HISTORY_TTL_DAYS = "7", TEST_ACL_ENABLED = "true"
      EDGE_ORIGIN_VERIFY = jsondecode(file("${local.d}/origin.json")).Parameter.Value
    })
  }
}
