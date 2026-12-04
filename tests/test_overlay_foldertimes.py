"""Folder times (round 41): recorded for folders read whole, restored by ``get`` last, only where it made or wrote."""
from __future__ import annotations

import os
import pathlib
import shutil
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_overlay_cli import ADDRESS, _Cli  # noqa: E402

T_PROJ, T_SUB, T_EMPTY = 1_500_000_000_000_000_000, 1_500_000_100_000_000_000, 1_500_000_200_000_000_000


def at(path: pathlib.Path, ns: int) -> None:
    os.utime(path, ns=(ns, ns))


class FolderTimes(_Cli):
    def setUp(self) -> None:
        super().setUp()
        self.ok("init", ADDRESS)
        self.write("proj/a.txt", b"alpha")
        self.write("proj/sub/b.txt", b"bravo")
        (self.home / "proj" / "empty").mkdir()
        self.stamp()
        self.ok("put", "proj")

    def stamp(self) -> None:
        proj = self.home / "proj"
        at(proj / "sub", T_SUB)
        at(proj / "empty", T_EMPTY)
        at(proj, T_PROJ)

    def ns(self, rel: str, base: "pathlib.Path | None" = None) -> int:
        return os.stat((base or self.home) / rel).st_mtime_ns

    def layers(self) -> int:
        return len(self.writer.read_store().layers)

    def test_a_restore_makes_the_empty_folder_and_sets_every_folder_time(self):
        shutil.rmtree(self.home / "proj")
        self.ok("get", "proj")
        self.assertEqual((self.ns("proj"), self.ns("proj/sub"), self.ns("proj/empty")), (T_PROJ, T_SUB, T_EMPTY))

    def test_a_get_that_writes_nothing_sets_no_time(self):
        with mock.patch("os.utime") as utime:
            self.ok("get", "proj")
        utime.assert_not_called()

    def test_only_the_folder_written_into_is_set(self):
        (self.home / "proj" / "sub" / "b.txt").unlink()
        at(self.home / "proj", 1_600_000_000_000_000_000)
        self.ok("get", "proj")
        self.assertEqual(self.ns("proj/sub"), T_SUB)
        self.assertEqual(self.ns("proj"), 1_600_000_000_000_000_000)

    def test_the_destination_of_a_contents_get_keeps_its_time(self):
        out = self.elsewhere / "out"
        out.mkdir()
        self.ok("get", "proj/", "-o", str(out))
        self.assertEqual((self.ns("sub", out), self.ns("empty", out)), (T_SUB, T_EMPTY))
        self.assertNotEqual(self.ns(".", out), T_PROJ)

    def test_a_folder_time_alone_is_a_change_and_only_once(self):
        before = self.layers()
        self.ok("put", "proj")
        self.assertEqual(self.layers(), before)
        at(self.home / "proj" / "sub", T_SUB + 10**9)
        self.ok("put", "proj")
        self.assertEqual(self.layers(), before + 1)
        self.assertIn("already there", self.ok("put", "proj"))

    def test_a_file_put_alone_keeps_the_folder_times(self):
        self.write("proj/sub/c.txt", b"charlie")
        self.ok("put", "proj/sub/c.txt")
        folders = self.writer.read_store().reading()[1]
        self.assertEqual((folders["proj"], folders["proj/sub"]), (T_PROJ, T_SUB))

    def test_a_deleted_folder_is_not_made_and_an_undo_brings_it_back_with_its_time(self):
        self.ok("delete", "proj/sub", "--yes")
        self.assertNotIn("proj/sub", self.writer.read_store().reading()[1])
        shutil.rmtree(self.home / "proj")
        self.ok("get", "proj")
        self.assertFalse((self.home / "proj" / "sub").exists())
        self.ok("undo")
        self.assertEqual(self.writer.read_store().reading()[1]["proj/sub"], T_SUB)

    def test_an_empty_folder_alone_can_be_put_once_and_got(self):
        (self.home / "bare").mkdir()
        at(self.home / "bare", T_EMPTY)
        self.ok("put", "bare")
        self.assertIn("already there", self.ok("put", "bare"))
        (self.home / "bare").rmdir()
        self.ok("get", "bare")
        self.assertEqual(self.ns("bare"), T_EMPTY)

    def test_a_folder_never_hides_a_file(self):
        st = self.writer.read_store()
        self.assertEqual(set(st.view_entries()), set(st.view()))
        self.assertEqual(set(st.view()), {"proj/a.txt", "proj/sub/b.txt"})

    def test_a_time_that_cannot_be_set_is_a_note(self):
        shutil.rmtree(self.home / "proj")
        real = os.utime

        def refuse(path, *a, **k):
            if os.path.isdir(path):
                raise PermissionError("held open")
            return real(path, *a, **k)

        with mock.patch("os.utime", refuse):
            code, out, err = self.sf("get", "proj")
        self.assertEqual(code, 0, err)
        self.assertIn("some folder times were not set", out + err)


if __name__ == "__main__":
    unittest.main()
