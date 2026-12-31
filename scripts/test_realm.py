"""Public TEST identity projection. No admin credentials or private key material."""
from terraform_test_plan import FQDN, IDENTITY, matches
from verify_test_release import require

CONTEXT = dict(acquirerRef="ACQ-SIM-001", merchantRef="MERCH-SIM-001", terminalRef="TERM-SIM-001")
HOPS = {"console": "console.dispatch", "acl": "sim.iso87a.authorize"}


def subjects(account):
    require(matches("[0-9]{12}", account), "invalid TEST account")
    return {key: f"arn:aws:iam::{account}:role/acq-sim-test-{name}"
            for key, name in (("console", "console-api"), ("acl", "acl"))}


def realm_document(domain):
    require(matches(FQDN, domain), "invalid TEST realm domain")
    origin = "https://console." + domain
    presenter = dict(client="console-demo", public=True, pkce="S256",
                     redirect=origin + "/auth/callback", origin=origin,
                     grants={"console.demo": IDENTITY["console_audience"], "ws.observe": IDENTITY["ws_audience"]})
    browser = presenter
    grants = browser["grants"].copy()
    common = dict(enabled=True, protocol="openid-connect", fullScopeAllowed=False,
                  implicitFlowEnabled=False, directAccessGrantsEnabled=False, defaultClientScopes=[])
    clients = [dict(**common, clientId=browser["client"], publicClient=True, standardFlowEnabled=True,
                    serviceAccountsEnabled=False, redirectUris=[browser["redirect"]], webOrigins=[browser["origin"]],
                    attributes={"pkce.code.challenge.method": "S256", "use.refresh.tokens": "false",
                                "exclude.session.state.from.auth.response": "true"},
                    optionalClientScopes=list(grants))]
    presenter = IDENTITY["demo_subject"]
    users = [dict(id=presenter, username=presenter, enabled=True, firstName="Demo",
                  lastName="Console", email="console-demo@example.invalid",
                  credentials=[dict(type="password", temporary=False, value="${ACQ_DEMO_PASSWORD}")])]
    scopes = [dict(name=name, protocol="openid-connect", attributes={"include.in.token.scope": "true"},
                   protocolMappers=[dict(name="sub", protocol="openid-connect", protocolMapper="oidc-sub-mapper",
                                         config={"access.token.claim": "true"}),
                                    dict(name=name, protocol="openid-connect", protocolMapper="oidc-audience-mapper",
                                         config={"included.custom.audience": audience, "access.token.claim": "true",
                                                 "id.token.claim": "false"})]) for name, audience in grants.items()]
    return dict(realm="acq-test", enabled=True, sslRequired="external", registrationAllowed=False,
                resetPasswordAllowed=False, accessTokenLifespan=300, defaultSignatureAlgorithm="RS256",
                users=users, clients=clients, clientScopes=scopes)
