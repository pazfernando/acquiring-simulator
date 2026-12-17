"""Public TEST enrollment projection. No admin credentials or private key material."""
import base64
from terraform_test_plan import FQDN, IDENTITY, matches
from verify_test_release import require

CONTEXT = dict(acquirerRef="ACQ-SIM-001", merchantRef="MERCH-SIM-001", terminalRef="TERM-SIM-001")
HOPS = {"console": ("console.dispatch", "acl_audience"), "acl": ("sim.iso87a.authorize", "simulator_audience")}
# Assigned local user primary keys for a fresh acq-test import, not client UUIDs.
SERVICE_SUBJECTS = {"console": "e8b294a4-10e7-4f01-a181-e9dba58fdc13",
                    "acl": "f0f28991-039f-411d-8764-ce016c97a3bb"}


def enrollment(domain, keys):
    """Public inputs to the native realm import."""
    require(matches(FQDN, domain) and keys.keys() == HOPS.keys(), "invalid TEST registration scope")
    origin = "https://console." + domain
    presenter = dict(client="console-demo", public=True, pkce="S256",
                     redirect=origin + "/auth/callback", origin=origin,
                     grants={"console.demo": IDENTITY["console_audience"], "ws.observe": IDENTITY["ws_audience"]})
    services = {}
    for name, (scope, audience) in HOPS.items():
        key = keys[name]
        require(key.keys() == {"kid", "kty", "alg", "n", "e"} and key["kty"] == "RSA"
                and key["alg"] == "RS256" and key["e"] == "AQAB"
                and matches("[A-Za-z0-9_-]{342,683}", key["n"])
                and matches("[A-Za-z0-9_.-]{1,128}", key["kid"]), "invalid public assertion key")
        services["svc-" + name] = dict(authentication="private_key_jwt", grant="client_credentials",
                                        scope=scope, audience=IDENTITY[audience], publicKey=key.copy())
    require(keys["console"]["n"] != keys["acl"]["n"], "shared TEST assertion key")
    return dict(realm="acq-test", issuer="https://auth." + domain + "/realms/acq-test",
                presenters=[IDENTITY["demo_subject"]], browser=presenter, services=services)


def public_registration(domain, refs, public):
    """Reconstruct only the fixed realm template, never trust a supplied import document."""
    require(public.keys() == HOPS.keys(), "unexpected public client inventory")
    keys = {}
    for name, encoded in public.items():
        der = base64.b64decode(encoded, validate=True)
        require(len(der) == 422 and der[:33] == bytes.fromhex(
            "308201a2300d06092a864886f70d01010105000382018f003082018a0282018100")
            and der[33] >= 128 and der.endswith(bytes.fromhex("0203010001"))
            and base64.b64encode(der).decode() == encoded, "unexpected registration key")
        keys[name] = dict(kid=refs[name]["assertion_key_id"], kty="RSA", alg="RS256",
                          n=base64.urlsafe_b64encode(der[33:-5]).decode(), e="AQAB")
    return realm_document(enrollment(domain, keys), public)


def realm_document(expected, public):
    browser = expected["browser"]
    grants = browser["grants"].copy()
    common = dict(enabled=True, protocol="openid-connect", fullScopeAllowed=False,
                  implicitFlowEnabled=False, directAccessGrantsEnabled=False, defaultClientScopes=[])
    clients = [dict(**common, clientId=browser["client"], publicClient=True, standardFlowEnabled=True,
                    serviceAccountsEnabled=False, redirectUris=[browser["redirect"]], webOrigins=[browser["origin"]],
                    attributes={"pkce.code.challenge.method": "S256", "use.refresh.tokens": "false"},
                    optionalClientScopes=list(grants))]
    presenter = IDENTITY["demo_subject"]
    users = [dict(id=presenter, username=presenter, enabled=True)]
    for name in HOPS:
        client = "svc-" + name
        users.append(dict(id=SERVICE_SUBJECTS[name], username="service-account-" + client,
                          enabled=True, serviceAccountClientId=client))
        hop = expected["services"][client]
        grants[hop["scope"]] = hop["audience"]
        clients.append(dict(**common, clientId=client, publicClient=False, standardFlowEnabled=False,
                            serviceAccountsEnabled=True, clientAuthenticatorType="client-jwt",
                            redirectUris=[], webOrigins=[], optionalClientScopes=[hop["scope"]],
                            attributes={"use.jwks.url": "false", "jwt.credential.public.key": public[name],
                                        "jwt.credential.kid": hop["publicKey"]["kid"],
                                        "token.endpoint.auth.signing.alg": "RS256"}))
    scopes = [dict(name=name, protocol="openid-connect", attributes={"include.in.token.scope": "true"},
                   protocolMappers=[dict(name="sub", protocol="openid-connect", protocolMapper="oidc-sub-mapper",
                                         config={"access.token.claim": "true"}),
                                    dict(name=name, protocol="openid-connect", protocolMapper="oidc-audience-mapper",
                                         config={"included.custom.audience": audience, "access.token.claim": "true",
                                                 "id.token.claim": "false"})]) for name, audience in grants.items()]
    return dict(realm="acq-test", enabled=True, sslRequired="external", registrationAllowed=False,
                resetPasswordAllowed=False, accessTokenLifespan=300, defaultSignatureAlgorithm="RS256",
                users=users, clients=clients, clientScopes=scopes)
