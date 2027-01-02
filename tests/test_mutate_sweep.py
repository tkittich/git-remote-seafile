"""Tests for tools/mutate_sweep.py diff parsing and changed-line filtering."""

from __future__ import annotations

import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import mutate_sweep  # noqa: E402


class ChangedLinesDiffTests(unittest.TestCase):
    def test_parses_single_multi_deletion_and_multiple_files(self):
        diff = "\n".join([
            "diff --git a/git_remote_seafile/a.py b/git_remote_seafile/a.py",
            "--- a/git_remote_seafile/a.py",
            "+++ b/git_remote_seafile/a.py",
            "@@ -10 +10 @@",
            "@@ -20,2 +20,3 @@",
            "@@ -30,2 +30,0 @@",
            "diff --git a/README.md b/README.md",
            "--- a/README.md",
            "+++ b/README.md",
            "@@ -1 +1 @@",
            "diff --git a/git_remote_seafile/b.py b/git_remote_seafile/b.py",
            "--- a/git_remote_seafile/b.py",
            "+++ b/git_remote_seafile/b.py",
            "@@ -5 +7,2 @@",
        ])
        got = mutate_sweep.changed_lines_from_diff(diff)
        self.assertEqual(got, {
            "git_remote_seafile/a.py": {10, 20, 21, 22},
            "git_remote_seafile/b.py": {7, 8},
        })

    def test_mutants_filter_to_changed_lines(self):
        src = "def f(x):\n    if x == 1:\n        return True\n    return False\n"
        all_mutants = mutate_sweep.mutants(src)
        filtered = [m for m in all_mutants if m[0] in {3}]
        self.assertTrue(filtered)
        self.assertTrue(all(m[0] == 3 for m in filtered))

    def test_noop_mutation_survives_with_staged_root_files(self):
        import queue
        import tempfile
        part = "git_remote_seafile/units.py"
        text = (ROOT / part).read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as tmp:
            copy = pathlib.Path(tmp)
            mutate_sweep._stage_copy(copy)
            mutate_sweep._check_baseline(copy, ["tests.test_version_consistency"], 30)
            pool: queue.Queue[pathlib.Path] = queue.Queue()
            pool.put(copy)
            _line, _what, _shown, outcome = mutate_sweep._run_one(
                (0, (1, "no change", 0, 0, "")), part, text, ["tests.test_version_consistency"], pool, 30
            )
            self.assertEqual(outcome, "SURVIVED")

    def test_broken_baseline_raises_instead_of_counting_as_kill(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            copy = pathlib.Path(tmp)
            mutate_sweep._stage_copy(copy)
            with self.assertRaisesRegex(RuntimeError, "baseline failed"):
                mutate_sweep._check_baseline(copy, ["tests.no_such_test_module"], 30)


if __name__ == "__main__":
    unittest.main()
