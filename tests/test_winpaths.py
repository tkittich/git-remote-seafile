"""Tests for typed path value objects in ``git_remote_seafile.winpaths``."""

from __future__ import annotations

import os
import pathlib
import unittest
from unittest.mock import patch

from git_remote_seafile import winpaths


class TypedPathTests(unittest.TestCase):
    def test_distinct_types_and_fspath(self) -> None:
        raw = pathlib.Path("some/file.txt")
        os_p = winpaths.OsPath(str(raw))
        ext_p = winpaths.ExtendedPath(str(raw))
        key = winpaths.fold_key("Café")
        rel = winpaths.repo_rel_path(r"\a\b/c/")
        self.assertEqual(os.fspath(os_p), str(raw))
        self.assertEqual(str(os_p), str(raw))
        self.assertEqual(os.fspath(ext_p), str(raw))
        self.assertEqual(str(ext_p), str(raw))
        self.assertNotEqual(os_p, ext_p)
        self.assertEqual(str(key), "café")
        self.assertEqual(str(rel), "a/b/c")

    def test_fold_key_nfc_nfd_and_sharp_s(self) -> None:
        nfd = "Cafe\u0301"
        nfc = "Caf\u00e9"
        self.assertEqual(winpaths.fold_key(nfd), winpaths.fold_key(nfc))
        self.assertNotEqual(winpaths.fold_key("straße"), winpaths.fold_key("strasse"))
        self.assertEqual(winpaths.fold_key("Σ"), winpaths.fold_key("σ"))

    def test_repo_rel_path_normalization(self) -> None:
        self.assertEqual(winpaths.repo_rel_path("/payload2/ab/name/"), winpaths.RepoRelPath("payload2/ab/name"))
        self.assertEqual(winpaths.repo_rel_path(r"a\b\c"), winpaths.RepoRelPath("a/b/c"))
        self.assertEqual(winpaths.repo_rel_path(""), winpaths.RepoRelPath(""))

    def test_to_extended_and_extended_path(self) -> None:
        with patch.object(winpaths.os, "name", "posix"):
            self.assertEqual(winpaths.to_extended("/tmp/a"), winpaths.ExtendedPath("/tmp/a"))
            self.assertEqual(winpaths.extended_path(pathlib.Path("/tmp/a")), pathlib.Path("/tmp/a"))
        if os.name == "nt":
            bs = "\\"
            abs_win = f"C:{bs}dir{bs}file.txt"
            self.assertEqual(winpaths.to_extended(abs_win), winpaths.ExtendedPath(f"{bs}{bs}?{bs}{abs_win}"))
            self.assertEqual(winpaths.to_extended("C:/dir/file.txt"), winpaths.ExtendedPath(f"{bs}{bs}?{bs}{abs_win}"))
            self.assertEqual(winpaths.to_extended(f"{bs}{bs}?{bs}{abs_win}"), winpaths.ExtendedPath(f"{bs}{bs}?{bs}{abs_win}"))
            self.assertEqual(winpaths.to_extended(f"{bs}{bs}server{bs}share{bs}f"), winpaths.ExtendedPath(f"{bs}{bs}?{bs}UNC{bs}server{bs}share{bs}f"))
            self.assertEqual(winpaths.to_extended(f"rel{bs}file"), winpaths.ExtendedPath(f"rel{bs}file"))
            self.assertEqual(winpaths.to_extended(f"{bs}root_rel"), winpaths.ExtendedPath(f"{bs}root_rel"))


if __name__ == "__main__":
    unittest.main()
