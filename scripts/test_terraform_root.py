"""Materialize the test-only HCL and reject deployment identity ownership."""
from pathlib import Path
import shutil
import sys

SOURCE = Path(__file__).resolve().parents[1] / "infra/terraform"
DEPLOY_TYPES = {"aws_iam_role", "aws_iam_policy", "aws_iam_role_policy_attachment"}
OIDC_TYPE = "aws_iam_openid_connect_provider"


def materialize(destination, phase="stack", remote_bootstrap=False):
    root = destination / ("envs/stack" if phase == "stack" else "bootstrap-sse-s3")
    root.mkdir(parents=True)
    source = SOURCE / root.relative_to(destination)
    for path in (*source.glob("*.tf"), source / ".terraform.lock.hcl"):
        shutil.copyfile(path, root / path.name)
    if phase == "stack":
        modules = destination / "modules"
        for path in (SOURCE / "modules").glob("*/*.tf"):
            if path.parent.name == "identity" and path.name not in {"runtime.tf", "variables.tf"}:
                continue
            target = modules / path.relative_to(SOURCE / "modules")
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, target)
        shutil.copyfile(SOURCE / "modules/identity/test/outputs.tftpl",
                        modules / "identity/outputs.tf")
        (root / "test_override.tf").write_text(
            '# The private test module never constructs deployment trust.\n'
            'variable "github_oidc_subject" {\n'
            '  default = "unused-by-test"\n'
            '}\n'
        )
    elif remote_bootstrap:
        shutil.copyfile(SOURCE / "envs/stack/backend.tf", root / "backend_override.tf")
    return root


def deployment_identity(resource, role, values):
    kind = resource["type"]
    if kind == OIDC_TYPE or (
        (resource.get("module") or resource.get("module_address") or
         resource.get("address", "").rsplit(".", 2)[0]) == "module.identity"
        and (resource.get("name") == "deploy" or ".deploy" in resource.get("address", ""))
        and kind in DEPLOY_TYPES
    ):
        return True
    role_name = role.rsplit("/", 1)[-1].lower()
    return kind.startswith("aws_iam_") and any(
        isinstance(value, str) and value.lower() in {role.lower(), role_name}
        for value in (values.get(key) for key in ("arn", "name", "role", "role_name"))
    )


def guard_state(state, role, error):
    for resource in state["resources"]:
        if resource["mode"] == "managed" and (
            deployment_identity(resource, role, {})
            or any(deployment_identity(resource, role, instance["attributes"])
                   for instance in resource["instances"])
        ):
            raise error("test state manages a deployment identity; reconcile it outside this workflow")


def guard_plan(plan, role, error):
    for resource in plan.get("resource_changes", []):
        if resource["mode"] != "managed":
            continue
        change = resource["change"]
        if any(deployment_identity(resource, role, change.get(side) or {}) for side in ("before", "after")):
            raise error("test plan would manage a deployment identity")


if __name__ == "__main__":
    destination = Path(sys.argv[1])
    materialize(destination)
    materialize(destination, "bootstrap", remote_bootstrap=True)
