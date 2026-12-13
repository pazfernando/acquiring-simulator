"""Reject generated test reports from a Git ls-files -z stream."""

import sys


REPORT_DIRECTORIES = {b"reports", b"surefire-reports"}


def blocked_path(path: bytes) -> bool:
    # Match the report-specific rules in .gitignore at any depth.
    *parents, name = path.split(b"/")
    return (
        (not name.endswith(b".md") and any(part in REPORT_DIRECTORIES for part in parents))
        or (name.startswith(b"TEST-") and name.endswith(b".xml"))
        or name == b"surefire-report.xml"
        or name.endswith(b"surefire-report.txt")
    )


def main() -> int:
    try:
        data = sys.stdin.buffer.read()
    except OSError:
        print("::error::Could not read the tracked-path inventory.")
        return 1
    entries = data.split(b"\0")
    if entries.pop() or any(
        part in (b"", b".", b"..")
        for path in entries
        for part in path.split(b"/")
    ):
        print("::error::Malformed tracked-path inventory.")
        return 1
    if any(blocked_path(path) for path in entries):
        print("::error::Generated test reports must not be tracked. Keep raw reports local and retain only sanitized evidence.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
