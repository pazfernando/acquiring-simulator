"""Synthetic workflow, state and release contracts; no provider clients."""
from copy import deepcopy
from contextlib import ExitStack
import json
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

import check_delivery_workflows as policy
import deploy_product as product
import provision_test as stack
import stage_test_release as staging
import terraform_test_plan as tf
import test_terraform_root as root_config
import verify_test_release as verify
from test_terraform_test_plan import BACKEND, OPTIONAL_FIXTURE, enrolled, workload_fixture
from test_deploy_test_release import ACCOUNT, DIGEST, FakeAdapters, POLICY
from verify_test_release import ReleaseRefused


from test_realm import subjects
from test_terraform_test_plan import KEY_ID
KEY = f"arn:aws:kms:us-east-2:{ACCOUNT}:key/{KEY_ID}"
ISSUER_CURVE = "ECC_NIST_EDWARDS25519"
IDS = dict(issuer_key_sha256=stack.hashlib.sha256(KEY.encode()).hexdigest(), acl_api_id="a123456789", processor_api_id="b123456789", console_distribution_id="E123456789")


def effective_review(target):
    api = f"arn:aws:execute-api:us-east-2:{ACCOUNT}:"
    role = f"arn:aws:iam::{ACCOUNT}:role/acq-sim-test-"
    return dict(target_sha256=product.binding_digest(target), valid_until=int(stack.installation.time())+1800,
                evidence_sha256="c"*64, routes={
                    api+IDS["acl_api_id"]+"/v1/GET/version": target["role"],
                    api+IDS["acl_api_id"]+"/v1/POST/console/v1/authorizations":role+"console-api",
                    api+IDS["processor_api_id"]+"/v1/POST/internal/sim-iso87a/v1/authorizations":role+"acl"},
                key=dict(arn=KEY,public_sha256="b"*64,signer=role+"issuer",verifier=role+"processor",
                         algorithm="ED25519_SHA_512"),
                denied=["other_routes_or_callers", "missing_or_wrong_source", "direct_ingress", "function_urls",
                        "alternate_integrations", "role_bypass", "other_signers", "runtime_key_administration", "grant_bypass"])


def observed_storage(test):
    observed = BACKEND | dict(backend_region="us-east-1", dependencies="c"*64)
    test.enterContext(patch.object(stack, "storage_observations", return_value=[observed]))
    return observed



def profile_fixture(test):
    observed_storage(test)
    values = workload_fixture() | OPTIONAL_FIXTURE
    profile = deepcopy({k: values[k] for k in ("keycloak_image_digest",)})
    test.enterContext(patch.object(root_config, "supply", return_value={"live": False}))
    profile["keycloak_image_digest"] = f"{ACCOUNT}.dkr.ecr.us-east-2.amazonaws.com/keycloak@sha256:" + "b"*64
    profile.update(account=BACKEND["account"], region=tf.REGION, issuer="https://auth.test.example/realms/acq-test",
                   claims=tf.IDENTITY.copy())
    services = dict(issuer_key_arn=KEY, release_role=BACKEND["role"])
    for module in (stack, verify):
        test.enterContext(patch.object(module, "bootstrap_evidence",
            side_effect=lambda key: {"identity":profile, "services":services,
                                     "realm": {"realm":"acq-test"},
                                     "subjects":subjects(ACCOUNT)}[key]))
    return profile


def environment():
    env = enrolled()
    outside = dict.fromkeys(tf.TEST_VARIABLES, "") | {"AWS_REGION": "us-east-2"}
    env["OUTSIDE_SCOPE"] = json.dumps(tf.outside_scope(outside))
    for field in tf.SUPPLIED | tf.DERIVED | tf.OPTIONAL:
        if field not in ("base_domain", "dns_zone_id"):
            env.pop(tf.input_name(field), None)
    return env | dict(CANDIDATE="101:105:" + "b"*64, GITHUB_SHA="a"*40, OPERATION="APPLY",
                      GITHUB_RUN_ID="202", GITHUB_RUN_ATTEMPT="1",
                      GITHUB_WORKFLOW_REF=stack.TEST_REPOSITORY + "/.github/workflows/deploy-product.yml@refs/heads/main")


class ProductGate(unittest.TestCase):
    def setUp(self):
        self.observed = observed_storage(self)

    def test_known_exclusions_and_contradictions(self):
        profile_fixture(self)
        observed = observed_storage(self)
        def configure():
            return stack.configure(environment(), BACKEND.copy())["legacy_state_bucket_names"]
        self.assertEqual(configure(), [])
        for history in (None, [tf.release_bucket(BACKEND)], [BACKEND["state_bucket"]],
                        [tf.console_bucket(BACKEND)], ["same", "same"]):
            with patch.dict(observed, history=history), self.assertRaises((ReleaseRefused, tf.PlanError)):
                configure()
        other = observed | dict(state_key="other", history=["fixture-historical-state"])
        with patch.object(stack, "storage_observations", return_value=[observed, other]):
            self.assertEqual(configure(), other["history"])
            for delta in (dict(backend_region="us-west-1"), dict(history=[tf.release_bucket(BACKEND)]),
                          dict(state_key=observed["state_key"]), dict(state_bucket=tf.console_bucket(BACKEND)),
                          dict(region="us-west-2"), dict(recovery_denied=False)):
                with patch.dict(other, delta), self.assertRaises((ReleaseRefused, tf.PlanError)):
                    configure()

    def test_console_reuse_and_partial_or_ambiguous_history(self):
        store = FakeAdapters()
        store.locked = True
        bundle = Path(self.enterContext(TemporaryDirectory()))
        (bundle / "console").mkdir()
        with ZipFile(bundle / "console/console.zip", "w") as archive:
            for name in staging.CONSOLE_FILES:
                archive.writestr(name, "synthetic " + name)
        args = bundle, POLICY["console_bucket"], ACCOUNT, DIGEST, {}
        listing = {}

        def aws(service, action, *options):
            raw = store.aws(service, action, *options)
            if action == "list-object-versions":
                return json.dumps(json.loads(raw) | listing)
            return raw

        self.enterContext(patch.object(staging, "aws", side_effect=aws))
        first = staging.stage_console(*args)
        original = deepcopy(store.objects)
        self.assertEqual(first, staging.stage_console(*args, expected=first["staged_console"]))
        key = next(iter(original))
        for field in ("VersionId", "ChecksumSHA256", "ContentLength", "ContentType", "ServerSideEncryption",
                      "Metadata", "CacheControl", "ContentEncoding"):
            store.objects = deepcopy(original)
            store.objects[key][field] = "different"
            with self.subTest(field=field), self.assertRaises(ReleaseRefused):
                staging.stage_console(*args, expected=first["staged_console"])
        store.objects = original.copy()
        del store.objects[key]
        with self.assertRaises(ReleaseRefused):
            staging.stage_console(*args)
        store.objects = original
        row = dict(Key=key[1], IsLatest=True, VersionId="v1")
        for listing in ({"IsTruncated": True}, {"DeleteMarkers": [row]}, {"Versions": [row, row]}):
            with self.assertRaises(ReleaseRefused):
                staging.stage_console(*args)
        self.assertEqual(store.calls.count(("s3api", "put-object")), len(staging.CONSOLE_FILES))
        listing = {}
        store.objects = {}
        with self.assertRaises(ReleaseRefused):
            staging.stage_console(*args, guard=lambda: verify.require(not store.objects, "expired"))
        self.assertEqual(len(store.objects), 1)

    def test_root_activation_is_conditional_and_rejects_partial_reuse(self):
        bundle = Path(self.enterContext(TemporaryDirectory()))
        (bundle / "console").mkdir()
        rows = {}
        with ZipFile(bundle / "console/console.zip", "w") as archive:
            for name in staging.CONSOLE_FILES:
                archive.writestr(name, name)
                rows[name] = dict(sha256_b64=staging.base64.b64encode(staging.hashlib.sha256(name.encode()).digest()).decode())
        served = {}
        def call(service, action, *args):
            self.assertEqual(service, "s3api")
            def arg(key):
                return args[args.index("--" + key) + 1]
            if action == "list-object-versions":
                key = arg("prefix")
                versions = [dict(Key=key, VersionId="v1", IsLatest=True)] if key in served else []
                return dict(Name=arg("bucket"), Prefix=key, IsTruncated=False, Versions=versions)
            key = arg("key")
            if action == "head-object":
                return served[key.removeprefix(f"releases/test/{DIGEST}/")]
            self.assertEqual(action, "put-object")
            self.assertEqual(arg("if-none-match"), "*")
            self.assertEqual(Path(arg("body")).read_text(), key)
            self.assertEqual(arg("metadata"), "release=" + DIGEST)
            served[key] = dict(VersionId="v1", ServerSideEncryption="AES256", Metadata={"release": DIGEST},
                               ChecksumSHA256=arg("checksum-sha256"), ContentType=arg("content-type"),
                               CacheControl=arg("cache-control"))
            return served[key]
        def activate():
            staging.serve_console(bundle, "fixture", ACCOUNT, DIGEST, {"staged_console": rows}, lambda: None, call)
        activate()
        self.assertEqual(list(served)[-1], "index.html")
        activate()
        del served["index.html"]
        with self.assertRaises(ReleaseRefused):
            activate()

    def test_prior_alias_requires_matching_success_marker(self):
        specs = {name: dict(configuration={"Handler": name}) for name in tf.BACKENDS}
        prefix = "fixture/product"
        versions = []
        checksum = "A"*43 + "="
        alias_revision = "first"
        def read(service, action, *args):
            if action == "head-object":
                return dict(VersionId="v1", ChecksumSHA256=proof)
            arn = args[1]
            if action == "get-alias":
                return dict(AliasArn=arn+":test", FunctionVersion="1", RevisionId=alias_revision)
            self.assertEqual(action, "get-function-configuration")
            return dict(FunctionArn=arn+":1", CodeSha256=checksum, State="Active", Handler=arn.split("-")[-1])

        with patch.object(stack, "history", return_value=(versions, [])):
            def observe():
                return product.ownership(read, (), prefix, ACCOUNT, IDS, specs)
            self.assertTrue(all(s["new"] for s in observe().values()))
            versions.extend(dict(Key=prefix+"/attempts/1/"+k, VersionId="v1", LastModified="today",
                                 IsLatest=True) for k in ("start", "success"))
            proof = product.ownership_checksum({
                name: product.installed_backend(read, ACCOUNT, IDS[name+"_api_id"], name, spec["configuration"])
                for name, spec in specs.items()})
            self.assertFalse(any(s["new"] for s in observe().values()))
            alias_revision = "replaced"
            with self.assertRaises(ReleaseRefused):
                observe()

    def test_scope_continuity(self):
        env = environment()
        product.target(env)
        with self.assertRaisesRegex(tf.PlanError, "AWS_REGION"):
            product.target(env | {"AWS_REGION": "us-east-1"})
        for name in tf.TEST_VARIABLES - {"AWS_REGION"}:
            outside = json.loads(env["OUTSIDE_SCOPE"]) | {name: tf.scope_digest(env[name])}
            with self.assertRaises(tf.PlanError):
                product.target(env | {"OUTSIDE_SCOPE": json.dumps(outside)})

    def test_terminal_scope_before_discovery(self):
        with (TemporaryDirectory() as tmp, patch.object(stack, "verify_source"),
              patch.object(stack, "federated") as discovery):
            env = environment() | dict(RUNNER_TEMP=tmp, OUTSIDE_SCOPE="")
            for phase in ("bind", "deploy"):
                with self.assertRaises(tf.PlanError):
                    product.main(env, phase)
            discovery.assert_not_called()

    def test_backend_build_requires_bound_manifest_contracts_and_classes(self):
        profile_fixture(self)
        bundle = Path(self.enterContext(TemporaryDirectory()))
        directory = bundle / "lambda"
        directory.mkdir()
        handlers = {name: f"fixture.{name}::handleRequest" for name in (*tf.BACKENDS,"issuer","network")}
        self.enterContext(patch.dict(verify.TEST_BACKEND_HANDLERS, handlers))
        inputs = stack.test_preview.basic_inputs(environment(), BACKEND)
        inputs.update(IDS, release_role=BACKEND["role"])
        archive = directory / "lambda.zip"
        manifest = directory / "artifact-manifest.json"
        release = bundle / "release-manifest.json"
        for missing in ("issuer", "network", "processor", "acl", None):
            with ZipFile(archive, "w") as output:
                for name in handlers:
                    if name != missing:
                        output.writestr(f"fixture/{name}.class", "synthetic")
            manifest.write_text(json.dumps(dict(sha256=verify.sha256(archive), test_backend_handlers=handlers,
                                                lambda_handlers_by_stack_artifact_input={})))
            release.write_text(json.dumps({"packages": {"lambda": {"manifest_sha256": verify.sha256(manifest)}}}))
            inputs["candidate"] = "101:105:" + verify.sha256(release)
            if missing:
                with self.assertRaises(ReleaseRefused):
                    verify.product_release(inputs, bundle)
        self.assertEqual(set(verify.product_release(inputs, bundle)["backends"]), set(handlers))
        runtime = verify.backend_settings(inputs)
        common = set("ENVIRONMENT TEST_ACCOUNT REGISTRY_TABLE JOURNAL_TABLE EVENT_TABLE DEMO_SUBJECT CONSOLE_SUBJECT ACL_SUBJECT OIDC_ISSUER_URL BOUNDARY BOOT_INSTANCE_ID SERVICE_DOMAIN SERVICE_API_ID".split())
        self.assertEqual(runtime["acl"]["Environment"]["Variables"].keys(),
                         common | {"VERSION_READER", "TEST_ACL_FQDN", "ENABLE_LIVE_TRACE"})
        self.assertEqual(runtime["processor"]["Environment"]["Variables"].keys(),
                         common | {"MASTERCARD_FUNCTION", "ISSUER_KEY_ARN"})
        settings = verify.bootstrap_evidence("services")
        for invalid in ({"critical_slots":8}, {"issuer_key_arn":"foreign"}):
            with patch.dict(settings, invalid), self.assertRaises(ReleaseRefused):
                verify.backend_settings(inputs)
        self.assertNotIn("Layers", runtime["processor"])
        for name in tf.BACKENDS:
            self.assertEqual(runtime[name]["Environment"]["Variables"]["SERVICE_API_ID"], IDS[name+"_api_id"])
        for name in runtime:
            self.assertNotIn("Layers", runtime[name])
            self.assertEqual("ISSUER_KEY_ARN" in runtime[name]["Environment"]["Variables"], name in ("processor","issuer"))
        self.assertTrue(product.matches_configuration(runtime["acl"],runtime["acl"]))
        self.assertFalse(product.matches_configuration(runtime["acl"] | {"Layers":[{"Arn":"legacy"}]},runtime["acl"]))
        with self.assertRaises(ReleaseRefused):
            verify.backend_settings(inputs | {"release_role": BACKEND["role"]+"foreign"})
        for path in (release, manifest, archive):
            raw = path.read_bytes()
            path.write_bytes(raw + b" ")
            with self.assertRaises(ReleaseRefused):
                verify.product_release(inputs, bundle)
            path.write_bytes(raw)

    def test_real_graph_and_conditions(self):
        path = policy.DEFAULT_TERRAFORM
        infra, _ = policy.load(path)
        caller, _ = policy.load(path.with_name("deploy-product.yml"))
        self.assertFalse(path.with_name("stage-initial-zip.yml").exists())
        self.assertNotIn("test-stage", policy.load(policy.DEFAULT_CI)[0]["jobs"])

        def valid(doc, tfdoc):
            report = policy.Report("TEST")
            policy.check_terraform(tfdoc, report)
            policy.check_product(doc, tfdoc, report)
            return all(ok for _, ok, _ in report.rows)

        self.assertTrue(valid(caller, infra))
        guard, checkout, resolve = caller["jobs"]["candidate"]["steps"]
        for target, operation, status in (("test", "PLAN", 0), ("test", "APPLY", 0), ("production", "APPLY", 1),
                                          ("TEST", "PLAN", 1), ("test", "apply", 1), ("test", "", 1)):
            result = subprocess.run(["bash", "-c", guard["run"]], env={"TRUSTED": "true", "TARGET": target, "OPERATION": operation},
                                    capture_output=True)
            self.assertEqual(result.returncode, status)
        for step in (checkout, resolve):
            self.assertNotIn("if", step)
        self.assertNotIn("if", caller["jobs"]["infrastructure"])
        for job, delta in [
            ("infrastructure", {"if": "needs.candidate.outputs.candidate != ''"}),
            ("infrastructure", {"secrets": "inherit"}),
            ("infrastructure", {"uses": "other.yml"}), ("infrastructure", {"concurrency": caller["concurrency"]}),
            ("result", {"if": "always()"}), ("result", {"outputs": {"release": "ready"}}),
            ("apply", {"if": "success()"}), ("apply", {"continue-on-error": True}),
            ("plan", {"permissions": {"contents": "write"}}), ("plan", {"environment": "other"}),
        ]:
            a, b = deepcopy(caller), deepcopy(infra)
            (a if job in a["jobs"] else b)["jobs"][job].update(delta)
            self.assertFalse(valid(a, b), job)
        for index, delta in [(-4, {"run": "true"}), (-3, {"if": "always()"}),
                             (-2, {"if": "always()"}), (-1, {"continue-on-error": True})]:
            b = deepcopy(infra)
            b["jobs"]["plan"]["steps"][index].update(delta)
            self.assertFalse(valid(caller, b))

    def test_candidate_pins_unique_push_run_and_bundle(self):
        with TemporaryDirectory() as tmp, patch.object(stack, "verify_source"), \
                patch.object(stack, "github") as lookup, patch.object(stack, "candidate_zip") as download:
            output = Path(tmp) / "out"
            env = environment() | {"RUNNER_TEMP": tmp, "GITHUB_OUTPUT": str(output)}
            download.return_value = (None, "105", "b"*64)
            for ids in ([], [101, 102]):
                lookup.return_value = {"total_count": len(ids), "workflow_runs": [{"id": n} for n in ids]}
                with self.assertRaises(ReleaseRefused):
                    product.main(env, "candidate")
                download.assert_not_called()
                self.assertFalse(output.exists())
            lookup.return_value = {"total_count": 1, "workflow_runs": [{"id": 101}]}
            product.main(env, "candidate")
            lookup.assert_called_with("actions/workflows/ci.yml/runs?branch=main&event=push&head_sha=" + env["GITHUB_SHA"])
            self.assertEqual(download.call_args.args[1:], (env["GITHUB_SHA"], "101", None, None))
            self.assertEqual(output.read_text(), "candidate=" + env["CANDIDATE"] + "\n")

    def test_caller_requires_terminal_product_success(self):
        infra, _ = policy.load(policy.DEFAULT_TERRAFORM)
        script = infra["jobs"]["result"]["steps"][0]["run"]
        for values in (("PLAN", "success", "inspected", "skipped", "skipped", ""),
                       ("APPLY", "success", "unchanged", "success", "skipped", ""),
                       ("APPLY", "success", "changed", "skipped", "success", "success")):
            env = dict(zip(("OPERATION", "PLAN", "OUTCOME", "PLAN_PRODUCT", "APPLY", "APPLY_PRODUCT"), values))
            self.assertEqual(subprocess.run(["bash", "-c", script], env=env).returncode, 0)
            for key in env:
                for value in ("failure", "cancelled", "skipped", "", "success"):
                    if value != env[key]:
                        self.assertNotEqual(subprocess.run(["bash", "-c", script],
                                                           env=env | {key: value}).returncode, 0)

    def test_exit_requires_consistent_rendered_actions(self):
        for changed in (True, False):
            plan = {"applyable": changed, "resource_changes": [
                {"change": {"actions": ["update" if changed else "no-op"]}}]}
            installs = [] if changed else None
            stack.validate_exit(2 if changed else 0, plan, installs)
            for status in (None, 1, 3, False, 0 if changed else 2):
                with self.assertRaises(ReleaseRefused):
                    stack.validate_exit(status, plan, installs)
            with self.assertRaises(ReleaseRefused):
                stack.validate_exit(2 if changed else 0, plan | {"output_changes": {"id": {"actions": ["delete"]}}},
                                    installs)

    def test_exact_two_branches_and_stale_or_ambiguous_handoff(self):
        env = environment()
        review = "c"*64
        state = {"resources": IDS, "serial": 1234, "lineage": "private", "version": "hidden"}
        noop = product.receipt(env, state, "unchanged", "", {"version": "v1"})
        applied = product.receipt(env, state, "applied", review, {"version": "v1"})
        fields = dict(STACK="success", READY="", REVIEW="")
        saved = env | dict(STACK="success", GITHUB_JOB="plan", OUTCOME="changed", RELEASE="",
                           READY="true", REVIEW=review)
        self.assertIsNone(product.terminal(saved))
        for delta in ({"READY": ""}, {"REVIEW": ""}, {"RELEASE": noop}):
            with self.assertRaises(ReleaseRefused):
                product.terminal(saved | delta)
        for raw, branch in [
            (noop, dict(GITHUB_JOB="plan", OUTCOME="unchanged", RELEASE=noop)),
            (applied, dict(GITHUB_JOB="apply", OUTCOME="applied", RELEASE=applied,
                           REVIEW_DIGEST=review)),
        ]:
            case = env | fields | branch
            repo = {"id": 1464183820}
            run = dict(id=202, event="workflow_dispatch", head_branch="main", head_sha=env["GITHUB_SHA"],
                       path=".github/workflows/deploy-product.yml", run_attempt=1, status="in_progress",
                       conclusion=None, repository=repo, head_repository=repo,
                       actor=dict(type="User", id=819418, login="fixture-owner"))
            with patch.object(stack, "github", return_value=run) as lookup:
                self.assertEqual(product.terminal(case), json.loads(raw))
                lookup.assert_called_once_with("actions/runs/202")
                for change in (dict(dependencies="d"*64), dict(backend_region="us-west-1"),
                               dict(history=["previous-bucket"])):
                    with patch.dict(self.observed, change), self.assertRaisesRegex(ReleaseRefused, "wrong stack receipt"):
                        product.terminal(case)
                run.update(status="completed", conclusion="cancelled")
                with self.assertRaisesRegex(ReleaseRefused, "invalid current run"):
                    product.terminal(case)
            self.assertNotIn("private", raw)
            for k, v in (fields | branch).items():
                with self.assertRaises((ValueError, ReleaseRefused)):
                    product.terminal(case | {k: "" if v else "unexpected"})
            for delta in ({"STACK": "failure"}, {"STACK": "cancelled"}, {"STACK": "skipped"},
                          {"OPERATION": "PLAN"}, {"REVIEW_DIGEST": "a"*64},
                          {"RELEASE": applied if raw == noop else noop}):
                with self.assertRaises(ReleaseRefused):
                    product.terminal(case | delta)
            for key in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
                with self.assertRaisesRegex(ReleaseRefused, "session not cleared"):
                    product.main(case | {key: "fixture"}, "bind")
            for delta in ({"GITHUB_RUN_ID": "other"}, {"GITHUB_RUN_ATTEMPT": "2"},
                          {"GITHUB_SHA": "e"*40}, {"CANDIDATE": "101:106:" + "b"*64},
                          {"BASE_DOMAIN": "other.example"}, {"DNS_ZONE_ID": "ZOTHER"}):
                with self.assertRaises(ReleaseRefused):
                    product.validate(case | delta, raw)
            for delta in ({"issued": 0}, {"issued": 10**12}, {"outcome": "diagnostic"},
                          {"extra": "not allowed"}, {"acl_api_id": IDS["processor_api_id"]}):
                with self.assertRaises(ReleaseRefused):
                    product.validate(case, json.dumps(json.loads(raw) | delta))

    def test_effective_review_excludes_bypass_and_wrong_signer(self):
        target = dict(account=ACCOUNT,role=BACKEND["role"])
        review = effective_review(target)
        installed = dict(target=target,access_review=review,issuer_key_arn=KEY,public_sha256="b"*64)
        check = stack.installation.check_access_review
        check(installed, IDS)
        for delta in (dict(valid_until=0),dict(denied=review["denied"][:-1]),dict(routes=review["routes"]|{"*":"*"}),
                      dict(key=review["key"]|dict(signer=review["key"]["verifier"])),dict(target_sha256="d"*64)):
            with patch.dict(review,delta), self.assertRaises(ReleaseRefused):
                check(installed,IDS)
        with self.assertRaises(ReleaseRefused):
            check(installed,IDS|dict(acl_api_id="z123456789"))

    def test_actual_outputs_only(self):
        binding = BACKEND | {"base_domain": "test.example"}
        snapshot = {"outputs": {}, "resources": []}
        for field, value in (IDS | {"console_bucket_name": tf.console_bucket(BACKEND)}).items():
            snapshot["outputs"][field] = dict(value=value, type="string", sensitive=False)
            if field == "issuer_key_sha256":
                continue
            api = field.endswith("_api_id")
            snapshot["resources"].append(dict(
                module="module.mtls_" + field.split("_")[0] if api else "module.console",
                mode="managed", name="this" if api else "console",
                type="aws_api_gateway_rest_api" if api else (
                    "aws_s3_bucket" if "bucket" in field else "aws_cloudfront_distribution"),
                instances=[dict(attributes={"id": value})]))
            if api:
                name = field.split("_")[0]
                snapshot["resources"][-1]["instances"][0]["attributes"].update(
                    name=f"acq-sim-test-{name}-mtls", disable_execute_api_endpoint=True, root_resource_id="root",
                    binary_media_types=["application/octet-stream"] if name == "processor" else [])
                def add(kind, label, **attrs):
                    snapshot["resources"].append(dict(module="module.mtls_" + name, mode="managed",
                        type="aws_api_gateway_" + kind, name=label,
                        instances=[dict(attributes=dict(rest_api_id=value, **attrs))]))
                add("integration", "proxy", type="AWS_PROXY", uri=tf.backend_uri(BACKEND["account"], name),
                    resource_id="proxy", http_method="POST", integration_http_method="POST")
                add("resource", "proxy", id="proxy", parent_id="root", path_part="{proxy+}", path="/{proxy+}")
                add("method", "proxy_any", resource_id="proxy", http_method="POST", authorization="AWS_IAM")
        snapshot["resources"].append(dict(mode="managed", type="aws_kms_key", name="issuer",
            instances=[dict(attributes=dict(arn=KEY, key_usage="SIGN_VERIFY", customer_master_key_spec=ISSUER_CURVE,
                                           is_enabled=True, multi_region=False))]))
        for backend in tf.BACKENDS:
            api_id = IDS[backend+"_api_id"]
            host = backend + ".test.example"
            for kind, attrs in (
                    ("stage", dict(rest_api_id=api_id, stage_name="v1", deployment_id=backend)),
                    ("deployment", dict(rest_api_id=api_id, id=backend)),
                    ("domain_name", dict(domain_name=host)),
                    ("base_path_mapping", dict(api_id=api_id, stage_name="v1", domain_name=host, base_path=""))):
                snapshot["resources"].append(dict(module="module.mtls_"+backend, mode="managed",
                    type="aws_api_gateway_"+kind, name="this", instances=[dict(attributes=attrs)]))
            role = f"arn:aws:iam::{ACCOUNT}:role/acq-sim-test-{backend}"
            snapshot["outputs"][backend+"_role_arn"] = dict(value=role, type="string", sensitive=False)
            snapshot["resources"].append(dict(module="module.mtls_"+backend, mode="managed",
                type="aws_iam_role", name="backend", instances=[dict(attributes={"arn":role})]))
            producer = "issuer" if backend == "acl" else "network"
            snapshot["resources"].append(dict(module="module.mtls_"+backend, mode="managed",
                type="aws_iam_role", name="producer", instances=[dict(attributes={
                    "arn": f"arn:aws:iam::{ACCOUNT}:role/acq-sim-test-{producer}"})]))
        api = IDS["acl_api_id"]
        snapshot["outputs"]["version_read_arn"] = dict(type="string", sensitive=False,
            value=f"arn:aws:execute-api:us-east-2:{ACCOUNT}:{api}/v1/GET/version")
        for kind, attrs in (("resource",dict(id="v",path_part="version",path="/version",parent_id="root")),
                ("method",dict(resource_id="v",http_method="GET",authorization="AWS_IAM")),
                ("integration",dict(resource_id="v",http_method="GET",integration_http_method="POST",
                                    type="AWS_PROXY",uri=tf.backend_uri(ACCOUNT,"acl")))):
            snapshot["resources"].append(dict(module="module.mtls_acl", mode="managed",
                type="aws_api_gateway_"+kind, name="version",
                instances=[dict(index_key=0,attributes=dict(rest_api_id=api,**attrs))]))
        self.assertEqual(tf.release_outputs(snapshot, binding), IDS)
        self.assertEqual(tf.release_outputs(snapshot, BACKEND, writer_base="test.example"), IDS)
        with self.assertRaises(tf.PlanError):
            tf.release_outputs(snapshot, BACKEND)
        with self.assertRaises(tf.PlanError):
            tf.release_outputs(snapshot, binding, writer_base="other.example")
        with self.assertRaises(tf.PlanError):
            tf.release_outputs(snapshot, BACKEND, writer_base="other.example")
        for swap_domains in (False, True):
            bad = deepcopy(snapshot)
            for row in bad["resources"]:
                if row["type"] == "aws_api_gateway_base_path_mapping" or (
                        swap_domains and row["type"] == "aws_api_gateway_domain_name"):
                    other = "processor" if row["module"] == "module.mtls_acl" else "acl"
                    row["instances"][0]["attributes"]["domain_name"] = other + ".test.example"
            with self.subTest(swap_domains=swap_domains), self.assertRaises(tf.PlanError):
                tf.release_outputs(bad, binding)
        for row in snapshot["resources"]:
            kind = row["type"].removeprefix("aws_api_gateway_")
            if kind in ("domain_name", "base_path_mapping"):
                with patch.dict(row["instances"][0]["attributes"]) as attrs, self.assertRaises(tf.PlanError):
                    del attrs["domain_name"]
                    tf.release_outputs(snapshot, binding)
                with patch.dict(row, instances=row["instances"] * 2), self.assertRaises(tf.PlanError):
                    tf.release_outputs(snapshot, binding)
            if kind == "rest_api" and row["module"] == "module.mtls_processor":
                with patch.dict(row["instances"][0]["attributes"], binary_media_types=[]), self.assertRaises(tf.PlanError):
                    tf.release_outputs(snapshot, binding)
            for field in {"rest_api": ("id","root_resource_id","name","disable_execute_api_endpoint"),
                          "aws_iam_role": ("arn",),
                          "stage": ("rest_api_id","stage_name","deployment_id","canary_settings"),
                          "domain_name": ("domain_name",),
                          "base_path_mapping": ("api_id","stage_name","base_path","domain_name"),
                          "deployment": ("rest_api_id","id"),
                          "method": ("authorizer_id","authorization","http_method","resource_id","rest_api_id"),
                          "resource": ("path","path_part","parent_id","rest_api_id"),
                          "integration": ("http_method","integration_http_method","resource_id","rest_api_id","uri")
                          }.get(kind, ()):
                with self.subTest(kind=kind, field=field, name=row["name"], module=row["module"]), \
                        patch.dict(row["instances"][0]["attributes"], {field:"foreign"}), self.assertRaises(tf.PlanError):
                    tf.release_outputs(snapshot, binding)
            if kind in ("stage","method","integration","resource","domain_name","base_path_mapping"):
                for extra in (True,False):
                    bad = deepcopy(snapshot)
                    if extra:
                        bad["resources"].append(row | dict(name="extra"))
                    else:
                        bad["resources"].remove(row)
                    with self.assertRaises(tf.PlanError):
                        tf.release_outputs(bad, binding)
        bad = deepcopy(snapshot)
        bad["resources"].append(dict(module="module.mtls_acl", mode="managed",
            type="aws_api_gateway_authorizer", name="foreign", instances=[dict(attributes=dict(rest_api_id=api))]))
        with self.assertRaises(tf.PlanError):
            tf.release_outputs(bad, binding)
        bad = deepcopy(snapshot)
        for row in deepcopy(snapshot["resources"][-3:]):
            row["module"] = "module.mtls_processor"
            attrs = row["instances"][0]["attributes"]
            attrs["rest_api_id"] = IDS["processor_api_id"]
            if "uri" in attrs:
                attrs["uri"] = tf.backend_uri(ACCOUNT,"processor")
            bad["resources"].append(row)
        with self.assertRaises(tf.PlanError):
            tf.release_outputs(bad, binding)
        for key in ("acl_role_arn", "processor_role_arn", "version_read_arn"):
            raw = deepcopy(snapshot)
            output = raw["outputs"][key]
            del output["sensitive"]
            self.assertEqual(tf.release_outputs(raw, binding), IDS)
            for change in (dict(sensitive=True), dict(sensitive=0), dict(sensitive=None),
                           dict(type="number"), dict(value="other"), dict(extra=False)):
                with patch.dict(output, change), self.assertRaises(tf.PlanError):
                    tf.release_outputs(raw, binding)
        bad = deepcopy(snapshot)
        bad["resources"][-2]["instances"][0]["attributes"]["authorization"] = "NONE"
        with self.assertRaises(tf.PlanError):
            tf.release_outputs(bad, binding)
        for index in range(10):
            for delta in (dict(status="invalid"), dict(index_key=0), dict(deposed="old")):
                bad = deepcopy(snapshot)
                bad["resources"][index]["instances"][0].update(delta)
                with self.assertRaises(tf.PlanError):
                    tf.release_outputs(bad, binding)
        for index, fields in [(1, ("http_method", "integration_http_method", "resource_id", "rest_api_id")),
                              (2, ("parent_id", "path_part")), (3, ("authorization", "authorizer_id", "http_method")),
                              (10, ("arn", "key_usage", "customer_master_key_spec", "is_enabled", "multi_region"))]:
            for key in fields:
                bad = deepcopy(snapshot)
                bad["resources"][index]["instances"][0]["attributes"][key] = "GET"
                with self.assertRaises(tf.PlanError):
                    tf.release_outputs(bad, binding)
        for field in snapshot["outputs"]:
            for delta in (dict(sensitive=True), dict(value="mismatch"), dict(type="number")):
                bad = deepcopy(snapshot)
                bad["outputs"][field].update(delta)
                with self.assertRaises(tf.PlanError):
                    tf.release_outputs(bad, binding)
        snapshot["resources"][1]["instances"][0]["attributes"]["uri"] = "foreign"
        with self.assertRaises(tf.PlanError):
            tf.release_outputs(snapshot, binding)

    def test_full_route_never_uses_foundation_or_manual_inputs(self):
        env = environment()
        with self.assertRaisesRegex(ReleaseRefused, "bootstrap evidence.*Keycloak"):
            stack.configure(env, BACKEND.copy())
        for delta in ({"CANDIDATE": ""}, {"CANDIDATE": "invalid"}, {"GITHUB_WORKFLOW_REF": "terraform.yml"}):
            with self.assertRaises((ReleaseRefused, tf.PlanError)):
                stack.configure(env | delta, BACKEND.copy())
        profile = profile_fixture(self)
        binding = BACKEND.copy()
        inputs = stack.configure(env, binding)
        retired = enrolled(OPTIONAL_FIXTURE) | {"PRIVATE_BUCKET": "manual", "LEGACY_STATE_BUCKET_NAMES": "[]",
                                               "LAMBDA_PACKAGE": "invalid", "HISTORY_CURSOR": "ignored",
                                               "ENABLE_LIVE_TRACE": "true", "KEYCLOAK_IMAGE_DIGEST": "foreign"}
        retired.update({name.upper()+"_FQDN": name+".production.example.org" for name in tf.DOMAINS})
        self.assertEqual(stack.configure(retired | env, BACKEND.copy()), inputs)
        self.assertEqual({v for k, v in inputs.items() if k.endswith("_fqdn")},
                         {name + ".test.example" for name in ("acl", "processor", "auth", "api", "ws", "console")})
        self.assertEqual(binding["product"], env["CANDIDATE"])
        self.assertNotIn("preview", binding)
        self.assertNotIn("test_service_subjects", inputs)
        self.assertEqual(profile["issuer"], f"https://{inputs['auth_fqdn']}/realms/acq-test")
        self.assertEqual(profile["claims"], {key: inputs[key] for key in tf.IDENTITY})
        with self.assertRaisesRegex(ReleaseRefused, "registered claims") as error:
            stack.configure(env | {"BASE_DOMAIN": "private.example"}, BACKEND.copy())
        self.assertNotIn("private.example", str(error.exception))
        with patch.dict(profile, claims=tf.IDENTITY | {"acl_audience": "other"}), \
                self.assertRaisesRegex(ReleaseRefused, "registered claims"):
            stack.configure(env, BACKEND.copy())
        for name in tf.BACKENDS:
            self.assertTrue(inputs[name + "_backend_lambda_invoke_arn"].endswith(f"{name}:test/invocations"))
        for delta in (dict(issuer="foreign"), dict(claims={}), dict(trust={}),
                      dict(account="999999999999"), dict(region="us-east-1")):
            with patch.dict(profile, delta), self.assertRaises(ReleaseRefused):
                stack.configure(env, BACKEND.copy())
        with TemporaryDirectory() as tmp, patch.object(stack, "candidate_zip") as package:
            stack.configure(env | {"GITHUB_JOB": "apply", "RUNNER_TEMP": tmp}, BACKEND.copy())
            package.assert_not_called()
        with TemporaryDirectory() as tmp:
            root = stack.materialize(Path(tmp))
            self.assertIn("module.mtls_acl.api_id", (root / "product.tf").read_text())
            self.assertNotIn('resource "aws_lambda_permission" "backend"', (Path(tmp)/"modules/mtls/main.tf").read_text())

    def test_private_reuse_requires_effective_and_resource_policy_checks(self):
        from test_installation import invocation_fixture
        target = dict(account=ACCOUNT,role=BACKEND["role"])
        review = invocation_fixture(target)
        enrollment = dict(target=target, invocation_review=review, expires=review["valid_until"])
        self.enterContext(patch.object(stack, "bootstrap_evidence", return_value=(enrollment, 1)))
        message = (b"An error occurred (ResourceNotFoundException) when calling the GetPolicy operation: "
                   b"The resource you requested does not exist.")
        package = dict(bucket="fixture", key="key", version="zip", sha256_b64="checksum")
        for name in ("issuer", "network"):
            arn = f"arn:aws:lambda:us-east-2:{ACCOUNT}:function:acq-sim-test-{name}"
            config = dict(Role=f"arn:aws:iam::{ACCOUNT}:role/acq-sim-test-{name}", Handler=name, Runtime="java25")
            spec = dict(new=False, configuration=config, version="1", revision="alias",
                        previous_sha256_b64="checksum", sha256_b64="checksum")
            writes = []

            def call(service, action, *args):
                if action == "get-parameter":
                    return dict(Parameter=dict(Name=args[1], ARN=f"arn:aws:ssm:us-east-2:{ACCOUNT}:parameter{args[1]}",
                                               Type="String", Version=1, Value=json.dumps(enrollment)))
                if action == "get-policy":
                    reads.append(args[-1] if "--qualifier" in args else None)
                    if len(reads) == fail_at:
                        if isinstance(fault, bytes):
                            raise subprocess.CalledProcessError(254, "fixture", stderr=fault)
                        return fault
                    raise subprocess.CalledProcessError(254, "fixture", stderr=message)
                if action in ("create-function", "create-alias"):
                    writes.append(action)
                    return {"Version": "1"}
                if action == "get-alias":
                    return dict(AliasArn=arn+":test", FunctionVersion="1", RevisionId="alias")
                if action == "get-function-configuration":
                    return config | dict(FunctionArn=arn+(":1" if "--qualifier" in args else ""),
                                         State="Active", LastUpdateStatus="Successful", CodeSha256="checksum")
                self.assertEqual(action, "wait")

            def reuse():
                return product.install(call, ACCOUNT, None, name, spec, package, lambda: None)
            fail_at, reads = 0, []
            self.assertEqual(reuse()["version"], "1")
            self.assertEqual(reads, [None, "test", "1"]*2)
            for fail_at in range(1, 7):
                for fault in ({}, {"Policy": '{"Statement":[{"Principal":"*","Effect":"Allow"}]}'},
                              b"AccessDeniedException", message+b" ambiguous"):
                    reads = []
                    with self.assertRaises(ReleaseRefused):
                        reuse()
                    self.assertEqual(len(reads), fail_at)
            for grant in review["only_allowed"].values():
                for change in (dict(source=""), dict(role=config["Role"]+"-other")):
                    with patch.dict(grant, change), self.assertRaises(ReleaseRefused):
                        reuse()
            self.assertFalse(writes)
            with patch.dict(spec, new=True):
                with patch.dict(review, valid_until=0), self.assertRaises(ReleaseRefused):
                    reuse()
                self.assertFalse(writes)
                fail_at, reads, fault = 3, [], {"Policy": '{"Statement":[{"Principal":"*"}]}'}
                with self.assertRaises(ReleaseRefused):
                    reuse()
                self.assertEqual(writes, ["create-function", "create-alias"])
                self.assertEqual(reads, [None, "test", "1"])

    def test_private_authority_at_code_and_alias_writes(self):
        from test_installation import invocation_fixture
        target = stack.installation.scope(BACKEND, "test.example", "ZFIXTURE")
        package = dict(bucket="fixture", key="key", version="zip", sha256_b64="new")
        absent = (b"An error occurred (ResourceNotFoundException) when calling the GetPolicy operation: "
                  b"The resource you requested does not exist.")

        def exercise(name, new, boundary, fault):
            arn = f"arn:aws:lambda:us-east-2:{ACCOUNT}:function:acq-sim-test-{name}"
            config = dict(Role=f"arn:aws:iam::{ACCOUNT}:role/test-{name}", Handler=name, Runtime="java25")
            spec = dict(new=new, configuration=config, version="1", revision="alias",
                        previous_sha256_b64="old", sha256_b64="new")
            review = invocation_fixture(target) | {"valid_until": 1005 if fault == "review" else 2000}
            installed = dict(target=target, invocation_review=review, expires=1005 if fault == "expiry" else 3100)
            writes = []
            changed = False

            def advance(step):
                nonlocal changed
                changed |= step == boundary

            def call(service, action, *args):
                if action == "get-parameter":
                    self.assertEqual(args, ("--name", "/test/acq/"+stack.installation.digest(target)+"/enrollment",
                                            "--no-with-decryption"))
                    current = deepcopy(installed)
                    if changed and fault == "target":
                        current["target"]["domain"] = "other.invalid"
                    if changed and fault == "evidence":
                        current["invocation_review"]["evidence_sha256"] = "b"*64
                    return dict(Parameter=dict(Name=args[1], ARN=f"arn:aws:ssm:us-east-2:{ACCOUNT}:parameter{args[1]}",
                                               Type="String", Version=2 if changed and fault == "generation" else 1,
                                               Value=json.dumps(current)))
                if action == "get-policy":
                    raise subprocess.CalledProcessError(254, "fixture", stderr=absent)
                if action == "get-alias":
                    return dict(AliasArn=arn+":test", FunctionVersion="2" if len(writes) == 2 else "1",
                                RevisionId="alias")
                if action == "get-function-configuration":
                    if "--qualifier" not in args:
                        advance("preparation")
                        return config | dict(FunctionArn=arn, State="Active", LastUpdateStatus="Successful",
                                             CodeSha256="old", RevisionId="function")
                    return config | dict(FunctionArn=arn+":"+args[-1], State="Active",
                                         CodeSha256="new" if args[-1] == "2" else "old")
                if action == "wait":
                    advance("wait")
                    return
                self.assertIn(action, ("create-function", "update-function-code", "create-alias", "update-alias"))
                writes.append(action)
                return {"Version": "2"}

            def clock():
                return 1010 if changed else 1000

            def install():
                return product.install(call, ACCOUNT, None, name, spec, package, lambda: advance("refresh"))

            with (patch.object(stack, "bootstrap_evidence", return_value=(installed, 1)),
                  patch.object(product, "time", clock), patch.object(stack.installation, "time", clock)):
                expected = ["create-function", "create-alias"] if new else ["update-function-code", "update-alias"]
                if fault:
                    with self.assertRaisesRegex(ReleaseRefused, "private enrollment changed|private invocation evidence"):
                        install()
                    self.assertEqual(writes, [] if boundary == "preparation" else expected[:1])
                else:
                    self.assertEqual(install()["version"], "2")
                    self.assertEqual(writes, expected)
                self.assertTrue(changed)

        for name in ("issuer", "network"):
            for new in (True, False):
                for boundary in (("wait", "refresh") if new else ("preparation", "wait", "refresh")):
                    for fault in ("generation", "target", "evidence", "review", "expiry", None):
                        with self.subTest(name=name, new=new, boundary=boundary, fault=fault):
                            exercise(name, new, boundary, fault)

    def test_backend_create_and_revision_guarded_update(self):
        account = BACKEND["account"]
        arn = f"arn:aws:lambda:us-east-2:{account}:function:acq-sim-test-acl"
        config = dict(Role=f"arn:aws:iam::{account}:role/test-acl", Handler="fixture", Runtime="java25")
        package = dict(bucket="artifacts", key="immutable", version="v1", sha256_b64="checksum")
        for new in (True, False):
            calls = []
            spec = dict(configuration=config, new=new, version="1", revision="alias", previous_sha256_b64="previous",
                        sha256_b64="checksum")

            def call(service, action, *args):
                self.assertEqual(service, "lambda")
                calls.append(action)
                if action == "get-function-configuration":
                    published = "--qualifier" in args
                    return config | dict(State="Active", LastUpdateStatus="Successful", RevisionId="code",
                                         FunctionArn=arn + (":2" if published else ""),
                                         CodeSha256="checksum" if published else "previous")
                if action == "get-alias":
                    return dict(AliasArn=arn + ":test", RevisionId="alias",
                                FunctionVersion="2" if new or "update-alias" in calls else "1")
                if action == "get-policy":
                    source = f"arn:aws:execute-api:us-east-2:{account}:{IDS['acl_api_id']}/v1/"
                    return dict(Policy=json.dumps({"Statement": [dict(Sid=sid, Effect="Allow",
                        Principal={"Service": "apigateway.amazonaws.com"}, Action="lambda:InvokeFunction",
                        Resource=arn + ":test", Condition={"ArnLike": {"AWS:SourceArn": source + path}})
                        for sid,path in (("AllowBackendInvoke","POST/console/v1/authorizations"),
                                         ("AllowVersionRead","GET/version"))]}))
                if action.startswith("update"):
                    self.assertIn("--revision-id", args)
                return {"Version": "2"}

            product.install(call, account, IDS["acl_api_id"], "acl", spec, package, lambda: None)
            self.assertIn("create-function" if new else "update-function-code", calls)
            self.assertIn("add-permission" if new else "update-alias", calls)
            with self.assertRaises(ReleaseRefused):
                product.install(call, account, IDS["acl_api_id"], "acl", spec, package | {"sha256_b64": "other"}, lambda: None)

    def test_product_sequence_stops_on_state_lambda_console_or_smoke_failure(self):
        env = environment()
        state = dict(resources=IDS, serial=2, lineage="fixture", version="one")
        package = {"version": "zip-version"}
        env["RELEASE"] = product.receipt(env, state, "unchanged", "", package)
        data = product.validate(env, env["RELEASE"])
        runtime = {"backends": {"issuer": {}, "network": {}, "acl": {}, "processor": {}}}

        self.enterContext(patch.object(stack, "plan_retention", return_value="current"))

        def aws(service, action, *args):
            if action == "put-object":
                return json.dumps(dict(VersionId="unexpected", ServerSideEncryption="AES256",
                                       ChecksumSHA256=args[-1]))
            if action == "get-bucket-location":
                return json.dumps({"LocationConstraint": None})
            if service == "sts":
                return json.dumps({"Account": BACKEND["account"], "Arn":
                    f"arn:aws:sts::{BACKEND['account']}:assumed-role/FixtureWriter/test-release"})
            self.assertEqual((service, action), ("cloudfront", "get-distribution"))
            self.assertEqual(args[-1], IDS["console_distribution_id"])
            return json.dumps({"Distribution": {"Id": args[-1], "Status": "Deployed",
                "DistributionConfig": {"Aliases": {"Items": ["console.test.example"]}}}})

        sequence = ["issuer", "network", "processor", "acl", "console", "serve", "smoke", "verified"]
        for failure in [None, "state", "preflight", "reservation", "task", "access", *sequence]:
            events = []

            def record(name):
                events.append(name)
                if failure == name:
                    raise ReleaseRefused("fixture failure")

            def install(call, account, api, backend, spec, artifact, refresh):
                self.assertEqual(api, IDS.get(backend + "_api_id"))
                self.assertEqual(artifact, package)
                record(backend)
                return dict(arn=backend, version="1")

            with self.subTest(failure=failure), TemporaryDirectory() as tmp, ExitStack() as mocks:
                def mock(module, name, **kwargs):
                    return mocks.enter_context(patch.object(module, name, **kwargs))

                mock(product, "aws", side_effect=aws)
                from test_installation import invocation_fixture
                target = dict(account=ACCOUNT,role=BACKEND["role"])
                enrollment = dict(target=target, access_review=effective_review(target), invocation_review=invocation_fixture(target), expires=product.time()+300,
                                  issuer_key_arn=KEY, public_sha256="b"*64, task="original")
                def task(*args):
                    if failure == "access":
                        enrollment["access_review"]["valid_until"] = 0
                    return "replacement" if failure == "task" else "original"
                mock(stack.installation, "verify_task", side_effect=task)
                mock(stack, "bootstrap_evidence", return_value=(enrollment,1))
                mock(product, "parameter", return_value=(enrollment,1))
                mock(stack.installation, "verify_issuer_key", return_value="b"*64)
                mock(stack, "verify_private_bucket")
                mock(stack, "check_attempts")
                mock(stack, "candidate_run", return_value="101")
                mock(stack, "require_current_main")
                mock(stack, "observe_backend", return_value=state | {"serial": 3} if failure == "state" else state)
                publication = mock(product, "stage", return_value=package | {"run": "101", "artifact_id": "105"})
                marker = mock(stack, "put_once", return_value={"ChecksumSHA256": "verified"},
                              side_effect=stack.put_once if failure == "reservation" else None)
                mock(product, "install", side_effect=install)
                mock(product, "private_grants")
                mock(product, "ownership", side_effect=lambda *args: args[-1])
                mock(product, "inspect_console", return_value={},
                     side_effect=ReleaseRefused("conflict") if failure == "preflight" else None)
                mock(product, "stage_console", side_effect=lambda *args, **kw: record("console"))
                mock(product, "serve_console", side_effect=lambda *args: record("serve"))
                mock(product, "check_payloads")
                staged = mock(product, "check_staged_payloads")
                mock(product, "check_runner_cutover", side_effect=lambda *args, **kwargs: record("verified"))
                args = (env, BACKEND, data, runtime, lambda *args: record("smoke"), Path(tmp))
                if failure:
                    with self.assertRaises(ReleaseRefused):
                        product.deploy(*args)
                    early = failure in ("state", "preflight", "task", "access")
                    self.assertEqual(events, [] if early or failure == "reservation" else sequence[:sequence.index(failure)+1])
                    self.assertEqual(marker.call_count, 0 if early else 1)
                else:
                    product.deploy(*args)
                    self.assertIs(publication.call_args.kwargs["publish"], False)
                    self.assertEqual(events, sequence)
                    self.assertTrue(marker.call_args.args[2].endswith("/success"))
                    start = marker.call_args_list[0].args[2]
                    self.assertEqual(staged.call_args.args[0].reservation, stack.fingerprint([start, "verified"]))

    def test_expiry_at_effect_boundaries(self):
        self.enterContext(patch.object(product, "private_authority"))
        self.enterContext(patch.object(product, "private_grants"))
        state = dict(resources=IDS, serial=2, lineage="fixture", version="one")
        config = dict(Role=f"arn:aws:iam::{ACCOUNT}:role/test", Handler="fixture", Runtime="java25")
        package = dict(version="zip", bucket="fixture", key="key", sha256_b64="checksum")
        spec = dict(configuration=config, new=True, sha256_b64="checksum")
        runtime = {"backends": dict.fromkeys((*tf.BACKENDS,"issuer","network"), spec)}
        work = Path(self.enterContext(TemporaryDirectory()))
        clock = self.enterContext(patch.object(product, "time"))
        from test_installation import invocation_fixture
        target = dict(account=ACCOUNT,role=BACKEND["role"])
        enrollment = dict(target=target, access_review=effective_review(target), invocation_review=invocation_fixture(target), expires=3000,
                          issuer_key_arn=KEY, public_sha256="b"*64, task="original")
        running = self.enterContext(patch.object(stack.installation,"verify_task",return_value="original"))
        self.enterContext(patch.object(stack,"bootstrap_evidence",return_value=(enrollment,1)))
        self.enterContext(patch.object(product,"parameter",return_value=(enrollment,1)))
        self.enterContext(patch.object(stack.installation,"verify_issuer_key",return_value="b"*64))
        for name in ("verify_private_bucket", "check_attempts", "require_current_main"):
            self.enterContext(patch.object(stack, name))
        self.enterContext(patch.object(stack, "candidate_run", return_value="101"))
        self.enterContext(patch.object(product, "stage", side_effect=lambda *a, **k:
                                      package | dict(run="101", artifact_id="105")))
        self.enterContext(patch.object(product, "inspect_console", return_value={}))
        self.enterContext(patch.object(product, "check_staged_payloads"))
        self.enterContext(patch.object(product, "check_payloads"))

        def delay(point):
            if point == stop:
                clock.return_value = expiry

        def observe(*args):
            delay("state" if not writes else "after-start")
            return state

        self.enterContext(patch.object(stack, "plan_retention", return_value=True))

        def aws(service, action, *args):
            if action == "get-bucket-location":
                return json.dumps({"LocationConstraint": None})
            if service == "sts":
                return FakeAdapters().aws(service, action, *args)
            if service == "cloudfront":
                return json.dumps({"Distribution": {"Id": args[-1], "Status": "Deployed",
                    "DistributionConfig": {"Aliases": {"Items": ["console.test.example"]}}}})
            if service == "s3api":
                writes.append(args[args.index("--key")+1].split("/")[-1])
                return json.dumps(dict(ServerSideEncryption="AES256", VersionId="v1", ChecksumSHA256=args[-1]))
            arn = args[args.index("--function-name")+1]
            if action == "wait":
                delay("wait")
                if stop == "replace-task":
                    running.return_value = "replacement"
                if stop == "expire-access":
                    review_clock.return_value = enrollment["access_review"]["valid_until"]
                return ""
            if action == "get-function-configuration":
                if "--qualifier" not in args:
                    delay("before-update")
                    return json.dumps(config | dict(FunctionArn=arn, State="Active", LastUpdateStatus="Successful",
                                                    CodeSha256="previous", RevisionId="revision"))
                return json.dumps(config | dict(FunctionArn=arn+":2", State="Active", CodeSha256="checksum"))
            if action == "get-alias":
                return json.dumps(dict(AliasArn=arn+":test", RevisionId="alias",
                                       FunctionVersion="2" if spec["new"] else "1"))
            if action == "get-policy":
                return json.dumps({"Policy": json.dumps({"Statement": grant[arn]})})
            writes.append(action)
            delay(action)
            if action == "add-permission":
                grant.setdefault(arn, []).append(dict(Sid=args[args.index("--statement-id")+1], Effect="Allow", Principal={"Service": "apigateway.amazonaws.com"},
                             Action="lambda:InvokeFunction", Resource=arn+":test",
                             Condition={"ArnLike": {"AWS:SourceArn": args[-1]}}))
            return '{"Version":"2"}'

        self.enterContext(patch.object(stack, "observe_backend", side_effect=observe))
        self.enterContext(patch.object(product, "aws", side_effect=aws))
        self.enterContext(patch.object(product, "stage_console", side_effect=lambda *a, **k: delay("console")))
        self.enterContext(patch.object(product, "serve_console"))
        self.enterContext(patch.object(product, "ownership", side_effect=lambda *args: args[-1]))
        self.enterContext(patch.object(product, "check_runner_cutover", side_effect=lambda *a, **k: delay("verified")))
        full = (["start"] + ["create-function", "create-alias"]*2
                + ["create-function", "create-alias", "add-permission"]*2 + ["add-permission", "smoke", "success"])
        for outcome in ("unchanged", "applied"):
            clock.return_value = 1000
            env = environment()
            env["RELEASE"] = product.receipt(env, state, outcome, "" if outcome == "unchanged" else "b"*64, package)
            data = product.validate(env, env["RELEASE"])
            for stop, count in (("state", 0), ("after-start", 1), ("wait", 2), ("create-alias", 3),
                                ("console", 12), ("verified", 13)):
                for expiry in (2199, 2200, 2201):
                    writes, grant = [], {}
                    clock.return_value = 2199
                    with self.subTest(stop=stop, expiry=expiry, outcome=outcome), ExitStack() as checks:
                        if expiry >= 2200:
                            checks.enter_context(self.assertRaisesRegex(ReleaseRefused, "stale"))
                        product.deploy(env, BACKEND, data, runtime, lambda *a: writes.append("smoke"), work)
                    self.assertEqual(writes, full if expiry == 2199 else full[:count])
        for stop, reason in (("replace-task", "task or enrollment"), ("expire-access", "effective TEST ingress")):
            writes, grant = [], {}
            running.return_value = "original"
            clock.return_value = 2199
            with patch.object(stack.installation, "time", return_value=2000) as review_clock, \
                    patch.dict(enrollment["access_review"], valid_until=2001), \
                    patch.dict(enrollment["invocation_review"], valid_until=2200), \
                    self.assertRaisesRegex(ReleaseRefused, reason):
                product.deploy(env, BACKEND, data, runtime, None, work)
            self.assertEqual(writes, ["start", "create-function"])
        spec.update(new=False, version="1", revision="alias", previous_sha256_b64="previous")
        arn = f"arn:aws:lambda:us-east-2:{ACCOUNT}:function:acq-sim-test-processor"
        grant = {arn: [dict(Sid="AllowBackendInvoke", Effect="Allow", Principal={"Service": "apigateway.amazonaws.com"},
                     Action="lambda:InvokeFunction", Resource=arn+":test", Condition={"ArnLike": {
                         "AWS:SourceArn": f"arn:aws:execute-api:us-east-2:{ACCOUNT}:{IDS['processor_api_id']}/v1/POST/internal/sim-iso87a/v1/authorizations"}})]}
        for stop in ("before-update", "wait"):
            writes = []
            clock.return_value, expiry = 2199, 2200
            with self.assertRaisesRegex(ReleaseRefused, "stale"):
                product.deploy(env, BACKEND, data, runtime, None, work)
            self.assertEqual(writes, ["start"] if stop == "before-update" else ["start", "update-function-code"])
