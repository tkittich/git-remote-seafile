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


if __name__ == "__main__":
    unittest.main()
