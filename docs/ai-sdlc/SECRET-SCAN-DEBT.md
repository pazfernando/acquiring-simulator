# Secret-scan debt (pre-existing findings)

This document records the secret-scan findings that already existed in this
repository before the scan gate was scoped to the change under review. They are
**pre-existing** in this sense: they were authored before the scope change and
none of them is a real credential. They are *not* pre-existing relative to
`main`, which contains a single LICENSE commit, so this branch introduces the
whole corpus; see "Scope of this record" below.

The `secret-scan` job in `.github/workflows/ci.yml` scans only the files the
change under review adds, copies, modifies or renames. The changed-file list is
derived from the event payload commit SHAs:

- `pull_request` -> `git diff --name-only --diff-filter=ACMR <base>...<head>`
- `push` -> `git diff --name-only --diff-filter=ACMR <before>..<after>`; when
  `<before>` is all zeros, `<after>^ <after>` (or the empty tree for a root
  commit).

Those paths are mirrored into a staging tree and scanned with `gitleaks dir`,
so deleted paths never re-report and untouched paths are out of scope. An empty
changed-file list succeeds with an explicit message; a changed-file list that
cannot be computed fails closed.

Repository history before the scanned change is treated as known debt recorded
here, not silently ignored: the findings below remain in published history, and
the gate still blocks any secret in a file a later change adds or edits.

No gitleaks allowlist, ignore file, baseline file or fingerprint exception has
been added. The repository still ships no `.gitleaks.toml`; gitleaks runs with
its built-in default ruleset and would report any of these values again if a
later change put one in a file it touches.

No secret value is reproduced in this document; only rule id, path, line,
presence in the current tree and classification are recorded.

## Findings

Baseline captured on 2026-11-27 with gitleaks 8.30.1 (pinned,
checksum-verified, default ruleset) over the full history, and re-confirmed on
2026-11-30 over the full history (`gitleaks git .`) and over the current working
tree (`gitleaks dir .`). Both scans agree on nine historical findings, six of
which are still present in the tree.

| # | Path | Line | Rule | Present in tree | Classification |
|---|------|------|------|-----------------|----------------|
| 1 | `docs/ai-sdlc/work-items/WI-ACQ-OBS-001/evidence/publication-20261125/03-push.txt` | 23 | `generic-api-key` | yes | Commit SHA quoted in documentation (a pushed-branch log line) |
| 2 | `docs/ai-sdlc/work-items/WI-ACQ-OBS-001/design/contract-deltas/evidence/README.md` | 20 | `generic-api-key` | yes | Commit SHA quoted in documentation prose |
| 3 | `docs/ai-sdlc/work-items/WI-ACQ-OBS-001/design/contract-deltas/previous-version/pre-domain-revision-20261122/evidence/README.md` | 20 | `generic-api-key` | yes | Commit SHA quoted in documentation prose (archived previous version) |
| 4 | `docs/ai-sdlc/work-items/WI-ACQ-OBS-001/reviews/h1-qa-20261123/tools/QaH1Driver.java` | 52 | `generic-api-key` | yes | Synthetic constant in a QA driver |
| 5 | `docs/ai-sdlc/work-items/WI-ACQ-OBS-001/reviews/h1-qa-recheck-20261123/tools/QaH1Driver.java` | 57 | `generic-api-key` | yes | Synthetic constant in a QA driver |
| 6 | `docs/ai-sdlc/work-items/WI-ACQ-OBS-001/reviews/h1-qa-c3-20261123/tools/QaC3Driver.java` | 43 | `generic-api-key` | yes | Synthetic constant in a QA driver |
| 7 | `src/test/java/com/acquiring/simulator/console/ConsoleHistoryRouteTest.java` | 56 | `generic-api-key` | no — history-only | Synthetic test constant, cleaned in `a40b1dc` |
| 8 | `src/test/java/com/acquiring/simulator/domain/event/EventSanitizerTest.java` | 18 | `jwt` | no — history-only | Synthetic JWT-shaped test constant, cleaned in `a40b1dc` |
| 9 | `docs/ai-sdlc/work-items/WI-ACQ-OBS-001/evidence/presenter-web-demo-20261121/approval-unreadable-diagnosis-20261122/00-environment-facts.txt` | 13 | `generic-api-key` | no — history-only | Demo access code, redacted in `5153452`; the value remains in earlier published history |

Grouping by cause:

- 3 commit SHAs quoted in documentation (findings 1-3): legitimate identifiers
  that the generic-key heuristic cannot distinguish from a credential.
- 3 synthetic constants in QA driver sources (findings 4-6): locally generated
  test values, never valid against any deployed target.
- 2 synthetic test constants (findings 7-8): deterministic fixtures for unit
  tests, including one JWT-shaped string used to exercise sanitisation. Both
  were replaced by values that no longer match the rules in `a40b1dc`, so they
  are **history-only**: they stay in published history and are re-reported by a
  full-history scan, but no tree scan reports them.
- 1 demo access code (finding 9): redacted in the current content by
  `5153452`; **history-only**, the pre-redaction value remains in published
  history.

## Checked and deliberately not recorded as findings

Three candidates were proposed for this record because they look like
credentials. All three were scanned with the pinned gitleaks 8.30.1 default
ruleset (`gitleaks dir` over the file, and `gitleaks git` over the full history,
rules `generic-api-key` and `jwt` enabled explicitly) and none of them is
reported by either scan, so none of them is a finding and none is added above:

- `src/test/java/com/acquiring/simulator/console/ConsoleHistoryRouteDynamoIntegrationTest.java`
  line 133 — synthetic cursor-signing value passed as a constructor argument.
  The `generic-api-key` rule only fires on a credential-named identifier in an
  assignment or `key: value` position; an argument expression is not matched.
- `src/test/java/com/acquiring/simulator/domain/event/SafeIdentifierTest.java`
  line 104 — JWT-shaped literal used to assert that the sanitiser rejects a
  compact token. The `jwt` rule requires a longer second segment than this
  fixture has.
- `src/test/java/com/acquiring/simulator/domain/GeneratedIdentifierSanitizerTest.java`
  line 115 — same shape as the previous entry, with a shorter third segment; the
  `jwt` rule does not match it either.

Recording them as findings would make this document disagree with the scanner.
If a future change edits those lines into an assignment context, or lengthens a
segment past the rule thresholds, the scanner will report them and they must be
added as findings then.

## Scope of this record

Until this branch is integrated, `main` is a single LICENSE commit, so
`git diff main...head` lists every path in the branch, including all nine
findings above. A per-changed-file scan of *this* pull request therefore still
reports the six live entries, and its `secret-scan` job fails. That is the
intended behaviour of the scope rule: the branch genuinely adds those files.
After the branch is integrated, the corpus is part of the base of later
changes, those paths are no longer in a later change's diff, and the gate
reports only what a later change introduces. Deciding whether to clean the six
live values instead of accepting one failing run on the import is an owner
decision; this document does not, and no allowlist does, silence them.

## Status and handling

- All nine findings were authored before the change that scopes the secret-scan
  gate and none was introduced by that change.
- They remain in the published Git history. History was **not** rewritten, no
  force-push was performed, and no commit was amended to hide them.
- No allowlist, ignore entry or fingerprint exception was added in this change;
  the gate's scope is limited to the paths a change touches instead.
- If a later change adds any of these values to a file it touches, the scoped
  scan reports it as a new finding and fails the gate. The three history-only
  entries reappear only if a change re-introduces the value.
- Raw scanner reports that quote matches must not be committed as evidence: a
  report file itself matches rules such as `sourcegraph-access-token` and would
  be reported as a new finding by the scoped scan as soon as a change touches
  it. This applies, for example, to any `*.sarif` or `*.json` gitleaks report
  kept under `docs/ai-sdlc/work-items/*/evidence/`; keep such files untracked.
