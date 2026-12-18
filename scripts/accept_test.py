"""Explicit private presenter session. No workflow entry point, credentials or fallback evidence."""
from contextlib import contextmanager
from dataclasses import asdict
from hashlib import sha256
import os
from pathlib import Path
import select
import subprocess
import sys
from time import time, time_ns

from cutover_test_release import RunnerSmokeRequest
from deploy_test_release import TEST_REPOSITORY
from package_candidate import CONSOLE_FILES
from staged_test_smoke import FAILURES, FunctionalAcceptance, Violation, acceptance_status, encoded
from technical_smoke import get
from terraform_test_plan import FQDN, IDENTITY, matches
from test_realm import CONTEXT
from verify_test_release import parse, require

FIXTURE = dict(credentialFixtureRef="SIM-APP-001", amount="10.00", currency="USD",
               entryMode="simulated-contact", cvm="simulated-verified", cryptogramPresent=True)


class Browser:
    def __init__(self, process, job, until):
        self.process, self.job, self.until = process, job, until

    def step(self, action, **data):
        require(time_ns() < self.until, "session expired")
        p = self.process
        p.stdin.write(encoded(dict(action=action, **data)) + b"\n")
        p.stdin.flush()
        require(select.select([p.stdout], [], [], max(0, (self.until-time_ns())/1e9))[0], "session expired")
        result = parse(p.stdout.readline(1048576))
        if result.get("failed"):
            raise Violation("browser observation contradicted the fixture")
        return result["value"]

    def read_serving(self):
        host = "console." + self.job["domain"]
        def body(path):
            status, data = get(host, path)
            require(status == 200, "missing deployed asset")
            return data
        config = body("/config.json")
        live = parse(config)
        require(live["issuer"] == self.job["issuer"] and live["demoSubject"] == IDENTITY["demo_subject"]
                and live["demoContext"] == CONTEXT | {"currency": "USD"}
                and live["wsUrl"] == "wss://ws." + self.job["domain"], "different TEST context")
        # Identity comes from the pinned independent installed-version read.
        return self.job["installed"] | dict(url="https://" + host + "/", config=config,
                                             assets={name: body("/" + name) for name in CONSOLE_FILES})

    def login(self):
        return self.step("login", origin=self.job["config"]["serving_origin"], context=CONTEXT,
                         configHash=self.job["config"]["browser_config_sha256"],
                         contextHash=self.job["config"]["context_sha256"])

    def purchase_once(self, fixture, attempt):
        return self.step("purchase", attempt=attempt, fixture=FIXTURE)

    def observe_live(self):
        return self.step("trace")

    def block_live(self):
        return self.step("block")

    def recover(self):
        return self.step("recover")


def launch(raw, approval, source, output):
    require(sha256(raw).hexdigest() == approval, "unapproved acceptance inputs")
    job = parse(raw)
    config = job["config"]
    installed = job["installed"]
    domain = job["domain"]
    require(matches(FQDN, domain) and config["serving_origin"] == "https://console." + domain
            and job["issuer"] == "https://auth." + domain + "/realms/acq-test"
            and job["repository"] == TEST_REPOSITORY and installed["environment"] == "test"
            and installed["region"] == "us-east-2" and time() < job["expires"] <= time()+3600
            and config["expected_outcome"] == "APPROVED" and config["expected_claims"] == config["expected_sends"] == 1
            and sha256(encoded(FIXTURE)).hexdigest() == config["fixture_sha256"]
            and source.is_absolute() and source.is_file() and not source.is_symlink()
            and sha256(source.read_bytes()).hexdigest() == config["evidence_source_sha256"], "incomplete TEST authority")
    receipt = encoded(job["staged"])
    request = RunnerSmokeRequest(repository=TEST_REPOSITORY, started_at=int(time()), **installed, **job["run"])

    def counts(bound, attempt, tx, minimum, deadline):
        require(time() < job["expires"] and sha256(source.read_bytes()).hexdigest() ==
                config["evidence_source_sha256"], "stale acceptance authority")
        query = dict(request=asdict(bound), attempt_sha256=attempt, transaction_sha256=tx,
                     context_sha256=config["context_sha256"], minimum_ns=minimum, deadline_ns=deadline,
                     payment_ref="PAY-" + attempt[:24], approval=approval)
        result = subprocess.run([str(source)], input=encoded(query), capture_output=True, check=True,
                                timeout=max(1, (deadline-time_ns())/1e9))
        proof = parse(result.stdout)
        require(time() < job["expires"] and proof["installed"] == installed
                and proof["configuration"] == config["browser_config_sha256"]
                and proof["context_sha256"] == config["context_sha256"] and proof["complete"] is True
                and proof["query_sha256"] == sha256(encoded(query)).hexdigest(),
                "unproven current installation or financial evidence")
        return proof["counts"]

    @contextmanager
    def browser(url, until):
        safe = {k: os.environ[k] for k in ("HOME", "PATH", "DISPLAY", "XAUTHORITY", "WAYLAND_DISPLAY",
                "XDG_RUNTIME_DIR", "PLAYWRIGHT_MODULE", "PLAYWRIGHT_BROWSERS_PATH") if k in os.environ}
        with subprocess.Popen(["node", str(Path(__file__).with_name("hosted_acceptance.mjs"))], env=safe,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as child:
            try:
                yield Browser(child, job, min(until, int(job["expires"]*1e9)))
                child.stdin.close()
                require(child.wait(timeout=15) == 0, "browser cleanup incomplete")
            finally:
                if child.poll() is None:
                    child.kill()

    def save(digest, report):
        path = output / (digest + ".json")
        with path.open("xb") as file:
            file.write(report)
        return path.read_bytes() == report

    settings = encoded(config)
    runner = FunctionalAcceptance(settings, sha256(settings).hexdigest(), browser, counts, save)
    # Verify installation before navigation too; never feed a browser a caller-selected host.
    probe = dict(approval=approval, request=asdict(request), serving_origin=config["serving_origin"])
    proof = parse(subprocess.run([str(source)], input=encoded(probe), capture_output=True, check=True,
                                 timeout=30).stdout)
    require(proof["query_sha256"] == sha256(encoded(probe)).hexdigest() and proof["installed"] == installed
            and proof["configuration"] == config["browser_config_sha256"]
            and proof["context_sha256"] == config["context_sha256"],
            "deployment not verified")
    # A lost browser or missing final proof must never turn into an automatic retry.
    (output / (approval + ".started")).touch(exist_ok=False)
    return acceptance_status(True, runner, request, receipt)


def main(argv):
    status = "NOT_RUN" if len(argv) == 1 else "BLOCKED"
    if len(argv) == 6 and argv[1] == "--accept-test":
        try:
            status = launch(Path(argv[2]).read_bytes(), argv[3], Path(argv[4]), Path(argv[5]))
        except FAILURES:
            status = "FAILED"
        except Exception:
            status = "BLOCKED"
    print(status)
    return 0 if status in ("NOT_RUN", "PASSED") else 1


if __name__ == "__main__":
    os.umask(0o077)
    sys.exit(main(sys.argv))
