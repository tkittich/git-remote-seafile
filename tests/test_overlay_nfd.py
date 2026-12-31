"""A11 remainder (round 27 backlog): names in NFD, as a macOS tree walks them, are stored in NFC and every command finds them by either spelling.  Run with ``unittest``."""

from __future__ import annotations

import os
import pathlib
import shlex
import sys
import unicodedata
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from _helpers import requires_non_ascii_names  # noqa: E402
from git_remote_seafile.blob.overlay_session import EXIT_REFUSED  # noqa: E402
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

    def test_a_name_that_ends_in_a_dot_or_a_blank_is_not_the_file_beside_it(self):
        """W786: Windows drops the last dot or blank, so the bytes of ``report`` were stored under ``report.`` as well, exit 0.  Real files: WSL and Linux leave such names."""
        self.ok("init", ADDRESS)
        self.write("d/report", b"the final report")
        self.write("d/x/f.txt", b"plain")
        long = "\\\\?\\" + str(self.home / "d")
        for name in ("report.", "report ", "x.", "x "):
            with self.subTest(name=name):
                odd = long + "\\" + name
                if name.startswith("x"):
                    os.mkdir(odd)
                    self.addCleanup(lambda odd=odd: os.path.isdir(odd) and os.rmdir(odd))
                else:
                    with open(odd, "wb") as fh:
                        fh.write(b"another text")
                    self.addCleanup(lambda odd=odd: os.path.lexists(odd) and os.remove(odd))
                self.assertIn(name, os.listdir(long))
                code, out, err = self.sf("put", "d")
                self.assertNotEqual(code, 0, out + err)
                self.assertIn("ends in a dot or a blank", out + err)
                hint = shlex.split(out + err)
                typed = "d/" + name.upper() if name[0] == "r" else "d/" + name + "/f.txt"          # as a shell fills it in from "d/*"
                code, out, err = self.sf("put", "d/report", typed)
                self.assertNotEqual(code, 0, out + err)
                self.assertIn("ends in a dot or a blank", out + err)
                self.assertEqual(self.writer.read_store().view(), {})
                pattern = next(h for h in hint if h.startswith("--exclude=")).rstrip(";")
                self.assertIn("would put 2 files", self.ok("put", "d", pattern, "--dry-run"))          # and nothing else is left out
                (os.rmdir if name.startswith("x") else os.remove)(odd)
        self.ok("put", "d")

    def _put_from_linux(self, **files: bytes) -> None:
        from git_remote_seafile.blob import overlay_put as op
        specs = []
        for i, (name, body) in enumerate(files.items()):
            src = self.work / f"linux{i}"
            src.write_bytes(body)
            specs.append(op.FileSpec(name, src, 1))
        self.writer.put(specs)

    def _odd(self, name: str, folder: bool = False) -> None:
        """An entry Windows itself cannot make: WSL and Linux do."""
        odd = "\\\\?\\" + str(self.home / "d") + "\\" + name
        if folder:
            os.mkdir(odd)
        else:
            with open(odd, "wb") as fh:
                fh.write(b"odd")
        self.addCleanup(lambda: os.path.lexists(odd) and (os.rmdir if folder else os.remove)(odd))

    def test_a_get_never_writes_into_the_entry_windows_opens_instead(self):
        """W792: ``get d/a.txt. --overwrite`` replaced ``d/a.txt``, and the next ``put`` stored the wrong bytes as ``d/a.txt``."""
        self.ok("init", ADDRESS)
        self._put_from_linux(**{"d/a.txt.": b"DOT", "d/b ": b"BLANK", "d/proj./only.txt": b"ONLY", "d/proj./x.txt": b"X", "d/new./f": b"F"})
        self.write("d/a.txt", b"mine")
        self.write("d/b", b"mine")
        self.write("d/proj/x.txt", b"mine")
        before = {p: p.read_bytes() for p in (self.home / "d").rglob("*") if p.is_file()}
        for typed in ("d/a.txt.", "d/b ", "d/proj.", "d/proj./only.txt", "d/proj./x.txt", "d/new.", "d/new./f", "d"):
            for more in ((), ("--overwrite",)):
                with self.subTest(typed=typed, more=more):
                    code, out, err = self.sf("get", typed, *more)
                    self.assertEqual(code, 4, out + err)
                    self.assertNotIn("--overwrite replaces", out + err)
                    self.assertEqual({p: p.read_bytes() for p in (self.home / "d").rglob("*") if p.is_file()}, before)
        self.ok("get", "d/a.txt.", "-o", "copy.txt")          # what the message advises
        self.assertEqual((self.home / "copy.txt").read_bytes(), b"DOT")
        self.ok("get", "d/proj./", "-o", "copy")
        self.assertEqual((self.home / "copy/only.txt").read_bytes(), b"ONLY")

    def test_a_get_never_writes_into_a_file_by_its_short_name(self):
        """W792: a file called ``longfi~1.txt`` on Linux replaced this machine's ``longfilename one.txt``, "proved 1 file"."""
        self.ok("init", ADDRESS)
        self._put_from_linux(**{"d/longfi~1.txt": b"SHORT", "d/LONGFO~1/new.txt": b"NEW", "d/other~1.txt": b"ALONE"})
        self.write("d/longfilename one.txt", b"mine")
        self.write("d/longfolder name/x.txt", b"mine")
        if not (self.home / "d/LONGFI~1.TXT").exists():
            self.skipTest("this volume makes no short names")
        for typed in ("d/longfi~1.txt", "d/LONGFO~1", "d/LONGFO~1/new.txt", "d"):
            for more in ((), ("--overwrite",)):
                with self.subTest(typed=typed, more=more):
                    code, out, err = self.sf("get", typed, *more)
                    self.assertEqual(code, 4, out + err)
                    self.assertEqual(sorted(os.listdir(self.home / "d/longfolder name")), ["x.txt"])
                    self.assertEqual((self.home / "d/longfilename one.txt").read_bytes(), b"mine")
        self.assertEqual((self.home / "d/other~1.txt").read_bytes(), b"ALONE")          # a name that merely looks short is a name
        self.ok("put", "d/LONGFI~1.TXT")          # typed for the long one, it still is the long one
        self.ok("get", "d/longfilename one.txt", "-o", "copy.txt")
        self.assertEqual((self.home / "copy.txt").read_bytes(), b"mine")

    def test_no_command_takes_the_entry_beside_the_one_typed(self):
        """W792, the siblings: ``root``, ``-o``, ``delete`` and ``get`` of a name that stands in the folder and that Windows cannot open."""
        self.ok("init", ADDRESS)
        self.write("d/a.txt", b"stored")
        self.write("d/work/x", b"x")
        self.ok("put", "d")
        self._odd("a.txt.")
        self._odd("work.", folder=True)
        view = self.writer.read_store().view()
        for argv in (("root", "wk", "d/work."), ("get", "d/a.txt", "-o", "d/work."), ("get", "d/a.txt", "-o", "d/a.txt.", "--overwrite"), ("get", "d/a.txt.", "--overwrite"),
                     ("delete", "d/a.txt.", "--yes"), ("get", "d/work.", "--overwrite")):
            with self.subTest(argv=argv):
                code, out, err = self.sf(*argv)
                self.assertNotIn(code, (0, 4), out + err)
        self.assertFalse((self.home / "d/work/.sfblob").exists())
        self.assertEqual(sorted(os.listdir(self.home / "d/work")), ["x"])
        self.assertEqual(self.writer.read_store().view(), view)
        self.write("o.txt", b"mine")
        self.assertNotEqual(self.sf("get", "d/a.txt", "-o", "o.txt.", "--overwrite")[0], 0)
        self.assertEqual((self.home / "o.txt").read_bytes(), b"mine")
        self.ok("delete", "d/a.txt", "--yes")          # the stored one: the record to bring back is that of the neighbour
        code, out, err = self.sf("undo", "d/a.txt.")
        self.assertNotEqual(code, 0, out + err)
        self.assertNotIn("d/a.txt", str(self.writer.read_store().view()))


class TheRootThatMoved(_Cli):
    def test_a_root_inside_is_not_overwritten_from_outside(self):
        """W793, its siblings: a folder below that is a root of its own now, and one under home that was made one later."""
        self.ok("init", ADDRESS)
        self.write("w/sub/s.txt", b"old")
        self.write("w/a.txt", b"old")
        self.write("docs/d.txt", b"old")
        self.ok("root", "work", "w")
        self.ok("put", "w", "docs")
        self.ok("root", "sub", "w/sub")
        self.ok("root", "docs", "docs")
        for name in ("w/sub/s.txt", "docs/d.txt", "w/a.txt"):
            self.write(name, b"never stored")
        for typed in ("+work/sub/s.txt", "+work", "w", "docs/d.txt", "."):
            with self.subTest(typed):
                code, out, err = self.sf("get", typed, "--overwrite")
                self.assertNotEqual(code, 0, out + err)
                for name in ("w/sub/s.txt", "docs/d.txt"):
                    self.assertEqual((self.home / name).read_bytes(), b"never stored")
        self.assertEqual((self.home / "w/a.txt").read_bytes(), b"old")          # the rest is given back
        self.ok("get", "+work/sub", "-o", "copy")
        self.ok("put", "w/sub")
        self.write("w/sub/s.txt", b"changed")
        self.ok("get", "w/sub/s.txt", "--overwrite")          # by its own name it is
        self.assertEqual((self.home / "w/sub/s.txt").read_bytes(), b"never stored")
        self.write("w/sub/s.txt", b"old")
        self.ok("get", "+work", "--overwrite")          # nothing differs: nothing to refuse

    def test_home_itself_may_have_become_a_root(self):
        """The check of W793: the marker stood in home, one folder above where the look ended."""
        self.ok("init", ADDRESS)
        self.write("docs/d.txt", b"old")
        self.ok("put", "docs")
        self.ok("root", "hh", ".")
        self.write("docs/d.txt", b"never stored")
        code, out, err = self.sf("get", "docs/d.txt", "--overwrite")
        self.assertNotEqual(code, 0, out + err)
        self.assertEqual((self.home / "docs/d.txt").read_bytes(), b"never stored")

    def test_a_folder_that_holds_home(self):
        """W805: ``put C:\\Users`` stores home's files as ``+abs/...``, and ``get C:\\Users --overwrite`` put them over the newer ones that home's own put had stored."""
        self.ok("init", ADDRESS)
        up = self.home.parent
        self.write("docs/a.txt", b"one")
        self.write("docs/b.txt", b"one")
        ours = ("--exclude", "cache", "--exclude", "cfg")          # what this very test runs on
        out = "".join(self.sf("put", str(up), *ours)[1:])
        self.assertIn("is your home folder", out)
        view = self.writer.read_store().view()
        self.assertEqual([name for name in view if not name.startswith("+abs/")], [])
        self.write("docs/a.txt", b"two")
        self.ok("put", "docs/a.txt")
        self.write("docs/a.txt", b"never stored")
        self.write("docs/b.txt", b"changed")
        code, out, err = self.sf("get", str(up), "--overwrite")
        self.assertNotEqual(code, 0, out + err)
        self.assertIn("is docs/a.txt now, so it is not replaced", out + err)
        self.assertEqual((self.home / "docs/a.txt").read_bytes(), b"never stored")
        self.assertEqual((self.home / "docs/b.txt").read_bytes(), b"one", "stored under one name only: --overwrite does what it says")
        self.write("docs/a.txt", b"three")
        os.utime(self.home / "docs/a.txt", (4_000_000_000, 4_000_000_000))
        self.ok("put", str(up), *ours)
        self.write("docs/a.txt", b"never stored")
        self.ok("get", str(up), "--overwrite")
        self.assertEqual((self.home / "docs/a.txt").read_bytes(), b"three", "the newer of the two")

    def test_a_marker_is_not_stored_when_it_is_typed(self):
        """W806: restored elsewhere it made that folder the root."""
        self.ok("init", ADDRESS)
        self.write("w/a.txt", b"work")
        self.ok("root", "work", "w")
        self.assertNotEqual(self.sf("put", "w/.sfblob")[0], 0)
        self.assertEqual(dict(self.writer.read_store().view()), {})
        self.ok("put", "w/a.txt", "w/.sfblob")
        self.ok("put", "w/a.txt", "w/.sfblob", "--exclude", ".sfblob")
        self.assertEqual(list(self.writer.read_store().view()), ["+work/a.txt"])
        if os.name != "nt":
            return
        os.replace(self.home / "w/.sfblob", self.home / "w/t")
        os.replace(self.home / "w/t", self.home / "w/.SFBLOB")          # W819: the walk compared it letter by letter, Windows does not
        self.write("w/b.txt", b"new")
        self.assertIn(".SFBLOB: left out", self.ok("put", "w"))
        self.assertEqual(sorted(self.writer.read_store().view()), ["+work/a.txt", "+work/b.txt"])

    def test_get_believes_the_marker_and_not_the_list(self):
        """W793: ``get +work --overwrite`` replaced a file of the folder that is ``+photos`` since, and of another folder put in the place of a renamed one."""
        self.ok("init", ADDRESS)
        self.write("w/a.txt", b"work")
        self.ok("root", "work", "w")
        self.ok("put", "w")
        self.write("w/a.txt", b"never stored")
        (self.home / "w/.sfblob").unlink()
        code, out, err = self.sf("get", "+work/a.txt", "--overwrite")          # no marker: it may be any folder
        self.assertEqual((code, (self.home / "w/a.txt").read_bytes()), (EXIT_REFUSED, b"never stored"), out + err)
        self.write("back/.keep", b"")
        self.ok("get", "+work/a.txt", "-o", "back")
        (self.home / "w/.sfblob").write_text("# sfblob root v1\nroot: photos\n", encoding="utf-8")
        for more in ((), ("--overwrite",)):
            code, out, err = self.sf("get", "+work/a.txt", *more)
            self.assertEqual((code, (self.home / "w/a.txt").read_bytes()), (EXIT_REFUSED, b"never stored"), out + err)
            self.assertIn("+photos now", out + err)
        self.write("w2/keep", b"")
        self.ok("root", "work", "w2")          # what the message advises
        self.ok("get", "+work/a.txt")
        self.assertEqual((self.home / "w2/a.txt").read_bytes(), b"work")

    def test_a_folder_has_one_name_in_the_list(self):
        self.ok("init", ADDRESS)
        self.write("w/a.txt", b"work")
        self.ok("root", "work", "w")
        (self.home / "w/.sfblob").unlink()
        self.ok("root", "work", "w")          # as the message says, for a folder that lost its marker
        self.assertTrue((self.home / "w/.sfblob").exists())
        (self.home / "w/.sfblob").unlink()
        self.ok("root", "photos", "w")
        self.assertEqual(list(self.machine.roots.load()), ["photos"])


if __name__ == "__main__":
    unittest.main()
