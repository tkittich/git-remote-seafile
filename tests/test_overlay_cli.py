"""The first slice of the overlay commands (git_remote_seafile/blob/overlay_cli.py): ``init``, ``root``, ``put``, ``get``, ``ls`` run through ``run()`` on the stub, over temporary
home and config folders.  The point of the slice: ``put X`` then ``get X`` gives the file back (draft 12 section 3, BLOB_NAMES.md).  Run with ``unittest``, not pytest."""

from __future__ import annotations

import io
import json
import os
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_overlay_hk import _WithAStore  # noqa: E402

from git_remote_seafile.blob import names, overlay_cli  # noqa: E402

ADDRESS = "seafile://lib/store"


class _Cli(_WithAStore):
    def setUp(self) -> None:
        super().setUp()
        self.home = pathlib.Path(os.path.realpath(self.work / "home"))
        self.home.mkdir()
        self.cfg = self.work / "cfg"
        self.elsewhere = pathlib.Path(os.path.realpath(self.work / "elsewhere"))
        self.elsewhere.mkdir()
        self.cwd = str(self.home)
        self.machine = overlay_cli.Machine(home=str(self.home), config_dir=self.cfg, cwd=lambda: self.cwd, env={}, label="m1", open_store=lambda address: self.store,
                                           account=lambda store: "alice@example.com", now=self.now)

    def sf(self, *argv: str, machine: "overlay_cli.Machine | None" = None) -> "tuple[int, str, str]":
        out, err = io.StringIO(), io.StringIO()
        code = overlay_cli.run(list(argv), machine or self.machine, out, err)
        return code, out.getvalue(), err.getvalue()

    def ok(self, *argv: str) -> str:
        code, out, err = self.sf(*argv)
        self.assertEqual(code, 0, (argv, out, err))
        return out

    def write(self, rel: str, data: bytes = b"hello", base: "pathlib.Path | None" = None) -> pathlib.Path:
        path = (base or self.home) / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path


class TheStores(_Cli):
    def test_init_names_the_store_after_its_library_and_a_second_init_says_so(self):
        out = self.ok("init", ADDRESS)
        self.assertIn("store lib:", out)
        self.assertIn("is already set up", self.ok("init", ADDRESS))
        self.assertEqual(list(overlay_cli._load(self.machine)["stores"]), ["lib"])

    def test_init_without_an_address_refuses_with_the_command(self):
        code, out, err = self.sf("init")
        self.assertEqual(code, 1)
        self.assertIn("Error:", err)
        self.assertIn("Hint: sfblob init seafile://LIBRARY/FOLDER", err)

    def test_a_command_before_init_names_the_command_that_works(self):
        code, _out, err = self.sf("ls")
        self.assertEqual(code, 1)
        self.assertIn("sfblob init", err)

    def test_two_stores_and_no_choice_lists_them(self):
        self.ok("init", ADDRESS)
        self.ok("init", "seafile://other/store")
        code, _out, err = self.sf("ls")
        self.assertEqual(code, 1)
        self.assertIn("--store lib", err)
        self.assertIn("--store other", err)

    def test_a_refusal_in_json_is_one_document(self):
        code, out, _err = self.sf("ls", "--json")
        self.assertEqual(code, 1)
        doc = json.loads(out)
        self.assertEqual((doc["schema"], doc["ok"], doc["code"]), (1, False, "no-store"))
        self.assertTrue(doc["hint"])


class ThePutAndGet(_Cli):
    def setUp(self) -> None:
        super().setUp()
        self.ok("init", ADDRESS)

    def test_put_then_get_gives_the_file_back_to_the_same_place(self):                  # requirement 1
        f = self.write("docs/a.txt", b"alpha bytes")
        os.utime(f, ns=(1_700_000_000 * 10**9, 1_700_000_000 * 10**9))
        out = self.ok("put", "docs/a.txt")
        self.assertIn("layer ", out)
        f.unlink()
        out = self.ok("get", "docs/a.txt")
        self.assertIn("restoring docs/a.txt", out)
        self.assertNotIn("used as a", out, "a typed path needs no comment")
        self.assertEqual(f.read_bytes(), b"alpha bytes")
        self.assertEqual(f.stat().st_mtime_ns // 10**9, 1_700_000_000)
        self.assertIn("proved 1 file, 11 bytes", out)

    def test_a_stored_name_typed_from_another_folder_restores_into_home(self):
        f = self.write("docs/a.txt", b"x")
        self.ok("put", "docs/a.txt")
        f.unlink()
        self.cwd = str(self.elsewhere)
        out = self.ok("get", "docs/a.txt")
        self.assertIn("used as a stored name", out)
        self.assertEqual(f.read_bytes(), b"x")

    def test_a_file_that_is_already_there_is_skipped_and_a_different_one_is_not_overwritten(self):
        f = self.write("a.txt", b"one")
        self.ok("put", "a.txt")
        self.assertIn("1 already there", self.ok("get", "a.txt"))
        f.write_bytes(b"two")
        code, _out, err = self.sf("get", "a.txt")
        self.assertEqual(code, 4)
        self.assertIn("skipped, differs", err)
        self.assertEqual(f.read_bytes(), b"two")
        self.assertEqual(self.sf("get", "a.txt", "--overwrite")[0], 0)
        self.assertEqual(f.read_bytes(), b"one")

    def test_a_folder_goes_in_whole_and_comes_back_whole(self):
        for rel, data in (("photos/a.jpg", b"1"), ("photos/sub/b.jpg", b"22"), ("photos/c.txt", b"333")):
            self.write(rel, data)
        self.ok("put", "photos")
        for rel in ("photos/a.jpg", "photos/sub/b.jpg", "photos/c.txt"):
            (self.home / rel).unlink()
        self.ok("get", "photos")
        self.assertEqual((self.home / "photos/sub/b.jpg").read_bytes(), b"22")

    def test_the_second_put_of_a_folder_is_complete_for_it(self):
        self.write("d/a.txt", b"a")
        self.write("d/b.txt", b"b")
        self.ok("put", "d")
        (self.home / "d/b.txt").unlink()
        self.ok("put", "d")
        view = self.writer.read_store().view_entries()
        self.assertEqual(sorted(view), ["d/a.txt"], "a complete put hides what is no longer there")

    def test_a_missing_path_refuses_before_anything_is_uploaded(self):
        self.write("a.txt")
        before = set(self.stub.files.get(self.rid, {}))
        code, _out, err = self.sf("put", "a.txt", "nope.txt")
        self.assertEqual(code, 1)
        self.assertIn("nope.txt does not exist", err)
        self.assertEqual(set(self.stub.files.get(self.rid, {})), before)

    def test_a_symlink_is_refused_with_its_target(self):
        real = self.write("real.txt")
        link = self.home / "link.txt"
        try:
            os.symlink(real, link)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks need privileges here")
        code, _out, err = self.sf("put", "link.txt")
        self.assertEqual(code, 1)
        self.assertIn(f"Hint: sfblob put {real}", err)

    def test_a_symlink_inside_a_folder_is_skipped_and_named(self):
        self.write("d/real.txt", b"r")
        try:
            os.symlink(self.home / "d" / "real.txt", self.home / "d" / "link.txt")
        except (OSError, NotImplementedError):
            self.skipTest("symlinks need privileges here")
        code, _out, err = self.sf("put", "d")
        self.assertEqual(code, 0, err)
        self.assertIn("d/link.txt is a symlink and was skipped", err)
        self.assertEqual(sorted(self.writer.read_store().view_entries()), ["d/real.txt"])

    def test_an_object_housekeeping_quarantined_is_brought_back_by_get(self):
        f = self.write("a.txt", b"precious")
        self.ok("put", "a.txt")
        sha = next(iter(self.writer.read_store().view_entries().values()))[0]
        folder = f"{self.store.root}/blobs/{sha[:2]}"
        self.client.rename_entry_result(self.rid, f"{folder}/{sha}", f"{sha}.gc-aaaaaaaaaaaaaaaa")
        self.assertNotIn(f"{folder}/{sha}", self.stub.files[self.rid])
        f.unlink()
        code, out, err = self.sf("get", "a.txt")
        self.assertEqual(code, 0, err)
        self.assertIn("housekeeping had quarantined the object; it was brought back", err)
        self.assertEqual(f.read_bytes(), b"precious")

    def test_ls_lists_a_folder_and_searches_a_name(self):
        self.write("docs/a.txt", b"12345")
        self.write("docs/sub/b.txt", b"1")
        self.ok("put", "docs")
        self.assertEqual(self.ok("ls", "docs").split("\n")[:2], ["a.txt  5 bytes", "sub/"])
        out = self.ok("ls", "b.txt")
        self.assertIn("no path b.txt; names containing it:", out)
        self.assertIn("docs/sub/b.txt", out)

    def test_dry_run_changes_nothing(self):
        self.write("a.txt")
        before = set(self.stub.files.get(self.rid, {}))
        self.assertIn("would put 1 files", self.ok("put", "a.txt", "--dry-run"))
        self.assertEqual(set(self.stub.files.get(self.rid, {})), before)


class OutsideHome(_Cli):
    def setUp(self) -> None:
        super().setUp()
        self.ok("init", ADDRESS)

    def test_a_drive_outside_home_is_stored_as_abs_with_a_note_and_comes_back_by_its_path(self):     # S2
        f = self.write("work/x.bin", b"xbytes", base=self.elsewhere)
        code, out, err = self.sf("put", str(f))
        self.assertEqual(code, 0, err)
        self.assertIn("+abs/", out + err)
        self.assertIn("sfblob root NAME FOLDER", err)
        self.assertIn("so their names depend on this machine's layout", err)
        f.unlink()
        self.cwd = str(self.home)
        out = self.ok("get", str(f))
        self.assertEqual(f.read_bytes(), b"xbytes")

    def test_a_stored_abs_name_needs_dash_o_and_keeps_the_leaf(self):
        f = self.write("work/photos/a.jpg", b"jpg", base=self.elsewhere)
        self.ok("put", str(f.parent))
        stored = [n for n in self.writer.read_store().view_entries()]
        name = stored[0].rsplit("/", 1)[0]
        code, _out, err = self.sf("get", name)
        self.assertEqual(code, 1)
        self.assertIn("Hint: sfblob get " + name + " -o DIR", err)
        dest = self.work / "back"
        dest.mkdir()
        self.ok("get", name, "-o", str(dest))
        self.assertEqual((dest / "photos" / "a.jpg").read_bytes(), b"jpg", "the leaf is kept, never the chain above it")


class TheRoots(_Cli):
    def setUp(self) -> None:
        super().setUp()
        self.ok("init", ADDRESS)
        self.folder = self.elsewhere / "work"
        self.folder.mkdir()

    def test_a_root_gives_one_name_and_get_restores_into_its_folder(self):
        self.cwd = str(self.folder)
        self.assertIn("is now +work", self.ok("root", "work"))
        self.write("photos/a.jpg", b"jpg", base=self.folder)
        out = self.ok("put", "photos")
        self.assertIn("+work/photos", out)
        (self.folder / "photos" / "a.jpg").unlink()
        self.cwd = str(self.home)
        self.ok("get", "+work/photos")
        self.assertEqual((self.folder / "photos" / "a.jpg").read_bytes(), b"jpg")

    def test_a_machine_that_does_not_know_the_root_is_told_the_command(self):
        self.cwd = str(self.folder)
        self.ok("root", "work")
        self.write("x.txt", b"x", base=self.folder)
        self.ok("put", "x.txt")
        self.machine.config_dir = self.work / "other-machine"
        self.cwd = str(self.home)
        self.machine.config_dir.mkdir()
        (self.machine.config_dir / "overlay.json").write_text((self.cfg / "overlay.json").read_text())
        code, _out, err = self.sf("get", "+work/x.txt")
        self.assertEqual(code, 1)
        self.assertIn("sfblob root work FOLDER", err)
        self.assertIn("-o DIR", err)

    def test_a_nested_root_is_left_out_and_named(self):
        self.write("a.txt", b"a", base=self.folder)
        inner = self.folder / "inner"
        inner.mkdir()
        self.write("b.txt", b"b", base=inner)
        (inner / names.MARKER).write_text(names.marker_text("inner"), encoding="utf-8")
        self.cwd = str(self.folder)
        self.ok("root", "work")
        code, out, err = self.sf("put", ".")
        self.assertEqual(code, 0, err)
        self.assertIn("inner is its own root +inner: put it separately", err)
        self.assertEqual(sorted(self.writer.read_store().view_entries()), ["+work/.sfblob", "+work/a.txt"])

    def test_a_built_in_root_name_and_a_taken_one_are_refused_with_a_hint(self):
        self.cwd = str(self.folder)
        code, _out, err = self.sf("root", "abs")
        self.assertEqual(code, 1)
        self.assertIn("built-in", err)
        self.ok("root", "work")
        other = self.elsewhere / "other"
        other.mkdir()
        self.cwd = str(other)
        code, _out, err = self.sf("root", "work")
        self.assertEqual(code, 1)
        self.assertIn("already the root", err)


class TheSharedStore(_Cli):
    def test_a_shared_store_names_each_home_by_its_person_and_get_restores_your_own(self):
        out = self.ok("init", ADDRESS, "--shared")
        self.assertIn("+u/alice/", out)
        f = self.write("docs/a.txt", b"mine")
        self.ok("put", "docs/a.txt")
        self.assertEqual(sorted(self.writer.read_store().view_entries()), ["+u/alice/docs/a.txt"])
        f.unlink()
        self.ok("get", "docs/a.txt")
        self.assertEqual(f.read_bytes(), b"mine")

    def test_another_persons_name_never_lands_in_your_home(self):
        self.ok("init", ADDRESS, "--shared")
        self.write("docs/a.txt", b"alice")
        self.ok("put", "docs/a.txt")
        data = overlay_cli._load(self.machine)
        data["stores"]["lib"]["user"] = "bob"
        overlay_cli._save(self.machine, data)
        code, _out, err = self.sf("get", "+u/alice/docs/a.txt")
        self.assertEqual(code, 1)
        self.assertIn("-o DIR", err)


if __name__ == "__main__":
    unittest.main()
