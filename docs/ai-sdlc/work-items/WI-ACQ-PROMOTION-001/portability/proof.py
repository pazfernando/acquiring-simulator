"""Offline AC07 experiment. Run only as described in ../portability.md."""
import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys

TF = Path("/terraform")
PIN = "dbfef0be43ba2117481be510d3b83a2d8cdfa6ae7ec69c5aeb04b3947956ff7e"
STATE = Path("/state/synthetic.tfstate")
LOCK = STATE.with_name(".synthetic.tfstate.lock.info")
PLAN = Path("review.tfplan")
FLAGS = ["-input=false", "-lock=true", "-lock-timeout=60s"]
ENV = dict(PATH="/deny:/usr/bin:/bin", HOME="/tmp/home", CHECKPOINT_DISABLE="1",
           TF_IN_AUTOMATION="1", TF_INPUT="0", LC_ALL="C")
BOX = ["/usr/bin/bwrap", "--unshare-all", "--die-with-parent", "--new-session",
       "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin",
       "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64",
       "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp"]
PY = ["/usr/bin/python3", "-I", "-B", "/proof.py"]

# The native apply must read an absolute path AND hold the local backend lock.
HCL = r"""
terraform {
  required_version = "= 1.17.2"
  backend "local" {}
}
resource "terraform_data" "proof" {
  input = {
    location = abspath("payload")
    digest   = filesha256("payload")
  }
  provisioner "local-exec" {
    command = "test -s /state/.synthetic.tfstate.lock.info && test -s \"${self.input.location}\""
  }
}
"""

def check(ok, label):
    if not ok:
        raise SystemExit("FAIL: " + label)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def launch(args, tf, mounts):
    cmd = BOX + ["--ro-bind", str(tf), TF, "--ro-bind", __file__, "/proof.py",
                 *mounts, "--chdir", "/tmp", "--", *PY, *args]
    result = subprocess.run(cmd, env=ENV, stdin=subprocess.DEVNULL)
    if result.returncode:
        raise SystemExit(result.returncode)


def isolate():
    interfaces = {line.split(":")[0].strip() for line in
                  Path("/proc/net/dev").read_text().splitlines()[2:]}
    check(interfaces == {"lo"} and dict(os.environ) == {**ENV, "PWD": "/tmp"}, "isolation")
    for path in ["/run", "/var/run", "/home", "/root", "/tmp/home"]:
        check(not Path(path).exists(), "unexpected host path")
    Path(ENV["HOME"]).mkdir()
    for name in ["aws", "gh"]:
        check(shutil.which(name) == "/deny/" + name, "deny PATH")
    check(digest(TF) == PIN and platform.machine() == "x86_64", "tool pin")
    print("isolation OK:", sys.argv[2], "lo only; clean env/home; no Docker socket;"
          " aws/gh denied; empty workdir", flush=True)


def terraform(*args, expected=0):
    proc = subprocess.run([TF, *args], capture_output=True, timeout=90, env=ENV)
    check(not Path("/tmp/hit").exists(), "missed mock")
    check(proc.returncode == expected, f"{args[0]} exit {proc.returncode}")
    return proc.stdout if expected != 1 else proc.stderr


def state_id():
    return digest(STATE) if STATE.exists() else "absent"


def phase(name, value, action, *producer):
    isolate()
    check(not any(Path("/work").iterdir()), "dirty workspace")
    root = Path("/work/other" if name == "path" else "/work/root")
    root.mkdir()
    os.chdir(root)
    Path("main.tf").write_text(HCL)
    Path("payload").write_text(value)
    Path("backend.hcl").write_text('path = "/state/synthetic.tfstate"\n')
    files = [Path(s) for s in ("main.tf", "payload", "backend.hcl")]
    inputs = [str(root), *(digest(p) for p in files)]
    before = state_id()
    if name == "initial-A":
        check(before == "absent", "not first use")
    version = json.loads(terraform("version", "-json"))
    check((version["terraform_version"], version["platform"]) ==
          ("1.17.2", "linux_amd64"), "Terraform platform/version")
    terraform("init", "-input=false", "-lockfile=readonly", "-backend-config=backend.hcl")
    terraform("validate")
    check(before == state_id() and not LOCK.exists(), "init state mutation")
    if name == "contention":
        with STATE.open("r+b") as state:
            fcntl.lockf(state, fcntl.LOCK_EX | fcntl.LOCK_NB)
            err = terraform("plan", "-input=false", "-lock=true", "-lock-timeout=0s",
                            "-detailed-exitcode", "-out=review.tfplan", expected=1)
            check(b"Error acquiring the state lock" in err and not PLAN.exists()
                  and before == state_id(), "contended plan")
        print("contention: rc=1 lock refused; no plan or state change")
        return
    if name.endswith("-A"):
        rc = 0 if action == "no-op" else 2
        terraform("plan", *FLAGS, "-detailed-exitcode", "-out=review.tfplan", expected=rc)
        sha = digest(PLAN)
        data = json.loads(terraform("show", "-json", PLAN))
        changes = data["resource_changes"]
        check(len(changes) == 1 and changes[0]["address"] == "terraform_data.proof"
              and changes[0]["change"]["actions"] == [action]
              and changes[0]["change"]["after"]["input"] ==
              {"location": str(root / "payload"), "digest": digest(Path("payload"))},
              "unexpected saved effects")
        check(not LOCK.exists() and before == state_id(), "plan changed state/held lock")
        with Path("/exchange/plan").open("xb") as stream:
            stream.write(PLAN.read_bytes())
        check(sha == digest(PLAN) == digest(Path("/exchange/plan")), "producer bytes")
        Path("/exchange/record").write_text(json.dumps([sha, before, *inputs]))
        print(name, action, "rc=" + str(rc), "state unchanged, lock released", sha)
        return

    sha, prior, layout, *deps = producer
    shutil.copyfile("/transfer", PLAN)
    mismatch = ("path" if layout != inputs[0] else "dependency" if deps != inputs[1:]
                else "digest" if sha != digest(PLAN) else "state" if prior != before else "")
    if name in ("path", "dependency", "digest", "state"):
        check(mismatch == name and state_id() == before, "wrong refusal reason")
        print(name, "fixture preflight refused; apply calls=0; state unchanged")
        return
    # Independent negative control: native stale-plan behavior, not an approval retry.
    stale = name == "native-stale"
    check(mismatch == ("state" if stale else ""), "unexpected handoff")
    check(digest(PLAN) == sha, "pre-apply bytes")
    result = terraform("apply", *FLAGS, PLAN, expected=1 if stale else 0)
    check(digest(PLAN) == sha and not LOCK.exists(), "post-apply bytes/lock")
    if stale:
        check(b"Saved plan is stale" in result and before == state_id(), "stale refusal")
        print(name, "rc=1 Saved plan is stale; state unchanged", sha)
        return
    state = json.loads(STATE.read_bytes())
    items = state["resources"]
    check(len(items) == 1 and items[0]["type"] == "terraform_data" and
          items[0]["instances"][0]["attributes"]["output"]["value"] ==
          {"location": str(root / "payload"), "digest": digest(Path("payload"))},
          "wrong applied resource")
    check((before == state_id()) == (action == "no-op"), "unexpected state change")
    print(name, action, "rc=0 apply calls=1; resource verified; lock released", sha)


def experiment():
    print(datetime.datetime.now(datetime.timezone.utc).isoformat(),
          "Terraform 1.17.2 linux_amd64", PIN, platform.release(),
          "Python", platform.python_version(), "fixture", digest(Path(__file__)), flush=True)
    Path("backend").mkdir()
    Path("deny").mkdir()
    for name in ("aws", "gh"):
        shim = Path("deny") / name
        shim.write_text("#!/bin/sh\n: > /tmp/hit\nexit 97\n")
        shim.chmod(0o500)
    mounts = ["--ro-bind", "/tmp/deny", "/deny", "--bind", "/tmp/backend", "/state",
              "--tmpfs", "/work"]

    def plan(label, value, action):
        slot = Path.cwd() / label
        slot.mkdir()
        launch(["phase", label + "-A", value, action], TF,
               mounts + ["--bind", slot, "/exchange"])
        record = json.loads((slot / "record").read_text())
        def consume(name, payload=value):
            source = slot / "plan"
            if name == "digest":
                source = slot / "altered"
                source.write_bytes((slot / "plan").read_bytes() + b"!")
            launch(["phase", name, payload, action, *record], TF,
                   mounts + ["--ro-bind", source, "/transfer"])
        return consume

    plan("initial", "alpha", "create")("initial-B")
    launch(["phase", "contention", "alpha", "none"], TF, mounts)
    plan("noop", "alpha", "no-op")("noop-B")
    waiting = plan("waiting", "beta", "update")
    waiting("path")
    waiting("dependency", "changed")
    waiting("digest")
    plan("independent", "gamma", "update")("independent-B")
    waiting("state")
    waiting("native-stale")


if __name__ == "__main__":
    os.umask(0o077)
    if len(sys.argv) == 2:
        binary = Path(sys.argv[1]).resolve(strict=True)
        check(digest(binary) == PIN, "unexpected Terraform executable")
        launch(["experiment", "outer"], binary, [])
        print("PASS; sandbox exited, private tmpfs discarded")
    elif sys.argv[1] == "experiment" and Path(__file__) == Path("/proof.py"):
        experiment()
    elif sys.argv[1] == "phase" and Path(__file__) == Path("/proof.py"):
        phase(*sys.argv[2:])
    else:
        raise SystemExit("usage: proof.py /path/to/terraform")
