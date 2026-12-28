"""``sfblob``: a typed word means one file, and every reader finds what ``get`` finds (release review 1: W576, W579, W580, W581, W586)."""
from __future__ import annotations

import io
import os
import pathlib
import sys
import types
import unittest
import unittest.mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import e2e_harness  # noqa: E402
from _helpers import requires_non_ascii_names  # noqa: E402
from test_overlay_cli import ADDRESS, _Cli  # noqa: E402

from git_remote_seafile import git_util  # noqa: E402
from git_remote_seafile.blob import cli_read, names, overlay_cli, store as store_mod  # noqa: E402


class _Store(_Cli):
    def setUp(self):
        super().setUp()
        self.ok("init", ADDRESS)

    def stored(self, name: str, data: bytes) -> str:
        path = self.write(name, data)
        self.ok("put", name)
        path.unlink()
        return self.writer.read_store().view_entries()[name][0]

    def blob(self, sha: str) -> str:
        return f"{self.store.root}/blobs/{sha[:2]}/{sha}"

    def to_stdout(self, *argv: str) -> "tuple[int, bytes, str]":
        raw, err = io.BytesIO(), io.StringIO()
        out = io.TextIOWrapper(raw, encoding="utf-8")
        code = overlay_cli.run(list(argv), self.machine, out, err)
        out.flush()
        return code, raw.getvalue(), err.getvalue()


class EveryReader(_Store):
    def readers(self, name: str, sha: str) -> "dict[str, object]":
        there = self.elsewhere / f"copy-{name}"
        return {"cat": lambda: self.to_stdout("cat", name)[:2],
                "get -o -": lambda: self.to_stdout("get", name, "-o", "-")[:2],
                "cat by hash": lambda: self.to_stdout("cat", f"sha256:{sha}")[:2],
                "get by hash": lambda: (self.sf("get", f"sha256:{sha}", "-o", str(there))[0], there.read_bytes()),
                "get by short hash": lambda: (self.sf("get", f"sha256:{sha[:10]}", "-o", str(there) + "2")[0], pathlib.Path(str(there) + "2").read_bytes())}

    def test_brings_back_what_was_set_aside(self):
        for i, kind in enumerate(self.readers("", "")):          # an object of its own for each: one that was read may be in the cache
            with self.subTest(kind):
                data = b"precious %d" % i
                sha = self.stored(f"{i}.txt", data)
                read = self.readers(f"{i}.txt", sha)[kind]
                self.client.rename_entry_result(self.rid, self.blob(sha), f"{sha}.gc-aaaaaaaaaaaaaaaa00")
                self.assertEqual(read(), (0, data))
                self.assertIn(self.blob(sha), self.stub.files[self.rid])

    def test_does_not_call_a_file_absent_that_its_folder_lists(self):
        self.stored("a.txt", b"precious")
        sha = self.writer.read_store().view_entries()["a.txt"][0]
        real = e2e_harness._Handler.do_GET

        def answering(times: int):
            left = [times]

            def get(h):
                if "/file/" in h.path and sha in h.path and left[0]:
                    left[0] -= 1
                    return h._send(404, b"null")
                return real(h)
            return unittest.mock.patch.object(e2e_harness._Handler, "do_GET", get)
        with answering(1):
            self.assertEqual(self.to_stdout("cat", "a.txt")[:2], (0, b"precious"))
        with answering(1000):
            code, _out, err = self.to_stdout("cat", "a.txt")
        self.assertNotEqual(code, 0)
        self.assertNotIn("is not in the store", err)


class ATypedWord(_Store):
    def test_that_names_another_file_here_replaces_and_hides_nothing(self):
        self.write("notes.txt", b"home v1")
        self.ok("put", "notes.txt")
        self.write("notes.txt", b"home v2, not stored")
        self.write("work/notes.txt", b"work notes")
        self.cwd = str(self.home / "work")
        before = dict(self.stub.files[self.rid])
        for argv in (("get", "notes.txt", "--overwrite"), ("delete", "notes.txt", "--yes")):
            with self.subTest(argv):
                self.cwd = str(self.home / "work")
                code, out, err = self.sf(*argv)
                self.assertNotEqual(code, 0)
                self.assertIn(f"run the command in {self.home}, for notes.txt alone", (out + err).replace('"', ""))
                self.assertEqual((self.home / "notes.txt").read_bytes(), b"home v2, not stored")
                self.assertEqual(self.stub.files[self.rid], before)
        self.cwd = str(self.home)          # as advised
        self.ok("get", "notes.txt", "--overwrite")
        self.assertEqual((self.home / "notes.txt").read_bytes(), b"home v1")
        self.cwd = str(self.home / "work")
        (self.home / "work/notes.txt").unlink()          # nothing of that name here: the stored name can only mean one thing
        self.ok("delete", "notes.txt", "--yes")


    def test_that_is_the_stored_file_itself_under_another_case_or_as_a_link_is_not_another_file(self):
        self.write("Notes.txt", b"v1")
        self.ok("put", "Notes.txt")
        if (self.home / "nOTES.txt").exists():
            (self.home / "Notes.txt").rename(self.home / "notes.txt")
            self.ok("get", "Notes.txt", "--overwrite")
            self.ok("delete", "Notes.txt", "--yes")
        self.write("docs/a.txt", b"a")
        self.ok("put", "docs")
        (self.home / "docs").rename(self.elsewhere / "docs")
        try:
            (self.home / "docs").symlink_to(self.elsewhere / "docs", target_is_directory=True)
        except OSError:
            self.skipTest("this account may not make links")
        self.write("work/docs/b.txt", b"b")
        self.cwd = str(self.home / "work")
        code, out, err = self.sf("delete", "docs", "--yes")
        self.assertNotEqual(code, 0)
        self.assertIn("docs alone", out + err)
        self.cwd = str(self.home)          # as advised: the full path would follow the link, away from the stored name
        self.ok("delete", "docs", "--yes")

    def test_two_entries_are_one_only_in_one_folder_and_under_one_name(self):
        a, other = self.write("a/x", b"1"), self.write("b/x", b"1")
        self.assertTrue(cli_read._one_entry(str(a), str(a)))
        self.assertFalse(cli_read._one_entry(str(a), str(other)))
        self.assertFalse(cli_read._one_entry(str(a), str(a.with_name("y"))))


class NamesThatOnlyUnicodeFoldingMakesOne(_Store):
    @requires_non_ascii_names
    def test_are_two_files_in_a_put_and_a_get(self):
        both = ("Stra\u00dfe.txt", "strasse.txt")
        for n in both:
            self.write("d/" + n, n.encode())
        if len(os.listdir(self.home / "d")) != 2:
            self.skipTest("this volume makes them one")
        self.ok("put", "d")
        for p in list((self.home / "d").iterdir()):
            p.unlink()
        self.ok("get", "d")
        self.assertEqual({(self.home / "d" / n).read_bytes() for n in both}, {n.encode() for n in both})

    @requires_non_ascii_names
    def test_a_third_name_is_compared_with_every_one_before_it(self):
        """With only the last destination remembered, ``strasse`` was set against ``Stra\u00dfe`` and replaced the ``STRASSE`` written a moment before."""
        three = ("STRASSE.txt", "Stra\u00dfe.txt", "strasse.txt")
        self.write("d/x", b"x")
        for i, n in enumerate(three):          # from machines that keep case, one folder each
            self.write(f"m{i}/{n}", n.encode())
            self.ok("put", f"m{i}")
        entries = self.writer.read_store().view_entries()
        view = {f"d/{n}": entries[f"m{i}/{n}"] for i, n in enumerate(three)}
        with unittest.mock.patch.object(cli_read, "reading_at", return_value=(view, {})), unittest.mock.patch.object(cli_read, "_one_file", side_effect=lambda a, b, real=cli_read._one_file: str(a).lower() == str(b).lower() or real(a, b)):          # a Mac's volume makes all three one
            code, out, err = self.sf("get", "d", "--overwrite")
        self.assertNotEqual(code, 0)
        self.assertIn("would replace d/STRASSE.txt", out + err)
        self.assertEqual((self.home / "d/STRASSE.txt").read_bytes(), b"STRASSE.txt")

    @requires_non_ascii_names
    def test_are_one_to_a_get_where_the_volume_makes_them_one(self):
        self.write("d/Stra\u00dfe.txt", b"one")          # a folder each: a Mac's volume makes them one, and the test could not even write both
        self.write("e/strasse.txt", b"two")
        self.ok("put", "d", "e")
        entries = self.writer.read_store().view_entries()
        view = {"d/Stra\u00dfe.txt": entries["d/Stra\u00dfe.txt"], "d/strasse.txt": entries["e/strasse.txt"]}
        with unittest.mock.patch.object(cli_read, "reading_at", return_value=(view, {})), unittest.mock.patch.object(cli_read, "_one_file", return_value=True) as asked:
            code, out, err = self.sf("get", "d", "-o", str(self.elsewhere))
        self.assertTrue(asked.called)
        self.assertNotEqual(code, 0)
        self.assertIn("would replace", out + err)

    def test_a_home_folder_is_not_another_with_such_a_name(self):
        self.assertEqual(names.fold("STRA\u00dfE"), names.fold("stra\u00dfe"))
        self.assertNotEqual(names.fold("stra\u00dfe"), names.fold("strasse"))
        self.assertEqual(names.fold("\u0391\u03a3"), names.fold("\u03b1\u03c3"))          # a last capital sigma


class WhatIsALink(unittest.TestCase):
    def test_is_told_by_the_tag_and_not_by_the_attribute(self):
        import stat

        def entry(tag: int, attributes: int = 0x400, mode: int = stat.S_IFREG) -> types.SimpleNamespace:
            return types.SimpleNamespace(st_mode=mode, st_file_attributes=attributes, st_reparse_tag=tag)
        for tag in (0x80000013, 0x9000001A, 0x9000701A, 0x80000017):          # deduplicated, two cloud files, compressed
            self.assertFalse(git_util.leads_elsewhere(entry(tag)), hex(tag))
        for tag in (0xA0000003, 0xA000000C, 0xA000001D):          # junction, symlink, WSL symlink
            self.assertTrue(git_util.leads_elsewhere(entry(tag)), hex(tag))
        self.assertTrue(git_util.leads_elsewhere(types.SimpleNamespace(st_mode=stat.S_IFLNK)))
        self.assertFalse(git_util.leads_elsewhere(types.SimpleNamespace(st_mode=stat.S_IFREG)))
        for tag, skipped in ((0x80000023, True), (0x8000001B, True), (0x80000013, False)):
            with unittest.mock.patch.object(names.os, "lstat", return_value=entry(tag)):
                self.assertEqual(names.is_link_or_junction(pathlib.Path("x")), skipped, hex(tag))


class AStoppedGet(_Store):
    def test_never_leaves_a_file_without_its_time(self):
        when = 1_600_000_000
        path = self.write("a.txt", b"x")
        os.utime(path, (when, when))
        self.ok("put", "a.txt")
        path.unlink()
        real = store_mod.place_new

        def place(temp, target, **k):
            if target.name != "a.txt":
                return real(temp, target, **k)
            real(temp, target, **k)
            raise KeyboardInterrupt
        with unittest.mock.patch.object(store_mod, "place_new", place):
            try:
                self.sf("get", "a.txt")
            except KeyboardInterrupt:
                pass
        self.assertEqual(int(path.stat().st_mtime), when)

    def test_a_volume_that_refuses_a_time_or_a_mode_keeps_the_file_and_it_is_said(self):
        said: "list[str]" = []
        printer = types.SimpleNamespace(note=said.append)
        path = self.write("a.txt", b"x")
        with unittest.mock.patch.object(cli_read.os, "utime", side_effect=PermissionError("no")), unittest.mock.patch.object(pathlib.Path, "chmod", side_effect=PermissionError("no")):
            cli_read._finisher(printer, "a.txt", 1, True)(path)
        self.assertEqual(len(said), 2)
        self.assertIn("is not one this system can set", said[0])
        self.assertIn("it could not be made runnable here", said[1])


del _Store, _Cli

if __name__ == "__main__":
    unittest.main()
