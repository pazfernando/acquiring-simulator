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
import stage_initial_zip as publication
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


def discovered(section):
    return {"task": "original", "services": {"issuer_key_arn": KEY}, "issuer_public_sha256": "b"*64}[section]


def observed_storage(test):
    observed = BACKEND | dict(backend_region="us-east-1", dependencies="c"*64)
    test.enterContext(patch.object(stack, "storage_observations", return_value=[observed]))
    return observed



def profile_fixture(test):
    observed_storage(test)
    values = workload_fixture() | OPTIONAL_FIXTURE
    profile = deepcopy({k: values[k] for k in ("keycloak_image_digest",)})
    test.enterContext(patch.object(root_config, "supply", return_value=root_config.supply() | {"live": False}))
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


class RepeatDelivery(unittest.TestCase):
    """Exercise main's release writer against persistent synthetic S3 and Lambda state."""

    def setUp(self):
        observed_storage(self)
        self.tmp = self.enterContext(TemporaryDirectory())
        self.objects, self.latest, self.versions, self.aliases, self.grants = {}, {}, {}, {}, {}
        self.events = []
        self.failure = None
        self.candidates = {}
        self.prefix = f"first-test/{BACKEND['state_bucket']}/"
        self.backends = ("issuer", "network", "processor", "acl")
        self.functions = ("ws-notifier", "ws-authorizer", "console-api")
        self.state = dict(resources=IDS, serial=2, lineage="fixture", version="one",
                          issuer_key_arn=KEY, issuer_public_sha256="b"*64, functions={})
        for name in self.functions:
            arn = self.arn(name)
            config = dict(FunctionArn=arn, Handler=name, Runtime="java25")
            self.state["functions"]["acq-sim-test-"+name] = config
            self.latest[arn] = config | dict(Version="$LATEST", CodeSha256=stack.INACTIVE_B64,
                State="Active", LastUpdateStatus="Successful", RevisionId="inactive")

        def mock(module, name, **kwargs):
            return self.enterContext(patch.object(module, name, **kwargs))

        image = stack.installation.keycloak_image()
        profile = dict(account=ACCOUNT, region=tf.REGION, keycloak_image_digest=image)
        mock(stack, "verify_source")
        mock(stack, "federated", return_value=lambda: {"services": {}, "task": "original"})
        mock(stack, "bootstrap_evidence", side_effect=lambda k: profile if k == "identity" else discovered(k))
        mock(stack.installation, "verify_task", return_value="original")
        mock(stack.installation, "verify_issuer_key", return_value="b"*64)
        mock(stack, "observe_backend", return_value=self.state)
        mock(stack, "plan_retention", return_value="both")
        mock(stack, "github", side_effect=lambda path: dict(id=int(path.split("/")[-1]), event="workflow_dispatch",
            head_branch="main", head_sha=self.env["GITHUB_SHA"], path=".github/workflows/deploy-product.yml",
            run_attempt=1, status="in_progress", conclusion=None, repository=dict(id=1464183820),
            head_repository=dict(id=1464183820)))
        mock(stack, "candidate_run", side_effect=lambda sha: self.env["CANDIDATE"].split(":")[0])
        for module in (stack, publication):
            mock(module, "require_current_main")
            mock(module, "verify_private_bucket")
            mock(module, "history", side_effect=self.history)
        mock(publication.release_storage, "verify")
        mock(publication, "candidate_zip", side_effect=self.candidate)
        mock(stack, "verified_runtime", side_effect=lambda *args: {"backends": self.specs})
        mock(product, "aws", side_effect=lambda *args: json.dumps(self.aws(*args)))
        mock(product, "inspect_console", return_value={})
        mock(product, "stage_console", return_value={})
        mock(product, "serve_console", side_effect=lambda *args: self.events.append("console"))
        mock(product, "resolve_smoke_runner", return_value=self.smoke)
        for name in ("check_payloads", "check_staged_payloads", "check_runner_cutover"):
            mock(product, name)

    def arn(self, name):
        return f"arn:aws:lambda:{tf.REGION}:{ACCOUNT}:function:acq-sim-test-{name}"

    def smoke(self, *args):
        self.events.append("smoke")
        if self.failure == "grant":
            self.grants[self.arn("acl")].clear()
        if self.failure == "late":
            self.latest[self.arn("ws-notifier")]["RevisionId"] = "foreign"

    def candidate(self, work, commit, run, artifact, digest):
        path = work / "lambda.zip"
        path.write_bytes(self.body)
        return path, artifact, digest

    def history(self, read, args, prefix, **kwargs):
        return [dict(Key=k, VersionId="v"+str(i), IsLatest=True, Size=len(body), LastModified=i)
                for i, (k, body) in enumerate(self.objects.items()) if k.startswith(prefix)], []

    def aws(self, service, action, *args):
        def arg(flag):
            return args[args.index(flag)+1]

        if service == "sts":
            return dict(Account=ACCOUNT, Arn=f"arn:aws:sts::{ACCOUNT}:assumed-role/FixtureWriter/test-release")
        if service == "cloudfront":
            return {"Distribution": dict(Id=arg("--id"), Status="Deployed",
                DistributionConfig={"Aliases": {"Items": ["console.test.example"]}})}
        if action == "get-bucket-location":
            return {"LocationConstraint": None}
        if service == "s3api":
            key = arg("--key")
            if action == "put-object":
                self.assertEqual(arg("--if-none-match"), "*")
                self.assertNotIn(key, self.objects)
                self.objects[key] = Path(arg("--body")).read_bytes()
                self.events.append(key.split("/")[-1])
            body = self.objects[key]
            if action == "get-object":
                Path(args[-1]).write_bytes(body)
            version = "v"+str(list(self.objects).index(key))
            if "--version-id" in args:
                self.assertEqual(arg("--version-id"), version)
            return dict(VersionId=version, ServerSideEncryption="AES256",
                        ContentLength=len(body), ChecksumSHA256=stack.checksum_of(body))
        self.assertEqual(service, "lambda")
        arn = arg("--function-name")
        name = arn.split(":acq-sim-test-")[1]
        if action == "list-aliases":
            return {"Aliases": []}
        if action == "get-function-configuration":
            return self.versions[arn, arg("--qualifier")] if "--qualifier" in args else self.latest[arn]
        if action == "get-alias":
            return self.aliases[arn]
        if action == "get-policy":
            if arn not in self.grants:
                raise subprocess.CalledProcessError(254, [], output=b"", stderr=(
                    b"An error occurred (ResourceNotFoundException) when calling the GetPolicy operation: "
                    b"The resource you requested does not exist."))
            return {"Policy": json.dumps({"Statement": self.grants[arn]})}
        if action == "add-permission":
            self.events.append("grant")
            self.grants.setdefault(arn, []).append(dict(Sid=arg("--statement-id"), Effect="Allow",
                Principal={"Service": arg("--principal")}, Action=arg("--action"), Resource=arn+":test",
                Condition={"ArnLike": {"AWS:SourceArn": arg("--source-arn")}}))
            return {}
        if action == "wait":
            return {}
        if action in ("create-alias", "update-alias"):
            if action == "update-alias":
                self.assertEqual(arg("--revision-id"), self.aliases[arn]["RevisionId"])
                if self.failure == name:
                    raise ReleaseRefused("lost alias race")
            else:
                self.assertNotIn(arn, self.aliases)
            self.events.append("alias:"+name)
            version = arg("--function-version")
            self.aliases[arn] = dict(AliasArn=arn+":test", FunctionVersion=version, RevisionId="alias"+version)
            return self.aliases[arn]
        if action == "create-function":
            self.assertNotIn(arn, self.latest)
            config = json.loads(arg("--cli-input-json"))
            code = json.loads(arg("--code"))
            key, version = code["S3Key"], code["S3ObjectVersion"]
        else:
            self.assertEqual(action, "update-function-code")
            config = self.latest[arn]
            self.assertEqual(arg("--revision-id"), config["RevisionId"])
            key, version = arg("--s3-key"), arg("--s3-object-version")
        self.assertEqual(version, "v"+str(list(self.objects).index(key)))
        self.events.append(name)
        live = config | dict(FunctionArn=arn, State="Active", LastUpdateStatus="Successful",
            Version="$LATEST", RevisionId="code"+version, CodeSha256=stack.checksum_of(self.objects[key]))
        self.latest[arn] = live
        if "--publish" in args:
            number = str(11 + len(self.versions))
            self.versions[arn, number] = live | dict(FunctionArn=arn+":"+number, Version=number)
            return self.versions[arn, number]
        return live

    def prepare(self, run, body, digest):
        self.events.clear()
        self.body = body
        review = stack.fingerprint([run, digest])
        candidate = self.candidates.setdefault(digest, f"{run+100}:{run+200}:{digest}")
        self.env = environment() | dict(RUNNER_TEMP=self.tmp, GITHUB_RUN_ID=str(run), GITHUB_SHA=digest[:40],
            CANDIDATE=candidate, STACK="success", GITHUB_JOB="apply",
            OUTCOME="applied", REVIEW_DIGEST=review, REVIEW="", READY="")
        for phase in ("start", "success"):
            self.objects[f"{self.prefix}stack/attempts/{run}/{phase}"] = f"{run}:{review}".encode()
        self.attempt = f"{self.prefix}product/attempts/{run}/"
        self.specs = {name: dict(configuration=dict(Handler=name, Runtime="java25",
            Role=f"arn:aws:iam::{ACCOUNT}:role/{name}"), sha256_b64=stack.checksum_of(body))
            for name in self.backends}
        with TemporaryDirectory() as tmp:
            intent = product.stage(self.aws, Path(tmp), ACCOUNT, digest[:40],
                (tf.release_bucket(BACKEND), *self.env["CANDIDATE"].split(":")), role=BACKEND["role"])
        attempts = stack.fingerprint(stack.journal(self.aws, (), BACKEND["state_bucket"]))
        self.env["RELEASE"] = product.receipt(self.env, self.state, "applied", review, intent, attempts)

    def deliver(self, run, body, digest):
        self.prepare(run, body, digest)
        product.main(self.env, "deploy")
        proof = json.loads(self.objects[self.attempt+"success"])
        self.assertEqual(proof["review"], self.env["REVIEW_DIGEST"])
        self.assertEqual(proof["package"]["key"], f"releases/test/{digest}/lambda.zip")
        self.assertEqual(proof["package"]["sha256_b64"], stack.checksum_of(body))
        targets = [self.versions[arn, alias["FunctionVersion"]] for arn, alias in self.aliases.items()]
        targets.extend(self.latest[self.arn(name)] for name in self.functions)
        self.assertEqual(len(targets), 7)
        self.assertEqual({v["CodeSha256"] for v in targets}, {stack.checksum_of(body)})
        self.assertEqual(self.events[-3:], ["console", "smoke", "success"])

    def test_successive_releases(self):
        self.deliver(201, b"A", "a"*64)
        for run, body, digest in ((202, b"B", "b"*64), (203, b"C", "c"*64)):
            self.deliver(run, body, digest)
            self.assertEqual(self.events, ["start", "lambda.zip",
                *(event for name in self.backends for event in (name, "alias:"+name)),
                *self.functions, "console", "smoke", "success"])
        self.deliver(204, b"C", "c"*64)
        self.assertEqual(self.events, ["start", "console", "smoke", "success"])
        self.deliver(205, b"C", "d"*64)
        self.assertEqual(self.events, ["start", "lambda.zip", "console", "smoke", "success"])

    def test_late_grant_change(self):
        self.deliver(201, b"A", "a"*64)
        self.failure = "grant"
        self.prepare(202, b"B", "b"*64)
        with self.assertRaisesRegex(ReleaseRefused, "grant"):
            product.main(self.env, "deploy")
        self.assertNotIn(self.attempt+"success", self.objects)

    def test_same_bytes_and_consumed_review(self):
        self.deliver(201, b"A", "a"*64)
        self.deliver(202, b"A", "a"*64)
        self.events.clear()
        with self.assertRaises(ReleaseRefused):
            product.main(self.env, "deploy")
        self.assertFalse(self.events)

    def test_changed_candidate_does_not_authorize_drift_or_partial_retry(self):
        self.deliver(201, b"A", "a"*64)
        prior = self.attempt+"success"
        self.prepare(202, b"B", "b"*64)
        for change in (dict(STACK="failure"), dict(REVIEW_DIGEST=""), dict(OUTCOME="unchanged")):
            with self.assertRaises(ReleaseRefused):
                product.main(self.env | change, "deploy")
        for target, change in ((self.latest[self.arn("console-api")], dict(CodeSha256=stack.checksum_of(b"B"))),
                               (self.aliases[self.arn("acl")], dict(RevisionId="foreign")),
                               (self.specs["issuer"]["configuration"], dict(Handler="foreign"))):
            with patch.dict(target, change), self.assertRaises(ReleaseRefused):
                product.main(self.env, "deploy")
        with patch.dict(self.objects, {"releases/test/"+"a"*64+"/lambda.zip": b"foreign"}), \
                self.assertRaises(ReleaseRefused):
            product.main(self.env, "deploy")
        proof = json.loads(self.objects[prior])
        with patch.dict(self.objects, {prior: json.dumps(proof | dict(installed="0"*64)).encode()}), \
                self.assertRaisesRegex(ReleaseRefused, "unproven prior"):
            product.main(self.env, "deploy")
        self.assertFalse(self.events)
        self.failure = "network"
        with self.assertRaisesRegex(ReleaseRefused, "lost alias race"):
            product.main(self.env, "deploy")
        self.assertEqual(self.events, ["start", "lambda.zip", "issuer", "alias:issuer", "network"])
        self.assertIn(self.attempt+"start", self.objects)
        self.assertNotIn(self.attempt+"success", self.objects)
        self.prepare(203, b"B", "b"*64)
        with self.assertRaises(ReleaseRefused):
            product.main(self.env, "deploy")
        self.assertFalse(self.events)

    def test_drift_after_smoke(self):
        self.deliver(201, b"A", "a"*64)
        self.prepare(202, b"B", "b"*64)
        self.failure = "late"
        with self.assertRaisesRegex(ReleaseRefused, "installed TEST identity"):
            product.main(self.env, "deploy")
        self.assertEqual(self.events[-1], "smoke")
        self.assertNotIn(self.attempt+"success", self.objects)


class AliasRevision(unittest.TestCase):
    def check_interference(self, backend, mode, fault):
        delivery = RepeatDelivery()
        try:
            delivery.setUp()
            self.run_attempt(delivery, backend, mode, fault)
        finally:
            delivery.doCleanups()

    def run_attempt(self, delivery, backend, mode, fault):
        if mode != "create-alias":
            delivery.deliver(201, b"A", "a"*64)
        delivery.prepare(202, b"A" if mode == "reuse" else b"B", "b"*64)
        arn = delivery.arn(backend)
        prior = delivery.aliases.get(arn, {}).get("RevisionId")
        original = delivery.aws

        def interfere(service, action, *args):
            response = original(service, action, *args)
            reuse = mode == "reuse" and action == "wait" and "published-version-active" in args
            if arn in args and (action == mode or reuse):
                if fault == "writer":
                    delivery.aliases[arn] = dict(delivery.aliases[arn], RevisionId="other-writer",
                                                  Description="foreign")
                elif fault == "read":
                    delivery.aliases[arn] = delivery.aliases[arn].copy()
                    del delivery.aliases[arn]["RevisionId"]
                elif fault == "stale":
                    delivery.aliases[arn] = response = dict(response, RevisionId=prior)
                else:
                    response = response.copy()
                    if fault == "missing":
                        del response["RevisionId"]
                    else:
                        response["RevisionId"] = fault
            return response

        delivery.aws = interfere
        with self.assertRaisesRegex(ReleaseRefused, "alias"):
            product.main(delivery.env, "deploy")
        self.assertIn(delivery.attempt+"start", delivery.objects)
        self.assertNotIn(delivery.attempt+"success", delivery.objects)
        self.assertNotIn("console", delivery.events)
        self.assertNotIn("smoke", delivery.events)

    def test_competing_revision(self):
        for backend in ("issuer", "network", "processor", "acl"):
            for mode in ("create-alias", "update-alias", "reuse"):
                with self.subTest(backend=backend, mode=mode):
                    self.check_interference(backend, mode, "writer")

    def test_final_private_alias_revision(self):
        for backend in ("issuer", "network"):
            for mode in ("create", "change", "reuse"):
                for revision in ("other-writer", None, " ", 1):
                    with self.subTest(backend=backend, mode=mode, revision=revision):
                        delivery = RepeatDelivery()
                        try:
                            delivery.setUp()
                            self.check_final_read(delivery, backend, mode, revision)
                        finally:
                            delivery.doCleanups()

    def check_final_read(self, delivery, backend, mode, revision):
        if mode != "create":
            delivery.deliver(201, b"A", "a"*64)
        delivery.prepare(202, b"A" if mode == "reuse" else b"B", "b"*64)
        arn = delivery.arn(backend)
        original = delivery.aws
        reads = 0

        def interfere(service, action, *args):
            nonlocal reads
            if action == "get-alias" and arn in args and "smoke" in delivery.events:
                reads += 1
                if reads == 3:
                    alias = delivery.aliases[arn].copy()
                    if revision is None:
                        del alias["RevisionId"]
                    else:
                        alias["RevisionId"] = revision
                    delivery.aliases[arn] = alias
            return original(service, action, *args)

        delivery.aws = interfere
        with self.assertRaisesRegex(ReleaseRefused, "alias"):
            product.main(delivery.env, "deploy")
        self.assertEqual(reads, 3)
        self.assertIn(delivery.attempt+"start", delivery.objects)
        self.assertNotIn(delivery.attempt+"success", delivery.objects)

    def test_incomplete_or_wrong_revision(self):
        self.check_interference("acl", "update-alias", "stale")
        for mode in ("create-alias", "update-alias", "reuse"):
            for fault in (("read",) if mode == "reuse" else ("read", "missing", "", " ", 1, "wrong")):
                with self.subTest(mode=mode, fault=fault):
                    self.check_interference("acl", mode, fault)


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
                return dict(VersionId="v1", ChecksumSHA256=checksum, ServerSideEncryption="AES256")
            arn = args[1]
            if action == "get-alias":
                return dict(AliasArn=arn+":test", FunctionVersion="1", RevisionId=alias_revision)
            self.assertEqual(action, "get-function-configuration")
            return dict(FunctionArn=arn+":1", CodeSha256=checksum, State="Active", Handler=arn.split("-")[-1])

        def history(call, args, key, **kwargs):
            if key == "package":
                return [dict(Key=key, VersionId="v1", IsLatest=True)], []
            return versions, []
        with patch.object(stack, "history", side_effect=history), patch.object(product, "prior_delivery") as prior:
            def observe():
                return product.ownership(read, (), prefix, ACCOUNT, IDS, specs, {}, "fixture")
            self.assertTrue(all(s["new"] for s in observe().values()))
            versions.extend(dict(Key=prefix+"/attempts/1/"+k, VersionId="v1", LastModified="today",
                                 IsLatest=True) for k in ("start", "success"))
            proof = stack.fingerprint({
                name: product.installed_backend(read, ACCOUNT, IDS[name+"_api_id"], name, spec["configuration"])
                for name, spec in specs.items()})
            prior.return_value = dict(installed=proof, lineage="fixture", functions=stack.fingerprint({}),
                                      package=dict(bucket=tf.release_bucket(BACKEND), key="package", version="v1",
                                                   sha256_b64=checksum))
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
                       ("PLAN", "success", "storage_inspected", "skipped", "skipped", ""),
                       ("APPLY", "success", "storage_changed", "skipped", "success", "success"),
                       ("APPLY", "success", "unchanged", "success", "skipped", ""),
                       ("APPLY", "success", "review", "skipped", "success", "success")):
            env = dict(zip(("OPERATION", "PLAN", "OUTCOME", "PLAN_PRODUCT", "APPLY", "APPLY_PRODUCT"), values))
            if values[2] not in ("review", "inspected"):
                self.assertNotEqual(subprocess.run(["bash", "-c", script], env=env).returncode, 0)
                continue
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
        noop = product.receipt(env, state, "unchanged", "", {"version": "v1"}, "c"*64)
        applied = product.receipt(env, state, "applied", review, {"version": "v1"}, "c"*64)
        fields = dict(STACK="success", READY="", REVIEW="")
        saved = env | dict(STACK="success", GITHUB_JOB="plan", OUTCOME="changed", RELEASE="",
                           READY="true", REVIEW=review)
        with self.assertRaises(ReleaseRefused):
            product.terminal(saved)
        with self.assertRaises(ReleaseRefused):
            product.validate(env, noop)
        for delta in ({"READY": ""}, {"REVIEW": ""}, {"RELEASE": noop}):
            with self.assertRaises(ReleaseRefused):
                product.terminal(saved | delta)
        for raw, branch in [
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

    def test_private_reuse_requires_resource_policy_checks(self):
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
                if action == "get-policy":
                    reads.append(args[-1] if "--qualifier" in args else None)
                    if len(reads) == fail_at:
                        if isinstance(fault, bytes):
                            raise subprocess.CalledProcessError(254, "fixture", output=b"", stderr=fault)
                        if isinstance(fault, subprocess.CalledProcessError):
                            raise fault
                        return fault
                    raise subprocess.CalledProcessError(254, "fixture", output=b"", stderr=absence)
                if action in ("create-function", "create-alias"):
                    writes.append(action)
                    return {"Version": "1"} if action == "create-function" else {"RevisionId": "alias"}
                if action == "get-alias":
                    return dict(AliasArn=arn+":test", FunctionVersion="1", RevisionId="alias")
                if action == "get-function-configuration":
                    return config | dict(FunctionArn=arn+(":1" if "--qualifier" in args else ""),
                                         State="Active", LastUpdateStatus="Successful", CodeSha256="checksum")
                self.assertEqual(action, "wait")

            def reuse():
                return product.install(call, ACCOUNT, None, name, spec, package, lambda: None)
            fail_at = 0
            for absence in (message, b"aws: [ERROR]: " + message + b"\n"):
                reads = []
                self.assertEqual(reuse()["version"], "1")
                self.assertEqual(reads, [None, "test", "1"]*2)
                with patch.dict(spec, new=True):
                    reads = []
                    self.assertEqual(reuse()["version"], "1")
                    self.assertEqual(writes, ["create-function", "create-alias"])
                    writes.clear()
                product.private_grants(call, arn, "1", "alias")
                self.assertEqual(reads[-3:], [None, "test", "1"])
            for fail_at in range(1, 7):
                for fault in ({}, {"Policy": '{"Statement":[{"Principal":"*","Effect":"Allow"}]}'},
                              b"AccessDeniedException", message+b" ambiguous", absence+message,
                              b"aws: [ERROR]: " + absence,
                              subprocess.CalledProcessError(254, "fixture", output=b"x", stderr=absence),
                              subprocess.CalledProcessError(255, "fixture", output=b"", stderr=absence)):
                    reads = []
                    with self.assertRaises(ReleaseRefused):
                        reuse()
                    self.assertEqual(len(reads), fail_at)
            self.assertFalse(writes)
            with patch.dict(spec, new=True):
                fail_at, reads, fault = 3, [], {"Policy": '{"Statement":[{"Principal":"*"}]}'}
                with self.assertRaises(ReleaseRefused):
                    reuse()
                self.assertEqual(writes, ["create-function", "create-alias"])
                self.assertEqual(reads, [None, "test", "1"])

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
                    moved = new or "update-alias" in calls
                    return dict(AliasArn=arn + ":test", RevisionId="next" if moved else "alias",
                                FunctionVersion="2" if moved else "1")
                if action == "get-policy":
                    source = f"arn:aws:execute-api:us-east-2:{account}:{IDS['acl_api_id']}/v1/"
                    return dict(Policy=json.dumps({"Statement": [dict(Sid=sid, Effect="Allow",
                        Principal={"Service": "apigateway.amazonaws.com"}, Action="lambda:InvokeFunction",
                        Resource=arn + ":test", Condition={"ArnLike": {"AWS:SourceArn": source + path}})
                        for sid,path in (("AllowBackendInvoke","POST/console/v1/authorizations"),
                                         ("AllowVersionRead","GET/version"))]}))
                if action.startswith("update"):
                    self.assertIn("--revision-id", args)
                if action in ("create-alias", "update-alias"):
                    return {"RevisionId": "next"}
                return {"Version": "2"}

            product.install(call, account, IDS["acl_api_id"], "acl", spec, package, lambda: None)
            self.assertIn("create-function" if new else "update-function-code", calls)
            self.assertIn("add-permission" if new else "update-alias", calls)
            with self.assertRaises(ReleaseRefused):
                product.install(call, account, IDS["acl_api_id"], "acl", spec, package | {"sha256_b64": "other"}, lambda: None)

    def test_product_sequence_stops_on_state_lambda_console_or_smoke_failure(self):
        env = environment()
        state = dict(resources=IDS, serial=2, lineage="fixture", version="one")
        package = dict(version="zip-version", bucket="fixture", key="key", sha256_b64="checksum")
        intent = package | dict(run="101", artifact_id="105")
        env["RELEASE"] = product.receipt(env, state, "applied", "d"*64, intent, "c"*64)
        self.enterContext(patch.object(stack, "product_history", return_value="c"*64))
        data = product.validate(env, env["RELEASE"])
        runtime = {"backends": dict.fromkeys(("issuer", "network", "acl", "processor"),
                                              dict(configuration={}, sha256_b64="checksum"))}

        self.enterContext(patch.object(stack, "plan_retention", return_value="current"))

        def aws(service, action, *args):
            if action == "put-object":
                return json.dumps(dict(VersionId="unexpected", ServerSideEncryption="AES256",
                                       ChecksumSHA256=args[-1]))
            if action == "get-bucket-location":
                return json.dumps({"LocationConstraint": None})
            if action == "list-object-versions":
                return json.dumps(dict(Name=BACKEND["state_bucket"], Prefix=args[args.index("--prefix")+1],
                                       IsTruncated=False, Versions=[]))
            if service == "sts":
                return json.dumps({"Account": BACKEND["account"], "Arn":
                    f"arn:aws:sts::{BACKEND['account']}:assumed-role/FixtureWriter/test-release"})
            self.assertEqual((service, action), ("cloudfront", "get-distribution"))
            self.assertEqual(args[-1], IDS["console_distribution_id"])
            return json.dumps({"Distribution": {"Id": args[-1], "Status": "Deployed",
                "DistributionConfig": {"Aliases": {"Items": ["console.test.example"]}}}})

        sequence = ["issuer", "network", "processor", "acl", "console", "serve", "smoke", "verified"]
        for failure in [None, "state", "preflight", "reservation", "task", "key", *sequence]:
            events = []

            def record(name):
                events.append(name)
                if failure == name:
                    raise ReleaseRefused("fixture failure")

            def install(call, account, api, backend, spec, artifact, refresh):
                self.assertEqual(api, IDS.get(backend + "_api_id"))
                self.assertEqual(artifact, package)
                record(backend)
                return dict(arn=backend, version="1", revision="rev-"+backend)

            with self.subTest(failure=failure), TemporaryDirectory() as tmp, ExitStack() as mocks:
                def mock(module, name, **kwargs):
                    return mocks.enter_context(patch.object(module, name, **kwargs))

                mock(product, "aws", side_effect=aws)
                mock(stack.installation, "verify_task", return_value="replacement" if failure == "task" else "original")
                mock(stack, "bootstrap_evidence", side_effect=discovered)
                mock(stack.installation, "verify_issuer_key", return_value="c"*64 if failure == "key" else "b"*64)
                mock(stack, "verify_private_bucket")
                mock(stack, "candidate_run", return_value="101")
                mock(stack, "require_current_main")
                mock(stack, "observe_backend", return_value=state | {"serial": 3} if failure == "state" else state)
                publication = mock(product, "stage", return_value=package | {"run": "101", "artifact_id": "105"})
                marker = mock(stack, "put_once", return_value={"ChecksumSHA256": "verified"},
                              side_effect=stack.put_once if failure == "reservation" else None)
                mock(product, "install", side_effect=install)
                grants = mock(product, "verify_grant")
                mock(product, "ownership", side_effect=lambda *args: args[-3])
                mock(product, "live_functions", return_value={})
                mock(product, "install_functions", return_value={})
                mock(product, "installed_backend", side_effect=lambda *args: dict(
                    arn=args[-2], version="1", revision="rev-"+args[-2]))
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
                    early = failure in ("state", "preflight", "task", "key")
                    self.assertEqual(events, [] if early or failure == "reservation" else sequence[:sequence.index(failure)+1])
                    self.assertEqual(marker.call_count, 0 if early else 1)
                else:
                    product.deploy(*args)
                    self.assertEqual([c.args[1] for c in grants.call_args_list], list(runtime["backends"]))
                    self.assertEqual([c.args[3] for c in grants.call_args_list],
                                     ["rev-"+name for name in runtime["backends"]])
                    self.assertEqual(publication.call_args.kwargs["authorized"], intent)
                    self.assertEqual(events, sequence)
                    self.assertTrue(marker.call_args.args[2].endswith("/success"))
                    start = marker.call_args_list[0].args[2]
                    self.assertEqual(staged.call_args.args[0].reservation, stack.fingerprint([start, "verified"]))

    def test_managed_attempt_loss_before_product_reservation(self):
        env = environment()
        package = dict(version="zip-version", run="101", artifact_id="105")
        self.enterContext(patch.object(product, "live_functions", return_value={}))
        bucket = BACKEND["state_bucket"]
        prefix = f"first-test/{bucket}/"
        review = "d"*64
        writes = []
        self.enterContext(patch.object(stack, "plan_retention", return_value="both"))
        self.enterContext(patch.object(stack, "verify_private_bucket"))
        self.enterContext(patch.object(stack, "require_current_main"))
        self.enterContext(patch.object(stack, "candidate_run", return_value="101"))
        self.enterContext(patch.object(stack, "bootstrap_evidence", side_effect=discovered))
        self.enterContext(patch.object(stack.installation, "verify_task", return_value="original"))
        self.enterContext(patch.object(stack.installation, "verify_issuer_key", return_value="b"*64))
        self.enterContext(patch.object(product, "inspect_console", return_value={}))
        self.enterContext(patch.object(product, "stage", side_effect=lambda *a, **kw:
                                      package | dict(run="101", artifact_id="105")))

        def read(service, action, *args):
            if action == "get-bucket-location":
                return {"LocationConstraint": None}
            if service == "sts":
                return json.loads(FakeAdapters().aws(service, action, *args))
            if service == "cloudfront":
                return {"Distribution": {"Id": args[-1], "Status": "Deployed",
                        "DistributionConfig": {"Aliases": {"Items": ["console.test.example"]}}}}
            if action == "list-object-versions":
                scope = args[args.index("--prefix")+1]
                return dict(Name=bucket, Prefix=scope, IsTruncated=False, Versions=[
                    dict(Key=k, IsLatest=True, VersionId=version, ETag='"fixture"', Size=len(body),
                         LastModified="2026-12-18T12:00:00+00:00")
                    for k, body in objects.items() if k.startswith(scope)])
            key = args[args.index("--key")+1]
            if action in ("head-object", "get-object"):
                if action == "get-object":
                    Path(args[-1]).write_bytes(objects[key])
                return dict(VersionId=version, ServerSideEncryption="AES256", ETag='"fixture"',
                            ContentLength=len(objects[key]),
                            ChecksumSHA256=stack.base64.b64encode(stack.hashlib.sha256(objects[key]).digest()).decode())
            self.assertEqual(action, "put-object")
            writes.append(key)
            raise ReleaseRefused("reached reservation")

        self.enterContext(patch.object(product, "aws", side_effect=lambda *args: json.dumps(read(*args))))
        work = Path(self.enterContext(TemporaryDirectory()))
        for version in ("ver1", "null"):
            state = dict(resources=IDS, serial=3, lineage="test", version=version,
                         managed_storage=True, storage_only=False)
            storage = {prefix+"storage/attempts/101/start": b"101:" + b"a"*64,
                       prefix+"storage/attempts/101/success": b"s"*32}
            stack_keys = {prefix+"stack/attempts/202/"+k: f"202:{review}".encode() for k in ("start","success")}
            objects = storage | stack_keys
            args = ("--bucket", bucket)
            with self.assertRaisesRegex(ReleaseRefused, "approved APPLY"):
                stack.product_history(read, args, bucket, state, "202", "")
            with patch.dict(objects, {prefix+"stack/attempts/202/start": b"changed"}):
                with self.assertRaisesRegex(ReleaseRefused, "attempt receipt changed"):
                    stack.product_history(read, args, bucket, state, "202", review)
            with self.assertRaisesRegex(ReleaseRefused, "storage receipt changed"):
                stack.product_history(read, args, bucket, state, "202", review,
                                      storage_proof=(prefix+"storage/attempts/101/success", b"prior"))
            proof = stack.product_history(read, args, bucket, state, "202", review)
            env["RELEASE"] = product.receipt(env, state, "applied", review, package, proof)
            data = product.validate(env, env["RELEASE"])
            for records in ({}, storage, stack_keys, storage | {k.replace("202","201"): v for k,v in stack_keys.items()},
                            objects | {prefix+"stack/attempts/202/start": b"wrong"},
                            objects | {prefix+"stack/attempts/202/success": b"wrong"},
                            objects | {prefix+"storage/attempts/101/success": b"changed"},
                            storage | {prefix+"stack/attempts/202/start": b"orphan"}, objects):
                valid = records == storage | stack_keys
                objects = {BACKEND["state_key"]: b"state"} | records
                writes.clear()
                with self.subTest(version=version, keys=list(records)), patch.object(stack, "read_state", return_value=state):
                    with self.assertRaises(ReleaseRefused):
                        product.deploy(env, BACKEND, data, {"backends": {}}, None, work)
                    self.assertEqual(writes, [prefix+"product/attempts/202/start"] if valid else [])

    def test_expiry_at_effect_boundaries(self):
        self.enterContext(patch.object(product, "private_grants"))
        state = dict(resources=IDS, serial=2, lineage="fixture", version="one")
        config = dict(Role=f"arn:aws:iam::{ACCOUNT}:role/test", Handler="fixture", Runtime="java25")
        package = dict(version="zip", bucket="fixture", key="key", sha256_b64="checksum")
        spec = dict(configuration=config, new=True, sha256_b64="checksum")
        runtime = {"backends": dict.fromkeys((*tf.BACKENDS,"issuer","network"), spec)}
        work = Path(self.enterContext(TemporaryDirectory()))
        clock = self.enterContext(patch.object(product, "time"))
        running = self.enterContext(patch.object(stack.installation,"verify_task",return_value="original"))
        self.enterContext(patch.object(stack,"bootstrap_evidence",side_effect=discovered))
        key = self.enterContext(patch.object(stack.installation,"verify_issuer_key",return_value="b"*64))
        self.enterContext(patch.object(stack, "product_history", return_value="c"*64))
        for name in ("verify_private_bucket", "require_current_main"):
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
                if stop == "key-drift":
                    key.return_value = "c"*64
                return ""
            if action == "get-function-configuration":
                if "--qualifier" not in args:
                    delay("before-update")
                    return json.dumps(config | dict(FunctionArn=arn, State="Active", LastUpdateStatus="Successful",
                                                    CodeSha256="previous", RevisionId="revision"))
                return json.dumps(config | dict(FunctionArn=arn+":2", State="Active", CodeSha256="A"*43+"="))
            if action == "get-alias":
                return json.dumps(dict(AliasArn=arn+":test", RevisionId="alias",
                                       FunctionVersion="2" if spec["new"] else "1"))
            if action == "get-policy":
                return json.dumps({"Policy": json.dumps({"Statement": grant[arn]})})
            writes.append(action)
            delay(action)
            if action == "create-alias":
                return '{"RevisionId":"alias"}'
            if action == "add-permission":
                grant.setdefault(arn, []).append(dict(Sid=args[args.index("--statement-id")+1], Effect="Allow", Principal={"Service": "apigateway.amazonaws.com"},
                             Action="lambda:InvokeFunction", Resource=arn+":test",
                             Condition={"ArnLike": {"AWS:SourceArn": args[-1]}}))
            return '{"Version":"2"}'

        self.enterContext(patch.object(stack, "observe_backend", side_effect=observe))
        self.enterContext(patch.object(product, "aws", side_effect=aws))
        self.enterContext(patch.object(product, "stage_console", side_effect=lambda *a, **k: delay("console")))
        self.enterContext(patch.object(product, "serve_console"))
        self.enterContext(patch.object(product, "ownership", side_effect=lambda *args: args[-3]))
        self.enterContext(patch.object(product, "live_functions", return_value={}))
        self.enterContext(patch.object(product, "install_functions", return_value={}))
        self.enterContext(patch.object(product, "check_runner_cutover", side_effect=lambda *a, **k: delay("verified")))
        full = (["start"] + ["create-function", "create-alias"]*2
                + ["create-function", "create-alias", "add-permission"]*2 + ["add-permission", "smoke", "success"])
        for outcome in ("applied",):
            package["sha256_b64"] = spec["sha256_b64"] = "A"*43+"="
            clock.return_value = 1000
            env = environment()
            env["RELEASE"] = product.receipt(env, state, outcome, "b"*64,
                                             package | dict(run="101", artifact_id="105"), "c"*64)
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
        for stop, reason in (("replace-task", "task changed"), ("key-drift", "issuer key changed")):
            writes, grant = [], {}
            running.return_value = "original"
            clock.return_value = 2199
            with self.assertRaisesRegex(ReleaseRefused, reason):
                product.deploy(env, BACKEND, data, runtime, None, work)
            self.assertEqual(writes, ["start", "create-function"])
        key.return_value = "b"*64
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
