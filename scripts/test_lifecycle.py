#!/usr/bin/env python3
"""Read the checked-in test lifecycle; absence is a configuration error."""
import argparse
import sys
from pathlib import Path

PENDING = "pending-first-provisioning"
READY = "ready"
PATH = Path(__file__).resolve().parent.parent / "infra/terraform/test-lifecycle.txt"


def read_mode(path=None):
    path = PATH if path is None else path
    if path.is_symlink():
        raise ValueError("test lifecycle must be a checked-in file")
    raw = path.read_bytes()
    for mode in (PENDING, READY):
        if raw == (mode + "\n").encode():
            return mode
    raise ValueError("invalid test lifecycle; expected one exact version-controlled mode")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--require-ready", action="store_true")
    args = parser.parse_args()
    try:
        mode = read_mode()
        if args.require_ready and mode != READY:
            raise ValueError("test lifecycle is pending; follow the first-provisioning guide before using hosted PLAN")
    except (OSError, ValueError) as exc:
        print(f"::error::{exc}", file=sys.stderr)
        return 1
    print(mode)
    return 0


if __name__ == "__main__":
    sys.exit(main())
