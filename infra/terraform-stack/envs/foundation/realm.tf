# Keycloak resolves the placeholder at import, not Terraform or the init container.
locals {
  console_origin = "https://${local.hosts.console}"
  demo_grants = {
    "console.demo" = local.console_audience
    "ws.observe"   = local.ws_audience
  }

  realm_json = var.environment == "test" ? jsonencode({
    realm                     = local.realm_name
    enabled                   = true
    sslRequired               = "external"
    registrationAllowed       = false
    resetPasswordAllowed      = false
    accessTokenLifespan       = 300
    defaultSignatureAlgorithm = "RS256"
    users = [{
      id        = local.demo_subject
      username  = local.demo_subject
      enabled   = true
      firstName = "Demo"
      lastName  = "Console"
      email     = "console-demo@example.invalid"
      credentials = [{
        type      = "password"
        temporary = false
        value     = "$${ACQ_DEMO_PASSWORD}"
      }]
    }]
    clients = [{
      clientId                  = "console-demo"
      enabled                   = true
      protocol                  = "openid-connect"
      publicClient              = true
      fullScopeAllowed          = false
      standardFlowEnabled       = true
      implicitFlowEnabled       = false
      directAccessGrantsEnabled = false
      serviceAccountsEnabled    = false
      redirectUris              = ["${local.console_origin}/auth/callback"]
      webOrigins                = [local.console_origin]
      defaultClientScopes       = []
      optionalClientScopes      = keys(local.demo_grants)
      attributes = {
        "pkce.code.challenge.method" = "S256"
        "use.refresh.tokens"         = "false"
        # Keep iss and state; the browser rejects extra callback parameters.
        "exclude.session.state.from.auth.response" = "true"
      }
    }]
    clientScopes = [for scope, audience in local.demo_grants : {
      name       = scope
      protocol   = "openid-connect"
      attributes = { "include.in.token.scope" = "true" }
      protocolMappers = [
        {
          name           = "sub"
          protocol       = "openid-connect"
          protocolMapper = "oidc-sub-mapper"
          config         = { "access.token.claim" = "true" }
        },
        {
          name           = scope
          protocol       = "openid-connect"
          protocolMapper = "oidc-audience-mapper"
          config = {
            "included.custom.audience" = audience
            "access.token.claim"       = "true"
            "id.token.claim"           = "false"
          }
        }
      ]
    }]
    }) : jsonencode({
    realm       = local.realm_name
    enabled     = false
    sslRequired = "external"
  })
}
