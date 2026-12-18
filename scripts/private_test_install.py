"""Retired TEST operator model for offline contract tests only."""
import sys
from verify_test_release import require


def aws(service, operation, **body):
    raise RuntimeError("Retired TEST operator; no provider access")


def foundation_session(target):
    caller = aws("sts", "get-caller-identity")
    prefix = f"arn:aws:sts::{target['account']}:assumed-role/"
    require(caller["Account"] == target["account"] and caller["Arn"].startswith(prefix)
            and caller["Arn"].split("/")[-2] != target["role"].split("/")[-1],
            "private foundation session required")


if __name__ == "__main__":
    sys.exit("Retired TEST operator. Only protected deploy-product is active.")
