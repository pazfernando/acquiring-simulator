"""Synthetic operator, release and acceptance boundaries. Never open an external session."""
from base64 import b64encode
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from hashlib import sha256
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from time import time, time_ns
from types import SimpleNamespace
from package_candidate import LAMBDA_INPUTS

import accept_test
import deploy_product
import installation
import private_test_install as private
import test_bootstrap_operator as operator
from terraform_test_plan import BACKEND_VARIABLES, PlanError
from test_realm import CONTEXT
from test_staged_test_smoke import alter_counts, check_diagnostics, expected_status, receipt_cases
from test_terraform_test_plan import ACCOUNT, BACKEND, KEY_ID
from test_terraform_root import supply
from verify_test_release import ReleaseRefused, backend_settings, bootstrap_scope, parse

IMPORTED = {"console": "e8b294a4-10e7-4f01-a181-e9dba58fdc13",
            "acl": "f0f28991-039f-411d-8764-ce016c97a3bb"}


def invocation_fixture(target):
    prefix = f"arn:aws:lambda:us-east-2:{target['account']}:function:acq-sim-test-"
    return dict(target_sha256=installation.digest(target), evidence_sha256="a"*64, valid_until=int(time())+2500,
                only_allowed={prefix+name+":test": dict(source=prefix+source,
                    role=f"arn:aws:iam::{target['account']}:role/acq-sim-test-{source}")
                    for name, source in (("issuer", "network"), ("network", "processor"))},
                denied=["other_principals", "missing_or_wrong_source", "other_aliases", "versions", "unqualified"])


def registration_fixture(refs):
    prefix = bytes.fromhex("308201a2300d06092a864886f70d01010105000382018f003082018a0282018100")
    public = {name: b64encode(prefix + bytes([v])*384 + bytes.fromhex("0203010001")).decode()
              for name, v in (("acl", 193), ("console", 195))}
    evidence = {name: [refs[name]["assertion_key_id"],
                       b64encode(bytes.fromhex("302a300506032b6570032100")+bytes([v])*32).decode()]
                for name, v in (("issuer", 1), ("network", 2))}
    return dict(public=public, references=refs, evidence=evidence)


class Installation(unittest.TestCase):
    def test_retired_foundation_has_no_provider_transport(self):
        with patch.object(private.subprocess, "run") as process:
            for provider in (private.aws, operator.aws):
                with self.assertRaises(RuntimeError):
                    provider("sts", "get-caller-identity")
            process.assert_not_called()

    def test_keycloak_service_waits_for_forwarding_writer_and_execution_permissions(self):
        from test_terraform_root import materialize
        with TemporaryDirectory() as tmp:
            materialize(Path(tmp))
            module = (Path(tmp)/"modules/keycloak/main.tf").read_text()
        service = module.split('resource "aws_ecs_service" "keycloak" {')[1].split("\n}")[0]
        dependencies = service.split("depends_on = [")[1].split("]")[0]
        self.assertEqual({item.strip() for item in dependencies.split(",") if item.strip()}, {
            "aws_lb_listener_rule.allowlisted_paths", "aws_rds_cluster_instance.keycloak",
            "aws_iam_role_policy_attachment.execution_managed", "aws_iam_role_policy.execution_secrets",
        })

    def test_generated_keys_drive_public_only_materialized_test_root(self):
        from test_terraform_root import materialize
        import json
        kms = f"arn:aws:kms:us-east-2:{ACCOUNT}:key/{KEY_ID}"
        saved = {}

        def external(service, action, **body):
            if action == "describe-key":
                return dict(KeyMetadata=dict(Arn=kms, KeyState="Enabled", KeyUsage="ENCRYPT_DECRYPT",
                                             KeyManager="CUSTOMER"))
            if action == "put-parameter":
                self.assertFalse(body["Overwrite"])
                self.assertNotIn(body["Name"], saved)
                saved[body["Name"]] = dict(Name=body["Name"], KeyId=kms, Type="SecureString",
                                          Version=1, Value=body["Value"])
                return
            if action == "describe-parameters":
                return dict(Parameters=[saved[body["ParameterFilters"][0]["Values"][0]]])
            self.assertEqual(action, "get-parameter")
            return dict(Parameter=saved[body["Name"].split(":")[0]])

        with patch.object(private, "aws", external):
            refs, _, public, evidence = private.generate(ACCOUNT, kms)
        self.assertEqual(len(saved), 4)
        self.assertNotEqual(evidence["issuer"][1], evidence["network"][1])
        document = private.public_registration("test.invalid", refs, public)
        services = dict(processor_identity=refs["acl"], evidence={k: refs[k] for k in evidence})
        token = bootstrap_scope.set(lambda: dict(identity=dict(account=ACCOUNT), services=services,
                                                 registration=document))
        self.addCleanup(bootstrap_scope.reset, token)
        with TemporaryDirectory() as tmp:
            modules = Path(tmp)/"modules"
            materialize(Path(tmp))
            startup = (modules/"keycloak/main.tf").read_text()
            command, = [json.loads(line.split("=",1)[1]) for line in startup.splitlines()
                        if line.strip().startswith("command ") and "--import-realm" in line]
            self.assertEqual(json.loads(command[2]), document)
            self.assertNotIn("assertionPkcs8B64", startup)
            self.assertFalse(document["registrationAllowed"])
            self.assertEqual(document["accessTokenLifespan"], 300)
            self.assertEqual(document["users"], [
                dict(id="acq-test-console-demo", username="acq-test-console-demo", enabled=True),
                *[dict(id=subject, username="service-account-svc-"+name, enabled=True,
                       serviceAccountClientId="svc-"+name) for name, subject in IMPORTED.items()]])
            browser, console, acl = document["clients"]
            self.assertTrue(browser["publicClient"] and browser["standardFlowEnabled"])
            self.assertFalse(browser["serviceAccountsEnabled"])
            self.assertEqual(browser["attributes"]["pkce.code.challenge.method"], "S256")
            self.assertEqual(browser["redirectUris"], ["https://console.test.invalid/auth/callback"])
            for client in document["clients"]:
                for flag in ("directAccessGrantsEnabled", "implicitFlowEnabled", "fullScopeAllowed"):
                    self.assertIs(client[flag], False)
                self.assertEqual(client["defaultClientScopes"], [])
                self.assertNotIn("secret", client)
            for client, name, scope in ((console, "console", "console.dispatch"),
                                        (acl, "acl", "sim.iso87a.authorize")):
                self.assertEqual(client["clientId"], "svc-"+name)
                self.assertTrue(client["serviceAccountsEnabled"])
                self.assertFalse(client["standardFlowEnabled"] or client["publicClient"])
                self.assertEqual(client["clientAuthenticatorType"], "client-jwt")
                self.assertEqual(client["optionalClientScopes"], [scope])
                self.assertEqual(client["attributes"], {"use.jwks.url": "false",
                    "jwt.credential.public.key": public[name], "jwt.credential.kid": refs[name]["assertion_key_id"],
                    "token.endpoint.auth.signing.alg": "RS256"})
            for scope in document["clientScopes"]:
                sub, audience = scope["protocolMappers"]
                self.assertEqual(sub["protocolMapper"], "oidc-sub-mapper")
                self.assertEqual(sub["config"], {"access.token.claim": "true"})
                self.assertEqual(audience["protocolMapper"], "oidc-audience-mapper")
            policies = {k.strip():json.loads(v) for k,v in (line.split(" = ",1) for line in
                        (modules/"mtls/grants.tf").read_text().splitlines() if " = " in line)}
            for name in evidence:
                grants = policies[name+"_policy"]
                self.assertTrue(grants[0]["Resource"].endswith("/evidence-"+name))
                self.assertEqual(grants[0]["Resource"],
                                 grants[1]["Condition"]["StringEquals"]["kms:EncryptionContext:PARAMETER_ARN"])
                self.assertEqual("issuer-truth" in json.dumps(grants), name == "issuer")
            self.assertTrue(policies["network_policy"][2]["Resource"].endswith("issuer:test"))
            self.assertTrue(policies["network_grants"][0]["Resource"].endswith("network:test"))

    def test_material_round_trip_requires_same_encrypted_version(self):
        kms = f"arn:aws:kms:us-east-2:{ACCOUNT}:key/{KEY_ID}"
        saved = {}

        def external(service, action, **body):
            if action == "describe-key":
                return dict(KeyMetadata=dict(Arn=kms, KeyState="Enabled", KeyUsage="ENCRYPT_DECRYPT",
                                             KeyManager="CUSTOMER"))
            if action == "put-parameter":
                self.assertFalse(body["Overwrite"])
                saved.update(Name=body["Name"], KeyId=body["KeyId"], Type=body["Type"], Version=1,
                             Value=body["Value"])
                return
            if action == "describe-parameters":
                return dict(Parameters=[saved])
            self.assertEqual(body, dict(Name="/test/acq/svc-console:1", WithDecryption=True))
            return dict(Parameter=saved | {"Version": version})

        with patch.object(private, "aws", external):
            version = 1
            result = private.material(ACCOUNT, "console", kms)
            self.assertEqual(result, private.material(ACCOUNT, "console"))
            self.assertEqual(len(result[1]["n"]), 512)
            version = 2
            with self.assertRaises(ReleaseRefused):
                private.material(ACCOUNT, "console")

    def test_explicit_launcher_binds_same_install_and_requires_final_coverage(self):
        for complete, duplicate, verdict in [(True, False, "PASSED"), (False, False, "BLOCKED"),
                                             (None, False, "BLOCKED"), (True, True, "FAILED"),
                                             (False, True, "FAILED"), (None, True, "FAILED")]:
            self.run_launcher(complete, duplicate, verdict)

    def test_cli_receipt_integrity_and_measure_gaps(self):
        for case in receipt_cases():
            with self.subTest(case=case):
                self.run_launcher(True, False, expected_status(case), case)

    def test_cli_unproven_reader_cannot_supply_contradictions(self):
        for key in ("installed", "configuration", "mandate_current", "complete", "query_sha256"):
            for ids, phase, label in (("111", "baseline", "journey"), ("112", "before", "before counts"),
                                      ("122", "final", "final counts")):
                with self.subTest(key=key, phase=phase):
                    case = ids, phase, {"claims": 2, "sends": None}, (), (label,)
                    self.run_launcher(True, False, "BLOCKED", case, key)

    def run_launcher(self, complete, duplicate, verdict, case=None, unproven=None):
        steps, reads = [], []
        encode = accept_test.encoded
        pin = lambda data: sha256(data).hexdigest()
        origin = "https://console.test.invalid"
        issuer = "https://auth.test.invalid/realms/acq-test"
        runtime = encode(dict(mode="oidc", pkce=True, environment="test", liveTraceImplemented=True,
                              history=dict(mode="http-only", serverReadImplemented=True), issuer=issuer,
                              redirectUri=origin+"/auth/callback", demoSubject="acq-test-console-demo",
                              demoContext=CONTEXT | {"currency": "USD"}, wsUrl="wss://ws.test.invalid"))
        candidate = "a"*64
        installed = dict(environment="test", region="us-east-2", account=ACCOUNT, candidate_sha256=candidate,
                         source_commit="b"*40)
        def location(name):
            return dict(bucket="private", key=f"releases/test/{candidate}/{name}", version="v1",
                        sha256_b64=b64encode(sha256(name.encode()).digest()).decode())
        staged = dict(release_sha256=candidate, lambda_inputs=dict.fromkeys(LAMBDA_INPUTS, location("lambda.zip")),
                      staged_console={name: location(name) for name in accept_test.CONSOLE_FILES})
        run = dict(run_id="42", reservation="fixture", backend="test/fixture.tfstate", lineage="test",
                   serial=1, stage_receipt_sha256=pin(encode(staged)))
        config = dict(schema_version=1, serving_origin=origin, expected_outcome="APPROVED", expected_claims=1,
                      expected_sends=1, browser_config_sha256=pin(runtime), fixture_sha256=pin(encode(accept_test.FIXTURE)),
                      context_sha256="c"*64, evidence_source_sha256=pin(b"reader"))
        raw = encode(dict(domain="test.invalid", issuer=issuer, repository=accept_test.TEST_REPOSITORY,
                          installed=installed, staged=staged, config=config, run=run, expires=int(time())+1800))
        def reader(args, input, **kw):
            query = parse(input)
            proof = dict(installed=installed, configuration=pin(runtime), mandate_current=True, query_sha256=pin(input))
            if "payment_ref" in query:
                reads.append(query["transaction_sha256"])
                if len(reads) == 3:
                    if complete is None:
                        raise accept_test.subprocess.TimeoutExpired("reader", 1)
                sent = int("purchase" in steps)
                proof.update(complete=complete or "recover" not in steps, counts=dict(
                    attempt_sha256=query["attempt_sha256"], context_sha256="c"*64,
                    transaction_sha256=query["transaction_sha256"], claims=sent, sends=sent,
                    covered_through_ns=time_ns(), receipt_sha256=pin(input), source_sha256=pin(b"reader")))
                if case:
                    alter_counts(case, len(reads) - 1, proof["counts"])
                    if unproven and case[1] == ("baseline", "before", "final")[len(reads) - 1]:
                        proof[unproven] = False
            return SimpleNamespace(stdout=encode(proof))
        def step(browser, action, **kw):
            steps.append(action)
            if action == "login":
                return dict(mode="oidc_pkce", context_sha256="c"*64)
            if action == "block":
                return True
            common = dict(context_sha256="c"*64, transaction_sha256="d"*64)
            event = dict(sequence=1, event_sha256="e"*64)
            if action == "purchase":
                return dict(**common, attempt_sha256=kw["attempt"], outcome="APPROVED")
            if action == "trace":
                return dict(**common, **event, redacted=True)
            common.update(head=2, source="authorized_persisted_http")
            return dict(websocket_blocked_throughout=True,
                        initial=dict(**common, after=0, coveredThrough=1, limit=1, events=[event]),
                        next=[dict(**common, after=1, coveredThrough=2, limit=100,
                                   events=[dict(sequence=2, event_sha256=("e" if duplicate else "f")*64)])])
        def fetch(host, path):
            return 200, runtime if path == "/config.json" else path[1:].encode()
        with TemporaryDirectory() as temp, patch.object(accept_test.subprocess, "run", reader), \
                patch.object(accept_test.subprocess, "Popen") as child, patch.object(accept_test, "get", fetch), \
                patch.object(accept_test.Browser, "step", step):
            child.return_value.__enter__.return_value.wait.return_value = 0
            source = Path(temp)/"reader"
            source.write_bytes(b"reader")
            if case:
                job = Path(temp)/"job"
                job.write_bytes(raw)
                with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
                    code = accept_test.main(["accept_test.py", "--accept-test", str(job), pin(raw), str(source), temp])
                self.assertEqual((code, out.getvalue()), (int(verdict != "PASSED"), verdict + "\n"))
                check_diagnostics(self, case, err.getvalue())
            else:
                self.assertEqual(accept_test.launch(raw, pin(raw), source, Path(temp)), verdict)
            self.assertEqual(len(list(Path(temp).glob("*.json"))), int(verdict == "PASSED"))
            with self.assertRaises(FileExistsError):
                accept_test.launch(raw, pin(raw), source, Path(temp))
            baseline_stop = case is not None and case[1] == "baseline"
            self.assertEqual(reads, [None] if baseline_stop else [None, "d"*64, "d"*64])
            self.assertEqual(steps.count("purchase"), int(not baseline_stop))
            if not case or verdict == "PASSED":
                self.assertEqual(steps, ["login", "purchase", "trace", "block", "recover"])

    def test_release_resolves_subjects_only_against_current_versions_and_running_image(self):
        target = installation.scope(BACKEND, "test.invalid", "ZTEST")
        prefix = "/test/acq/" + installation.digest(target)
        kms = f"arn:aws:kms:us-east-2:{ACCOUNT}:key/{KEY_ID}"
        task = f"arn:aws:ecs:us-east-2:{ACCOUNT}:task/acq-sim-test-keycloak/one"
        current = supply()["keycloak"]["linux_amd64"]
        image = f"{ACCOUNT}.dkr.ecr.us-east-2.amazonaws.com/keycloak@{current}"
        container = dict(name="keycloak", image=image, imageDigest=current, lastStatus="RUNNING")
        layer = supply()["extension"]
        refs = {key: dict(parameter_name="/test/acq/"+prefix+key, parameter_version=3, kms_key_arn=kms,
                          assertion_key_id=prefix+key+"-v3", extension_arn=layer)
                for prefix, names in [("svc-", ("acl", "console")), ("evidence-", ("network", "issuer"))]
                for key in names}
        registration = registration_fixture(refs)
        document = private.public_registration(target["domain"], refs, registration["public"])
        options = dict(critical_max=5, critical_slots=8, invocation_review=invocation_fixture(target))
        records = {prefix+"/custody": dict(target=target, evidence_sha256="c"*64, valid_until=4102444800),
                   prefix+"/registration": registration}
        def read(service, action, *args):
            if service == "sts":
                return dict(Account=ACCOUNT, Arn=f"arn:aws:sts::{ACCOUNT}:assumed-role/FixtureWriter/test-release")
            if action == "get-parameter":
                return dict(Parameter=dict(Name=args[1], ARN=f"arn:aws:ssm:us-east-2:{ACCOUNT}:parameter{args[1]}",
                                           Type="String", Version=2, Value=accept_test.encoded(records[args[1]]).decode()))
            if action == "get-bucket-location":
                return {"LocationConstraint": None}
            if action == "get-layer-version-by-arn":
                return dict(arn=layer, arch=["arm64"], digest="A"*43+"=")
            if action == "describe-parameters":
                return dict(Parameters=[dict(Name=args[-1].split("=")[-1], Type="SecureString", Version=3, KeyId=kms)])
            if action == "describe-key":
                return dict(KeyMetadata=dict(Arn=kms, KeyState="Enabled", KeyUsage="ENCRYPT_DECRYPT", KeyManager="CUSTOMER"))
            if action == "list-tasks":
                return dict(taskArns=[task])
            self.assertEqual(action, "describe-tasks")
            return dict(tasks=[dict(taskArn=task, clusterArn=args[1], group="service:acq-sim-test-keycloak",
                                    lastStatus="RUNNING", desiredStatus="RUNNING", containers=[container])])
        rows, writes = {}, []
        def operator_call(service, action, **body):
            if action == "get-caller-identity":
                return dict(Account=ACCOUNT, Arn=f"arn:aws:sts::{ACCOUNT}:assumed-role/Foundation/operator")
            if action == "describe-parameters":
                return read(service, action, "Values="+body["ParameterFilters"][0]["Values"][0])
            if action == "get-parameter":
                self.assertFalse(body["WithDecryption"])
                return read(service, action, "--name", body["Name"])
            if action == "describe-tasks":
                return read(service, action, "--cluster", body["cluster"])
            if action in ("describe-key", "list-tasks"):
                return read(service, action)
            if action == "transact-write-items":
                self.assertFalse(rows)
                for item in body["TransactItems"]:
                    row = item["Put"]["Item"]
                    rows[row["pk"]["S"]] = row
                return
            if action == "get-item":
                self.assertIs(body["ConsistentRead"], True)
                return dict(Item=rows.get(body["Key"]["pk"]["S"]))
            self.assertEqual(action, "put-parameter")
            self.assertEqual(body["Name"], prefix+"/enrollment")
            self.assertEqual(body["Overwrite"], bool(writes))
            writes.append(parse(body["Value"]))
            records[body["Name"]] = writes[-1]

        env_vars = {k: BACKEND[v] for k, v in BACKEND_VARIABLES.items()}
        env_vars.update(BASE_DOMAIN="test.invalid", DNS_ZONE_ID="ZTEST")
        with patch.dict(private.os.environ, env_vars, clear=True), patch.object(private, "aws", operator_call), \
                patch.object(private.subprocess, "run", side_effect=AssertionError("unexpected subprocess")):
            private.main("initialize", options)
            self.assertEqual(writes[0]["subjects"], IMPORTED)
            self.assertEqual(writes[0]["registration_sha256"],
                             installation.registration_digest(document, registration["evidence"]))
            for name, subject in IMPORTED.items():
                row = rows["ENV#test#SERVICE#svc-"+name]
                self.assertEqual(row["subject"]["S"], subject)
                self.assertEqual(row["clientId"]["S"], "svc-"+name)
            for bad in (dict(status={"S": "REVOKED"}), dict(subject={"S": IMPORTED["console"]}),
                        dict(clientId={"S": "svc-console"})):
                with patch.dict(rows["ENV#test#SERVICE#svc-acl"], bad), self.assertRaises(ReleaseRefused):
                    private.main("readback", options)
            with patch.dict(rows, {}, clear=True), self.assertRaises(ReleaseRefused):
                private.main("readback", options)
            with self.assertRaises(ReleaseRefused):
                private.main("readback", options | {"invocation_review": None})
            with self.assertRaises(ReleaseRefused):
                private.main("readback", options | {"admin_token": "forbidden"})
            self.assertEqual(len(writes), 1)
            private.main("readback", options)
        self.assertEqual(len(writes), 2)
        installed = writes[-1]
        subjects = installed["subjects"]
        self.assertEqual(subjects, IMPORTED)
        token = bootstrap_scope.set(installation.discovery(read, target, True))
        try:
            arn = f"arn:aws:lambda:us-east-2:{ACCOUNT}:function:acq-sim-test-network"
            deploy_product.private_authority(read, arn)
            def newer(service, action, *args):
                result = read(service, action, *args)
                result["Parameter"]["Version"] += 1
                return result
            with self.assertRaises(ReleaseRefused):
                deploy_product.private_authority(newer, arn)
        finally:
            bootstrap_scope.reset(token)

        def runtime():
            token = bootstrap_scope.set(installation.discovery(read, target, True))
            try:
                return backend_settings(dict(aws_account_id=ACCOUNT, release_role=BACKEND["role"], base_domain="test.invalid"))
            finally:
                bootstrap_scope.reset(token)
        settings = runtime()
        env = settings["acl"]["Environment"]["Variables"]
        self.assertNotIn("ISSUER_TRUTH_TABLE", settings["network"]["Environment"]["Variables"])
        self.assertNotIn("REGISTRY_TABLE", settings["issuer"]["Environment"]["Variables"])
        for name in ("issuer", "network"):
            self.assertEqual(settings[name]["Environment"]["Variables"]["TEST_ACL_IDENTITY_PARAMETER"],
                             "/test/acq/evidence-"+name)
        self.assertEqual(env["ACL_SUBJECT"], subjects["acl"])
        self.assertEqual(env["CONSOLE_SUBJECT"], subjects["console"])
        self.assertEqual(settings["processor"]["Environment"]["Variables"]["ACL_SUBJECT"], IMPORTED["acl"])
        self.assertEqual(env["TEST_ACL_IDENTITY_VERSION"], "3")
        for obj, change in [(container, dict(imageDigest="other")), (installed, dict(expires=0)),
                            (installed, dict(invocation_review=None)),
                            (installed["invocation_review"], dict(denied=[])),
                            (installed["invocation_review"], dict(valid_until=0)),
                            (installed["invocation_review"], dict(only_allowed={})),
                            (installed["invocation_review"], dict(target_sha256="a"*64)),
                            (installed, dict(registration_sha256="a"*64)),
                            (installed, dict(task=task+"-other")),
                            (refs["acl"], dict(parameter_version=2)), (subjects, dict(console=KEY_ID)),
                            (subjects, dict(console=IMPORTED["acl"])),
                            (installed, dict(subjects={"acl": IMPORTED["acl"]})),
                            (subjects, dict(console=IMPORTED["acl"], acl=IMPORTED["console"]))]:
            with patch.dict(obj, change), self.assertRaises(PlanError if obj is refs["acl"] else ReleaseRefused):
                runtime()

    def test_grants_and_profiles_are_create_only_and_correlated(self):
        rows = {}
        def call(service, action, **args):
            if action == "transact-write-items":
                self.assertFalse(rows)
                for item in args["TransactItems"]:
                    put = item["Put"]
                    self.assertEqual(put["ConditionExpression"], "attribute_not_exists(pk)")
                    rows[put["Item"]["pk"]["S"]] = deepcopy(put["Item"])
                return
            self.assertTrue(args["ConsistentRead"])
            return {"Item": rows[args["Key"]["pk"]["S"]]}
        with patch.object(private, "aws", call):
            evidence = {"issuer": ("issuer-v1", "a"), "network": ("network-v1", "b")}
            private.bind_rows("demo", True, evidence)
            self.assertEqual(len(rows), 7)
            caller = parse(rows["CALLER#svc-console"]["payload"]["S"])
            self.assertEqual(caller["terminalRef"], CONTEXT["terminalRef"])
            self.assertEqual(caller["callerId"], IMPORTED["console"])
            private.bind_rows("demo", False, evidence)
            with self.assertRaises(ReleaseRefused):
                private.bind_rows("demo", False, evidence | {"network": ("network-v1","a")})
            rows["ENV#test#SERVICE#svc-acl"]["status"]["S"] = "REVOKED"
            with self.assertRaises(ReleaseRefused):
                private.bind_rows("demo", False, evidence)

    def test_release_storage_requires_distinct_operator_and_versioning(self):
        target = installation.scope(BACKEND, "test.invalid", "ZTEST")
        decision = dict(target=target)
        custody = dict(target=target, history=["previous-bucket"], evidence_sha256="a"*64,
                       valid_until=int(time())+3600, active_backend=True, complete_history=True,
                       recovery_denied=True, transport_enforced=True, state_equivalent_access=True,
                       encrypted_runner_scratch=True)
        writes = []
        def aws(service, action, **params):
            if service == "sts":
                return dict(Account=ACCOUNT, Arn=f"arn:aws:sts::{ACCOUNT}:assumed-role/{role}/private")
            if service == "ssm":
                self.assertEqual(params["Name"], "/test/acq/"+installation.digest(target)+"/custody")
                self.assertIs(params["WithDecryption"], False)
                return dict(Parameter=dict(Name=params["Name"], ARN=f"arn:aws:ssm:us-east-2:{ACCOUNT}:parameter{params['Name']}",
                                           Type="String", Version=1, Value=accept_test.encoded(custody).decode()))
            self.assertEqual(params["Bucket"], operator.release_bucket(target))
            writes.append(action)
            return dict(Status=status, PolicyStatus=dict(IsPublic=False))
        with patch.object(operator, "aws", aws), patch.object(private, "aws", aws):
            role = target["role"].split("/")[-1]
            with self.assertRaises(ReleaseRefused):
                operator.produce("releases", target, decision)
            self.assertFalse(writes)
            role = "ExistingFoundation"
            for delta in (dict(valid_until=0), dict(target={}), dict(complete_history=False),
                          dict(history=None), dict(history=[operator.release_bucket(target)]),
                          dict(history=[target["state_bucket"]]), dict(history=["same", "same"])):
                with patch.dict(custody, delta), self.assertRaises((ReleaseRefused, PlanError)):
                    operator.produce("releases", target, decision)
            with patch.dict(custody, {}, clear=True), self.assertRaises(ReleaseRefused):
                operator.produce("releases", target, decision)
            self.assertFalse(writes)
            status = "Suspended"
            with self.assertRaises(ReleaseRefused):
                operator.produce("releases", target, decision)
            self.assertIn("put-bucket-encryption", writes)
            self.assertIn("put-public-access-block", writes)

    def test_acceptance_preflight_cannot_start_without_authority(self):
        with TemporaryDirectory() as temp, patch.object(accept_test.subprocess, "Popen") as browser:
            with self.assertRaises(ReleaseRefused):
                accept_test.launch(b"{}", "a"*64, Path(temp)/"missing", Path(temp))
            browser.assert_not_called()
            self.assertEqual(list(Path(temp).iterdir()), [])
