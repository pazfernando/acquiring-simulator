"""Read-only serving checks. Never obtain presenter or payment credentials."""
from base64 import b64encode
from hashlib import sha256
import hmac
import os
from datetime import datetime, timezone
from http.client import HTTPSConnection, HTTPException
from time import time

from cutover_test_release import RunnerSmokeEvidence, SMOKE_CHECKS, check_staged_payloads
from stage_test_release import aws
from terraform_test_plan import FQDN, IDENTITY, matches
from verify_test_release import ReleaseRefused, parse, require
from test_realm import CONTEXT
from test_terraform_root import supply


def get(host, path, headers=None):
    connection = HTTPSConnection(host, timeout=5)
    try:
        connection.request("GET", path, headers={"Accept-Encoding": "identity", **(headers or {})})
        response = connection.getresponse()
        body = response.read(1048577)
        require(len(body) <= 1048576, "oversized HTTPS smoke response")
        return response.status, body
    except (OSError, HTTPException):
        raise ReleaseRefused("TEST HTTPS read unavailable") from None
    finally:
        connection.close()


def version_headers(host):
    """Sign only the fixed TEST application read, in memory with the current STS session."""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    day = stamp[:8]
    scope = f"{day}/us-east-2/execute-api/aws4_request"
    session = os.environ["AWS_SESSION_TOKEN"]
    names = "host;x-amz-date;x-amz-security-token"
    canonical = (f"GET\n/version\n\nhost:{host}\nx-amz-date:{stamp}\nx-amz-security-token:{session}\n\n"
                 f"{names}\n{sha256(b'').hexdigest()}")
    message = f"AWS4-HMAC-SHA256\n{stamp}\n{scope}\n{sha256(canonical.encode()).hexdigest()}"
    key = ("AWS4" + os.environ["AWS_SECRET_ACCESS_KEY"]).encode()
    for part in (day, "us-east-2", "execute-api", "aws4_request"):
        key = hmac.digest(key, part.encode(), "sha256")
    signature = hmac.digest(key, message.encode(), "sha256").hex()
    return {"X-Amz-Date": stamp, "X-Amz-Security-Token": session,
            "Authorization": f"AWS4-HMAC-SHA256 Credential={os.environ['AWS_ACCESS_KEY_ID']}/{scope}, "
                             f"SignedHeaders={names}, Signature={signature}"}


def technical_runner(domain, fetch=get, signed=aws, sign=version_headers):
    require(matches(FQDN, domain), "missing TEST serving domain")
    console, auth = "console." + domain, "auth." + domain
    realm = "/realms/acq-test"
    issuer = "https://" + auth + realm

    def read(host, path):
        status, body = fetch(host, path)
        require(status == 200, "unexpected TEST HTTPS response")
        return body

    def run(request, receipt):
        started = int(time())
        staged = parse(receipt)
        check_staged_payloads(request, receipt, staged)
        require(request.environment == "test" and request.region == "us-east-2"
                and matches("[0-9]{12}", request.account), "wrong smoke target")
        assets = staged["staged_console"]
        for path, name in [("/", "index.html"), ("/auth/callback", "auth/callback.html"),
                           *(("/" + name, name) for name in assets)]:
            require(b64encode(sha256(read(console, path)).digest()).decode() == assets[name]["sha256_b64"],
                    "served console differs from CI candidate")
        config = read(console, "/config.json")
        settings = parse(config)
        expected = dict(mode="oidc", issuer=issuer, apiBaseUrl="/api", scope="console.demo", clientId="console-demo",
                        redirectUri="https://" + console + "/auth/callback",
                        audience=IDENTITY["console_audience"], apiAudience=IDENTITY["console_audience"],
                        wsAudience=IDENTITY["ws_audience"], demoSubject=IDENTITY["demo_subject"],
                        wsUrl="wss://ws." + domain,
                        history={"mode": "http-only", "serverReadImplemented": True})
        require(settings["pkce"] is True and all(settings[k] == v for k, v in expected.items()),
                "served TEST configuration mismatch")
        require(settings.get("environment") == "test" and settings.get("liveTraceImplemented", False) is supply()["live"]
                and (not supply()["live"] or (settings.get("environment") == "test"
                    and settings.get("demoContext") == CONTEXT | {"currency": "USD"})),
                "foreign TEST environment or LIVE configuration")
        discovery = parse(read(auth, realm + "/.well-known/openid-configuration"))
        require(discovery["issuer"] == issuer and all(
            discovery[key] == issuer + "/protocol/openid-connect/" + suffix
            for key, suffix in (("authorization_endpoint", "auth"), ("token_endpoint", "token"),
                                ("jwks_uri", "certs"))), "unexpected TEST issuer")
        keys = parse(read(auth, realm + "/protocol/openid-connect/certs"))["keys"]
        signing = [key for key in keys if key.get("use") == "sig" and key.get("alg") == "RS256"]
        require(signing and len({key["kid"] for key in keys}) == len(keys)
                and all(key["kty"] == "RSA" and key["e"] == "AQAB" and key["kid"]
                        and matches("[A-Za-z0-9_-]{342,683}", key["n"]) for key in signing),
                "missing TEST issuer signing keys")
        host = "acl." + domain
        status, _ = fetch(host, "/version")
        require(status in (401, 403), "anonymous TEST application read not denied")
        status, body = fetch(host, "/version", sign(host))
        require(status == 200, "protected TEST application read failed")
        version = parse(body)
        digest = staged["lambda_inputs"]["console_api_artifact"]["sha256_b64"]
        for backend in ("acl", "processor", "network", "issuer"):
            function = f"arn:aws:lambda:us-east-2:{request.account}:function:acq-sim-test-{backend}"
            alias = parse(signed("lambda", "get-alias", "--function-name", function, "--name", "test",
                                 "--query", "[AliasArn,FunctionVersion,RoutingConfig.AdditionalVersionWeights]"))
            require(alias[0] == function + ":test" and matches("[1-9][0-9]*", alias[1])
                    and alias[2] in (None, {}), "unexpected installed TEST alias")
            live = parse(signed("lambda", "get-function-configuration", "--function-name", function,
                                "--qualifier", alias[1], "--query", "[FunctionArn,State,CodeSha256]"))
            require(live == [function + ":" + alias[1], "Active", digest]
                    and (backend != "acl" or version == {"version": alias[1]}),
                    "installed TEST application differs from candidate")
        arn = f"arn:aws:lambda:us-east-2:{request.account}:function:acq-sim-test-console-api"
        actual = parse(signed("lambda", "get-function-configuration", "--function-name", arn,
                              "--query", "[FunctionArn,State,CodeSha256]"))
        require(actual == [arn, "Active", staged["lambda_inputs"]["console_api_artifact"]["sha256_b64"]],
                "installed console function differs from CI candidate")
        report = sha256(receipt + config + body + request.source_commit.encode()).hexdigest()
        return RunnerSmokeEvidence(request, report, dict.fromkeys(SMOKE_CHECKS, True), started, int(time()))

    return run
