# Secret-scan debt (pre-existing findings)

This document records the secret-scan findings that already existed in this
repository before the scan gate was scoped to the change under review. They are
**pre-existing**: none of them was introduced by the change that added this
document, and none is a real credential.

The `secret-scan` job in `.github/workflows/ci.yml` now scans only the commits
introduced by the change under review (the pull-request `base..head` range or
the push `before..after` range) plus the checked-out tree. Repository history
before this change is treated as known debt recorded here, not silently
ignored: the findings below remain in published history, and the gate still
blocks any secret introduced by a later change.

No gitleaks allowlist, ignore file, baseline file or fingerprint exception has
been added. The repository still ships no `.gitleaks.toml`; gitleaks runs with
its built-in default ruleset and would report any of these values again if a
later change re-introduced one of them.

No secret value is reproduced in this document; only rule id, path, line and
classification are recorded.

## Findings

The baseline was captured on 2026-11-27 with gitleaks 8.30.1 (pinned,
checksum-verified) over the full history, and re-confirmed against the current
working tree.

| # | Path | Line | Rule | Classification |
|---|------|------|------|----------------|
| 1 | `docs/ai-sdlc/work-items/WI-ACQ-OBS-001/evidence/publication-20261125/03-push.txt` | 23 | `generic-api-key` | Commit SHA quoted in documentation (a pushed-branch log line) |
| 2 | `docs/ai-sdlc/work-items/WI-ACQ-OBS-001/design/contract-deltas/evidence/README.md` | 20 | `generic-api-key` | Commit SHA quoted in documentation prose |
| 3 | `docs/ai-sdlc/work-items/WI-ACQ-OBS-001/design/contract-deltas/previous-version/pre-domain-revision-20261122/evidence/README.md` | 20 | `generic-api-key` | Commit SHA quoted in documentation prose (archived previous version) |
| 4 | `docs/ai-sdlc/work-items/WI-ACQ-OBS-001/reviews/h1-qa-20261123/tools/QaH1Driver.java` | 52 | `generic-api-key` | Synthetic constant in a QA driver |
| 5 | `docs/ai-sdlc/work-items/WI-ACQ-OBS-001/reviews/h1-qa-recheck-20261123/tools/QaH1Driver.java` | 57 | `generic-api-key` | Synthetic constant in a QA driver |
| 6 | `docs/ai-sdlc/work-items/WI-ACQ-OBS-001/reviews/h1-qa-c3-20261123/tools/QaC3Driver.java` | 43 | `generic-api-key` | Synthetic constant in a QA driver |
| 7 | `src/test/java/com/acquiring/simulator/console/ConsoleHistoryRouteTest.java` | 56 | `generic-api-key` | Synthetic test constant |
| 8 | `src/test/java/com/acquiring/simulator/domain/event/EventSanitizerTest.java` | 18 | `jwt` | Synthetic JWT-shaped test constant |
| 9 | `docs/ai-sdlc/work-items/WI-ACQ-OBS-001/evidence/presenter-web-demo-20261121/approval-unreadable-diagnosis-20261122/00-environment-facts.txt` | 13 | `generic-api-key` | Demo access code; redacted in the current content, value remains in earlier published history |

Grouping by cause:

- 3 commit SHAs quoted in documentation (findings 1-3): legitimate identifiers
  that the generic-key heuristic cannot distinguish from a credential.
- 3 synthetic constants in QA driver sources (findings 4-6): locally generated
  test values, never valid against any deployed target.
- 2 synthetic test constants (findings 7-8): deterministic fixtures for unit
  tests, including one JWT-shaped string used to exercise sanitisation.
- 1 demo access code (finding 9): the committed evidence was redacted in the
  current content; the pre-redaction value remains in published history.

## Status and handling

- All nine findings pre-date the change that scopes the secret-scan gate and
  were not introduced by it.
- They remain in the published Git history. History was **not** rewritten, no
  force-push was performed, and no commit was amended to hide them.
- No allowlist, ignore entry or fingerprint exception was added in this change;
  the gate's scope is narrowed to the commits under review instead.
- If a later change adds any of these values again, the scoped scan reports it
  as a new finding and fails the gate.
- Raw scanner reports that quote matches must not be committed as evidence: a
  report file itself matches rules such as `sourcegraph-access-token` and would
  be reported as a new finding by the scoped scan.
