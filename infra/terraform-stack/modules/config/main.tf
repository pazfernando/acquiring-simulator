locals {
  console_config = {
    issuer                = var.issuer_url
    clientId              = var.console_client_id
    redirectUri           = "https://${var.console_fqdn}/auth/callback"
    apiBaseUrl            = "/api"
    apiAudience           = var.console_audience
    wsUrl                 = "wss://${var.ws_fqdn}"
    wsSubprotocol         = var.ws_subprotocol
    accessTokenTtlSeconds = 900
  }
}

resource "aws_s3_object" "config" {
  bucket       = var.console_bucket_name
  key          = "config.json"
  content_type = "application/json"

  cache_control = var.test_oidc == null ? null : "no-store"

  content = var.test_oidc == null ? jsonencode(local.console_config) : jsonencode(merge(local.console_config, {
    mode       = "oidc"
    audience   = var.console_audience
    wsAudience = var.test_oidc.ws_audience
    pkce       = true
    history    = { mode = "http-only", serverReadImplemented = true }
    }, var.environment == "test" ? {
    demoSubject = var.test_oidc.subject
    scope       = "console.demo"
    } : {}, var.test_oidc.live_context == null ? null : {
    environment          = var.environment
    liveTraceImplemented = true
    demoContext          = var.test_oidc.live_context
  }))

  tags = var.tags
}


output "console_bucket_name" { value = var.console_bucket_name }
