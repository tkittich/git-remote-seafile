"""A11 remainder (round 27 backlog): names in NFD, as a macOS tree walks them, are stored in NFC and every command finds them by either spelling.  Run with ``unittest``."""

from __future__ import annotations

import pathlib
import sys
import unicodedata
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from _helpers import requires_non_ascii_names  # noqa: E402
from test_overlay_cli import ADDRESS, _Cli  # noqa: E402

NFC = unicodedata.normalize("NFC", "café.txt")
NFD = unicodedata.normalize("NFD", "café.txt")


@requires_non_ascii_names
class TheNfdName(_Cli):
    def setUp(self) -> None:
        super().setUp()
        self.assertNotEqual(NFC, NFD)
        try:
            self.write(NFD, b"coffee")
            if (self.home / NFC).exists() and not (self.home / NFD).exists():
                self.skipTest("this file system normalises names itself")
        except OSError:
            self.skipTest("this file system cannot hold an NFD name")

    def test_an_nfd_file_is_stored_in_nfc_and_a_second_put_is_already_there(self):
        self.ok("init", ADDRESS)
        self.ok("put", NFD)
        self.assertIn(NFC, self.writer.read_store().view())
        self.assertNotIn(NFD, self.writer.read_store().view())
        self.assertIn("already there", self.ok("put", NFD))

    def test_exclude_and_ls_and_delete_take_either_spelling(self):
        self.ok("init", ADDRESS)
        self.write("keep.txt", b"k")
        self.ok("put", ".", "--exclude", NFC)                           # an NFC pattern leaves out the NFD file
        self.assertNotIn(NFC, self.writer.read_store().view())
        self.ok("put", NFD)
        self.assertIn(NFC, self.ok("ls"))
        self.assertIn(NFC, self.ok("ls", NFD))
        self.ok("delete", NFD, "--yes")
        self.assertNotIn(NFC, self.writer.read_store().view())


@unittest.skipUnless(sys.platform == "win32", "the 260-character limit is Windows'")
class TheLongPath(_Cli):
    def test_get_writes_a_file_whose_path_is_over_260_characters(self):
        from git_remote_seafile.blob import overlay_put as op
        self.ok("init", ADDRESS)
        parts = ["d" * 80, "e" * 80, "f" * 80, "g" * 40]
        rel = "/".join(parts) + "/file.txt"
        src = self.work / "src.txt"
        src.write_bytes(b"deep")
        self.writer.put([op.FileSpec(rel, src, 1)])
        dest = self.home / "restore"
        code, out, err = self.sf("get", parts[0], "-o", str(dest) + "/")          # a folder: its files keep their paths under the destination
        self.assertEqual(code, 0, out + err)
        target = "\\\\?\\" + str(dest).replace("/", "\\") + "\\" + "\\".join(parts) + "\\file.txt"
        self.assertGreater(len(target) - 4, 260)
        with open(target, "rb") as fh:                                          # the extended-length form reads what a plain path cannot
            self.assertEqual(fh.read(), b"deep")


if __name__ == "__main__":
    unittest.main()
