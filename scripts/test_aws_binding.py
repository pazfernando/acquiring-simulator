"""Validate the test Environment's identity independently of release evidence."""
import hashlib
import re


class BindingError(ValueError):
    pass


def valid_role(account, role):
    if not isinstance(role, str) or not re.fullmatch(r"[0-9]{12}", account):
        return False
    # The path includes its leading and trailing slash. IAM permits
    # printable ASCII there, but the final name has a narrower grammar.
    prefix = f"arn:aws:iam::{account}:role/"
    return role.startswith(prefix) and bool(re.fullmatch(
        r"(?:[!-~]{1,510}/)?[A-Za-z0-9_+=,.@-]{1,64}", role[len(prefix):]
    ))


def publish_outside_scope(environ, output):
    if "TF_TEST_PRIVATE_BUCKET" in environ:
        print("outside_private=" + scope_digest(environ["TF_TEST_PRIVATE_BUCKET"]), file=output)
    for field in ("account_id", "role_arn"):
        value = environ.get("AWS_" + field.upper(), "")
        print(f"outside_{field}={scope_digest(value)}", file=output)


def scope_digest(value):
    return hashlib.sha256(value.lower().encode()).hexdigest()


def test_identity(environ):
    account = environ.get("AWS_ACCOUNT_ID", "")
    role = environ.get("AWS_ROLE_ARN", "")
    for field, value, valid in (
        ("ACCOUNT_ID", account, bool(re.fullmatch(r"[0-9]{12}", account))),
        ("ROLE_ARN", role, valid_role(account, role)),
    ):
        if not valid:
            raise BindingError(f"{'invalid' if value else 'missing'} test variable: AWS_{field}")
    for field, value in (("ACCOUNT_ID", account), ("ROLE_ARN", role)):
        outside = environ.get("OUTSIDE_AWS_" + field, "")
        if not re.fullmatch(r"[0-9a-f]{64}", outside) or outside == scope_digest(value):
            raise BindingError(f"cannot prove test Environment scope for AWS_{field}")
    return account, role


if __name__ == "__main__":
    import os

    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        publish_outside_scope(os.environ, output)
