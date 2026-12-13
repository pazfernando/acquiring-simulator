# WI-ACQ-OBS-001 — Sanitized historical test report summary

This is the tracked successor for the 87 raw Surefire reports in the bundles below. Each original raw report path maps to the row for its bundle (the first directory under `evidence/`, including reports that were nested under `surefire-reports/`). The source snapshot for the raw files is `820ec898e5d44eb2a5b779529c4a72aaf6d805cc`. It identifies the report bytes used for this summary; it does not identify the source revision tested by any historical run.

| Historical evidence bundle | Report files | Count source | Tests | Failures | Errors | Skipped |
| --- | ---: | --- | ---: | ---: | ---: | ---: |
| [p1b2d-2026-11-20](p1b2d-2026-11-20/manifest.md) | 3 | XML | 18 | 0 | 0 | 0 |
| [p1b6c-edge-20261120T182454Z](p1b6c-edge-20261120T182454Z/manifest.md) | 1 | Text | 7 | 0 | 0 | 0 |
| [p1b6c-test-20261120T182127Z](p1b6c-test-20261120T182127Z/manifest.md) | 2 | XML and text agree | 5 | 0 | 0 | 0 |
| [p1b6d-20261120T183430Z](p1b6d-20261120T183430Z/MANIFEST.md) | 2 | Text | 16 | 0 | 0 | 0 |
| [p1close-20261120T185404Z](p1close-20261120T185404Z/MAPPING.md) | 1 | XML | 2 | 0 | 0 | 0 |
| [p2a1c-20261120T191659Z](p2a1c-20261120T191659Z/EVIDENCE-MANIFEST.md) | 1 | Text | 94 | 2 | 0 | 0 |
| [p2a8-20261120T203052Z](p2a8-20261120T203052Z/EVIDENCE-MANIFEST.md) | 1 | XML | 53 | 0 | 0 | 0 |
| [p2a9-20261120T203715Z](p2a9-20261120T203715Z/EVIDENCE-MANIFEST.md) | 1 | XML | 51 | 0 | 0 | 0 |
| [p2b5c-20261120T221345Z](p2b5c-20261120T221345Z/MANIFEST.md) | 2 | XML and text agree | 15 | 0 | 0 | 0 |
| [p2b6b-20261120T223019Z](p2b6b-20261120T223019Z/MANIFEST.md) | 2 | XML | 10 | 0 | 0 | 0 |
| [p2b7-20261120T223613Z](p2b7-20261120T223613Z/MANIFEST.md) | 1 | XML | 3 | 0 | 0 | 0 |
| [p2b8-20261120T224049Z](p2b8-20261120T224049Z/MANIFEST.md) | 3 | XML | 46 | 0 | 0 | 0 |
| [p2c4-fullsuite-20261120T224632Z](p2c4-fullsuite-20261120T224632Z/MANIFEST.md) | 63 | XML | 959 | 0 | 0 | 0 |
| [t3-timeout-default-20261120](t3-timeout-default-20261120/MANIFEST.md) | 4 | XML | 45 | 0 | 0 | 0 |

Counts come from XML suite counters or text summary counters; duplicate XML/text representations are counted once. Rows may cover overlapping tests and should not be added together as a count of unique tests. The tests were not rerun for this change. The summary retains only aggregate results and documentary references.

## Historical references and checksums

Use the bundle row above when an existing record refers to a raw report. The linked records retain original run context and references. Raw entries in the following checksum records still identify the original bytes; a fresh checkout lacks those files and cannot verify the raw entries directly:

- [p1b2d checksums](p1b2d-2026-11-20/hashes.txt)
- [p2b6b manifest](p2b6b-20261120T223019Z/MANIFEST.md)
- [p2b7 manifest](p2b7-20261120T223613Z/MANIFEST.md) and [checksums](p2b7-20261120T223613Z/evidence.sha256)
- [p2b8 checksums](p2b8-20261120T224049Z/evidence.sha256)
- [p2c4 full-suite checksums](p2c4-fullsuite-20261120T224632Z/evidence.sha256)
- [T3 timeout-default checksums](t3-timeout-default-20261120/evidence.sha256)

The original files remain available in the retained local checkout for exact-byte verification. This summary does not replace any raw-file checksum or extend the historical verification scope.
