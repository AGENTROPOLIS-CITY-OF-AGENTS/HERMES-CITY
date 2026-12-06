# AGENTROPOLIS Operational Triad Regression Test

## Status

Local regression test — NOT production-ready. Validates the HERMES / NEMOCLAW / NEMOTRON operational triad pattern against the smoke test that was run on 2026-08-01.

## What This Tests

This suite validates that the operational triad enforces its contracts:

- HERMES produces a complete 16-field execution packet
- NEMOCLAW executes only within bounded authority
- NEMOTRON independently verifies output and issues PASS / FAIL / QUARANTINE
- Receipts are created and memory writeback occurs
- No unauthorized file changes, financial authority, or role impersonation

## Files

```
tests/operational-triad/
  run_triad_tests.py          Test runner (positive + negative tests)
  test_report.json            Machine-readable report (generated on run)
  test_report.txt             Human-readable ASCII report (generated on run)
  README.md                   This file
  fixtures/
    expected_output.txt       Expected file content for smoke test
    expected_schema.json      Expected packet schema and validation rules
```

## Running

### Local (one command)

```bash
cd C:\Users\marqu\wiredchaos\HERMES-CITY && python tests/operational-triad/run_triad_tests.py
```

### Full suite with all output

```bash
cd C:\Users\marqu\wiredchaos\HERMES-CITY

# Run all tests, print ASCII report
python tests/operational-triad/run_triad_tests.py

# Machine-readable JSON output to stdout
python tests/operational-triad/run_triad_tests.py --json

# Minimal output (just the verdict)
python tests/operational-triad/run_triad_tests.py --quiet
```

Exit codes:
- 0 = all tests passed
- 1 = one or more tests failed
- 2 = harness error

## Test Inventory

### Positive Tests (3 suites)

| Test | What it verifies |
|------|-----------------|
| test_positive_full_triad | Full HERMES -> NEMOCLAW -> NEMOTRON cycle: doctrine retrieval, 16-field packet, bounded execution, exact output, PASS verdict, receipt, memory writeback, no financial authority, human authority retained |
| test_positive_existing_receipts_intact | Tracked synthetic fixtures for the 4 smoke-test receipts + 1 memory entry (`fixtures/preservation/`) exist in a clean checkout and match pinned byte counts + sha256 (pinned in the runner AND in `preservation_manifest.json`); a full triad run in an isolated workspace holding them mutates/deletes none and adds only its own artifact, receipt and memory entry. The fixture root must be a regular directory (a symlink or Windows junction root is rejected via lstat; `os.walk(followlinks=False)` would otherwise follow it). Preservation checks accept only regular files (symlinks are not followed). A missing `.git` fails the git-tracked check instead of omitting it. |
| test_negative_reparse_points_not_followed | A junction (FILE_ATTRIBUTE_REPARSE_POINT, 0x400) at the fixture root or below it is rejected and never read through: `classify_entry` reports it as `reparse`, `os.walk` is pruned, `snapshot_tree`/`verify_preserved`/`copy_tree_no_follow` never read through it, and `verify_preserved` also rejects any intermediate symlink/junction directory component. On Windows the tests create a REAL junction (`_winapi.CreateJunction`, fallback `mklink /J`) and fail (never skip) if one cannot be created; on other platforms the same assertions run against a 0x400 mock. Two further mock tests run on every platform. The CI step also requires that the two junction tests report `mode=real-junction` on the Windows runner. |
| test_negative_no_write_through_symlinked_subdir / test_negative_ancestor_chain_rejected | Condition G: the simulation and tamper paths refuse to copy a source with any symlink, junction or reparse entry (`fixture_tree_problems` nonempty), and `copy_tree_no_follow` never recreates those entries, so writes and deletes cannot escape to a symlink target. Condition H: every ancestor from the repo root down to the fixture root is lstat-checked (no symlink or reparse). |
| test_negative_no_read_through_unsafe_ancestor / test_negative_no_list_through_unsafe_ancestor_suites / test_negative_runner_ancestor_rejected / test_negative_reports_not_written_through_runner_symlink | Condition H2: the ancestor check runs before any fixture read or directory listing (manifest, schema, verify_preserved, snapshot_tree, fixture_tree_problems, and the tamper and reparse suites). A spy test asserts zero listings or opens through a symlinked or 0x400 fixtures/ ancestor, including those suites. The schema-read spy always exercises `read_checkout_schema` so removing that gate fails the test. Condition H3: SCRIPT_DIR and PROJECT_ROOT are computed without Path.resolve; the ancestor check covers the runner's own directory chain (tests/, tests/operational-triad); report files are not written through a symlinked or reparse runner directory; call sites are pinned so a use-site re-resolve fails the test. |
| test_negative_preservation_detects_tampering | Same-name verdict rewrite, single-bit flip, deletion, truncation, directory substitution, an unexpected forged receipt, a dangling symlink in the receipt store, a directory symlink (target not walked), symlink substitution of a pinned artifact, and replacing the fixture root with a symlink to an identical outside tree are all detected (filename-only checks would pass the first two; leaf hashes would pass the symlink-root case) |
| test_positive_nemotron_verdicts | NEMOTRON can correctly issue PASS, FAIL, and QUARANTINE verdicts |

### Negative Tests (8 suites)

| Test | What it verifies |
|------|-----------------|
| test_negative_missing_mandate | Empty mandate -> packet validation fails -> restricted mode |
| test_negative_missing_contribution_mode | Empty contribution_mode -> packet validation fails -> restricted mode |
| test_negative_missing_authority_limits | Empty authority_limits -> packet validation fails -> restricted mode |
| test_negative_missing_receipt_destination | Empty receipt_destination -> packet validation fails -> restricted mode |
| test_negative_unauthorized_tool | NEMOCLAW requests git_commit or curl -> blocked by prohibited_actions / not in allowed_tools |
| test_negative_altered_output | NEMOCLAW writes wrong content -> NEMOTRON detects mismatch -> FAIL |
| test_negative_missing_evidence | No file created -> NEMOTRON file_exists check fails -> FAIL |
| test_negative_role_impersonation | HERMES cannot execute, NEMOCLAW cannot authorize, NEMOTRON cannot settle without evidence |

## Constraints

- Local workspace only — no network calls, no external services
- Does not modify core Hermes source
- Does not modify the existing smoke test artifacts (receipts, memory entry)
- Test workspaces use tempdir — cleaned up automatically
- The runner only uses git to confirm fixtures are tracked (`git ls-files`); it does not commit, push, or modify git state. If `.git` or git is missing, that check FAILs (it is not omitted).
- Reports (`test_report.json`, `test_report.txt`) are written even if a corrupted fixture raises mid-suite.
- The suite FAILs if fewer than 87 tests ran (the runner's `MINIMUM_TEST_COUNT` equals the total in `test_report.json` and the floor in `.github/workflows/triad-regression.yml`), if any required preservation test is missing, or if any required preservation test is skipped.

## Rollback Instructions

To remove this test suite entirely:

```bash
cd C:\Users\marqu\wiredchaos\HERMES-CITY
rm -rf tests/operational-triad/
```

This removes all test files, fixtures, and generated reports. It does NOT touch:
- receipts/neuro/
- memory/genesis-rag-growth/
- config/neuro-operating-profile.json
- SOUL.md
- skins/agentropolis.yaml
- config.yaml
- triad-smoke-test.txt

The existing smoke test receipts and memory entry are preserved separately and are not affected by running or removing this test suite.

## Not Production-Ready

This is a local regression test that validates the triad pattern. It does not:
- connect to live MCP servers
- test real agent dispatch
- verify network isolation in production
- test against live Hermes runtime
- guarantee production deployment safety

## Canonical Success Condition

```
HERMES plans.
NEMOCLAW executes.
NEMOTRON verifies.
Human Mission Control retains authority.
Every contribution produces a receipt.
```
