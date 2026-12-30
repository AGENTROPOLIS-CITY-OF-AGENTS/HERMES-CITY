"""Offline regressions for PR #96 review of 2026-12-06 (stdlib only)."""
import contextlib
import io
import json
import os
import pathlib
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

import run_triad_tests as runner


class ReviewRegressions(unittest.TestCase):
    @contextlib.contextmanager
    def layout(self):
        with tempfile.TemporaryDirectory(prefix="triad-review96-") as tmp:
            project = pathlib.Path(tmp) / "project"
            directory = project / "tests" / "operational-triad"
            directory.mkdir(parents=True)
            with mock.patch.multiple(runner, PROJECT_ROOT=project, SCRIPT_DIR=directory):
                yield pathlib.Path(tmp), directory

    def test_binary_reads_preserve_crlf_and_ctrl_z(self):
        with self.layout() as (_, directory):
            path = directory / "bytes.bin"
            raw = b"first\r\nsecond\x1a\r\nlast\n"
            path.write_bytes(raw)
            self.assertEqual(runner.read_regular_file_bytes(path), raw)

    def test_reader_passes_o_binary_when_available(self):
        with self.layout() as (_, directory):
            path = directory / "bytes.bin"
            path.write_bytes(b"a\r\nb\x1a")
            real_open = os.open
            native = getattr(os, "O_BINARY", 0)
            binary = native or (1 << 29)
            flags_seen = []

            def spy_open(p, flags, *args, **kwargs):
                flags_seen.append(flags)
                return real_open(p, flags if native else flags & ~binary, *args, **kwargs)

            with mock.patch.object(os, "O_BINARY", binary, create=True):
                with mock.patch.object(os, "open", side_effect=spy_open):
                    self.assertEqual(runner.read_regular_file_bytes(path), path.read_bytes())
            self.assertTrue(flags_seen and flags_seen[0] & binary)

    def test_report_symlinks_and_dangling_links_refused_before_either_write(self):
        for name in ("test_report.json", "test_report.txt"):
            for dangling in (False, True):
                with self.subTest(name=name, dangling=dangling), self.layout() as (tmp, directory):
                    target = tmp / "preservation-fixture"
                    if not dangling:
                        target.write_bytes(b"pinned\r\nbytes")
                    dest = directory / name
                    dest.symlink_to(target)
                    sibling = directory / ("test_report.txt" if name.endswith("json") else "test_report.json")
                    sibling.write_bytes(b"previous report")
                    with self.assertRaises(OSError):
                        runner._write_reports(False, True)
                    writer = runner.write_json_report if name.endswith("json") else runner.write_ascii_report_file
                    with self.assertRaises(OSError):
                        writer()
                    self.assertTrue(dest.is_symlink())
                    self.assertEqual(sibling.read_bytes(), b"previous report")
                    if dangling:
                        self.assertFalse(target.exists())
                    else:
                        self.assertEqual(target.read_bytes(), b"pinned\r\nbytes")

    def test_report_reparse_file_and_directory_refused(self):
        with self.layout() as (_, directory):
            for dest in runner.report_output_paths():
                dest.write_bytes(b"unchanged")
                st = dest.lstat()
                original = runner._lstat
                with mock.patch.object(runner, "_lstat", side_effect=lambda p: (
                    SimpleNamespace(st_mode=st.st_mode, st_file_attributes=0x400,
                                    st_reparse_tag=0xA0000003)
                    if pathlib.Path(p) == dest else original(p))):
                    self.assertFalse(runner._runner_dir_safe_to_write(dest))
                    with self.assertRaises(OSError):
                        runner._write_reports(False, True)
                self.assertEqual(dest.read_bytes(), b"unchanged")
                dest.unlink()
                dest.mkdir()
                self.assertFalse(runner._runner_dir_safe_to_write(dest))
                dest.rmdir()

    def test_unsafe_ancestors_and_outside_destinations_refused(self):
        with self.layout() as (tmp, directory):
            outside = tmp / "outside"
            outside.mkdir()
            (directory / "link").symlink_to(outside, target_is_directory=True)
            self.assertFalse(runner._runner_dir_safe_to_write(directory / "link" / "report"))
            self.assertFalse(runner._runner_dir_safe_to_write(outside / "report"))
            self.assertFalse(runner._runner_dir_safe_to_write(directory / ".." / "report"))
            original = runner._lstat
            with mock.patch.object(runner, "_lstat", side_effect=lambda p: (
                SimpleNamespace(st_mode=directory.lstat().st_mode, st_file_attributes=0x400,
                                st_reparse_tag=0xA0000003)
                if pathlib.Path(p) == directory else original(p))):
                with self.assertRaises(OSError):
                    runner._write_reports(False, True)
            self.assertFalse(any(p.exists() for p in runner.report_output_paths()))

    def test_safe_report_replaces_hardlink_without_touching_target(self):
        with self.layout() as (tmp, directory):
            target = tmp / "fixture"
            target.write_bytes(b"unchanged")
            dest = directory / "test_report.json"
            os.link(target, dest)
            runner.write_json_report()
            self.assertEqual(target.read_bytes(), b"unchanged")
            self.assertIn("verdict", json.loads(dest.read_text(encoding="utf-8")))
            self.assertFalse(list(directory.glob(".triad-report-*")))

    def test_spy_root_listing_control_and_lstat_exemption(self):
        with self.layout() as (tmp, directory):
            outside = tmp / "outside"
            outside.mkdir()
            (outside / "file").write_bytes(b"x")
            link = directory / "fixtures"
            link.symlink_to(outside, target_is_directory=True)
            with runner._ReadThroughSpy([link, outside], allowed_exact=[link]) as spy:
                runner._lstat(link)
                self.assertEqual(spy.hits, [])
                with os.scandir(link) as entries:
                    list(entries)
                list(os.walk(link))
                runner.read_regular_file_bytes(link / "file")
                runner._lstat(link / "file")
                runner._lstat(outside)
            self.assertIn(("scandir", str(link)), spy.hits)
            self.assertIn(("walk", str(link)), spy.hits)
            self.assertIn(("open", str(link / "file")), spy.hits)
            self.assertIn(("lstat", str(link / "file")), spy.hits)
            self.assertIn(("lstat", str(outside)), spy.hits)

    def test_actual_top_level_assignment_not_self_matching_string(self):
        src = pathlib.Path(runner.__file__).read_text(encoding="utf-8")
        self.assertTrue(runner._pin_unresolved_call_sites()[0])
        original = "SCRIPT_DIR = _absolute_unresolved(__file__).parent"
        for replacement in ("SCRIPT_DIR = _absolute_unresolved(__file__).resolve().parent",
                            "SCRIPT_DIR = pathlib.Path(__file__).resolve().parent",
                            "SCRIPT_DIR = pathlib.Path.cwd()"):
            with self.subTest(replacement=replacement):
                mutated = src.replace(original, replacement, 1) + "\n# " + original + "\n"
                self.assertNotEqual(src, mutated)
                with mock.patch.object(pathlib.Path, "read_text", return_value=mutated):
                    ok, detail = runner._pin_unresolved_call_sites()
                self.assertFalse(ok)
                self.assertIn("SCRIPT_DIR is not assigned", detail)
        formatted = src.replace(original, "SCRIPT_DIR = ( _absolute_unresolved(__file__).parent )", 1)
        with mock.patch.object(pathlib.Path, "read_text", return_value=formatted):
            self.assertTrue(runner._pin_unresolved_call_sites()[0])
        with mock.patch.object(pathlib.Path, "read_text", return_value=src + "\nSCRIPT_DIR = pathlib.Path.cwd()\n"):
            self.assertFalse(runner._pin_unresolved_call_sites()[0])

    def test_harness_error_continues_and_exits_two_with_fresh_reports(self):
        # Replace the unrelated suites with no-ops; exercise real dispatcher,
        # main, result recording and report writers. Ordinary assertion FAIL
        # must remain 1; suite exception must be 2; successful run remains 0.
        suite_names = [
            "test_positive_full_triad", "test_positive_existing_receipts_intact",
            "test_positive_nemotron_verdicts", "test_negative_missing_mandate",
            "test_negative_missing_contribution_mode", "test_negative_missing_authority_limits",
            "test_negative_missing_receipt_destination", "test_negative_unauthorized_tool",
            "test_negative_altered_output", "test_negative_missing_evidence",
            "test_negative_role_impersonation", "test_negative_preservation_detects_tampering",
            "test_negative_reparse_points_not_followed", "test_negative_no_write_through_symlinked_subdir",
            "test_negative_ancestor_chain_rejected", "test_negative_no_read_through_unsafe_ancestor",
            "test_negative_runner_ancestor_rejected", "test_negative_no_list_through_unsafe_ancestor_suites",
            "test_negative_reports_not_written_through_runner_symlink",
        ]
        for expected in (0, 1, 2):
            with self.subTest(expected=expected), self.layout() as (_, directory):
                def injected():
                    if expected == 2:
                        raise TypeError("synthetic harness exception")
                    runner.record("synthetic assertion", "NEGATIVE", expected == 0)

                def later():
                    runner.record("later suite ran", "POSITIVE", True)

                def gates():
                    runner.record("gates ran", "POSITIVE", True)

                replacements = dict.fromkeys(suite_names, lambda: None)
                replacements[suite_names[0]] = injected
                replacements[suite_names[-1]] = later
                replacements["apply_suite_gates"] = gates
                for p in runner.report_output_paths():
                    p.write_text("stale", encoding="utf-8")
                with mock.patch.multiple(runner, results=[], **replacements):
                    with mock.patch.object(runner.sys, "argv", ["runner", "--quiet"]):
                        with contextlib.redirect_stdout(io.StringIO()):
                            self.assertEqual(runner.main(), expected)
                jp, ap = runner.report_output_paths()
                report = json.loads(jp.read_text(encoding="utf-8"))
                names = [item["name"] for item in report["tests"]]
                self.assertIn("later suite ran", names)
                self.assertIn("gates ran", names)
                self.assertIn("later suite ran", ap.read_text(encoding="utf-8"))
                self.assertEqual(report["verdict"], "PASS" if expected == 0 else "FAIL")
                if expected == 2:
                    self.assertIn("Harness error in injected", names)


if __name__ == "__main__":
    unittest.main(verbosity=2)
