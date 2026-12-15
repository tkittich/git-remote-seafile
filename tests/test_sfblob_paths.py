"""``sfblob put``/``get`` and paths the usual rules do not cover (round 1 E1, found again 2026-12-13): a folder that cannot be listed stops the put (skipping it would hide its files), paths past 260
characters on Windows, and the case rule of the volume a ``get`` writes to.  Run with ``unittest``, not pytest."""

from __future__ import annotations

import os
import pathlib
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_overlay_cli import ADDRESS, _Cli  # noqa: E402

from git_remote_seafile.blob import cli_common  # noqa: E402


class Paths(_Cli):
    def test_a_folder_that_cannot_be_listed_stops_the_put_and_nothing_is_stored(self):
        self.ok("init", ADDRESS)
        self.write("docs/a.txt", b"a")
        self.write("docs/locked/b.txt", b"b")
        real = os.scandir

        def refuse(path="."):
            if str(path).rstrip("\\/").endswith("locked"):
                raise PermissionError(13, "Permission denied", str(path))
            return real(path)

        with patch.object(os, "scandir", refuse):
            code, out, err = self.sf("put", "docs")
        self.assertNotEqual(code, 0)
        self.assertIn("cannot be listed", out + err)
        self.assertEqual(self.writer.read_store().view_entries(), {})

    @unittest.skipUnless(os.name == "nt", "the 260-character limit is Windows'")
    def test_a_path_past_260_characters_is_put_and_got_back(self):
        from git_remote_seafile.snapshot.payload_restore import extended_path
        self.ok("init", ADDRESS)
        deep = self.home / "deep"
        for _ in range(7):
            deep = deep / ("x" * 40)
        target = deep / "file.txt"
        os.makedirs(extended_path(deep), exist_ok=True)
        with open(extended_path(target), "wb") as fh:
            fh.write(b"deep down")
        self.assertGreater(len(str(target)), 260)
        self.ok("put", "deep")
        os.remove(extended_path(target))
        code, out, err = self.sf("get", "deep")
        self.assertEqual(code, 0, out + err)
        with open(extended_path(target), "rb") as fh:
            self.assertEqual(fh.read(), b"deep down")

    def test_the_case_rule_is_probed_on_the_folder_written_to_and_a_dry_run_writes_nothing(self):
        probed = cli_common._folds_case(self.machine, str(self.home / "new" / "folder"))
        self.assertIsInstance(probed, bool)
        self.assertEqual([p for p in self.home.iterdir() if p.name.startswith(".sfblob-case-")], [])
        if os.name == "nt":
            self.assertTrue(probed)
        self.assertEqual(cli_common._folds_case(self.machine), self.machine.flavor == "windows" or sys.platform == "darwin")

    @unittest.skipIf(os.name == "nt", "needs a volume that keeps two names apart by case")
    def test_two_names_that_differ_only_in_case_are_both_restored_where_the_volume_keeps_them_apart(self):
        self.ok("init", ADDRESS)
        self.write("docs/Doc.txt", b"one")
        self.write("docs/doc.txt", b"two")
        if len(list((self.home / "docs").iterdir())) != 2:
            self.skipTest("this volume folds case (macOS): the second name is the first file")
        self.ok("put", "docs")
        dest = self.elsewhere / "lower"
        code, out, err = self.sf("get", "docs", "-o", str(dest))
        self.assertEqual(code, 0, out + err)
        self.assertEqual(sorted(p.name for p in dest.rglob("*.txt")), ["Doc.txt", "doc.txt"])


class TheTwoToolsReadAnExcludeAlike(unittest.TestCase):
    """Round 3, C9: ``sfblob put --exclude`` and ``git seafile-snapshot --exclude`` follow one rule."""

    def test_case_dot_slash_prefix_and_leading_slash(self):
        from git_remote_seafile.blob import cli_put
        for patterns, rel, expected in (
            (["build"], "BUILD/x", True), (["build"], "a/build/x", True), (["./build"], "build/x", True), (["a/b"], "a/b/c", True), (["a/b"], "x/a/b", False),
            (["/build"], "build/x", True), (["/build"], "a/build/x", False), (["*.TMP"], "a/x.tmp", True), (["café"], "café/x", True), (["build"], "rebuild/x", False),
        ):
            self.assertEqual(cli_put._excluded(patterns, rel, "proj/" + rel, set()), expected, (patterns, rel))


class RetiredCopiesAreBroughtBackOnlyWithRoom(unittest.TestCase):
    """Round 1 M8: the retired copies are all on this disk before the first is uploaded, so the space is checked first."""

    def test_no_room_stops_before_anything_is_downloaded(self):
        from git_remote_seafile import scratch
        from git_remote_seafile.snapshot import common, payload_upload
        with patch.object(scratch, "scratch_shortfall", lambda needed: "not enough room"), self.assertRaises(common.SnapshotError) as caught:
            payload_upload._recover_retired(None, "r", None, "/x/payload", {"a" * 64: 10}, None)
        self.assertIn("cannot be brought back yet: not enough room", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
