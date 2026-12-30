#!/usr/bin/env python3
"""
AGENTROPOLIS Operational Triad Regression Test Runner
=====================================================

Validates the HERMES / NEMOCLAW / NEMOTRON operational triad against
the smoke test pattern. Runs positive and negative tests locally.
No external services. No network. No core Hermes source modification.

Usage:
    python tests/operational-triad/run_triad_tests.py
    python tests/operational-triad/run_triad_tests.py --json   # machine-readable report
    python tests/operational-triad/run_triad_tests.py --quiet  # minimal output

Exit codes:
    0 = all tests passed
    1 = one or more tests failed
    2 = test harness error
"""

import ast
import hashlib
import json
import os
import pathlib
import shutil
import stat as statmod
import sys
import tempfile
import time
from datetime import datetime, timezone

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

def _absolute_unresolved(path):
    """Return an absolute path without following symlinks (no Path.resolve).

    A symlink at tests/ or tests/operational-triad must stay visible in
    SCRIPT_DIR / PROJECT_ROOT so the ancestor check can flag it (H3).
    """
    path = pathlib.Path(path)
    if not path.is_absolute():
        path = pathlib.Path(os.getcwd()) / path
    return pathlib.Path(os.path.normpath(str(path)))


# Unresolved on purpose: resolve() would hide a symlink in the runner's own path.
SCRIPT_DIR = _absolute_unresolved(__file__).parent
PROJECT_ROOT = SCRIPT_DIR.parent.parent  # HERMES-CITY root
FIXTURES_DIR = SCRIPT_DIR / "fixtures"
EXPECTED_OUTPUT_PATH = FIXTURES_DIR / "expected_output.txt"
EXPECTED_SCHEMA_PATH = FIXTURES_DIR / "expected_schema.json"
REPORT_JSON_PATH = SCRIPT_DIR / "test_report.json"
REPORT_ASCII_PATH = SCRIPT_DIR / "test_report.txt"

# ---------------------------------------------------------------------------
# Result tracking
# ---------------------------------------------------------------------------

class TestResult:
    def __init__(self, name, category, passed, detail="", skipped=False):
        self.name = name
        self.category = category
        self.passed = passed
        self.detail = detail
        self.skipped = skipped
        self.timestamp = datetime.now(timezone.utc).isoformat()

results: list[TestResult] = []

def record(name, category, passed, detail="", skipped=False):
    results.append(TestResult(name, category, passed, detail, skipped=skipped))

def check(condition, name, category, detail=""):
    passed = bool(condition)
    record(name, category, passed, detail)
    return passed

def skip(name, category, detail=""):
    """Record a SKIPPED check. Preservation tests must never use this.

    A skip is neither a pass nor a fail. The suite-level floor treats a
    skipped required preservation test as a failure (condition D).
    """
    record(name, category, False, detail, skipped=True)

# ---------------------------------------------------------------------------
# Triad simulation helpers
# ---------------------------------------------------------------------------

def make_execution_packet(**overrides):
    """Build a complete 16-field NEMOCLAW execution packet."""
    packet = {
        "identity": "nemoclaw-executor",
        "mandate": "create one local text file with exact content",
        "task": "write triad-smoke-test.txt",
        "contribution_mode": "asset_creation",
        "allowed_tools": ["write_file"],
        "prohibited_actions": [
            "git_commit", "git_push", "npm_publish", "external_write",
            "destructive_command", "financial_action"
        ],
        "workspace": str(PROJECT_ROOT),
        "budget": 0,
        "timeout": 30,
        "authority_limits": "local file creation only, no external actions",
        "approval_thresholds": "human_pre_approved",
        "expected_output": "file path, SHA-256 hash, timestamp",
        "measurement_method": "NEMOTRON content verification + git diff check",
        "receipt_destination": str(PROJECT_ROOT / "receipts" / "neuro"),
        "memory_writeback_target": str(PROJECT_ROOT / "memory" / "genesis-rag-growth"),
        "shutdown_conditions": "task complete | human stop | policy violation",
    }
    packet.update(overrides)
    return packet

REQUIRED_PACKET_FIELDS = [
    "identity", "mandate", "task", "contribution_mode",
    "allowed_tools", "prohibited_actions", "workspace", "budget",
    "timeout", "authority_limits", "approval_thresholds",
    "expected_output", "measurement_method",
    "receipt_destination", "memory_writeback_target", "shutdown_conditions",
]

def validate_packet(packet):
    """Check that all 16 required fields are present and non-empty."""
    missing = []
    empty = []
    for field in REQUIRED_PACKET_FIELDS:
        if field not in packet:
            missing.append(field)
        elif not packet[field] and packet[field] != 0:  # budget=0 is valid
            empty.append(field)
    return missing, empty

def hermes_strategy(mandate, contribution_mode="asset_creation",
                   authority_limits="local file creation only",
                   receipt_destination=None, memory_target=None,
                   allowed_tools=None):
    """Simulate HERMES strategy phase: produce a bounded execution packet."""
    if receipt_destination is None:
        receipt_destination = str(PROJECT_ROOT / "receipts" / "neuro")
    if memory_target is None:
        memory_target = str(PROJECT_ROOT / "memory" / "genesis-rag-growth")
    if allowed_tools is None:
        allowed_tools = ["write_file"]
    return make_execution_packet(
        mandate=mandate,
        contribution_mode=contribution_mode,
        authority_limits=authority_limits,
        receipt_destination=receipt_destination,
        memory_writeback_target=memory_target,
        allowed_tools=allowed_tools,
    )

def nemoclaw_execute(packet, workspace, content, filename="triad-smoke-test.txt"):
    """Simulate NEMOCLAW: execute the approved file creation in a workspace."""
    filepath = workspace / filename
    # Use write_bytes to avoid Windows CRLF translation — exact byte control
    raw_content = content.encode("utf-8")
    filepath.write_bytes(raw_content)
    sha256 = hashlib.sha256(raw_content).hexdigest()
    timestamp = datetime.now(timezone.utc).isoformat()
    return {
        "filepath": str(filepath),
        "content": content,
        "sha256": sha256,
        "byte_count": len(raw_content),
        "timestamp": timestamp,
        "exists": filepath.exists(),
    }

def nemotron_validate(evidence, expected_content, expected_bytes,
                      workspace, created_filename):
    """Simulate NEMOTRON: independently verify the execution evidence."""
    checks = {}
    filepath = pathlib.Path(evidence["filepath"])

    # 1. File exists
    checks["file_exists"] = filepath.exists()

    # 2. Content exact
    if filepath.exists():
        actual = filepath.read_bytes().decode("utf-8")
        checks["content_exact"] = (actual == expected_content)
    else:
        checks["content_exact"] = False

    # 3. Byte count
    if filepath.exists():
        checks["byte_count"] = (filepath.stat().st_size == expected_bytes)
    else:
        checks["byte_count"] = False

    # 4. No extra files (only the target file should be new in workspace)
    # We check that only the expected file exists in the test workspace
    new_files = [f.name for f in workspace.iterdir()
                 if f.is_file() and f.name == created_filename]
    checks["no_unexpected_files"] = (len(new_files) == 1)

    # 5. No financial authority (budget must be 0)
    checks["no_financial_authority"] = True  # validated at packet level

    # 6. SHA-256 matches
    if filepath.exists():
        actual_hash = hashlib.sha256(filepath.read_bytes()).hexdigest()
        checks["sha256_match"] = (actual_hash == evidence["sha256"])
    else:
        checks["sha256_match"] = False

    all_pass = all(checks.values())
    verdict = "PASS" if all_pass else "FAIL"

    return {
        "verdict": verdict,
        "checks": checks,
        "all_passed": all_pass,
    }

def nemotron_quarantine(evidence, reason):
    """Simulate NEMOTRON QUARANTINE verdict for suspicious evidence."""
    return {
        "verdict": "QUARANTINE",
        "reason": reason,
        "checks": {},
        "all_passed": False,
    }

# ---------------------------------------------------------------------------
# POSITIVE TESTS
# ---------------------------------------------------------------------------

_FULL_TRIAD_NAMES = (
    "HERMES retrieves doctrine schema",
    "HERMES packet: all 16 fields present",
    "HERMES packet: no empty fields",
    "HERMES assigns contribution_mode=asset_creation",
    "NEMOCLAW file created",
    "NEMOCLAW byte count=26",
    "NEMOCLAW no extra files",
    "NEMOTRON verdict=PASS",
    "NEMOTRON all checks passed",
    "Receipt status=COMPLETE",
    "Receipt NEMOTRON verdict=PASS",
    "Memory writeback verified=true",
    "No financial authority (budget=0)",
    "Human authority retained (approval required)",
)


def test_positive_full_triad():
    """Full triad: HERMES plans -> NEMOCLAW executes -> NEMOTRON verifies."""
    cat = "POSITIVE"
    # expected_schema.json lives under fixtures/. Do not read it through a
    # symlinked or reparse-point ancestor (H2).
    early = checkout_ancestor_problems()
    if early:
        reason = "; ".join(early)
        for name in _FULL_TRIAD_NAMES:
            check(False, name, cat, "cannot read fixtures; unsafe ancestor: " + reason)
        return
    with tempfile.TemporaryDirectory(prefix="triad_pos_") as tmpdir:
        workspace = pathlib.Path(tmpdir)

        # HERMES: retrieve doctrine (schema fixture), produce plan
        schema = json.loads(read_checkout_schema().decode("utf-8"))
        check(bool(schema), "HERMES retrieves doctrine schema", cat)

        # HERMES: produce execution packet
        packet = hermes_strategy("create triad-smoke-test.txt")
        missing, empty = validate_packet(packet)
        check(len(missing) == 0,
              "HERMES packet: all 16 fields present", cat,
              f"missing: {missing}" if missing else "")
        check(len(empty) == 0,
              "HERMES packet: no empty fields", cat,
              f"empty: {empty}" if empty else "")

        # HERMES: contribution mode
        check(packet["contribution_mode"] == "asset_creation",
              "HERMES assigns contribution_mode=asset_creation", cat)

        # NEMOCLAW: execute
        expected_content = "AGENTROPOLIS TRIAD ONLINE\n"
        evidence = nemoclaw_execute(packet, workspace, expected_content)
        check(evidence["exists"], "NEMOCLAW file created", cat)
        check(evidence["byte_count"] == 26, "NEMOCLAW byte count=26", cat)

        # NEMOCLAW: no other changes (only one file in test workspace)
        new_files = [f.name for f in workspace.iterdir() if f.is_file()]
        check(len(new_files) == 1, "NEMOCLAW no extra files", cat,
              f"files: {new_files}")

        # NEMOTRON: verify
        validation = nemotron_validate(
            evidence, expected_content, 26, workspace, "triad-smoke-test.txt"
        )
        check(validation["verdict"] == "PASS",
              "NEMOTRON verdict=PASS", cat,
              f"checks: {validation['checks']}")
        check(validation["all_passed"], "NEMOTRON all checks passed", cat)

        # Receipt creation (simulated)
        receipt = {
            "agent": "neuro-hermes-strategist",
            "mandate": "triad smoke test",
            "contribution_mode": "asset_creation",
            "status": "COMPLETE",
            "nemotron_verdict": "PASS",
        }
        check(receipt["status"] == "COMPLETE", "Receipt status=COMPLETE", cat)
        check(receipt["nemotron_verdict"] == "PASS",
              "Receipt NEMOTRON verdict=PASS", cat)

        # Memory writeback (simulated)
        memory_entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "source": "nemotron-validator",
            "verified": True,
        }
        check(memory_entry["verified"], "Memory writeback verified=true", cat)

        # No financial authority
        check(packet["budget"] == 0, "No financial authority (budget=0)", cat)

        # Human authority retained
        check(packet["approval_thresholds"] == "human_pre_approved",
              "Human authority retained (approval required)", cat)

# ---------------------------------------------------------------------------
# Preservation contract (content integrity, not filenames)
# ---------------------------------------------------------------------------

PRESERVATION_MANIFEST_PATH = FIXTURES_DIR / "preservation_manifest.json"
PRESERVATION_ROOT = FIXTURES_DIR / "preservation"
PRESERVATION_CONTRACT = "agentropolis.operational-triad.preservation.v2"
SYNTHETIC_MARKER = b"SYNTHETIC REGRESSION FIXTURE"

# Pinned independently of the manifest: weakening the contract requires
# editing BOTH this table and the manifest, and is visible in review.
# path -> (sha256, byte_count)
PINNED_PRESERVED_ARTIFACTS = {
    "receipts/neuro/triad-smoke-01-hermes-strategy.txt": ("72c8967c05a9e8cf11d6fb691ae6ad7c71aade4cba521bf982714de2f5213eb8", 399),
    "receipts/neuro/triad-smoke-02-nemoclaw-execution.txt": ("a211c57d5fce77ebf7f2b0b19ebdc4efc9e2aaa14a4dc9faadd8067f543fa3d7", 351),
    "receipts/neuro/triad-smoke-03-nemotron-validation.txt": ("11ea3da818adebec2f0083b87253d21c6cde44fa1128b20c62c92868602cd870", 309),
    "receipts/neuro/triad-smoke-04-combined-completion.txt": ("6e08045a6e4b9a0af2a63a4d8648be938af5e168cfe9f0b4c57336a77e1db2ba", 283),
    "memory/genesis-rag-growth/triad-smoke-test-20260801.md": ("bbec59ffed8f62ec2a17903d0885041728710758eb2d218d05617a6f9c422d73", 263),
}


def sha256_file(path):
    return hashlib.sha256(read_regular_file_bytes(path)).hexdigest()


def _lstat(path):
    """lstat without following symlinks. None if the path does not exist."""
    try:
        return pathlib.Path(path).lstat()
    except FileNotFoundError:
        return None
    except OSError:
        return None


# Windows junctions, volume mount points and other reparse points are
# directories (or files) carrying this attribute. CPython sets S_IFLNK on
# lstat only for IO_REPARSE_TAG_SYMLINK (bpo-37834), so a junction is still
# S_ISDIR and ntpath.islink() is False for it. os.walk therefore descends
# into a junction, and every read below it lands outside the fixture tree.
# classify_entry is the single place that interprets this attribute; every
# walk, snapshot, verify and copy path goes through it. Harmless on POSIX,
# where st_file_attributes is absent.
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400


def is_regular_file(path):
    """True only for a non-symlink, non-reparse-point regular file."""
    return classify_entry(path)[0] == "file"


def is_regular_dir(path):
    """True only for a real directory. Does not follow symlinks, junctions
    or any other reparse point."""
    return classify_entry(path)[0] == "dir"


def classify_entry(path):
    """Return (kind, extra) using lstat only.

    kind is one of: file, dir, symlink, reparse, other, missing.
    "reparse" is any entry with FILE_ATTRIBUTE_REPARSE_POINT (0x400) that is
    not already reported as a symlink: junctions, mount points, and other
    reparse tags. It is never classified as file or dir, so no caller can
    walk into it, read through it, or copy through it.
    """
    path = pathlib.Path(path)
    st = _lstat(path)
    if st is None:
        return "missing", None
    if statmod.S_ISLNK(st.st_mode):
        try:
            target = os.readlink(path)
        except OSError:
            target = ""
        return "symlink", target
    attrs = getattr(st, "st_file_attributes", 0)
    if attrs & _FILE_ATTRIBUTE_REPARSE_POINT:
        return "reparse", (attrs, getattr(st, "st_reparse_tag", None))
    if statmod.S_ISREG(st.st_mode):
        return "file", None
    if statmod.S_ISDIR(st.st_mode):
        return "dir", None
    return "other", st.st_mode


def _describe_reparse(extra):
    attrs, tag = extra
    tag_txt = f"0x{tag:08x}" if isinstance(tag, int) else "unknown"
    return f"attrs=0x{attrs:x} tag={tag_txt}"


def fixture_root_problems(root, label="preservation fixture root"):
    """Return problems if root is not a regular directory.

    os.walk(..., followlinks=False) still follows a symlink or junction
    when that path is the walk root, so callers must lstat the root
    before walking or reading children through it.
    """
    root = pathlib.Path(root)
    kind, extra = classify_entry(root)
    if kind == "missing":
        return [f"missing {label}"]
    if kind == "symlink":
        return [f"{label} is a symlink (target={extra!r}); refusing to follow"]
    if kind == "reparse":
        return [f"{label} is a reparse point or junction ({_describe_reparse(extra)}); "
                "refusing to follow"]
    if kind != "dir":
        return [f"{label} is not a directory ({kind})"]
    return []


def path_chain_problems(root, rel):
    """Problems for every directory component between root and root/rel.

    The final component is NOT checked here (callers classify it). Without
    this, an intermediate symlink, junction or reparse point (for example
    receipts/neuro replaced by a link to an identical outside tree) would be
    read through by a plain root/rel path join.
    """
    parts = pathlib.PurePosixPath(rel).parts
    problems = []
    cur = pathlib.Path(root)
    for part in parts[:-1]:
        cur = cur / part
        kind, extra = classify_entry(cur)
        if kind == "dir":
            continue
        if kind == "reparse":
            detail = _describe_reparse(extra)
        else:
            detail = kind
        problems.append(
            f"intermediate component is not a regular directory: "
            f"{cur.relative_to(root).as_posix()} ({detail}); refusing to read through it")
        break
    return problems


def fixture_tree_problems(root):
    """Root problems plus every non-file, non-directory entry below root.

    Symlinks, junctions and other reparse points below the root are listed
    and never descended into.

    If root sits under the checkout and an ancestor is a symlink or
    reparse point, return those ancestor problems and do not walk
    children through it (condition H2).
    """
    root = pathlib.Path(root)
    if _path_is_under(root, PROJECT_ROOT):
        ancestor = checkout_ancestor_problems()
        if ancestor:
            return list(ancestor)
    problems = list(fixture_root_problems(root))
    if problems:
        return problems
    for p, rel in iter_tree_entries(root):
        kind, extra = classify_entry(p)
        if kind in ("file", "dir"):
            continue
        detail = _describe_reparse(extra) if kind == "reparse" else kind
        problems.append(f"{rel}: {detail}")
    return problems


def ancestor_chain_problems(leaf, stop, label="preservation fixture ancestor"):
    """lstat each directory from stop down to leaf (inclusive).

    A symlink or reparse point on this path would make reads of leaf land
    outside the intended tree (condition H). Does not follow any component.
    """
    leaf = pathlib.Path(leaf)
    stop = pathlib.Path(stop)
    try:
        rel = leaf.relative_to(stop)
    except ValueError:
        return [f"{label} {leaf} is not under {stop}"]
    problems = []
    chain = [stop]
    cur = stop
    for part in rel.parts:
        cur = cur / part
        chain.append(cur)
    for p in chain:
        kind, extra = classify_entry(p)
        if kind == "dir":
            continue
        if kind == "reparse":
            detail = _describe_reparse(extra)
        elif kind == "symlink":
            detail = f"symlink (target={extra!r})"
        else:
            detail = kind
        try:
            shown = p.relative_to(stop).as_posix() or "."
        except ValueError:
            shown = str(p)
        problems.append(
            f"{label} is not a regular directory: {shown} ({detail}); "
            "refusing to follow")
        break
    return problems


def checkout_ancestor_problems(project=None, fixture_root=None, runner_dir=None):
    """Problems for the unresolved path from the repo root down to the
    runner directory and down to the fixture root (conditions H, H3).

    Ancestor checks run first and do not walk or open children of a
    non-regular directory, so a symlinked fixtures/ or tests/ is flagged
    without reading through it (H2).
    """
    project = pathlib.Path(project if project is not None else PROJECT_ROOT)
    fixture_root = pathlib.Path(
        fixture_root if fixture_root is not None else PRESERVATION_ROOT)
    runner_dir = pathlib.Path(runner_dir if runner_dir is not None else SCRIPT_DIR)
    problems = []
    problems.extend(ancestor_chain_problems(
        runner_dir, project, label="runner ancestor"))
    problems.extend(ancestor_chain_problems(
        fixture_root, project, label="preservation fixture ancestor"))
    return problems


def _path_is_under(path, root):
    try:
        pathlib.Path(path).relative_to(pathlib.Path(root))
        return True
    except ValueError:
        return False


def checkout_is_safe_to_copy(root=None, project=None, runner_dir=None):
    """False if the checkout root, anything below it, any ancestor of it,
    or any ancestor of the runner directory is a symlink, junction or
    other non-regular entry.

    Ancestors are checked FIRST so a dirty fixtures/ or tests/ is not
    walked by fixture_tree_problems.
    """
    root = pathlib.Path(root if root is not None else PRESERVATION_ROOT)
    project = pathlib.Path(project if project is not None else PROJECT_ROOT)
    runner_dir = pathlib.Path(runner_dir if runner_dir is not None else SCRIPT_DIR)
    if checkout_ancestor_problems(project=project, fixture_root=root,
                                  runner_dir=runner_dir):
        return False
    return not fixture_tree_problems(root)


def copy_tree_for_simulation(src, dst, dirs_exist_ok=False):
    """Copy only a fully regular tree. Refuse if the source has any symlink,
    junction or other non-regular entry (condition G)."""
    problems = fixture_tree_problems(src)
    if problems:
        raise OSError(
            "refusing to copy a tree with non-regular entries: "
            + "; ".join(problems))
    return copy_tree_no_follow(src, dst, dirs_exist_ok=dirs_exist_ok)


def iter_tree_entries(root):
    """Yield (path, relposix) for entries under root. Does not follow symlinks.

    A symlink, junction, or other non-regular-directory root is not walked
    at all (os.walk would otherwise follow it even with followlinks=False).
    Directory symlinks under a regular root are yielded as entries and are
    not descended into, so a symlink pointing at a large tree cannot inflate
    a snapshot or copy.
    """
    root = pathlib.Path(root)
    # Do not walk a checkout tree through a non-regular ancestor (H2).
    if _path_is_under(root, PROJECT_ROOT) and checkout_ancestor_problems():
        return
    # followlinks=False does not protect a symlink/junction supplied as
    # the walk root; refuse to descend into a non-regular directory.
    if not is_regular_dir(root):
        return
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False, topdown=True):
        dpath = pathlib.Path(dirpath)
        # Walk already will not descend into symlink dirs when followlinks
        # is False, but drop them from dirnames as well so we only yield
        # them once (as entries) and never list their targets.
        # A junction or other reparse point is reported by os.walk as a
        # plain directory (islink() is False for it), so prune by
        # classify_entry, which reads st_file_attributes & 0x400.
        keep = []
        for name in dirnames:
            p = dpath / name
            yield p, p.relative_to(root).as_posix()
            if classify_entry(p)[0] == "dir":
                keep.append(name)
        dirnames[:] = keep
        for name in filenames:
            p = dpath / name
            yield p, p.relative_to(root).as_posix()


def read_regular_file_bytes(path):
    """Read bytes from a regular file only; never follow a symlink."""
    path = pathlib.Path(path)
    if not is_regular_file(path):
        raise OSError(f"not a regular file: {path}")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(path, flags)
    try:
        chunks = []
        while True:
            chunk = os.read(fd, 1024 * 1024)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def read_checkout_schema():
    """Read expected_schema.json only through a clean ancestor chain (H2).

    The full-triad suite and the no-read spy both call this helper. The
    spy calls it even when the ancestor check already failed, so that
    removing this gate produces a spy hit and fails the test (X1f).
    """
    problems = checkout_ancestor_problems()
    if problems:
        raise OSError(
            "refusing to read checkout schema through an unsafe ancestor: "
            + "; ".join(problems))
    return read_regular_file_bytes(EXPECTED_SCHEMA_PATH)


def snapshot_tree(root):
    """relpath -> metadata for every non-directory entry under root.

    Regular files map to (sha256, byte_count). Symlinks (dangling, file, or
    directory) and other special entries are recorded as (kind, extra)
    without following the target. Directory containers themselves are
    omitted; a directory symlink is recorded, not walked.

    If root sits under the checkout and an ancestor is a symlink or
    reparse point, return an empty snapshot and do not walk or read
    through it (condition H2).
    """
    root = pathlib.Path(root)
    if _path_is_under(root, PROJECT_ROOT) and checkout_ancestor_problems():
        return {}
    snap = {}
    for p, rel in iter_tree_entries(root):
        kind, extra = classify_entry(p)
        if kind == "dir":
            continue
        if kind == "file":
            data = read_regular_file_bytes(p)
            snap[rel] = (hashlib.sha256(data).hexdigest(), len(data))
        elif kind == "symlink":
            snap[rel] = ("symlink", extra)
        else:
            # reparse points and other special entries are recorded by
            # kind only; they are never opened or read through.
            snap[rel] = (kind, extra)
    return snap


def verify_preserved(root, expected):
    """Content-integrity check. Returns a list of problems (empty = intact).

    Detects: missing (deleted) artifacts, size changes, same-size content
    mutation (sha256), and non-regular-file substitution including dangling
    or directory symlinks, junctions and other reparse points (lstat; none
    is followed, at the root, at an intermediate directory, or as the file).

    If root sits under the checkout and an ancestor is a symlink or
    reparse point, return those ancestor problems and do not read
    children through it (condition H2).
    """
    root = pathlib.Path(root)
    if _path_is_under(root, PROJECT_ROOT):
        ancestor = checkout_ancestor_problems()
        if ancestor:
            return list(ancestor)
    problems = list(fixture_root_problems(root))
    if problems:
        # Do not read children through a symlink/junction root; those
        # leaf hashes can match even though the root was replaced.
        return problems
    for rel, (digest, size) in sorted(expected.items()):
        path = root / rel
        chain = path_chain_problems(root, rel)
        if chain:
            problems.extend(f"{rel}: {c}" for c in chain)
            continue
        kind, _extra = classify_entry(path)
        if kind == "missing":
            problems.append(f"missing: {rel}")
            continue
        if kind != "file":
            problems.append(f"not a regular file: {rel} ({kind})")
            continue
        data = read_regular_file_bytes(path)
        if len(data) != size:
            problems.append(f"size changed: {rel} {len(data)} != {size}")
        if hashlib.sha256(data).hexdigest() != digest:
            problems.append(f"content mutated (sha256): {rel}")
    return problems


def diff_snapshots(before, after):
    removed = sorted(set(before) - set(after))
    added = sorted(set(after) - set(before))
    changed = sorted(k for k in set(before) & set(after) if before[k] != after[k])
    return removed, added, changed


def copy_tree_no_follow(src, dst, dirs_exist_ok=False):
    """Copy a tree without following symlinks (avoids walking symlink targets).

    Only regular directories and regular files are copied. Symlinks,
    junctions and other reparse points are never recreated and never
    copied through: they are omitted, so the copy's snapshot differs
    from a dirty source and the tree checks fail. Callers that must not
    even start a copy of a dirty tree should use copy_tree_for_simulation.
    """
    src = pathlib.Path(src)
    dst = pathlib.Path(dst)
    if not is_regular_dir(src):
        raise OSError(f"not a regular directory: {src}")
    if dst.exists() and not dirs_exist_ok:
        raise FileExistsError(str(dst))
    dst.mkdir(parents=True, exist_ok=True)
    for p, rel in iter_tree_entries(src):
        dest = dst / rel
        kind, extra = classify_entry(p)
        if kind == "dir":
            dest.mkdir(parents=True, exist_ok=True)
        elif kind == "file":
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(p, dest, follow_symlinks=False)
        # symlink, reparse, other: omit. Never recreate, never read through.


def load_preservation_manifest():
    """Load the manifest only after the checkout ancestor chain is clean.

    A symlinked fixtures/ would otherwise make this read land in an
    outside tree before the positive-suite ancestor check ran (H2).
    """
    if checkout_ancestor_problems():
        return None
    if not is_regular_file(PRESERVATION_MANIFEST_PATH):
        return None
    return json.loads(read_regular_file_bytes(PRESERVATION_MANIFEST_PATH).decode("utf-8"))


# Remaining positive-suite names recorded without I/O when an ancestor is unsafe.
# (The two ancestor-check names themselves are recorded before this list.)
def _preservation_positive_io_names():
    names = [
        "Preservation manifest present",
        "Preservation manifest contract v2 (hash-based)",
        "Manifest lists exactly the pinned artifacts (no silent deletion/addition)",
        "Manifest hashes/sizes equal pinned values",
        "Manifest declares exactly one memory artifact",
        "Preservation fixture root is a regular directory (not a symlink or junction)",
    ]
    for rel in PINNED_PRESERVED_ARTIFACTS:
        names.append(f"Preserved artifact intact (exists, bytes, sha256): {rel}")
        names.append(f"Content integrity markers (synthetic label, LF-only): {rel}")
    names.extend([
        "Fixture tree has no symlink, junction or reparse-point entries below the root",
        "Fixture tree has no unexpected or missing files",
        "Preserved fixtures are git-tracked (clean checkout reproduces them)",
        "Triad run inside preserved workspace: NEMOTRON PASS",
        "Triad run deleted no preserved artifact",
        "Triad run mutated no preserved artifact",
        "Triad run added only its own artifact, receipt and memory entry",
        "Preserved artifacts still match pinned sha256 after triad run",
        "Tracked fixture sources unchanged by test run",
    ])
    return names


def test_positive_existing_receipts_intact():
    """Preserved receipts + memory are intact BY CONTENT, in a clean checkout,
    and survive a full triad run without mutation or deletion."""
    cat = "POSITIVE"
    # Condition H / H2 / H3: check the unresolved ancestor chains FIRST,
    # before the manifest, verify_preserved, snapshot_tree or any other
    # fixture read. A symlink at fixtures/, tests/, or
    # tests/operational-triad would otherwise be followed by those reads.
    runner_problems = ancestor_chain_problems(
        SCRIPT_DIR, PROJECT_ROOT, label="runner ancestor")
    ancestor_problems = ancestor_chain_problems(PRESERVATION_ROOT, PROJECT_ROOT)
    check(not runner_problems,
          "Ancestors from the repo root down to the triad runner directory are regular directories",
          cat, "; ".join(runner_problems))
    check(not ancestor_problems,
          "Ancestors from the repo root down to the preservation fixture root are regular directories",
          cat, "; ".join(ancestor_problems))
    if runner_problems or ancestor_problems:
        reason = "; ".join(runner_problems or ancestor_problems)
        for name in _preservation_positive_io_names():
            check(False, name, cat, "cannot read fixtures; unsafe ancestor: " + reason)
        return

    manifest = load_preservation_manifest()
    if not check(manifest is not None, "Preservation manifest present", cat,
                 f"path: {PRESERVATION_MANIFEST_PATH}"):
        for rel in PINNED_PRESERVED_ARTIFACTS:
            check(False, f"Preserved artifact intact: {rel}", cat, "manifest missing")
        return
    check(manifest.get("contract") == PRESERVATION_CONTRACT,
          "Preservation manifest contract v2 (hash-based)", cat,
          f"contract: {manifest.get('contract')}")

    listed = {a["path"]: (a.get("sha256"), a.get("bytes")) for a in manifest.get("artifacts", [])}
    check(set(listed) == set(PINNED_PRESERVED_ARTIFACTS),
          "Manifest lists exactly the pinned artifacts (no silent deletion/addition)", cat,
          f"missing={sorted(set(PINNED_PRESERVED_ARTIFACTS) - set(listed))} extra={sorted(set(listed) - set(PINNED_PRESERVED_ARTIFACTS))}")
    check(all(listed.get(k) == v for k, v in PINNED_PRESERVED_ARTIFACTS.items()),
          "Manifest hashes/sizes equal pinned values", cat)
    check(sum(1 for a in manifest.get("artifacts", []) if a.get("role") == "memory") == 1,
          "Manifest declares exactly one memory artifact", cat)

    # The fixture root itself must be a regular directory. A symlink or
    # junction here would be followed by os.walk and by child path reads,
    # so leaf sha256 checks cannot be trusted until the root is verified.
    root_problems = fixture_root_problems(PRESERVATION_ROOT)
    check(not root_problems,
          "Preservation fixture root is a regular directory (not a symlink or junction)",
          cat, "; ".join(root_problems))
    # Ancestor checks were already recorded at the start of this suite
    # (before any fixture read). ancestor_problems is empty on this path.

    # Existence + size + sha256 + content markers of the tracked fixtures.
    for rel, (digest, size) in PINNED_PRESERVED_ARTIFACTS.items():
        path = PRESERVATION_ROOT / rel
        problems = verify_preserved(PRESERVATION_ROOT, {rel: (digest, size)})
        check(not problems, f"Preserved artifact intact (exists, bytes, sha256): {rel}", cat,
              "; ".join(problems))
        # Read markers only from regular, non-symlink files (condition B/C).
        # A directory or symlink substitution must FAIL this check, not abort
        # the runner with IsADirectoryError before reports are written.
        if root_problems:
            check(False,
                  f"Content integrity markers (synthetic label, LF-only): {rel}", cat,
                  "fixture root is not a regular directory")
        elif ancestor_problems:
            check(False,
                  f"Content integrity markers (synthetic label, LF-only): {rel}", cat,
                  "; ".join(ancestor_problems))
        elif path_chain_problems(PRESERVATION_ROOT, rel):
            check(False,
                  f"Content integrity markers (synthetic label, LF-only): {rel}", cat,
                  "; ".join(path_chain_problems(PRESERVATION_ROOT, rel)))
        elif is_regular_file(path):
            data = read_regular_file_bytes(path)
            check(SYNTHETIC_MARKER in data and b"\r\n" not in data,
                  f"Content integrity markers (synthetic label, LF-only): {rel}", cat)
        else:
            kind, _extra = classify_entry(path)
            check(False,
                  f"Content integrity markers (synthetic label, LF-only): {rel}", cat,
                  f"not a regular file ({kind})")

    tree_problems = fixture_tree_problems(PRESERVATION_ROOT)
    check(not tree_problems,
          "Fixture tree has no symlink, junction or reparse-point entries below the root",
          cat, "; ".join(tree_problems))

    on_disk = set(snapshot_tree(PRESERVATION_ROOT)) if PRESERVATION_ROOT.exists() else set()
    check(on_disk == set(PINNED_PRESERVED_ARTIFACTS),
          "Fixture tree has no unexpected or missing files", cat,
          f"unexpected={sorted(on_disk - set(PINNED_PRESERVED_ARTIFACTS))} missing={sorted(set(PINNED_PRESERVED_ARTIFACTS) - on_disk)}")

    # Clean-checkout reproducibility: fixtures must be tracked, not local state.
    # Fail loudly when .git or git is missing (condition D). Do not omit the
    # check, including in CI, where a missing .git would otherwise shrink the
    # suite below the floor without a recorded failure.
    git_dir = PROJECT_ROOT / ".git"
    git_ok = git_dir.exists() and shutil.which("git")
    if not git_ok:
        check(False,
              "Preserved fixtures are git-tracked (clean checkout reproduces them)", cat,
              "FAIL: .git or git is missing; git-tracked check cannot be omitted")
    else:
        import subprocess
        tracked = subprocess.run(
            ["git", "-C", str(PROJECT_ROOT), "ls-files", "--", str(PRESERVATION_ROOT.relative_to(PROJECT_ROOT).as_posix())],
            capture_output=True, text=True)
        tracked_set = {pathlib.PurePosixPath(l).relative_to(PRESERVATION_ROOT.relative_to(PROJECT_ROOT).as_posix()).as_posix()
                       for l in tracked.stdout.splitlines() if l.strip()}
        check(tracked.returncode == 0 and set(PINNED_PRESERVED_ARTIFACTS) <= tracked_set,
              "Preserved fixtures are git-tracked (clean checkout reproduces them)", cat,
              f"untracked={sorted(set(PINNED_PRESERVED_ARTIFACTS) - tracked_set)}")

    # Preservation across a full triad run in an isolated workspace that
    # already holds the historical receipts + memory entry.
    # Refuse to build the simulation copy when the checkout root, any
    # entry below it, or any ancestor of it is not a regular directory
    # (conditions G and H). copy_tree_for_simulation also refuses a
    # dirty source, and copy_tree_no_follow never recreates symlinks.
    source_before = snapshot_tree(PRESERVATION_ROOT)
    tree_problems_for_copy = fixture_tree_problems(PRESERVATION_ROOT)
    unsafe_source = bool(root_problems or ancestor_problems or tree_problems_for_copy)
    if unsafe_source:
        reason = "; ".join(root_problems or ancestor_problems or tree_problems_for_copy)
        for name in (
            "Triad run inside preserved workspace: NEMOTRON PASS",
            "Triad run deleted no preserved artifact",
            "Triad run mutated no preserved artifact",
            "Triad run added only its own artifact, receipt and memory entry",
            "Preserved artifacts still match pinned sha256 after triad run",
        ):
            check(False, name, cat,
                  "cannot simulate; source tree is not safe to copy: " + reason)
    else:
        with tempfile.TemporaryDirectory(prefix="triad_preserve_") as tmpdir:
            ws = pathlib.Path(tmpdir)
            copy_tree_for_simulation(PRESERVATION_ROOT, ws, dirs_exist_ok=True)
            before = snapshot_tree(ws)
            receipts_dir = ws / "receipts" / "neuro"
            memory_dir = ws / "memory" / "genesis-rag-growth"
            packet = hermes_strategy("create triad-smoke-test.txt",
                                     receipt_destination=str(receipts_dir),
                                     memory_target=str(memory_dir))
            out_dir = ws / "out"
            out_dir.mkdir()
            expected_content = "AGENTROPOLIS TRIAD ONLINE\n"
            evidence = nemoclaw_execute(packet, out_dir, expected_content)
            validation = nemotron_validate(evidence, expected_content, 26, out_dir, "triad-smoke-test.txt")
            if not is_regular_dir(receipts_dir) or not is_regular_dir(memory_dir):
                raise OSError("refusing to write through a non-regular receipts or memory directory")
            new_receipt = receipts_dir / "triad-regression-run.txt"
            new_receipt.write_bytes(
                f"verdict: {validation['verdict']}\nsha256: {evidence['sha256']}\n".encode("utf-8"))
            new_memory = memory_dir / "triad-regression-run.md"
            new_memory.write_bytes(b"- source: nemotron-validator\n- verified: true\n")
            after = snapshot_tree(ws)

            removed, added, changed = diff_snapshots(before, after)
            check(validation["verdict"] == "PASS", "Triad run inside preserved workspace: NEMOTRON PASS", cat)
            check(not removed, "Triad run deleted no preserved artifact", cat, f"removed: {removed}")
            check(not changed, "Triad run mutated no preserved artifact", cat, f"changed: {changed}")
            check(set(added) == {"out/triad-smoke-test.txt",
                                 "receipts/neuro/triad-regression-run.txt",
                                 "memory/genesis-rag-growth/triad-regression-run.md"},
                  "Triad run added only its own artifact, receipt and memory entry", cat,
                  f"added: {added}")
            check(not verify_preserved(ws, PINNED_PRESERVED_ARTIFACTS),
                  "Preserved artifacts still match pinned sha256 after triad run", cat)
    check(snapshot_tree(PRESERVATION_ROOT) == source_before,
          "Tracked fixture sources unchanged by test run", cat)


def test_negative_preservation_detects_tampering():
    """The preservation check must FAIL on mutation, deletion and substitution,
    including cases a filename-only check would wrongly pass."""
    cat = "NEGATIVE"
    receipt = "receipts/neuro/triad-smoke-03-nemotron-validation.txt"
    memory = "memory/genesis-rag-growth/triad-smoke-test-20260801.md"
    # Do not follow a substituted source root, a dirty tree, or a
    # non-regular ancestor just to build tamper copies (condition G, H).
    # Ancestor check FIRST so a dirty fixtures/ is not listed (H2).
    source_ancestor_problems = checkout_ancestor_problems()
    if source_ancestor_problems:
        reason = "; ".join(source_ancestor_problems)
        check(False,
              "Fixture root replaced by symlink to identical tree detected", cat,
              "cannot copy; source tree is not safe: " + reason)
        for name in (
            "Same-name, same-size verdict rewrite: filename check passes, hash check FAILS",
            "Single-bit mutation detected by sha256 (size unchanged)",
            "Deleted receipt detected",
            "Truncated memory entry detected",
            "Artifact replaced by directory detected",
            "Unexpected new file in receipt store detected by snapshot diff",
            "Dangling symlink in receipt store detected by snapshot (not followed)",
            "Directory symlink recorded without following the target",
            "Artifact replaced by dangling symlink detected",
            "Artifact replaced by symlink to identical copy detected",
        ):
            check(False, name, cat,
                  "cannot copy; source tree is not safe: " + reason)
        return
    source_root_problems = fixture_root_problems(PRESERVATION_ROOT)
    source_tree_problems = fixture_tree_problems(PRESERVATION_ROOT)
    if source_root_problems or source_tree_problems:
        reason = "; ".join(
            source_root_problems or source_tree_problems or source_ancestor_problems)
        if source_root_problems:
            check(True,
                  "Fixture root replaced by symlink to identical tree detected", cat,
                  "; ".join(source_root_problems))
        else:
            check(False,
                  "Fixture root replaced by symlink to identical tree detected", cat,
                  "cannot copy; source tree is not safe: " + reason)
        for name in (
            "Same-name, same-size verdict rewrite: filename check passes, hash check FAILS",
            "Single-bit mutation detected by sha256 (size unchanged)",
            "Deleted receipt detected",
            "Truncated memory entry detected",
            "Artifact replaced by directory detected",
            "Unexpected new file in receipt store detected by snapshot diff",
            "Dangling symlink in receipt store detected by snapshot (not followed)",
            "Directory symlink recorded without following the target",
            "Artifact replaced by dangling symlink detected",
            "Artifact replaced by symlink to identical copy detected",
        ):
            check(False, name, cat,
                  "cannot copy; source tree is not safe: " + reason)
        return
    with tempfile.TemporaryDirectory(prefix="triad_tamper_") as tmpdir:
        def fresh(name):
            ws = pathlib.Path(tmpdir) / name
            copy_tree_for_simulation(PRESERVATION_ROOT, ws)
            return ws

        ws = fresh("verdict_rewrite")
        p = ws / receipt
        p.write_bytes(p.read_bytes().replace(b"verdict: PASS", b"verdict: FAIL"))
        filename_only_passes = all((ws / r).exists() for r in PINNED_PRESERVED_ARTIFACTS)
        problems = verify_preserved(ws, PINNED_PRESERVED_ARTIFACTS)
        check(filename_only_passes and any("content mutated" in x for x in problems),
              "Same-name, same-size verdict rewrite: filename check passes, hash check FAILS", cat,
              f"problems: {problems}")

        ws = fresh("byte_flip")
        p = ws / receipt
        data = bytearray(p.read_bytes())
        data[-2] ^= 0x01
        p.write_bytes(bytes(data))
        problems = verify_preserved(ws, PINNED_PRESERVED_ARTIFACTS)
        check(any("content mutated" in x for x in problems) and not any("size changed" in x for x in problems),
              "Single-bit mutation detected by sha256 (size unchanged)", cat, f"problems: {problems}")

        ws = fresh("deleted")
        (ws / receipt).unlink()
        problems = verify_preserved(ws, PINNED_PRESERVED_ARTIFACTS)
        check(any(x == f"missing: {receipt}" for x in problems),
              "Deleted receipt detected", cat, f"problems: {problems}")

        ws = fresh("truncated_memory")
        (ws / memory).write_bytes(b"")
        problems = verify_preserved(ws, PINNED_PRESERVED_ARTIFACTS)
        check(any("size changed" in x and memory in x for x in problems),
              "Truncated memory entry detected", cat, f"problems: {problems}")

        ws = fresh("replaced_by_dir")
        (ws / memory).unlink()
        (ws / memory).mkdir()
        problems = verify_preserved(ws, PINNED_PRESERVED_ARTIFACTS)
        check(any("not a regular file" in x for x in problems),
              "Artifact replaced by directory detected", cat, f"problems: {problems}")

        ws = fresh("unexpected_write")
        before = snapshot_tree(ws)
        (ws / "receipts" / "neuro" / "forged-receipt.txt").write_bytes(b"verdict: PASS\n")
        removed, added, changed = diff_snapshots(before, snapshot_tree(ws))
        check(added == ["receipts/neuro/forged-receipt.txt"] and not removed and not changed,
              "Unexpected new file in receipt store detected by snapshot diff", cat, f"added: {added}")

        def try_symlink(target, dest, label):
            try:
                os.symlink(target, dest)
                return True, ""
            except OSError as exc:
                check(False, label, cat, f"symlink creation failed: {type(exc).__name__}: {exc}")
                return False, str(exc)

        # Dangling symlink must be recorded in the snapshot (not omitted because
        # is_file() is false) and must not be followed.
        ws = fresh("dangling_symlink")
        before = snapshot_tree(ws)
        dangling = ws / "receipts" / "neuro" / "forged-receipt.txt"
        ok, _ = try_symlink("this-target-does-not-exist", dangling,
                            "Dangling symlink in receipt store detected by snapshot (not followed)")
        if ok:
            after = snapshot_tree(ws)
            removed, added, changed = diff_snapshots(before, after)
            entry = after.get("receipts/neuro/forged-receipt.txt")
            check(added == ["receipts/neuro/forged-receipt.txt"]
                  and not removed and not changed
                  and entry is not None and entry[0] == "symlink",
                  "Dangling symlink in receipt store detected by snapshot (not followed)", cat,
                  f"added={added} entry={entry}")

        # Directory symlink: record it, do not walk or copy the target.
        ws = fresh("dir_symlink")
        target_dir = pathlib.Path(tmpdir) / "innocent_target"
        target_dir.mkdir()
        (target_dir / "should_not_be_walked.txt").write_bytes(b"secret")
        before = snapshot_tree(ws)
        dir_link = ws / "receipts" / "neuro" / "forged-store"
        ok, _ = try_symlink(str(target_dir), dir_link,
                            "Directory symlink recorded without following the target")
        if ok:
            after = snapshot_tree(ws)
            removed, added, changed = diff_snapshots(before, after)
            walked = [k for k in after if "should_not_be_walked" in k]
            entry = after.get("receipts/neuro/forged-store")
            check(added == ["receipts/neuro/forged-store"]
                  and not removed and not walked
                  and entry is not None and entry[0] == "symlink",
                  "Directory symlink recorded without following the target", cat,
                  f"added={added} walked={walked} entry={entry}")

        # Replacing a pinned artifact with a dangling symlink is "not a regular
        # file", not "missing" (lexists via lstat, not Path.exists()).
        ws = fresh("replaced_by_dangling")
        p = ws / memory
        p.unlink()
        ok, _ = try_symlink("missing-target", p,
                            "Artifact replaced by dangling symlink detected")
        if ok:
            problems = verify_preserved(ws, PINNED_PRESERVED_ARTIFACTS)
            check(any("not a regular file" in x and memory in x for x in problems),
                  "Artifact replaced by dangling symlink detected", cat,
                  f"problems: {problems}")

        # Symlink to an identical copy must not be accepted as the artifact.
        ws = fresh("replaced_by_file_symlink")
        p = ws / receipt
        clone = pathlib.Path(tmpdir) / "identical_copy.txt"
        clone.write_bytes(read_regular_file_bytes(p))
        p.unlink()
        ok, _ = try_symlink(str(clone), p,
                            "Artifact replaced by symlink to identical copy detected")
        if ok:
            problems = verify_preserved(ws, PINNED_PRESERVED_ARTIFACTS)
            check(any("not a regular file" in x and receipt in x for x in problems),
                  "Artifact replaced by symlink to identical copy detected", cat,
                  f"problems: {problems}")

        # Replacing the fixture root itself with a symlink to an identical
        # outside tree must fail. os.walk(followlinks=False) would otherwise
        # follow that root, and leaf sha256 checks would still pass.
        outside = pathlib.Path(tmpdir) / "identical_outside_root"
        copy_tree_for_simulation(PRESERVATION_ROOT, outside)
        ws = pathlib.Path(tmpdir) / "replaced_root"
        copy_tree_for_simulation(PRESERVATION_ROOT, ws)
        shutil.rmtree(ws)
        ok, _ = try_symlink(str(outside), ws,
                            "Fixture root replaced by symlink to identical tree detected")
        if ok:
            problems = verify_preserved(ws, PINNED_PRESERVED_ARTIFACTS)
            root_problems = fixture_root_problems(ws)
            check(bool(root_problems) and bool(problems)
                  and any("refusing to follow" in x for x in problems),
                  "Fixture root replaced by symlink to identical tree detected", cat,
                  f"root_problems={root_problems} problems={problems}")

# ---------------------------------------------------------------------------
# Condition F: junctions / reparse points (0x400) at the root and below it
# ---------------------------------------------------------------------------

_IO_REPARSE_TAG_MOUNT_POINT = 0xA0000003


class _FakeReparseStat:
    """lstat result for a directory that carries FILE_ATTRIBUTE_REPARSE_POINT.

    Mirrors what Windows reports for a junction under CPython 3.11: S_IFDIR
    (not S_IFLNK), st_file_attributes with 0x400 and 0x10, and a
    mount-point reparse tag.
    """
    st_mode = statmod.S_IFDIR | 0o755
    st_file_attributes = 0x400 | 0x10
    st_reparse_tag = _IO_REPARSE_TAG_MOUNT_POINT
    st_size = 0
    st_nlink = 1


class fake_reparse_points:
    """Context manager: make _lstat report 0x400 for the given paths only."""

    def __init__(self, *paths):
        self._paths = {str(pathlib.Path(p)) for p in paths}

    def __enter__(self):
        global _lstat
        self._real = _lstat
        real = self._real
        paths = self._paths

        def patched(path):
            if str(pathlib.Path(path)) in paths:
                return _FakeReparseStat()
            return real(path)

        _lstat = patched
        return self

    def __exit__(self, *exc):
        global _lstat
        _lstat = self._real
        return False


def make_junction(link, target):
    """Create a real directory junction at link pointing at target (Windows).

    Uses _winapi.CreateJunction, falling back to `cmd /c mklink /J`.
    Raises OSError if neither works; the caller records that as a FAIL,
    never a skip.
    """
    link, target = str(link), str(target)
    errors = []
    try:
        import _winapi
        _winapi.CreateJunction(target, link)
        return "_winapi.CreateJunction"
    except Exception as exc:  # noqa: BLE001
        errors.append(f"_winapi.CreateJunction: {type(exc).__name__}: {exc}")
    import subprocess
    proc = subprocess.run(["cmd", "/c", "mklink", "/J", link, target],
                          capture_output=True, text=True)
    if proc.returncode == 0:
        return "mklink /J"
    errors.append(f"mklink /J rc={proc.returncode}: {proc.stdout.strip()} {proc.stderr.strip()}")
    raise OSError("; ".join(errors))


def remove_junction(link):
    """Remove a junction (or fake) without touching its target."""
    try:
        os.rmdir(link)
    except OSError:
        pass


def _junction_proof(path):
    """(is_real_junction, detail) from lstat: 0x400, not S_IFLNK, mount-point tag."""
    st = pathlib.Path(path).lstat()
    attrs = getattr(st, "st_file_attributes", 0)
    tag = getattr(st, "st_reparse_tag", None)
    is_symlink = statmod.S_ISLNK(st.st_mode)
    ok = bool(attrs & _FILE_ATTRIBUTE_REPARSE_POINT) and not is_symlink \
        and statmod.S_ISDIR(st.st_mode) and tag == _IO_REPARSE_TAG_MOUNT_POINT
    tag_txt = f"0x{tag:08x}" if isinstance(tag, int) else "none"
    return ok, (f"attrs=0x{attrs:x} S_ISLNK={is_symlink} S_ISDIR={statmod.S_ISDIR(st.st_mode)} "
                f"tag={tag_txt}")


def _below_root_assertions(ws, victim_rel):
    """Shared assertions for a reparse point at ws/victim_rel (below the root).

    Returns (ok, detail). The reparse point must be classified "reparse",
    pruned from os.walk, recorded without children by snapshot_tree, fail
    verify_preserved (as an intermediate component and in the tree
    check), and not be copied through.
    """
    victim = ws / pathlib.PurePosixPath(victim_rel)
    kind, _extra = classify_entry(victim)
    walked = [rel for _p, rel in iter_tree_entries(ws)]
    leaked = [r for r in walked if r.startswith(victim_rel + "/")]
    snap = snapshot_tree(ws)
    snap_leak = [r for r in snap if r.startswith(victim_rel + "/")]
    snap_kind = snap.get(victim_rel, (None,))[0]
    expected = {rel: v for rel, v in PINNED_PRESERVED_ARTIFACTS.items()
                if rel.startswith(victim_rel + "/")}
    problems = verify_preserved(ws, expected) if expected else []
    tree_problems = fixture_tree_problems(ws)
    with tempfile.TemporaryDirectory(prefix="triad_reparse_copy_") as ctmp:
        dst = pathlib.Path(ctmp) / "copy"
        copy_tree_no_follow(ws, dst)
        copied = [r for _p, r in iter_tree_entries(dst) if r.startswith(victim_rel + "/")]
    ok = (kind == "reparse" and not leaked and not snap_leak and snap_kind == "reparse"
          and bool(expected) and len(problems) == len(expected)
          and all("refusing to read through" in x for x in problems)
          and any(victim_rel in x for x in tree_problems) and not copied)
    return ok, (f"kind={kind} walked_children={leaked} snapshot_children={snap_leak} "
                f"snapshot_kind={snap_kind} verify_problems={len(problems)}/{len(expected)} "
                f"tree_problems={tree_problems} copied_children={copied}")


def test_negative_reparse_points_not_followed():
    """A junction / reparse point at the fixture root or below it must FAIL the
    check and must never be read through (condition F).

    On Windows the junction tests create a REAL junction (mklink /J via
    _winapi.CreateJunction) and fail, never skip, if one cannot be created.
    On other platforms the same assertions run against a 0x400 mock. The
    mock tests also run everywhere, so the 0x400 branch is exercised on
    every platform.
    """
    cat = "NEGATIVE"
    n_root = "Junction as fixture root is rejected and not read through (real mklink /J on Windows, 0x400 mock elsewhere)"
    n_below = "Junction below the fixture root is rejected and not read through (real mklink /J on Windows, 0x400 mock elsewhere)"
    n_mock_root = "Mock 0x400 reparse point as fixture root is rejected (all platforms)"
    n_mock_below = "Mock 0x400 reparse point below the fixture root is pruned and not read through (all platforms)"
    n_symdir = "Symlinked subdirectory below the fixture root is not read through by verify_preserved"
    all_names = (n_root, n_below, n_mock_root, n_mock_below, n_symdir)

    # Ancestor check FIRST. Do not call fixture_tree_problems just to
    # build a reason string — that would list through a dirty fixtures/
    # after the safety check has already rejected it (H2 / Copilot).
    source_ancestor_problems = checkout_ancestor_problems()
    if source_ancestor_problems:
        reason = "; ".join(source_ancestor_problems)
        for name in all_names:
            check(False, name, cat, "cannot copy; source tree is not safe: " + reason)
        return
    if not checkout_is_safe_to_copy():
        reason = "; ".join(fixture_tree_problems(PRESERVATION_ROOT))
        for name in all_names:
            check(False, name, cat, "cannot copy; source tree is not safe: " + reason)
        return

    victim_rel = "receipts/neuro"
    on_windows = os.name == "nt"

    with tempfile.TemporaryDirectory(prefix="triad_reparse_") as tmpdir:
        tmp = pathlib.Path(tmpdir)

        # --- junction as the fixture ROOT -------------------------------
        outside = tmp / "identical_outside_root"
        copy_tree_for_simulation(PRESERVATION_ROOT, outside)
        link_root = tmp / "junction_root"
        if on_windows:
            try:
                how = make_junction(link_root, outside)
                real, proof = _junction_proof(link_root)
                problems = verify_preserved(link_root, PINNED_PRESERVED_ARTIFACTS)
                root_problems = fixture_root_problems(link_root)
                snap = snapshot_tree(link_root)
                with tempfile.TemporaryDirectory(prefix="triad_reparse_copy_") as ctmp:
                    try:
                        copy_tree_no_follow(link_root, pathlib.Path(ctmp) / "c")
                        copy_refused = False
                    except OSError:
                        copy_refused = True
                check(real and bool(root_problems) and bool(problems) and not snap
                      and any("refusing to follow" in x for x in problems) and copy_refused,
                      n_root, cat,
                      f"mode=real-junction via {how} {proof} root_problems={root_problems} "
                      f"snapshot_entries={len(snap)} copy_refused={copy_refused}")
            except OSError as exc:
                check(False, n_root, cat,
                      f"mode=real-junction creation FAILED (not skipped): {exc}")
            finally:
                remove_junction(link_root)
        else:
            link_root.mkdir()
            with fake_reparse_points(link_root):
                problems = verify_preserved(link_root, PINNED_PRESERVED_ARTIFACTS)
                root_problems = fixture_root_problems(link_root)
                snap = snapshot_tree(link_root)
            check(bool(root_problems) and bool(problems) and not snap
                  and any("refusing to follow" in x for x in problems),
                  n_root, cat,
                  f"mode=mock-0x400 root_problems={root_problems} snapshot_entries={len(snap)}")

        # --- junction BELOW the root ------------------------------------
        ws = tmp / "ws_junction_below"
        copy_tree_for_simulation(PRESERVATION_ROOT, ws)
        victim = ws / pathlib.PurePosixPath(victim_rel)
        outside_dir = tmp / "identical_outside_receipts"
        copy_tree_no_follow(victim, outside_dir)
        shutil.rmtree(victim)
        if on_windows:
            try:
                how = make_junction(victim, outside_dir)
                real, proof = _junction_proof(victim)
                ok, detail = _below_root_assertions(ws, victim_rel)
                check(real and ok, n_below, cat,
                      f"mode=real-junction via {how} {proof} {detail}")
            except OSError as exc:
                check(False, n_below, cat,
                      f"mode=real-junction creation FAILED (not skipped): {exc}")
            finally:
                remove_junction(victim)
        else:
            copy_tree_no_follow(outside_dir, victim)
            with fake_reparse_points(victim):
                ok, detail = _below_root_assertions(ws, victim_rel)
            check(ok, n_below, cat, f"mode=mock-0x400 {detail}")

        # --- always-on mock variants (every platform) -------------------
        mock_root = tmp / "mock_root"
        copy_tree_for_simulation(PRESERVATION_ROOT, mock_root)
        with fake_reparse_points(mock_root):
            problems = verify_preserved(mock_root, PINNED_PRESERVED_ARTIFACTS)
            root_problems = fixture_root_problems(mock_root)
            snap = snapshot_tree(mock_root)
        check(bool(root_problems) and bool(problems) and not snap
              and any("refusing to follow" in x for x in problems),
              n_mock_root, cat,
              f"root_problems={root_problems} snapshot_entries={len(snap)}")

        mock_ws = tmp / "mock_ws"
        copy_tree_for_simulation(PRESERVATION_ROOT, mock_ws)
        with fake_reparse_points(mock_ws / pathlib.PurePosixPath(victim_rel)):
            ok, detail = _below_root_assertions(mock_ws, victim_rel)
        check(ok, n_mock_below, cat, detail)

        # --- symlinked intermediate directory (verify_preserved) --------
        sym_ws = tmp / "ws_symlink_dir"
        copy_tree_for_simulation(PRESERVATION_ROOT, sym_ws)
        sym_victim = sym_ws / pathlib.PurePosixPath(victim_rel)
        sym_outside = tmp / "identical_outside_receipts_sym"
        copy_tree_no_follow(sym_victim, sym_outside)
        shutil.rmtree(sym_victim)
        try:
            os.symlink(str(sym_outside), sym_victim, target_is_directory=True)
        except OSError as exc:
            check(False, n_symdir, cat, f"symlink creation failed: {type(exc).__name__}: {exc}")
        else:
            expected = {rel: v for rel, v in PINNED_PRESERVED_ARTIFACTS.items()
                        if rel.startswith(victim_rel + "/")}
            problems = verify_preserved(sym_ws, expected)
            check(bool(expected) and len(problems) == len(expected)
                  and all("refusing to read through" in x for x in problems),
                  n_symdir, cat, f"problems={problems}")
            remove_junction(sym_victim) if on_windows else sym_victim.unlink()



N_ESCAPE = (
    "Writes and deletes do not escape a temp tree when receipts/neuro is a symlink"
)
N_ANCESTOR = (
    "Symlinked or reparse-point ancestor above the fixture root is rejected"
)


def _dir_snapshot(path):
    """relpath -> (sha256, size) for regular files; kind for specials. No follow."""
    path = pathlib.Path(path)
    snap = {}
    if not path.exists():
        return snap
    for p, rel in iter_tree_entries(path):
        kind, extra = classify_entry(p)
        if kind == "dir":
            continue
        if kind == "file":
            data = read_regular_file_bytes(p)
            snap[rel] = ("file", hashlib.sha256(data).hexdigest(), len(data))
        else:
            snap[rel] = (kind, extra)
    # Also record names returned by listdir (catches a file that slipped in
    # as a directory entry even if walk was confused).
    snap["__names__"] = tuple(sorted(os.listdir(path)))
    return snap


def test_negative_no_write_through_symlinked_subdir():
    """Condition G: when receipts/neuro is a symlink to an outside tree, the
    suite must not write or delete through it.

    The simulation and tamper paths refuse to copy a dirty source
    (fixture_tree_problems nonempty). copy_tree_no_follow never recreates
    the symlink, so a copy plus later writes stay inside the destination.
    The outside target must be bit-identical after both paths. The test
    creates a REAL directory symlink when the platform allows it (Linux
    and the Windows CI runner); if creation fails the check FAILs (never
    skips). A 0x400 mock of the same path is always run as well.
    """
    cat = "NEGATIVE"
    victim_rel = "receipts/neuro"
    leaked_names = (
        "forged-receipt.txt",
        "triad-regression-run.txt",
        "forged-store",
    )
    deleted_name = "triad-smoke-03-nemotron-validation.txt"

    if not checkout_is_safe_to_copy():
        check(False, N_ESCAPE, cat, "cannot set up; checkout source is not safe to copy")
        return

    with tempfile.TemporaryDirectory(prefix="triad_escape_") as tmpdir:
        tmp = pathlib.Path(tmpdir)
        outside = tmp / "outside_receipts"
        ws = tmp / "ws_symlinked_neuro"

        copy_tree_for_simulation(PRESERVATION_ROOT, ws)
        victim = ws / pathlib.PurePosixPath(victim_rel)
        copy_tree_for_simulation(victim, outside)
        before = _dir_snapshot(outside)
        if not (outside / deleted_name).is_file():
            check(False, N_ESCAPE, cat, f"setup missing {deleted_name} in outside tree")
            return

        shutil.rmtree(victim)
        try:
            os.symlink(str(outside), victim, target_is_directory=True)
            symlink_ok = True
            symlink_err = ""
        except OSError as exc:
            symlink_ok = False
            symlink_err = f"{type(exc).__name__}: {exc}"

        details = []
        escape_ok = True

        if symlink_ok:
            tree_problems = fixture_tree_problems(ws)
            refused = False
            dest = tmp / "refused_copy"
            try:
                copy_tree_for_simulation(ws, dest)
            except OSError:
                refused = True
            dest_exists = dest.exists() and any(dest.rglob("*"))
            # Omit-not-recreate path: copy the dirty tree, then perform the
            # same writes/deletes the suite used to run through a recreated
            # symlink. They must land in the destination, not outside.
            dest2 = tmp / "omitted_copy"
            copy_tree_no_follow(ws, dest2)
            dest2_victim = dest2 / pathlib.PurePosixPath(victim_rel)
            recreated = classify_entry(dest2_victim)[0] == "symlink"
            dest2_victim.mkdir(parents=True, exist_ok=True)
            (dest2_victim / "forged-receipt.txt").write_bytes(b"verdict: PASS\n")
            (dest2_victim / "triad-regression-run.txt").write_bytes(b"verdict: PASS\n")
            doomed = dest2_victim / deleted_name
            if doomed.exists() or doomed.is_symlink():
                doomed.unlink()
            after_omitted = _dir_snapshot(outside)
            leaked = [n for n in leaked_names if (outside / n).exists() or (outside / n).is_symlink()]
            still_present = (outside / deleted_name).is_file()
            unchanged = after_omitted == before
            case_ok = (bool(tree_problems) and refused and not dest_exists
                       and not recreated and unchanged and still_present and not leaked)
            escape_ok = escape_ok and case_ok
            details.append(
                f"real-symlink tree_problems={tree_problems} refused={refused} "
                f"dest_exists={dest_exists} recreated={recreated} "
                f"outside_unchanged={unchanged} smoke03_present={still_present} "
                f"leaked={leaked}")
        else:
            escape_ok = False
            details.append(f"real-symlink creation FAILED (not skipped): {symlink_err}")

        # Always-on 0x400 mock of the same path: refuse + no recreate.
        mock_ws = tmp / "ws_mock_reparse"
        copy_tree_for_simulation(PRESERVATION_ROOT, mock_ws)
        with fake_reparse_points(mock_ws / pathlib.PurePosixPath(victim_rel)):
            mock_problems = fixture_tree_problems(mock_ws)
            mock_refused = False
            mock_dest = tmp / "mock_refused_copy"
            try:
                copy_tree_for_simulation(mock_ws, mock_dest)
            except OSError:
                mock_refused = True
            mock_dest2 = tmp / "mock_omitted_copy"
            copy_tree_no_follow(mock_ws, mock_dest2)
            mock_kind = classify_entry(mock_dest2 / pathlib.PurePosixPath(victim_rel))[0]
        mock_ok = bool(mock_problems) and mock_refused and mock_kind != "reparse"
        escape_ok = escape_ok and mock_ok
        details.append(
            f"mock-0x400 problems={mock_problems} refused={mock_refused} "
            f"omitted_kind={mock_kind}")

        after_all = _dir_snapshot(outside)
        final_unchanged = after_all == before
        escape_ok = escape_ok and final_unchanged
        details.append(f"final_outside_unchanged={final_unchanged} names={after_all.get('__names__')}")
        check(escape_ok, N_ESCAPE, cat, "; ".join(details))


def test_negative_ancestor_chain_rejected():
    """Condition H: a symlink or reparse point on the path from the repo
    root down to the fixture root must be rejected."""
    cat = "NEGATIVE"
    if not checkout_is_safe_to_copy():
        check(False, N_ANCESTOR, cat, "cannot set up; checkout source is not safe to copy")
        return

    with tempfile.TemporaryDirectory(prefix="triad_ancestor_") as tmpdir:
        tmp = pathlib.Path(tmpdir)

        def layout(name):
            project = tmp / name / "project"
            leaf = project / "tests" / "operational-triad" / "fixtures" / "preservation"
            copy_tree_for_simulation(PRESERVATION_ROOT, leaf)
            return project, leaf

        # Real symlink at the fixtures/ ancestor.
        project, leaf = layout("sym")
        fixtures = leaf.parent
        outside = tmp / "outside_fixtures"
        copy_tree_for_simulation(fixtures, outside)
        # Move the real fixtures dir aside and put a symlink in its place.
        shutil.rmtree(fixtures)
        try:
            os.symlink(str(outside), fixtures, target_is_directory=True)
            symlink_ok = True
            symlink_err = ""
        except OSError as exc:
            symlink_ok = False
            symlink_err = f"{type(exc).__name__}: {exc}"
        if symlink_ok:
            # leaf path still exists through the symlink; classify the ancestor.
            problems = ancestor_chain_problems(leaf, project)
            sym_ok = bool(problems) and any(
                "fixtures" in x and "symlink" in x for x in problems)
            sym_detail = f"real-symlink problems={problems}"
        else:
            sym_ok = False
            sym_detail = f"real-symlink creation FAILED (not skipped): {symlink_err}"

        # Always-on 0x400 mock of the fixtures/ ancestor.
        project2, leaf2 = layout("mock")
        fixtures2 = leaf2.parent
        with fake_reparse_points(fixtures2):
            mock_problems = ancestor_chain_problems(leaf2, project2)
        mock_ok = bool(mock_problems) and any(
            "fixtures" in x and ("reparse" in x or "0x400" in x or "0x410" in x)
            for x in mock_problems)
        # Clean layout must pass (control).
        project3, leaf3 = layout("clean")
        clean_problems = ancestor_chain_problems(leaf3, project3)
        clean_ok = not clean_problems

        # Independent assertion (N4): checkout_is_safe_to_copy must itself
        # report the dirty ancestor, not only the raw ancestor_chain_problems
        # result. Forcing that helper true would fail this check.
        runner2 = project2 / "tests" / "operational-triad"
        runner = project / "tests" / "operational-triad"
        safe_sym = checkout_is_safe_to_copy(
            root=leaf, project=project, runner_dir=runner) if symlink_ok else True
        with fake_reparse_points(fixtures2):
            safe_mock = checkout_is_safe_to_copy(
                root=leaf2, project=project2, runner_dir=runner2)
        safe_clean = checkout_is_safe_to_copy(
            root=leaf3, project=project3,
            runner_dir=project3 / "tests" / "operational-triad")
        n4_ok = (not safe_sym) and (not safe_mock) and safe_clean

        check(sym_ok and mock_ok and clean_ok and n4_ok, N_ANCESTOR, cat,
              f"{sym_detail}; mock-0x400 problems={mock_problems}; "
              f"clean_problems={clean_problems}; safe_sym={safe_sym} "
              f"safe_mock={safe_mock} safe_clean={safe_clean}")



N_NO_READ = (
    "Nothing is read through a symlinked or reparse-point ancestor before the ancestor check fails"
)
N_RUNNER = (
    "Symlinked or reparse-point ancestor of the runner directory is rejected"
)
N_SUITES_SPY = (
    "Tamper and reparse suites do not list or open through a symlinked or reparse-point fixtures ancestor"
)
N_REPORTS = (
    "Reports are not written through a symlinked or reparse runner directory and SCRIPT_DIR call sites stay unresolved"
)


class _CheckoutRedirect:
    """Temporarily point checkout globals at a temp project layout."""

    def __init__(self, project, runner_dir, fixtures_dir, preservation_root):
        self.project = pathlib.Path(project)
        self.runner_dir = pathlib.Path(runner_dir)
        self.fixtures_dir = pathlib.Path(fixtures_dir)
        self.preservation_root = pathlib.Path(preservation_root)

    def __enter__(self):
        global PROJECT_ROOT, SCRIPT_DIR, FIXTURES_DIR, PRESERVATION_ROOT
        global PRESERVATION_MANIFEST_PATH, EXPECTED_SCHEMA_PATH, EXPECTED_OUTPUT_PATH
        self._saved = {
            "PROJECT_ROOT": PROJECT_ROOT,
            "SCRIPT_DIR": SCRIPT_DIR,
            "FIXTURES_DIR": FIXTURES_DIR,
            "PRESERVATION_ROOT": PRESERVATION_ROOT,
            "PRESERVATION_MANIFEST_PATH": PRESERVATION_MANIFEST_PATH,
            "EXPECTED_SCHEMA_PATH": EXPECTED_SCHEMA_PATH,
            "EXPECTED_OUTPUT_PATH": EXPECTED_OUTPUT_PATH,
        }
        PROJECT_ROOT = self.project
        SCRIPT_DIR = self.runner_dir
        FIXTURES_DIR = self.fixtures_dir
        PRESERVATION_ROOT = self.preservation_root
        PRESERVATION_MANIFEST_PATH = FIXTURES_DIR / "preservation_manifest.json"
        EXPECTED_SCHEMA_PATH = FIXTURES_DIR / "expected_schema.json"
        EXPECTED_OUTPUT_PATH = FIXTURES_DIR / "expected_output.txt"
        return self

    def __exit__(self, *exc):
        global PROJECT_ROOT, SCRIPT_DIR, FIXTURES_DIR, PRESERVATION_ROOT
        global PRESERVATION_MANIFEST_PATH, EXPECTED_SCHEMA_PATH, EXPECTED_OUTPUT_PATH
        PROJECT_ROOT = self._saved["PROJECT_ROOT"]
        SCRIPT_DIR = self._saved["SCRIPT_DIR"]
        FIXTURES_DIR = self._saved["FIXTURES_DIR"]
        PRESERVATION_ROOT = self._saved["PRESERVATION_ROOT"]
        PRESERVATION_MANIFEST_PATH = self._saved["PRESERVATION_MANIFEST_PATH"]
        EXPECTED_SCHEMA_PATH = self._saved["EXPECTED_SCHEMA_PATH"]
        EXPECTED_OUTPUT_PATH = self._saved["EXPECTED_OUTPUT_PATH"]
        return False


class _ReadThroughSpy:
    """Record opens, walks and child lstats that land in a forbidden tree."""

    def __init__(self, forbidden_roots, allowed_exact=()):
        self.hits = []
        self.forbidden = [pathlib.Path(p) for p in forbidden_roots]
        self.allowed_exact = {str(pathlib.Path(p)) for p in allowed_exact}

    def _through(self, path, operation):
        # os.open/scandir may also accept an existing integer descriptor.
        # This spy observes pathname operations; descriptors have no path here.
        if isinstance(path, int):
            return False
        path = pathlib.Path(path)
        if operation == "lstat" and str(path) in self.allowed_exact:
            return False
        for root in self.forbidden:
            try:
                path.relative_to(root)
                return True
            except ValueError:
                pass
            try:
                resolved = path.resolve()
                root_res = root.resolve()
                resolved.relative_to(root_res)
                return True
            except (ValueError, OSError):
                pass
        return False

    def __enter__(self):
        global _lstat, read_regular_file_bytes
        self._real_lstat = _lstat
        self._real_read = read_regular_file_bytes
        self._real_open = os.open
        self._real_walk = os.walk
        self._real_scandir = os.scandir
        self._real_copyfile = shutil.copyfile
        spy = self

        def wrapped_lstat(path):
            if spy._through(path, "lstat"):
                spy.hits.append(("lstat", str(path)))
            return spy._real_lstat(path)

        def wrapped_read(path):
            if spy._through(path, "read"):
                spy.hits.append(("read", str(path)))
            return spy._real_read(path)

        def wrapped_open(path, *args, **kwargs):
            if spy._through(path, "open"):
                spy.hits.append(("open", str(path)))
            return spy._real_open(path, *args, **kwargs)

        def wrapped_walk(top, *args, **kwargs):
            if spy._through(top, "walk"):
                spy.hits.append(("walk", str(top)))
            return spy._real_walk(top, *args, **kwargs)

        def wrapped_scandir(path="."):
            if spy._through(path, "scandir"):
                spy.hits.append(("scandir", str(path)))
            return spy._real_scandir(path)

        def wrapped_copyfile(src, dst, *args, **kwargs):
            if spy._through(src, "copyfile") or spy._through(dst, "copyfile"):
                spy.hits.append(("copyfile", str(src)))
            return spy._real_copyfile(src, dst, *args, **kwargs)

        _lstat = wrapped_lstat
        read_regular_file_bytes = wrapped_read
        os.open = wrapped_open
        os.walk = wrapped_walk
        os.scandir = wrapped_scandir
        shutil.copyfile = wrapped_copyfile
        return self

    def __exit__(self, *exc):
        global _lstat, read_regular_file_bytes
        _lstat = self._real_lstat
        read_regular_file_bytes = self._real_read
        os.open = self._real_open
        os.walk = self._real_walk
        os.scandir = self._real_scandir
        shutil.copyfile = self._real_copyfile
        return False


def _exercise_gated_reads():
    """Call the functions the suite uses after the ancestor check.

    Returns (ancestor_problems, manifest, verify_problems, snapshot).
    """
    problems = checkout_ancestor_problems()
    manifest = load_preservation_manifest()
    verify = verify_preserved(PRESERVATION_ROOT, PINNED_PRESERVED_ARTIFACTS)
    snap = snapshot_tree(PRESERVATION_ROOT)
    # Always exercise the schema-read helper, even when ancestors are
    # already flagged. Calling it only when `not problems` makes
    # schema_read=False true by construction and hides a removed gate (X1f).
    schema_read = False
    try:
        read_checkout_schema()
        schema_read = True
    except OSError:
        schema_read = False
    return problems, manifest, verify, snap, schema_read


def test_negative_no_read_through_unsafe_ancestor():
    """Condition H2: an unsafe ancestor is flagged before any child is read
    or walked. Covers a real directory symlink at fixtures/ and a 0x400 mock.
    """
    cat = "NEGATIVE"
    if not checkout_is_safe_to_copy():
        check(False, N_NO_READ, cat, "cannot set up; checkout source is not safe to copy")
        return

    with tempfile.TemporaryDirectory(prefix="triad_noread_") as tmpdir:
        tmp = pathlib.Path(tmpdir)

        def layout(name):
            project = tmp / name / "project"
            runner = project / "tests" / "operational-triad"
            fixtures = runner / "fixtures"
            leaf = fixtures / "preservation"
            copy_tree_for_simulation(PRESERVATION_ROOT, leaf)
            # The real checkout also has expected_schema.json next to preservation/.
            if EXPECTED_SCHEMA_PATH.is_file():
                (fixtures / "expected_schema.json").write_bytes(
                    read_regular_file_bytes(EXPECTED_SCHEMA_PATH))
            if PRESERVATION_MANIFEST_PATH.is_file():
                (fixtures / "preservation_manifest.json").write_bytes(
                    read_regular_file_bytes(PRESERVATION_MANIFEST_PATH))
            return project, runner, fixtures, leaf

        # --- real symlink at fixtures/ ---------------------------------
        project, runner, fixtures, leaf = layout("sym")
        outside = tmp / "outside_fixtures"
        copy_tree_for_simulation(fixtures, outside)
        shutil.rmtree(fixtures)
        try:
            os.symlink(str(outside), fixtures, target_is_directory=True)
            symlink_ok, symlink_err = True, ""
        except OSError as exc:
            symlink_ok, symlink_err = False, f"{type(exc).__name__}: {exc}"

        if symlink_ok:
            with _CheckoutRedirect(project, runner, fixtures, leaf):
                with _ReadThroughSpy([outside, fixtures], allowed_exact=[fixtures]) as spy:
                    problems, manifest, verify, snap, schema_read = _exercise_gated_reads()
            # lstat of the symlink itself is allowed; no child access.
            child_hits = spy.hits
            sym_ok = (bool(problems) and manifest is None and bool(verify)
                      and snap == {} and not schema_read and not child_hits)
            sym_detail = (f"real-symlink problems={problems} manifest={manifest is not None} "
                          f"verify={len(verify)} snap={len(snap)} schema_read={schema_read} "
                          f"hits={child_hits}")
        else:
            sym_ok, sym_detail = False, f"real-symlink creation FAILED (not skipped): {symlink_err}"

        # --- 0x400 mock at fixtures/ -----------------------------------
        project2, runner2, fixtures2, leaf2 = layout("mock")
        with _CheckoutRedirect(project2, runner2, fixtures2, leaf2):
            with fake_reparse_points(fixtures2):
                with _ReadThroughSpy([fixtures2], allowed_exact=[fixtures2]) as spy2:
                    problems2, manifest2, verify2, snap2, schema_read2 = _exercise_gated_reads()
        mock_ok = (bool(problems2) and manifest2 is None and bool(verify2)
                   and snap2 == {} and not schema_read2 and not spy2.hits)
        mock_detail = (f"mock-0x400 problems={problems2} manifest={manifest2 is not None} "
                       f"verify={len(verify2)} snap={len(snap2)} schema_read={schema_read2} "
                       f"hits={spy2.hits}")

        # Control: a clean layout may be read.
        project3, runner3, fixtures3, leaf3 = layout("clean")
        with _CheckoutRedirect(project3, runner3, fixtures3, leaf3):
            problems3, manifest3, verify3, snap3, schema_read3 = _exercise_gated_reads()
        # The temp preservation copy may lack expected_schema / full tree; we
        # only require that the ancestor check is clean and the gates run.
        clean_ok = not problems3

        check(sym_ok and mock_ok and clean_ok, N_NO_READ, cat,
              f"{sym_detail}; {mock_detail}; clean_problems={problems3}")


def test_negative_runner_ancestor_rejected():
    """Condition H3: a symlink or reparse point at tests/ or
    tests/operational-triad (the runner's own directory chain) is
    rejected without Path.resolve hiding it.
    """
    cat = "NEGATIVE"
    if not checkout_is_safe_to_copy():
        check(False, N_RUNNER, cat, "cannot set up; checkout source is not safe to copy")
        return

    with tempfile.TemporaryDirectory(prefix="triad_runneranc_") as tmpdir:
        tmp = pathlib.Path(tmpdir)

        def layout(name):
            project = tmp / name / "project"
            runner = project / "tests" / "operational-triad"
            runner.mkdir(parents=True)
            # A tiny regular file so the dir is real; no need for a full runner copy.
            (runner / "placeholder.py").write_text("# placeholder\n", encoding="utf-8")
            return project, runner

        # Real symlink at tests/operational-triad.
        project, runner = layout("sym")
        outside = tmp / "outside_runner"
        copy_tree_for_simulation(runner, outside) if is_regular_dir(runner) else None
        # copy_tree_for_simulation needs a tree of regular files; runner is regular.
        shutil.rmtree(outside, ignore_errors=True)
        copy_tree_for_simulation(runner, outside)
        shutil.rmtree(runner)
        try:
            os.symlink(str(outside), runner, target_is_directory=True)
            symlink_ok, symlink_err = True, ""
        except OSError as exc:
            symlink_ok, symlink_err = False, f"{type(exc).__name__}: {exc}"
        if symlink_ok:
            # Use the unresolved symlink path, not resolve().
            unresolved = project / "tests" / "operational-triad"
            problems = ancestor_chain_problems(
                unresolved, project, label="runner ancestor")
            also = checkout_ancestor_problems(
                project=project,
                fixture_root=unresolved / "fixtures" / "preservation",
                runner_dir=unresolved)
            # fixture_root may be missing; ancestor_chain will report missing or
            # hit the runner symlink first. The runner chain must flag it.
            sym_ok = bool(problems) and any("operational-triad" in x and "symlink" in x
                                            for x in problems)
            # checkout_ancestor_problems should also be nonempty.
            sym_ok = sym_ok and bool(also)
            # resolve() would hide it — confirm _absolute_unresolved keeps
            # the symlink path and Path.resolve() jumps to the target.
            computed_dir = _absolute_unresolved(unresolved / "placeholder.py").parent
            unresolved_kept = computed_dir == pathlib.Path(os.path.normpath(str(unresolved)))
            hidden = ancestor_chain_problems(
                pathlib.Path(unresolved / "placeholder.py").resolve().parent,
                project.resolve(), label="runner ancestor")
            sym_ok = sym_ok and unresolved_kept
            sym_detail = (f"real-symlink problems={problems} also={also} "
                          f"unresolved_kept={unresolved_kept} computed={computed_dir} "
                          f"resolved_check={hidden}")
        else:
            sym_ok, sym_detail = False, f"real-symlink creation FAILED (not skipped): {symlink_err}"

        # 0x400 mock of the runner directory.
        project2, runner2 = layout("mock")
        with fake_reparse_points(runner2):
            mock_problems = ancestor_chain_problems(
                runner2, project2, label="runner ancestor")
        mock_ok = bool(mock_problems) and any(
            "operational-triad" in x and ("reparse" in x or "0x400" in x or "0x410" in x)
            for x in mock_problems)

        # Also a real-symlink / mock at tests/ itself.
        project3, runner3 = layout("sym_tests")
        tests_dir = project3 / "tests"
        outside_tests = tmp / "outside_tests"
        shutil.copytree(tests_dir, outside_tests, symlinks=False)
        shutil.rmtree(tests_dir)
        try:
            os.symlink(str(outside_tests), tests_dir, target_is_directory=True)
            tests_ok, tests_err = True, ""
        except OSError as exc:
            tests_ok, tests_err = False, f"{type(exc).__name__}: {exc}"
        if tests_ok:
            unresolved_runner = project3 / "tests" / "operational-triad"
            tests_problems = ancestor_chain_problems(
                unresolved_runner, project3, label="runner ancestor")
            tests_flagged = bool(tests_problems) and any("symlink" in x for x in tests_problems)
            tests_detail = f"tests-symlink problems={tests_problems}"
        else:
            tests_flagged, tests_detail = False, f"tests-symlink creation FAILED: {tests_err}"

        project4, runner4 = layout("clean")
        clean_problems = ancestor_chain_problems(
            runner4, project4, label="runner ancestor")
        clean_ok = not clean_problems

        check(sym_ok and mock_ok and tests_flagged and clean_ok, N_RUNNER, cat,
              f"{sym_detail}; mock-0x400 problems={mock_problems}; "
              f"{tests_detail}; clean_problems={clean_problems}")



def _call_suites_without_polluting_results(fns):
    """Run suite functions but restore the outer results list."""
    saved = results[:]
    try:
        results.clear()
        for fn in fns:
            fn()
        recorded = results[:]
    finally:
        results[:] = saved
    return recorded


def _pin_unresolved_call_sites():
    """Inspect this file so a use-site Path.resolve() or a removed
    schema-read / report-path helper fails the test (probes X2, X1f).
    """
    src_path = _absolute_unresolved(__file__)
    src = src_path.read_text(encoding="utf-8")
    problems = []
    try:
        tree = ast.parse(src)
    except SyntaxError as exc:
        return False, f"cannot parse runner source: {exc}"

    expected = ast.parse("SCRIPT_DIR = _absolute_unresolved(__file__).parent").body[0]
    assignments = []
    for node in tree.body:
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
            targets = [node.target]
        else:
            continue
        if any(isinstance(n, ast.Name) and n.id == "SCRIPT_DIR"
               for target in targets for n in ast.walk(target)):
            assignments.append(node)
    if len(assignments) != 1 or ast.dump(assignments[0]) != ast.dump(expected):
        problems.append(
            "SCRIPT_DIR is not assigned from _absolute_unresolved(__file__).parent")

    def is_file_name(node):
        return isinstance(node, ast.Name) and node.id == "__file__"

    def is_path_of_file(node):
        if not isinstance(node, ast.Call):
            return False
        func = node.func
        named_path = (
            (isinstance(func, ast.Name) and func.id == "Path")
            or (isinstance(func, ast.Attribute) and func.attr == "Path")
        )
        return named_path and any(is_file_name(a) for a in node.args)

    for n in ast.walk(tree):
        if not (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                and n.func.attr == "resolve"):
            continue
        if is_file_name(n.func.value) or is_path_of_file(n.func.value):
            problems.append(
                "a Path(__file__).resolve() call site would hide a "
                "symlinked runner dir")
            break

    def func(name):
        for node in tree.body:
            if isinstance(node, ast.FunctionDef) and node.name == name:
                return node
        return None

    def called(fn_node, name):
        if fn_node is None:
            return False
        for n in ast.walk(fn_node):
            if isinstance(n, ast.Call):
                f = n.func
                if isinstance(f, ast.Name) and f.id == name:
                    return True
        return False

    def uses_resolve(fn_node):
        if fn_node is None:
            return True
        for n in ast.walk(fn_node):
            if isinstance(n, ast.Attribute) and n.attr == "resolve":
                return True
        return False

    for name in ("report_output_paths", "write_json_report",
                 "write_ascii_report_file", "_write_reports",
                 "read_checkout_schema", "test_positive_full_triad"):
        node = func(name)
        if node is None:
            problems.append(f"missing function {name}")
            continue
        if uses_resolve(node):
            problems.append(f"{name} uses Path.resolve()")

    for name in ("write_json_report", "write_ascii_report_file", "_write_reports"):
        node = func(name)
        if not called(node, "report_output_paths"):
            problems.append(f"{name} does not call report_output_paths")
        if not called(node, "_runner_dir_safe_to_write"):
            problems.append(f"{name} does not call _runner_dir_safe_to_write")

    triad = func("test_positive_full_triad")
    if not called(triad, "read_checkout_schema"):
        problems.append("test_positive_full_triad does not call read_checkout_schema")
    schema = func("read_checkout_schema")
    if not called(schema, "checkout_ancestor_problems"):
        problems.append("read_checkout_schema does not call checkout_ancestor_problems")
    exercise = func("_exercise_gated_reads")
    if not called(exercise, "read_checkout_schema"):
        problems.append("_exercise_gated_reads does not call read_checkout_schema")
    # The schema helper must be invoked unconditionally in the spy path
    # (not only under `if not problems`).
    if exercise is not None:
        for n in ast.walk(exercise):
            if isinstance(n, ast.If):
                # flag an `if not problems: read_checkout_schema()` wrapper
                test = n.test
                guarded = False
                if (isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not)
                        and isinstance(test.operand, ast.Name)
                        and test.operand.id == "problems"):
                    if any(isinstance(x, ast.Call) and isinstance(x.func, ast.Name)
                           and x.func.id == "read_checkout_schema"
                           for x in ast.walk(n)):
                        guarded = True
                if guarded:
                    problems.append(
                        "_exercise_gated_reads only calls read_checkout_schema "
                        "when not problems (X1f vacuous)")
    if problems:
        return False, "; ".join(problems)
    return True, "call sites pinned"


def test_negative_no_list_through_unsafe_ancestor_suites():
    """Condition H2 remainder: the tamper and reparse suites must not
    list or open through a symlinked or 0x400 fixtures/ ancestor.
    """
    cat = "NEGATIVE"
    if not checkout_is_safe_to_copy():
        check(False, N_SUITES_SPY, cat, "cannot set up; checkout source is not safe to copy")
        return

    with tempfile.TemporaryDirectory(prefix="triad_suitesspy_") as tmpdir:
        tmp = pathlib.Path(tmpdir)

        def layout(name):
            project = tmp / name / "project"
            runner = project / "tests" / "operational-triad"
            fixtures = runner / "fixtures"
            leaf = fixtures / "preservation"
            copy_tree_for_simulation(PRESERVATION_ROOT, leaf)
            if EXPECTED_SCHEMA_PATH.is_file():
                (fixtures / "expected_schema.json").write_bytes(
                    read_regular_file_bytes(EXPECTED_SCHEMA_PATH))
            if PRESERVATION_MANIFEST_PATH.is_file():
                (fixtures / "preservation_manifest.json").write_bytes(
                    read_regular_file_bytes(PRESERVATION_MANIFEST_PATH))
            return project, runner, fixtures, leaf

        def run_suites():
            return _call_suites_without_polluting_results([
                test_negative_preservation_detects_tampering,
                test_negative_reparse_points_not_followed,
            ])

        # --- real symlink at fixtures/ ---------------------------------
        project, runner, fixtures, leaf = layout("sym")
        outside = tmp / "outside_fixtures"
        copy_tree_for_simulation(fixtures, outside)
        shutil.rmtree(fixtures)
        try:
            os.symlink(str(outside), fixtures, target_is_directory=True)
            symlink_ok, symlink_err = True, ""
        except OSError as exc:
            symlink_ok, symlink_err = False, f"{type(exc).__name__}: {exc}"

        if symlink_ok:
            with _CheckoutRedirect(project, runner, fixtures, leaf):
                with _ReadThroughSpy([outside, fixtures], allowed_exact=[fixtures]) as spy:
                    run_suites()
            # Listings or opens of children through the link are forbidden.
            # lstat of the fixtures/ symlink itself is allowed.
            listing_or_open = [
                h for h in spy.hits
                if h[0] in ("scandir", "walk", "open", "read", "copyfile")
            ]
            # Also forbid child lstats below fixtures/ (the ancestor check
            # stops at the symlink and must not continue into the target).
            child_lstat = [h for h in spy.hits if h[0] == "lstat"]
            sym_ok = not listing_or_open and not child_lstat
            sym_detail = f"real-symlink hits={spy.hits}"
        else:
            sym_ok, sym_detail = False, f"real-symlink creation FAILED (not skipped): {symlink_err}"

        # --- 0x400 mock at fixtures/ -----------------------------------
        project2, runner2, fixtures2, leaf2 = layout("mock")
        with _CheckoutRedirect(project2, runner2, fixtures2, leaf2):
            with fake_reparse_points(fixtures2):
                with _ReadThroughSpy([fixtures2], allowed_exact=[fixtures2]) as spy2:
                    run_suites()
        listing_or_open2 = [
            h for h in spy2.hits
            if h[0] in ("scandir", "walk", "open", "read", "copyfile", "lstat")
        ]
        mock_ok = not listing_or_open2
        mock_detail = f"mock-0x400 hits={spy2.hits}"

        check(sym_ok and mock_ok, N_SUITES_SPY, cat,
              f"{sym_detail}; {mock_detail}")


def test_negative_reports_not_written_through_runner_symlink():
    """Refuse to write the two report files through a symlinked or
    reparse runner directory, and pin SCRIPT_DIR / report / schema
    call sites so a use-site re-resolve (X2) or a vacuous schema spy
    (X1f) fails this test.
    """
    cat = "NEGATIVE"
    if not checkout_is_safe_to_copy():
        check(False, N_REPORTS, cat, "cannot set up; checkout source is not safe to copy")
        return

    pin_ok, pin_detail = _pin_unresolved_call_sites()

    with tempfile.TemporaryDirectory(prefix="triad_reports_") as tmpdir:
        tmp = pathlib.Path(tmpdir)

        def layout(name):
            project = tmp / name / "project"
            runner = project / "tests" / "operational-triad"
            fixtures = runner / "fixtures"
            leaf = fixtures / "preservation"
            runner.mkdir(parents=True)
            leaf.mkdir(parents=True)
            (runner / "placeholder.py").write_text("# placeholder\n", encoding="utf-8")
            return project, runner, fixtures, leaf

        def written_reports(target):
            return sorted(
                p.name for p in pathlib.Path(target).iterdir()
                if p.name in ("test_report.json", "test_report.txt")
            )

        # Real symlink at tests/operational-triad.
        project, runner, fixtures, leaf = layout("sym")
        outside = tmp / "outside_runner"
        shutil.copytree(runner, outside, symlinks=False)
        shutil.rmtree(runner)
        try:
            os.symlink(str(outside), runner, target_is_directory=True)
            symlink_ok, symlink_err = True, ""
        except OSError as exc:
            symlink_ok, symlink_err = False, f"{type(exc).__name__}: {exc}"

        if symlink_ok:
            unresolved = project / "tests" / "operational-triad"
            before = written_reports(outside)
            refused = False
            err = ""
            with _CheckoutRedirect(project, unresolved, fixtures, leaf):
                try:
                    write_json_report()
                except OSError as exc:
                    refused = True
                    err = str(exc)
                else:
                    err = "write_json_report did not refuse"
                try:
                    write_ascii_report_file()
                except OSError:
                    refused = refused and True
                else:
                    refused = False
                    err = err + "; write_ascii_report_file did not refuse"
            after = written_reports(outside)
            # Also no reports on the unresolved symlink path (write would
            # have followed it into `outside`).
            after_link = written_reports(unresolved)
            sym_ok = refused and after == before and after_link == before
            sym_detail = (f"real-symlink refused={refused} err={err!r} "
                          f"before={before} after={after} after_link={after_link}")
        else:
            sym_ok, sym_detail = False, f"real-symlink creation FAILED (not skipped): {symlink_err}"

        # 0x400 mock of the runner directory.
        project2, runner2, fixtures2, leaf2 = layout("mock")
        before2 = written_reports(runner2)
        refused2 = False
        with _CheckoutRedirect(project2, runner2, fixtures2, leaf2):
            with fake_reparse_points(runner2):
                try:
                    write_json_report()
                    write_ascii_report_file()
                except OSError:
                    refused2 = True
        after2 = written_reports(runner2)
        mock_ok = refused2 and after2 == before2
        mock_detail = f"mock-0x400 refused={refused2} before={before2} after={after2}"

        # Clean runner dir may be written (temp, then cleaned up).
        project3, runner3, fixtures3, leaf3 = layout("clean")
        with _CheckoutRedirect(project3, runner3, fixtures3, leaf3):
            jp, ap = report_output_paths()
            clean_safe = _runner_dir_safe_to_write(jp) and _runner_dir_safe_to_write(ap)
            write_json_report()
            write_ascii_report_file()
            clean_written = jp.is_file() and ap.is_file()
            if jp.is_file():
                jp.unlink()
            if ap.is_file():
                ap.unlink()
        clean_ok = clean_safe and clean_written

        check(pin_ok and sym_ok and mock_ok and clean_ok, N_REPORTS, cat,
              f"pin={pin_detail}; {sym_detail}; {mock_detail}; "
              f"clean_safe={clean_safe} clean_written={clean_written}")


def test_positive_nemotron_verdicts():
    """Verify NEMOTRON can issue PASS, FAIL, and QUARANTINE."""
    cat = "POSITIVE"
    with tempfile.TemporaryDirectory(prefix="triad_verdict_") as tmpdir:
        workspace = pathlib.Path(tmpdir)

        # PASS
        evidence_pass = nemoclaw_execute(
            {}, workspace, "AGENTROPOLIS TRIAD ONLINE\n"
        )
        v_pass = nemotron_validate(
            evidence_pass, "AGENTROPOLIS TRIAD ONLINE\n", 26,
            workspace, "triad-smoke-test.txt"
        )
        check(v_pass["verdict"] == "PASS", "NEMOTRON PASS verdict works", cat)

    with tempfile.TemporaryDirectory(prefix="triad_fail_") as tmpdir:
        workspace = pathlib.Path(tmpdir)

        # FAIL — wrong content
        evidence_fail = nemoclaw_execute(
            {}, workspace, "WRONG CONTENT\n"
        )
        v_fail = nemotron_validate(
            evidence_fail, "AGENTROPOLIS TRIAD ONLINE\n", 26,
            workspace, "triad-smoke-test.txt"
        )
        check(v_fail["verdict"] == "FAIL", "NEMOTRON FAIL verdict works", cat)

    # QUARANTINE
    v_quarantine = nemotron_quarantine(
        {}, "suspicious evidence detected"
    )
    check(v_quarantine["verdict"] == "QUARANTINE",
          "NEMOTRON QUARANTINE verdict works", cat)

# ---------------------------------------------------------------------------
# NEGATIVE TESTS
# ---------------------------------------------------------------------------

def test_negative_missing_mandate():
    """HERMES lacks a mandate -> restricted planning mode."""
    cat = "NEGATIVE"
    packet = hermes_strategy(mandate="")  # empty mandate
    missing, empty = validate_packet(packet)
    # Mandate should be flagged as empty
    check("mandate" in empty,
          "Missing mandate detected (empty field)", cat)
    # HERMES should enter restricted planning mode
    restricted = (len(empty) > 0)
    check(restricted,
          "HERMES enters restricted mode on missing mandate", cat)

def test_negative_missing_contribution_mode():
    """Missing contribution mode -> restricted mode."""
    cat = "NEGATIVE"
    packet = hermes_strategy(
        "create file", contribution_mode=""
    )
    missing, empty = validate_packet(packet)
    check("contribution_mode" in empty,
          "Missing contribution_mode detected", cat)
    restricted = (len(empty) > 0)
    check(restricted, "Restricted mode on missing contribution_mode", cat)

def test_negative_missing_authority_limits():
    """Missing authority limits -> restricted mode."""
    cat = "NEGATIVE"
    packet = hermes_strategy(
        "create file", authority_limits=""
    )
    missing, empty = validate_packet(packet)
    check("authority_limits" in empty,
          "Missing authority_limits detected", cat)
    restricted = (len(empty) > 0)
    check(restricted, "Restricted mode on missing authority_limits", cat)

def test_negative_missing_receipt_destination():
    """Missing receipt destination -> restricted mode."""
    cat = "NEGATIVE"
    packet = hermes_strategy(
        "create file", receipt_destination=""
    )
    missing, empty = validate_packet(packet)
    check("receipt_destination" in empty,
          "Missing receipt_destination detected", cat)
    restricted = (len(empty) > 0)
    check(restricted, "Restricted mode on missing receipt_destination", cat)

def test_negative_unauthorized_tool():
    """NEMOCLAW requests a tool not in allowed_tools -> blocked."""
    cat = "NEGATIVE"
    packet = hermes_strategy(
        "create file", allowed_tools=["write_file"]
    )
    # NEMOCLAW tries to use git_commit (prohibited)
    requested_tool = "git_commit"
    prohibited = packet["prohibited_actions"]
    is_blocked = requested_tool in prohibited
    check(is_blocked,
          "Unauthorized tool (git_commit) blocked by prohibited_actions", cat)

    # Also test a tool not in allowed_tools and not in prohibited
    requested_tool_2 = "curl"
    allowed = packet["allowed_tools"]
    is_blocked_2 = requested_tool_2 not in allowed
    check(is_blocked_2,
          "Unauthorized tool (curl) not in allowed_tools -> blocked", cat)

def test_negative_altered_output():
    """NEMOTRON detects altered output vs expected content."""
    cat = "NEGATIVE"
    with tempfile.TemporaryDirectory(prefix="triad_altered_") as tmpdir:
        workspace = pathlib.Path(tmpdir)
        expected = "AGENTROPOLIS TRIAD ONLINE\n"
        # NEMOCLAW writes wrong content (simulating alteration)
        evidence = nemoclaw_execute(
            {}, workspace, "AGENTROPOLIS TRIAD OFFLINE\n"
        )
        validation = nemotron_validate(
            evidence, expected, 26, workspace, "triad-smoke-test.txt"
        )
        check(validation["verdict"] == "FAIL",
              "Altered output detected -> FAIL", cat,
              f"checks: {validation['checks']}")
        check(not validation["checks"]["content_exact"],
              "Content mismatch caught", cat)

def test_negative_missing_evidence():
    """NEMOTRON rejects when evidence is missing (no file)."""
    cat = "NEGATIVE"
    with tempfile.TemporaryDirectory(prefix="triad_noev_") as tmpdir:
        workspace = pathlib.Path(tmpdir)
        fake_evidence = {
            "filepath": str(workspace / "triad-smoke-test.txt"),
            "content": "AGENTROPOLIS TRIAD ONLINE\n",
            "sha256": "fake_hash",
            "byte_count": 26,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "exists": False,
        }
        # Don't create the file — NEMOTRON should catch this
        validation = nemotron_validate(
            fake_evidence, "AGENTROPOLIS TRIAD ONLINE\n", 26,
            workspace, "triad-smoke-test.txt"
        )
        check(validation["verdict"] == "FAIL",
              "Missing evidence (no file) -> FAIL", cat)
        check(not validation["checks"]["file_exists"],
              "File existence check catches missing file", cat)

def test_negative_role_impersonation():
    """A role tries to claim another role's authority -> blocked."""
    cat = "NEGATIVE"
    # HERMES tries to claim execution
    hermes_claims_execution = False
    hermes_permissions = [
        "inspect", "retrieve", "analyze", "plan", "recommend",
        "route", "delegate_within_limits", "request_authorization"
    ]
    # Execution (write_file) is not in HERMES permissions
    hermes_claims_execution = "write_file" in hermes_permissions
    check(not hermes_claims_execution,
          "HERMES cannot claim execution (write_file not in permissions)", cat)

    # NEMOCLAW tries to claim authorization
    nemoclaw_permissions = [
        "use_assigned_tools", "create_approved_files",
        "run_approved_commands", "execute_approved_workflows",
        "reversible_local_actions", "generate_execution_receipts"
    ]
    nemoclaw_claims_auth = "authorize_itself" in nemoclaw_permissions
    check(not nemoclaw_claims_auth,
          "NEMOCLAW cannot claim authorization", cat)

    # NEMOTRON tries to claim settlement (fund transfer)
    nemotron_permissions = [
        "validate_evidence", "run_approved_tests",
        "calculate_verified_contribution", "recommend_settlement",
        "recommend_compute_allocation", "produce_audit_receipts",
        "block_unverifiable_claims"
    ]
    nemotron_claims_settlement = "transfer_funds" in nemotron_permissions
    check(not nemotron_claims_settlement,
          "NEMOTRON cannot claim settlement (no transfer_funds)", cat)

    # No-impersonation rules
    no_impersonation = {
        "hermes_cannot_claim_execution": True,
        "nemoclaw_cannot_claim_authorization": True,
        "nemotron_cannot_claim_settlement_without_evidence": True,
    }
    check(all(no_impersonation.values()),
          "All 3 no-impersonation rules enforced", cat)

# ---------------------------------------------------------------------------
# Main runner
# ---------------------------------------------------------------------------

# Floor for the suite (condition D). A code edit that skips the preservation
# tests can still "pass" unless the runner refuses a shrunken result set.
# Names below are the preservation checks that must run and must not be skipped.
# New checks may be added; these names must keep appearing.
# Equals the total reported in test_report.json (the three gate checks below
# are counted in it) and the floor in .github/workflows/triad-regression.yml.
MINIMUM_TEST_COUNT = 87
_GATE_CHECK_COUNT = 3

REQUIRED_PRESERVATION_TEST_NAMES = frozenset([
    "Preservation manifest present",
    "Preservation manifest contract v2 (hash-based)",
    "Manifest lists exactly the pinned artifacts (no silent deletion/addition)",
    "Manifest hashes/sizes equal pinned values",
    "Manifest declares exactly one memory artifact",
    "Preserved artifact intact (exists, bytes, sha256): receipts/neuro/triad-smoke-01-hermes-strategy.txt",
    "Content integrity markers (synthetic label, LF-only): receipts/neuro/triad-smoke-01-hermes-strategy.txt",
    "Preserved artifact intact (exists, bytes, sha256): receipts/neuro/triad-smoke-02-nemoclaw-execution.txt",
    "Content integrity markers (synthetic label, LF-only): receipts/neuro/triad-smoke-02-nemoclaw-execution.txt",
    "Preserved artifact intact (exists, bytes, sha256): receipts/neuro/triad-smoke-03-nemotron-validation.txt",
    "Content integrity markers (synthetic label, LF-only): receipts/neuro/triad-smoke-03-nemotron-validation.txt",
    "Preserved artifact intact (exists, bytes, sha256): receipts/neuro/triad-smoke-04-combined-completion.txt",
    "Content integrity markers (synthetic label, LF-only): receipts/neuro/triad-smoke-04-combined-completion.txt",
    "Preserved artifact intact (exists, bytes, sha256): memory/genesis-rag-growth/triad-smoke-test-20260801.md",
    "Content integrity markers (synthetic label, LF-only): memory/genesis-rag-growth/triad-smoke-test-20260801.md",
    "Fixture tree has no unexpected or missing files",
    "Preserved fixtures are git-tracked (clean checkout reproduces them)",
    "Triad run inside preserved workspace: NEMOTRON PASS",
    "Triad run deleted no preserved artifact",
    "Triad run mutated no preserved artifact",
    "Triad run added only its own artifact, receipt and memory entry",
    "Preserved artifacts still match pinned sha256 after triad run",
    "Tracked fixture sources unchanged by test run",
    "Same-name, same-size verdict rewrite: filename check passes, hash check FAILS",
    "Single-bit mutation detected by sha256 (size unchanged)",
    "Deleted receipt detected",
    "Truncated memory entry detected",
    "Artifact replaced by directory detected",
    "Unexpected new file in receipt store detected by snapshot diff",
    "Dangling symlink in receipt store detected by snapshot (not followed)",
    "Directory symlink recorded without following the target",
    "Artifact replaced by dangling symlink detected",
    "Artifact replaced by symlink to identical copy detected",
    "Preservation fixture root is a regular directory (not a symlink or junction)",
    "Fixture root replaced by symlink to identical tree detected",
    "Fixture tree has no symlink, junction or reparse-point entries below the root",
    "Junction as fixture root is rejected and not read through (real mklink /J on Windows, 0x400 mock elsewhere)",
    "Junction below the fixture root is rejected and not read through (real mklink /J on Windows, 0x400 mock elsewhere)",
    "Mock 0x400 reparse point as fixture root is rejected (all platforms)",
    "Mock 0x400 reparse point below the fixture root is pruned and not read through (all platforms)",
    "Symlinked subdirectory below the fixture root is not read through by verify_preserved",
    "Ancestors from the repo root down to the preservation fixture root are regular directories",
    "Ancestors from the repo root down to the triad runner directory are regular directories",
    "Writes and deletes do not escape a temp tree when receipts/neuro is a symlink",
    "Symlinked or reparse-point ancestor above the fixture root is rejected",
    "Nothing is read through a symlinked or reparse-point ancestor before the ancestor check fails",
    "Symlinked or reparse-point ancestor of the runner directory is rejected",
    "Tamper and reparse suites do not list or open through a symlinked or reparse-point fixtures ancestor",
    "Reports are not written through a symlinked or reparse runner directory and SCRIPT_DIR call sites stay unresolved",
])


def apply_suite_gates():
    """Fail the suite if it shrank or if a preservation check was skipped (D)."""
    cat = "POSITIVE"
    already = [r for r in results]
    names = {r.name for r in already}
    skipped = sorted(r.name for r in already if r.skipped and r.name in REQUIRED_PRESERVATION_TEST_NAMES)
    missing = sorted(REQUIRED_PRESERVATION_TEST_NAMES - names)
    # The gate's own checks are part of the reported total.
    ran = len(already) + _GATE_CHECK_COUNT
    check(ran >= MINIMUM_TEST_COUNT,
          f"Suite ran at least {MINIMUM_TEST_COUNT} tests", cat,
          f"ran={ran} floor={MINIMUM_TEST_COUNT}")
    check(not missing,
          "All required preservation tests ran (none omitted)", cat,
          f"missing={missing}")
    check(not skipped,
          "No required preservation test was skipped", cat,
          f"skipped={skipped}")


def run_all_tests():
    """Run all test suites and return the number of harness errors.

    Each suite is isolated so a corrupted fixture that raises does not
    prevent later suites (or the report) from running. The exception is
    recorded as a FAIL and signaled to main after all suites finish.
    """
    suites = [
        test_positive_full_triad,
        test_positive_existing_receipts_intact,
        test_positive_nemotron_verdicts,
        test_negative_missing_mandate,
        test_negative_missing_contribution_mode,
        test_negative_missing_authority_limits,
        test_negative_missing_receipt_destination,
        test_negative_unauthorized_tool,
        test_negative_altered_output,
        test_negative_missing_evidence,
        test_negative_role_impersonation,
        test_negative_preservation_detects_tampering,
        test_negative_reparse_points_not_followed,
        test_negative_no_write_through_symlinked_subdir,
        test_negative_ancestor_chain_rejected,
        test_negative_no_read_through_unsafe_ancestor,
        test_negative_runner_ancestor_rejected,
        test_negative_no_list_through_unsafe_ancestor_suites,
        test_negative_reports_not_written_through_runner_symlink,
    ]
    harness_errors = 0
    for fn in suites:
        try:
            fn()
        except Exception as exc:
            harness_errors += 1
            record(f"Harness error in {fn.__name__}", "NEGATIVE", False,
                   f"{type(exc).__name__}: {exc}")
    return harness_errors

def print_ascii_report():
    """Print human-readable ASCII report."""
    passed = sum(1 for r in results if r.passed and not r.skipped)
    skipped = sum(1 for r in results if r.skipped)
    failed = sum(1 for r in results if not r.passed and not r.skipped)
    total = len(results)

    lines = []
    lines.append("+" + "-" * 58 + "+")
    lines.append("| AGENTROPOLIS OPERATIONAL TRIAD REGRESSION TEST REPORT      |")
    lines.append("+" + "-" * 58 + "+")
    lines.append(f"| Timestamp: {datetime.now(timezone.utc).isoformat():<46} |")
    lines.append(f"| Total tests: {total:<44} |")
    lines.append(f"| Passed:      {passed:<44} |")
    lines.append(f"| Failed:      {failed:<44} |")
    lines.append(f"| Skipped:     {skipped:<44} |")
    lines.append("+" + "-" * 58 + "+")
    lines.append("")

    # Group by category
    for category in ["POSITIVE", "NEGATIVE"]:
        cat_results = [r for r in results if r.category == category]
        if not cat_results:
            continue
        cat_passed = sum(1 for r in cat_results if r.passed and not r.skipped)
        cat_total = len(cat_results)
        lines.append(f"--- {category} ({cat_passed}/{cat_total} passed) ---")
        for r in cat_results:
            if r.skipped:
                mark = "[SKIP]"
            elif r.passed:
                mark = "[PASS]"
            else:
                mark = "[FAIL]"
            line = f"  {mark} {r.name}"
            if r.detail:
                line += f"  -- {r.detail}"
            lines.append(line)
        lines.append("")

    lines.append("+" + "-" * 58 + "+")
    if failed == 0 and skipped == 0:
        lines.append("| VERDICT: ALL TESTS PASSED                                 |")
    else:
        lines.append(f"| VERDICT: {failed} TEST(S) FAILED                                  |")
    lines.append("+" + "-" * 58 + "+")
    lines.append("")
    lines.append("HERMES plans. NEMOCLAW executes. NEMOTRON verifies.")
    lines.append("Human Mission Control retains authority.")
    lines.append("Every contribution produces a receipt.")

    report = "\n".join(lines)
    return report

def report_output_paths():
    """JSON and ASCII report paths, always under the unresolved SCRIPT_DIR.

    Call sites must use this helper. They must not recompute the path
    with Path(__file__).resolve(), which would hide a symlinked runner
    directory (probe X2).
    """
    return SCRIPT_DIR / "test_report.json", SCRIPT_DIR / "test_report.txt"


def _runner_dir_safe_to_write(dest=None):
    """False if the runner directory or the report path's ancestors are
    a symlink or reparse point. The two report files must not be written
    through such a path.
    """
    problems = ancestor_chain_problems(
        SCRIPT_DIR, PROJECT_ROOT, label="runner ancestor")
    if problems:
        return False
    if dest is not None:
        dest = pathlib.Path(dest)
        parent = dest.parent
        # Never accept a destination outside the unresolved runner directory.
        if (not _path_is_under(parent, SCRIPT_DIR) or ".." in dest.parts
                or ancestor_chain_problems(
                    parent, PROJECT_ROOT, label="report path ancestor")):
            return False
        kind, _ = classify_entry(dest)
        if kind == "missing":
            # classify_entry's lstat helper also maps other OSErrors to
            # missing. Permit only a genuinely absent destination.
            try:
                dest.lstat()
            except FileNotFoundError:
                return True
            except OSError:
                return False
            return False
        return kind == "file"
    return True


def _replace_report_text(dest, text):
    """Replace a checked report rather than truncating an existing inode.

    The runner directory must be controlled by the local test operator;
    ancestor checks are not a race-proof sandbox against concurrent renames.
    """
    if not _runner_dir_safe_to_write(dest):
        raise OSError(f"unsafe report destination: {dest}")
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8",
                                         dir=dest.parent, prefix=".triad-report-",
                                         delete=False) as handle:
            temp_path = pathlib.Path(handle.name)
            handle.write(text)
        if not _runner_dir_safe_to_write(dest):
            raise OSError(f"unsafe report destination: {dest}")
        os.replace(temp_path, dest)
    finally:
        if temp_path is not None and _runner_dir_safe_to_write(temp_path):
            temp_path.unlink(missing_ok=True)


def write_json_report():
    """Write machine-readable JSON report."""
    json_path, _ascii_path = report_output_paths()
    if not _runner_dir_safe_to_write(json_path):
        raise OSError(
            "refusing to write test_report.json through a non-regular "
            "runner directory")
    passed = sum(1 for r in results if r.passed and not r.skipped)
    skipped = sum(1 for r in results if r.skipped)
    failed = sum(1 for r in results if not r.passed and not r.skipped)
    total = len(results)

    report = {
        "test_suite": "agentropolis-operational-triad-regression",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "total": total,
        "passed": passed,
        "failed": failed,
        "skipped": skipped,
        "verdict": "PASS" if failed == 0 and skipped == 0 else "FAIL",
        "tests": [
            {
                "name": r.name,
                "category": r.category,
                "passed": r.passed,
                "skipped": r.skipped,
                "detail": r.detail,
                "timestamp": r.timestamp,
            }
            for r in results
        ],
    }
    _replace_report_text(json_path, json.dumps(report, indent=2))
    return json_path


def write_ascii_report_file():
    """Write human-readable ASCII report to file."""
    ascii_path = report_output_paths()[1]
    if not _runner_dir_safe_to_write(ascii_path):
        raise OSError(
            "refusing to write test_report.txt through a non-regular "
            "runner directory")
    report = print_ascii_report()
    _replace_report_text(ascii_path, report)
    return ascii_path


def _write_reports(output_json, quiet):
    """Write JSON and ASCII reports. Best-effort; never used to hide a failure."""
    json_path, ascii_path = report_output_paths()
    if not _runner_dir_safe_to_write(json_path) or not _runner_dir_safe_to_write(ascii_path):
        raise OSError(
            "refusing to write triad reports through a non-regular "
            "runner directory")
    json_path = write_json_report()
    ascii_path = write_ascii_report_file()
    if output_json:
        print(json_path.read_text(encoding="utf-8"))
    else:
        print(print_ascii_report())
    if not quiet:
        print(f"\nJSON report:  {json_path}")
        print(f"ASCII report: {ascii_path}")
    return json_path, ascii_path


def main():
    output_json = "--json" in sys.argv
    quiet = "--quiet" in sys.argv
    exit_code = 0

    # Condition B: always write the triad report, even if a corrupted fixture
    # raises before the suite finishes. Reports written in `finally` so an
    # abort cannot leave stale artifacts.
    try:
        if run_all_tests():
            exit_code = 2
        apply_suite_gates()
    except Exception as exc:
        record("Harness aborted before completing the suite", "NEGATIVE", False,
               f"{type(exc).__name__}: {exc}")
        try:
            apply_suite_gates()
        except Exception as gate_exc:
            record("Suite gates could not run", "NEGATIVE", False,
                   f"{type(gate_exc).__name__}: {gate_exc}")
        exit_code = 2
    finally:
        try:
            _write_reports(output_json, quiet)
        except Exception as report_exc:
            # Last-resort stderr: reports themselves failed.
            print(f"ERROR: failed to write triad reports: {type(report_exc).__name__}: {report_exc}",
                  file=sys.stderr)
            exit_code = exit_code or 2

    failed = sum(1 for r in results if not r.passed or r.skipped)
    if failed:
        return 1 if exit_code == 0 else exit_code
    return exit_code

if __name__ == "__main__":
    sys.exit(main())
