"""Synthetic operator, release and acceptance boundaries. Never open an external session."""
from base64 import b64encode
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from hashlib import sha256
from io import StringIO
import json
import subprocess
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

ISSUER_CURVE = "ECC_NIST_EDWARDS25519"

class Installation(unittest.TestCase):
    def test_task_readback_requires_platform_manifest_and_exact_origin(self):
        image = "quay.io/keycloak/keycloak@sha256:95de2c5998d1992acdaea863aa4c71054cce7ee2e07db80936c8785564308c4e"
        name = "acq-sim-test-keycloak"
        prefix = f"arn:aws:ecs:us-east-2:{ACCOUNT}:"
        arn = prefix + "task/" + name + "/fixture"
        container = dict(name="keycloak", lastStatus="RUNNING", image=image, imageDigest=image.split("@")[1])
        task = dict(taskArn=arn, clusterArn=prefix+"cluster/"+name, group="service:"+name,
                    lastStatus="RUNNING", desiredStatus="RUNNING", launchType="FARGATE", platformFamily="Linux")
        def read(service, action, *args):
            self.assertEqual(service, "ecs")
            return {"list-tasks": dict(taskArns=[arn]), "describe-tasks": dict(tasks=[task])}[action]
        task["containers"] = [container]
        self.assertEqual(installation.verify_task(read, ACCOUNT, image), arn)
        for bad in (dict(image=image.replace("quay.io", "foreign.invalid")), dict(imageDigest=supply()["keycloak"]["index"]),
                    dict(imageDigest="sha256:"+"a"*64), dict(image="quay.io/keycloak/keycloak:26.8.3")):
            task["containers"] = [container | bad]
            with self.assertRaises(ReleaseRefused):
                installation.verify_task(read, ACCOUNT, image)

    def test_supply_and_topology_tampering_stop_materialization(self):
        import test_terraform_root as config
        original = Path.read_bytes
        with TemporaryDirectory() as tmp:
            for field, value in (("source", "foreign.invalid/keycloak:26.8.3"),
                                 ("linux_amd64", supply()["keycloak"]["index"])):
                altered = supply()
                altered["keycloak"][field] = value
                with patch.object(Path, "read_bytes", lambda p: json.dumps(altered).encode()
                                  if p.name == "supply.json" else original(p)), self.assertRaises(ReleaseRefused):
                    config.keycloak_image()
            # Foundation replaces the retired terraform-test materializer.
            # Measure real Git trees, then require the active Application gate to
            # reject the previous contract even for a well-formed new digest.
            repo = Path(__file__).resolve().parents[1]
            fixture = Path(tmp)
            network = Path("infra/terraform-stack/modules/network/main.tf")
            rule = "referenced_security_group_id = aws_security_group.alb.id"
            source = (repo / network).read_text()
            self.assertEqual(source.count(rule), 1)
            (fixture / network).parent.mkdir(parents=True)

            def run(*args, **options):
                options.setdefault("env", {"HOME": tmp, "GIT_CONFIG_NOSYSTEM": "1"})
                return subprocess.run(args, cwd=fixture, text=True, capture_output=True, **options)

            run("git", "init", "-q", check=True)

            def measure(content):
                (fixture / network).write_text(content)
                run("git", "add", str(network), check=True)
                run("git", "-c", "user.name=Fixture", "-c", "user.email=qa@example.invalid",
                    "commit", "-qm", "Synthetic topology", check=True)
                digest = run("bash", repo / "scripts/delivery-scope.sh", "digest", check=True).stdout.strip()
                self.assertRegex(digest, r"^[a-f0-9]{64}$")
                return digest

            approved = measure(source)
            altered = measure(source.replace(rule, 'cidr_ipv4 = "0.0.0.0/0"'))
            self.assertNotEqual(approved, altered)
            account, region = "650251690024", "us-east-2"
            prefix = "arn:aws:"
            table_prefix = f"{prefix}dynamodb:{region}:{account}:table/"
            tables = {k: "acq-sim-test-" + k.replace("_", "-") for k in
                      ("journal", "events", "issuer_truth", "registry", "connections", "assertion_replay")}
            contract = dict(version=1, digest=approved, account=account, region=region, zone="ZFIXTURE",
                            issuer="https://auth.test.example/realms/acq-test", task="task", ready="ok",
                            distribution="cf", bucket=f"acq-sim-test-console-{account}-{region}",
                            certificate=f"{prefix}acm:{region}:{account}:certificate/mock",
                            viewer=f"{prefix}acm:us-east-1:{account}:certificate/mock",
                            guardrail=f"{prefix}iam::{account}:policy/acq-sim-test-runtime-guardrail",
                            data=dict(table_names=tables, table_arns={k: table_prefix + v for k, v in tables.items()}))
            (fixture / "contract.json").write_text(json.dumps(contract))
            for digest, expected in ((approved, 0), (altered, 1)):
                env = dict(TARGET="test", OPERATION="INSTALL", AWS_ACCOUNT_ID=account, AWS_REGION=region,
                           BASE_DOMAIN="test.example", DNS_ZONE_ID="ZFIXTURE", TF_VAR_foundation_sha256=digest)
                result = run("bash", "-ec", 'source "$1"; validate_contract contract.json', "qa",
                             repo / "scripts/stack-checks.sh", env=env)
                self.assertEqual(result.returncode, expected, result.stderr)

    def test_release_discovers_running_task_without_prior_records(self):
        target = installation.scope(BACKEND, "test.example", "ZFIXTURE")
        def read(service, action, *args):
            self.assertEqual((service, action), ("sts", "get-caller-identity"))
            return dict(Account=ACCOUNT, Arn=f"arn:aws:sts::{ACCOUNT}:assumed-role/{target['role'].split('/')[-1]}/test-release")
        with (patch.object(installation, "backend_args", lambda _, b: b.update(backend_region="us-east-2")),
              patch.object(installation, "verify_task", return_value="task-a") as verify):
            loaded = installation.discovery(read, target, release=True)()
            self.assertEqual(loaded["services"], dict(release_role=target["role"]))
            self.assertEqual(loaded["task"], "task-a")
            verify.side_effect = ReleaseRefused("task drift")
            with self.assertRaises(ReleaseRefused):
                installation.discovery(read, target, release=True)()

    def test_retired_foundation_has_no_provider_transport(self):
        with patch("subprocess.run") as process:
            for provider in (private.aws, operator.aws):
                with self.assertRaises(RuntimeError):
                    provider("sts", "get-caller-identity")
            process.assert_not_called()

    def test_keycloak_service_waits_for_forwarding_writer_and_execution_permissions(self):
        root = Path(__file__).resolve().parents[1] / "infra/terraform-stack"
        self.check_event_writes(root)
        self.check_topology(root)
        module = (root / "modules/keycloak/main.tf").read_text()
        self.assertNotIn("aws_rds_cluster", module)
        self.assertIn('resource "aws_db_instance" "keycloak"', module)
        self.assertIn('engine         = "postgres"', module)
        self.assertIn('instance_class = "db.t3.micro"', module)
        self.assertIn('requires_compatibilities = ["FARGATE"]', module)
        service = module.split('resource "aws_ecs_service" "keycloak" {')[1].split("\n}")[0]
        self.assertIn('launch_type     = "FARGATE"', service)
        self.assertRegex(service, r'wait_for_steady_state\s*=\s*var.realm_name == "acq-test"')
        self.assertRegex(service, r'health_check_grace_period_seconds\s*=\s*var.realm_name == "acq-test" \? 180 : 60')
        target = module.split('resource "aws_lb_target_group" "keycloak" {')[1].split("\n}")[0]
        self.assertIn('var.realm_name == "acq-test" ? "/realms/${var.realm_name}/.well-known/openid-configuration"', target)
        self.assertRegex(target, r'matcher\s*=\s*var.realm_name == "acq-test" \? "200" :')

        dependencies = service.split("depends_on = [")[1].split("]")[0]
        self.assertEqual({item.strip() for item in dependencies.split(",") if item.strip()}, {
            "aws_lb_listener_rule.allowlisted_paths", "aws_db_instance.keycloak",
            "aws_iam_role_policy.execution_secrets",
        })

    def check_topology(self, root):
        text = "\n".join(p.read_text() for p in root.rglob("*.tf"))
        self.assertNotRegex(text, r"(?i)\becr\b|AmazonECSTaskExecutionRolePolicy|app_to_regional_layers")
        self.assertIn('actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]', text)
        self.assertIn('resources = ["${aws_cloudwatch_log_group.keycloak.arn}:*"]', text)
        self.assertIn("aws_db_instance.keycloak.master_user_secret[0].secret_arn", text)
        self.assertIn("subnet_ids = var.private_subnet_ids", text)
        self.assertIn("publicly_accessible = false", text)
        self.assertIn('var.environment == "test" && var.state_key == "env/test/terraform.tfstate-foundation"',
                      (root / "envs/foundation/variables.tf").read_text())
        self.assertIn('subnets          = var.realm_name == "acq-test" ? var.public_subnet_ids : var.private_subnet_ids', text)
        self.assertEqual(text.count("assign_public_ip ="), 1)
        self.assertIn('assign_public_ip = var.realm_name == "acq-test"', text)
        self.assertIn("map_public_ip_on_launch = false", text)
        self.assertIn("gateway_id = aws_internet_gateway.this.id", text)
        self.assertIn("create_nat_gateways     = false", text)
        self.assertIn("create_waf                 = true", text)
        outputs = (root/"modules/network/outputs.tf").read_text()
        app = outputs.split('output "app_security_group_id"')[1].split("\n}")[0]
        self.assertIn("aws_route_table_association.public,", app)
        self.assertIn("aws_vpc_security_group_egress_rule.app_to_https,", app)
        self.assertIn('var.task_cpu_architecture == "X86_64"', text)
        self.assertIn(f'var.keycloak_image_digest == "{installation.keycloak_image()}"', text)

    def check_event_writes(self, root):
        self.assertIn('var.environment == "test" && var.state_key == "env/test/terraform.tfstate-application"',
                      (root / "envs/stack/variables.tf").read_text())
        services = (root/"modules/mtls/services.tf").read_text().replace("${var.environment}", "test")
        self.assertNotIn("dynamodb:UpdateItem", services)
        writes = services.split('Action   = ["dynamodb:PutItem", "dynamodb:ConditionCheckItem"]',1)[1].split(
            'Effect   = "Allow"',1)[0]
        self.assertIn('local.test_processor ? "EVID#test#*" : "BIZ#*"', writes)
        self.assertEqual(writes.count("EVID#"), 1)
        self.assertIn('"dynamodb:EnclosingOperation" = "TransactWriteItems"', writes)
        for path in root.rglob("*.tf"):
            self.assertNotRegex(path.read_text().lower(), "critical_(max|slot)")

    def test_federated_root_and_first_plan_do_not_use_registration(self):
        from test_realm import realm_document
        from terraform_test_plan import SESSION
        target = installation.scope(BACKEND, "test.example", "ZFIXTURE")
        def read(service, action, *args):
            self.assertEqual((service,action), ("sts","get-caller-identity"))
            return dict(Account=ACCOUNT,Arn=f"arn:aws:sts::{ACCOUNT}:assumed-role/{BACKEND['role'].split('/')[-1]}/{SESSION}")
        def location(read, binding):
            binding["backend_region"] = "us-east-2"
        with patch.object(installation,"backend_args",location), TemporaryDirectory() as tmp:
            load = installation.discovery(read,target)
            token = bootstrap_scope.set(load)
            try:
                root = Path(__file__).resolve().parents[1] / "infra/terraform-stack"
                self.check_topology(root)
                self.assertEqual(load()["realm"],realm_document(target["domain"]))
                realm = (root / "envs/foundation/realm.tf").read_text()
                self.assertRegex(realm, r"registrationAllowed\s*=\s*false")
                self.assertRegex(realm, r"serviceAccountsEnabled\s*=\s*false")
                self.assertNotRegex(realm, r"(registrationAllowed|serviceAccountsEnabled)\s*=\s*true")
                text = "\n".join(path.read_text() for path in root.rglob("*.tf"))
                self.assertEqual(load()["services"], {"release_role":target["role"]})
                self.check_event_writes(root)
                grants = (root / "modules/mtls/grants.tf").read_text()
                relay = grants.split("network_policy = [{", 1)[1].split("}]", 1)[0]
                self.assertIn('prefix    = "acq-sim-${var.environment}"', grants)
                self.assertIn('function:${local.prefix}-', grants)
                self.assertIn('Resource  = "${local.functions}network:${var.environment}"', grants)
                self.assertIn('Resource  = "${local.functions}issuer:${var.environment}"', relay)
                self.assertIn("lambda:InvokeFunction", relay)
                self.assertNotIn("dynamodb:", relay)
                self.assertEqual(text.count('resource "aws_kms_key"'),1)
                for value in ("ED25519_SHA_512", "kms:Sign", "kms:GetPublicKey", "--import-realm",
                              "v1/POST/console/v1/authorizations", "v1/POST/internal/sim-iso87a/v1/authorizations",
                              "${local.function_prefix}network:${var.environment}",
                              "${local.function_prefix}issuer:${var.environment}", "lambda:SourceFunctionArn"):
                    self.assertIn(value,text)
                for value in ("TEST_ACL_IDENTITY_PARAMETER", "private_key_jwt", "client-jwt", "evidence-network",
                              "AWS-Parameters-and-Secrets", "aws_api_gateway_authorizer", "serviceAccountClientId"):
                    self.assertNotIn(value,text)
            finally:
                bootstrap_scope.reset(token)

    def test_key_readback_rejects_disabled_foreign_and_wrong_algorithm(self):
        arn = f"arn:aws:kms:us-east-2:{ACCOUNT}:key/{KEY_ID}"
        der = bytes.fromhex("302a300506032b6570032100") + bytes(range(32))
        common = dict(KeyUsage="SIGN_VERIFY", KeySpec=ISSUER_CURVE, SigningAlgorithms=["ED25519_SHA_512"])
        meta = dict(**common,Arn=arn,KeyState="Enabled",KeyManager="CUSTOMER",Origin="AWS_KMS",MultiRegion=False)
        public = dict(**common,KeyId=arn,PublicKey=b64encode(der).decode())
        key, deny = installation.issuer_policies(ACCOUNT,arn)
        grants = {"Grants":[]}
        def read(service, action, *args):
            if action == "get-key-policy":
                return {"Policy":json.dumps(key)}
            if action == "list-grants":
                return grants
            if action == "get-role-policy":
                return dict(RoleName="acq-sim-test-issuer",PolicyName="test-issuer-source",PolicyDocument=deny)
            self.assertEqual(args,("--key-id",arn))
            return {"KeyMetadata":meta} if action == "describe-key" else public
        self.assertEqual(installation.verify_issuer_key(read,ACCOUNT,arn),sha256(der).hexdigest())
        for row, delta in [(key["Statement"][1],dict(Principal={"AWS":"*"})),
                           (deny["Statement"][0],dict(Condition={})), (grants,dict(Grants=[{}])),
                           (grants,dict(NextToken="unknown"))]:
            with patch.dict(row,delta), self.assertRaises(ReleaseRefused):
                installation.verify_issuer_key(read,ACCOUNT,arn)
        for row, delta in [(meta,dict(KeyState="Disabled")),(meta,dict(KeyUsage="ENCRYPT_DECRYPT")),
                           (public,dict(KeyId="foreign")),(public,dict(SigningAlgorithms=["ED25519_PH_SHA_512"])),
                           (public,dict(PublicKey="AAAA"))]:
            with patch.dict(row,delta), self.assertRaises(ReleaseRefused):
                installation.verify_issuer_key(read,ACCOUNT,arn)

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
        for key in ("installed", "configuration", "context_sha256", "complete", "query_sha256"):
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
        run = dict(run_id="42", backend="test/fixture.tfstate", lineage="test",
                   serial=1, stage_receipt_sha256=pin(encode(staged)))
        config = dict(schema_version=1, serving_origin=origin, expected_outcome="APPROVED", expected_claims=1,
                      expected_sends=1, browser_config_sha256=pin(runtime), fixture_sha256=pin(encode(accept_test.FIXTURE)),
                      context_sha256="c"*64, evidence_source_sha256=pin(b"reader"))
        raw = encode(dict(domain="test.invalid", issuer=issuer, repository=accept_test.TEST_REPOSITORY,
                          installed=installed, staged=staged, config=config, run=run, expires=int(time())+1800))
        def reader(args, input, **kw):
            query = parse(input)
            proof = dict(installed=installed, configuration=pin(runtime), context_sha256=config["context_sha256"], query_sha256=pin(input))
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

    def test_release_storage_requires_distinct_operator_and_versioning(self):
        target = installation.scope(BACKEND, "test.invalid", "ZTEST")
        decision = dict(target=target)
        writes = []
        def aws(service, action, **params):
            if service == "sts":
                return dict(Account=ACCOUNT, Arn=f"arn:aws:sts::{ACCOUNT}:assumed-role/{role}/private")
            self.assertNotEqual(service, "ssm")
            self.assertEqual(params["Bucket"], operator.release_bucket(target))
            writes.append(action)
            return dict(Status=status, PolicyStatus=dict(IsPublic=False))
        with patch.object(operator, "aws", aws), patch.object(private, "aws", aws):
            role = target["role"].split("/")[-1]
            with self.assertRaises(ReleaseRefused):
                operator.produce("releases", target, decision)
            self.assertFalse(writes)
            role = "ExistingFoundation"
            with self.assertRaises(ReleaseRefused):
                operator.produce("custody", target, decision)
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
