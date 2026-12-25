"""``tools/gates.py`` is the one entry point for the pre-commit gates.

The list of gates living in a tool instead of in prose is the whole point of
the tool, so the cheap tests are the load-bearing ones: every gate AGENTS.md
documents must be named, every script the steps invoke must exist, and ``-k``
must reach the suite step only.  A gates list that silently stopped running
mypy would otherwise look exactly like a green run.
"""

from __future__ import annotations

import contextlib
import io
import pathlib
import sys
import unittest

_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "tools"))

import gates  # noqa: E402


class TestGateList(unittest.TestCase):
    def test_every_gate_is_listed(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(gates.main(["--list"]), 0)
        text = out.getvalue()
        for fragment in (
            "-m ruff check .",
            "-m mypy",
            "--platform linux --python-version 3.11",
            "verify_docs_guards.py",
            "tests.test_docs_consistency",
            "run_tests_parallel.py -j 0",
        ):
            self.assertIn(fragment, text, f"--list no longer names: {fragment}")

    def test_every_script_the_steps_name_exists(self):
        for label, command in gates.STEPS:
            for arg in command:
                path = pathlib.Path(arg)
                if arg.endswith(".py") and path.is_absolute():
                    self.assertTrue(
                        path.exists(), f"the '{label}' step names {arg}, which is not there"
                    )


class TestFilterReachesTheSuiteOnly(unittest.TestCase):
    def test_k_appends_to_the_last_step_alone(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            gates.main(["--list", "-k", "test_snapshot_payload"])
        lines = out.getvalue().splitlines()
        self.assertEqual(
            sum(" -k test_snapshot_payload" in line for line in lines), 1,
            "-k must reach exactly one step",
        )
        self.assertIn(" -k test_snapshot_payload", lines[-1], "-k must reach the suite step")


class TestTheChangedMap(unittest.TestCase):
    """``--changed``: a mistake in the map may cost time, never coverage."""

    def test_shared_and_unknown_code_runs_everything(self):
        for path in ("git_remote_seafile/client.py", "git_remote_seafile/git_util.py",
                     "tests/e2e_harness.py", "tests/_helpers.py", "pyproject.toml",
                     "somewhere/new.py", "git_remote_seafile/brand_new.py"):
            with self.subTest(path=path):
                self.assertIsNone(gates.suite_for_changes([path]))
        # One shared file among many still runs everything.
        self.assertIsNone(gates.suite_for_changes(["README.md", "git_remote_seafile/client.py"]))

    def test_a_tool_script_runs_only_the_tests_that_name_it(self):
        # A one-line fix to tools/model_log.py ran all 1,129 tests: an unmapped tool is not shared code.
        got = gates.suite_for_changes(["tools/model_log.py"])
        self.assertIsNotNone(got)
        self.assertLess(len(got), len(gates._ALWAYS) + 4, got)          # the always-set and the few tests that name it, not the suite
        self.assertNotIn("test_lfs", got)
        soak = gates.suite_for_changes(["tools/soak.py"])
        self.assertIn("test_soak", soak)
        self.assertNotIn("test_lfs", soak)

    def test_a_blob_module_the_snapshot_tool_uses_runs_the_restore_tests(self):
        """W325: restore places its files with ``blob/store.py``, and an edit there ran no restore test."""
        for path in ("git_remote_seafile/blob/store.py", "git_remote_seafile/blob/cache.py", "git_remote_seafile/blob/refs.py"):
            with self.subTest(path=path):
                self.assertIn("test_snapshot_payload", gates.suite_for_changes([path]))
        self.assertNotIn("test_snapshot_payload", gates.suite_for_changes(["git_remote_seafile/blob/overlay_gc.py"]))

    def test_documents_alone_run_the_tests_that_read_them(self):
        """Walk-through of 2026-12-25: a changed guide was not retried until a full gate."""
        self.assertEqual(gates.suite_for_changes(["README.md", "DESIGN.md", "notes.txt"]), ["test_guide_commands"])
        self.assertEqual(gates.suite_for_changes(["EDGE_CASES.md"]), ["test_edge_cases", "test_guide_commands"])
        self.assertEqual(gates.suite_for_changes(["notes.txt"]), [])

    def test_an_area_runs_its_modules_and_the_always_set(self):
        got = gates.suite_for_changes(["git_remote_seafile/lfs.py", "README.md"])
        self.assertIn("test_lfs", got)
        self.assertIn("test_e2e", got)
        self.assertIn("test_message_style", got)
        self.assertNotIn("test_snapshot_payload", got)
        snap = gates.suite_for_changes(["git_remote_seafile/snapshot/payload_gc_run.py"])
        self.assertIn("test_snapshot_payload", snap)
        self.assertNotIn("test_lfs", snap)
        self.assertEqual(gates.suite_for_changes(["tests/test_url.py"]),
                         sorted({"test_url", *[m for m in gates._ALWAYS]}))

    def test_a_test_module_that_reaches_the_package_through_another_one_runs(self):
        # AA16: a package module selected neither test_e2e_conflict_copies nor
        # test_e2e_listing_faults, which import test_e2e and name no package module.
        got = gates.suite_for_changes(["git_remote_seafile/push2.py"])
        self.assertIn("test_e2e_conflict_copies", got)
        self.assertIn("test_e2e_listing_faults", got)

    def test_a_changed_test_module_selects_the_modules_that_import_it(self):
        # fable-G0.6: a base class in test_e2e.py is run by four other modules.
        got = gates.suite_for_changes(["tests/test_e2e.py"])
        self.assertIn("test_e2e_listing_faults", got)
        self.assertIn("test_e2e_conflict_copies", got)

    def test_every_module_the_map_names_exists(self):
        names = set(gates._ALWAYS) | set(gates._SNAPSHOT_TESTS)
        names |= {m for mods in gates._TOOL_TESTS.values() for m in mods}
        root = gates._ROOT / "tests"
        self.assertEqual({n for n in names if not (root / f"{n}.py").exists()}, set())
        for stem in gates._SHARED_STEMS:
            self.assertTrue((gates._ROOT / "git_remote_seafile" / f"{stem}.py").exists(), stem)

    def test_a_test_that_reads_the_snapshot_modules_by_path_runs_when_they_change(self):
        """Gemini G0.2 (review 9fe723f): ``test_client`` globs the snapshot package's folder by path;
        the import scan cannot see that."""
        import re

        reads = re.compile(r"/ \"snapshot\"|git_remote_seafile/snapshot/")
        covered = set(gates._SNAPSHOT_TESTS) | set(gates._ALWAYS)
        missed = [
            test.stem for test in sorted((gates._ROOT / "tests").glob("test_*.py"))
            if test.stem != "test_gates" and reads.search(test.read_text(encoding="utf-8"))
            and test.stem not in covered
        ]
        self.assertEqual(missed, [], "add these to _SNAPSHOT_TESTS")
        self.assertIn("test_client", gates.suite_for_changes(["git_remote_seafile/snapshot/payload_upload.py"]) or [])

    def test_a_helper_side_change_runs_the_snapshot_tests_that_drive_the_helper(self):
        """fable-G5.1 (review 134c8af): ``test_snapshot_tool`` and ``test_snapshot_payload`` push,
        clone and run the strict fetch through the helper process, which names no import."""
        for path in ("helper", "packs", "gc2", "diagnose"):
            with self.subTest(module=path):
                modules = gates.suite_for_changes([f"git_remote_seafile/{path}.py"]) or []
                self.assertIn("test_snapshot_payload", modules)
                self.assertIn("test_snapshot_tool", modules)

    def test_every_test_module_that_imports_a_changed_module_runs(self):
        # Review 06cc623: a hand-kept map sent a change to safety.py to no snapshot
        # test and a change to library_setup.py to no unit test at all.  Checked
        # here with the standard library's own parser, not the map's regexes: every
        # test module that imports a package module by any absolute form runs when
        # that module changes.
        import ast

        root = gates._ROOT
        for test in sorted((root / "tests").glob("test_*.py")):
            tree = ast.parse(test.read_text(encoding="utf-8"))
            imported: set[str] = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.module:
                    if node.module == "git_remote_seafile":
                        imported.update(alias.name for alias in node.names)
                    elif node.module.startswith("git_remote_seafile."):
                        imported.add(node.module.split(".")[1])
                elif isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name.startswith("git_remote_seafile."):
                            imported.add(alias.name.split(".")[1])
            for stem in sorted(imported):
                path = root / "git_remote_seafile" / f"{stem}.py"
                if not path.exists():
                    continue
                with self.subTest(test=test.stem, module=stem):
                    got = gates.suite_for_changes([f"git_remote_seafile/{stem}.py"])
                    if got is not None:
                        self.assertIn(test.stem, got)

    def test_a_module_the_snapshot_tool_imports_runs_the_snapshot_tests(self):
        got = gates.suite_for_changes(["git_remote_seafile/safety.py"])
        if got is not None:
            self.assertIn("test_snapshot_tool", got)
            self.assertIn("test_snapshot_payload", got)

    def test_a_module_shared_code_imports_is_shared(self):
        # client.py imports seafile_paths and sqlite_read: a change to either reaches
        # everything the client does.
        for stem in ("seafile_paths", "sqlite_read"):
            with self.subTest(stem=stem):
                self.assertIsNone(gates.suite_for_changes([f"git_remote_seafile/{stem}.py"]))

    def test_quick_narrows_the_suite_to_the_overlay_modules_and_keeps_every_lint_step(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(gates.main(["--list", "--quick"]), 0)
        text = out.getvalue()
        for label, _ in gates.STEPS[:-1]:
            self.assertIn(f"# {label}", text)
        suite = [ln for ln in text.splitlines() if "run_tests_parallel" in ln][0]
        for module in gates.QUICK_SUITE:
            self.assertIn(f"-k {module}", suite)

    def test_every_module_of_the_quick_set_is_a_test_file(self):
        """Round 27 (DeepSeek 7.1): ``test_names`` matched no target at all and the names module was never run before a commit."""
        tests = pathlib.Path(__file__).resolve().parent
        for module in gates.QUICK_SUITE:
            self.assertTrue(list(tests.glob(f"{module}*.py")), f"{module} matches no test file")

    def test_the_quick_set_holds_the_manifest_test(self):
        """The full run found a tool the manifest lacked; the quick run did not look."""
        self.assertIn("test_manifest_covers_tests", gates.QUICK_SUITE)

    def test_linux_is_the_whole_suite_alone(self):
        for extra in (["--quick"], ["-k", "test_url"], ["--changed"]):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
                gates.main(["--list", "--linux", *extra])
            self.assertEqual(raised.exception.code, 2)

    def test_linux_runs_the_committed_tip_in_a_clone_and_talks_to_no_server(self):
        script = gates._LINUX_SCRIPT
        self.assertIn("git -c safe.directory='*' clone", script)
        self.assertIn('checkout -q "$sha"', script)
        self.assertIn("SEAFILE_SERVER=http://127.0.0.1:9", script)
        self.assertIn("run_tests_parallel.py -j 12", script)
        self.assertIn("rm -rf", script)

    def test_quick_cannot_be_combined_with_k_or_changed(self):
        for extra in (["-k", "test_url"], ["--changed"]):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
                gates.main(["--list", "--quick", *extra])
            self.assertEqual(raised.exception.code, 2)

    def test_k_and_changed_together_are_refused(self):
        with contextlib.redirect_stderr(io.StringIO()) as err, \
                self.assertRaises(SystemExit) as raised:
            gates.main(["--list", "-k", "test_url", "--changed"])
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("cannot be combined", err.getvalue())


if __name__ == "__main__":
    unittest.main()
