"""The first slice of the overlay commands (git_remote_seafile/blob/overlay_cli.py): ``init``, ``root``, ``put``, ``get``, ``ls`` run through ``run()`` on the stub, over temporary
home and config folders.  The point of the slice: ``put X`` then ``get X`` gives the file back (draft 12 section 3, BLOB_NAMES.md).  Run with ``unittest``, not pytest."""

from __future__ import annotations

import io
import json
import os
import pathlib
import re
import shlex
import shutil
import sys
import unittest
from unittest.mock import patch
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_overlay_hk import _WithAStore  # noqa: E402

from git_remote_seafile.blob import names, overlay_cli, store as store_mod  # noqa: E402
from git_remote_seafile.blob import cli_common, cli_put  # noqa: E402
from git_remote_seafile.blob import overlay_put, overlay_session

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
                                           now=self.now)
        real_listing = self.store._listing

        def as_the_servers(path, **k):                                 # a real server says who wrote every file; the stub does not, so these tests are written by the stub's own account
            listing = real_listing(path, **k)
            if listing is not None and "/layers/" in path:
                for e in listing.entries:
                    e.setdefault("modifier_email", "e2e@example.com")
            return listing

        self.store._listing = as_the_servers                           # type: ignore[method-assign]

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
        self.assertEqual(list(overlay_session.load_config(self.machine)["stores"]), ["lib"])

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

    def test_an_advised_command_repeats_the_store_that_was_typed(self):
        """With two stores a hint without ``--store`` answers "which store?".  Each advice here is run as it is printed."""
        self.ok("init", ADDRESS)
        self.ok("init", "seafile://other/store")
        empty = self.ok("ls", "--store", "other")
        advised = re.findall(r"sfblob (put [^\n]*PATH)", empty)
        self.assertEqual(advised, ["put --store other PATH"], empty)
        self.write("d/a.txt")
        self.ok("put", "d", "--store", "lib")
        code, _out, err = self.sf("--store", "lib", "get", "nope.txt")
        self.assertEqual(code, 1)
        hints = re.findall(r"^Hint: sfblob (ls --store lib nope.txt)", err, re.M)
        self.assertEqual(len(hints), 1, err)
        hint = hints[0]
        self.assertNotIn("which store", self.sf(*shlex.split(hint))[2])
        for said in re.findall(r"`(sfblob [^`]*)`", err):
            self.assertIn("--store lib", said, err)
        code, out, _err = self.sf("get", "nope.txt", "--store", "lib", "--json")
        self.assertIn("sfblob ls --store lib nope.txt", json.loads(out)["hint"])
        code, _out, err = self.sf("--store", "lib", "gc")          # a removed verb: told before the command line is read
        self.assertIn("`sfblob free --store lib`", err)
        self.assertIn("`sfblob delete --store lib`", err)

    def test_an_advice_gets_no_store_that_was_not_typed_or_is_not_one(self):
        self.ok("init", ADDRESS)
        self.assertNotIn("--store", self.sf("get", "nope.txt")[2])
        code, _out, err = self.sf("ls", "--store", "nope")
        self.assertEqual(code, 1)
        self.assertNotIn("--store nope status", err)
        self.write("say sfblob get x.txt")
        self.ok("put", "say sfblob get x.txt", "--store", "lib")
        self.assertIn("say sfblob get x.txt", self.ok("ls", "--store", "lib"), "a stored name is not an advice")

    def test_which_words_are_an_advice(self):
        from git_remote_seafile.blob.names import with_store
        for text, expected in (
                ("sfblob ls   (lists)", "sfblob ls --store s   (lists)"),
                ("run `sfblob free` again", "run `sfblob free --store s` again"),
                ("Run sfblob status", "Run sfblob status --store s"),
                ("A -o DIR   or   sfblob get x -o DIR", "A -o DIR   or   sfblob get --store s x -o DIR"),
                ("`sfblob ls p --store s` and `sfblob get p`", "`sfblob ls p --store s` and `sfblob get --store s p`"),
                ("`sfblob init --remove`; sfblob root work F", "`sfblob init --remove`; sfblob root work F"),
                ("the sfblob status page", "the sfblob status page"),
                ('`sfblob get "x --paths y" --at ID`', '`sfblob get --store s "x --paths y" --at ID`'),
                ('`sfblob get "it\'s; sfblob get b"`', '`sfblob get --store s "it\'s; sfblob get b"`'),
        ):
            self.assertEqual(with_store(text, "s"), expected)
            self.assertEqual(with_store(text, ""), text)
        self.assertEqual(with_store("sfblob ls", "my photos"), 'sfblob ls --store "my photos"')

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

    def test_a_copy_that_stops_part_way_says_so_and_not_that_the_file_was_there(self):
        """W777: the second try met the part that the first had left, and `already exists` took the place of the true message; the next `put` stored the part."""
        f = self.write("d/b", b"x" * 5000)
        self.ok("put", "d")
        f.unlink()

        def half(temp, target, *, atomic_only=False):
            if target.exists():
                return False
            target.write_bytes(temp.read_bytes()[:1000])
            raise OSError(28, f"copy failed (No space left on device). Check {target} for a partial copy")

        with patch.object(store_mod, "place_new", half):
            code, out, err = self.sf("get", "d")
        self.assertNotEqual(code, 0)
        self.assertIn("No space left on device", out + err)
        self.assertIn("for a partial copy", out + err)
        self.assertNotIn("already exists", out + err)

    def test_a_cached_copy_that_vanishes_before_it_is_read_is_fetched_again(self):
        """Check of W777: a fault of the copy was taken for one of the place it goes to, and was not tried again."""
        f = self.write("d/b", b"x" * 5000)
        self.ok("put", "d")
        f.unlink()
        real, lost = store_mod.Store.get, []

        def get(store, *args, **kwargs):
            source, cached = real(store, *args, **kwargs)
            if not lost:
                lost.append(source)
                return source.with_name("gone"), cached
            return source, cached

        with patch.object(store_mod.Store, "get", get):
            self.ok("get", "d")
        self.assertEqual(f.read_bytes(), b"x" * 5000)
        self.assertTrue(lost)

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

    def test_r07_get_does_not_delete_13_digit_sfblob_new_lookalike(self):
        import time
        from git_remote_seafile import git_util
        lookalike = self.write("docs/.sfblob-new-123456789abcd", b"keep-me")
        real = self.write("docs/real", b"real-bytes")
        self.ok("put", "docs")
        real.unlink()
        git_util._LOOKED_FOR.clear()
        with patch.object(git_util.time, "time", return_value=time.time() + 25 * 3600):
            self.ok("get", "docs/real")
        self.assertTrue(lookalike.is_file())
        self.assertEqual(lookalike.read_bytes(), b"keep-me")
        self.assertEqual(real.read_bytes(), b"real-bytes")

    def test_r08_overwrite_fails_and_preserves_original_on_fsync_eio(self):
        import errno
        f = self.write("a.txt", b"one")
        self.ok("put", "a.txt")
        f.write_bytes(b"two")
        real_fsync = store_mod.os.fsync

        def fail_eio(fd):
            raise OSError(errno.EIO, "input/output error")

        with patch.object(store_mod.os, "fsync", fail_eio):
            code, _out, err = self.sf("get", "a.txt", "--overwrite")
        self.assertNotEqual(code, 0)
        self.assertEqual(f.read_bytes(), b"two")
        _ = real_fsync

    def test_r12_get_refuses_intermediate_sfblob_marker_directory(self):
        from git_remote_seafile.blob import overlay_put
        src = self.write("seed/other.txt", b"seed")
        self.writer.put([overlay_put.FileSpec("group/.sfblob/other", src, 0)])
        code, _out, err = self.sf("get", "group/.sfblob/other")
        self.assertNotEqual(code, 0)
        self.assertIn(".sfblob", err)
        self.assertFalse((self.home / "group/.sfblob").exists())
        out_dir = self.home / "out-r12"
        code2, _out2, err2 = self.sf("get", "group", "-o", str(out_dir))
        self.assertNotEqual(code2, 0)
        self.assertIn(".sfblob", err2)
        self.assertFalse((out_dir / ".sfblob").exists())
        self.writer.put([overlay_put.FileSpec("seed/plain.txt", src, 0)], folders={"empty_group/.sfblob/sub": 0})
        code3, _out3, err3 = self.sf("get", "seed/plain.txt", "-o", str(out_dir / ".sfblob"))
        self.assertNotEqual(code3, 0)
        self.assertIn(".sfblob", err3)
        self.assertFalse((out_dir / ".sfblob").exists())
        code4, _out4, err4 = self.sf("get", "empty_group", "-o", str(out_dir))
        self.assertNotEqual(code4, 0)
        self.assertIn(".sfblob", err4)
        self.assertFalse((out_dir / ".sfblob").exists())

    def test_r13_failed_root_marker_write_leaves_registry_unchanged(self):
        from git_remote_seafile.blob import names as names_mod
        target = self.home / "newroot"
        target.mkdir()
        with patch.object(names_mod, "write_atomic", side_effect=PermissionError("denied")):
            code, _out, _err = self.sf("root", "newr", str(target))
        self.assertNotEqual(code, 0)
        self.assertNotIn("newr", self.machine.roots.load())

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
        self.assertIn(f"Hint: sfblob put {cli_common._quote(str(real))}", err)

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
        self.assertIn("the object had been set aside to be freed; it was brought back", err)
        self.assertEqual(f.read_bytes(), b"precious")

    def test_ls_lists_a_folder_and_searches_a_name(self):
        self.write("docs/a.txt", b"12345")
        self.write("docs/sub/b.txt", b"1")
        self.ok("put", "docs")
        first, second = self.ok("ls", "docs").split("\n")[:2]
        self.assertRegex(first, r"^a\.txt  5 bytes  \d{4}-\d\d-\d\dT\d\d:\d\d\S*$")
        self.assertEqual(second, "sub/")
        out = self.ok("ls", "b.txt")
        self.assertIn("no path b.txt; names containing it:", out)
        self.assertIn("docs/sub/b.txt", out)

    def test_dry_run_changes_nothing(self):
        self.write("a.txt")
        before = set(self.stub.files.get(self.rid, {}))
        self.assertIn("would put 1 file", self.ok("put", "a.txt", "--dry-run"))
        self.assertEqual(set(self.stub.files.get(self.rid, {})), before)


class NothingAskedForIsDropped(_Cli):
    """The silent-failure scan of 2026-12-14."""

    def test_exclude_also_covers_a_file_named_on_the_command_line(self):
        self.ok("init", ADDRESS)
        self.write("keep.txt", b"k")
        self.write("secret.env", b"s")
        out = self.ok("put", "keep.txt", "secret.env", "--exclude", "*.env")
        self.assertIn("keep.txt", out)
        self.assertNotIn("secret.env", self.ok("ls"))

    def test_an_exclude_that_matched_nothing_is_named(self):
        self.ok("init", ADDRESS)
        self.write("keep.txt", b"k")
        self.write("secret.env", b"s")
        code, out, err = self.sf("put", "keep.txt", "secret.env", "--exclude", "*.env", "--exclude", "secret.env", "--exclude", "privte")
        self.assertEqual(code, 0, (out, err))
        self.assertIn("Note: --exclude 'privte' matched nothing, so it left nothing out", out + err)
        self.assertEqual((out + err).count("matched nothing"), 1, "a pattern a second one also covers did something too")

    def test_the_json_document_holds_what_a_person_would_be_told(self):
        self.ok("init", ADDRESS)
        self.write("keep.txt", b"k")
        self.write("secret.env", b"s")
        doc = json.loads(self.ok("put", "keep.txt", "secret.env", "--exclude", "*.env", "--json"))
        self.assertTrue(any("left out by --exclude" in line for line in doc.get("messages", [])), doc)

    def test_what_a_put_collected_about_itself_is_said(self):
        self.ok("init", ADDRESS)
        self.write("keep.txt", b"k")
        real = overlay_put.OverlayWriter.put

        def put_and_remark(writer, *args, **kwargs):
            result = real(writer, *args, **kwargs)
            result.notes.append("could not check whether a delete made during the put hides it")
            return result

        with mock.patch.object(overlay_put.OverlayWriter, "put", put_and_remark):
            code, out, err = self.sf("put", "keep.txt")
        self.assertIn("could not check whether a delete", out + err)

    def test_every_verb_keys_the_record_cache_by_the_stores_own_id(self):
        """The marker starts as ``{}``: asked "is None", it was never read first, and ``put`` and ``status`` kept two memories."""
        asked = []
        store = mock.Mock(marker={}, repo_id="r", root="/s")
        store.client.server_url = "https://x"
        store.check_root.side_effect = lambda create: asked.append(create)
        machine = mock.Mock(cache_dir=self.home / "cache", open_caches=[])
        overlay_session._meta_cache(machine, store)
        self.assertEqual(asked, [False])
        for cache in machine.open_caches:
            cache.close()


class WhatCannotBeReadIsNotEmpty(_Cli):
    """Scan of 2026-12-14, blob G1 (W137): a failed or vanished read came out as "nothing there", with exit 0."""

    def setUp(self) -> None:
        super().setUp()
        self.ok("init", ADDRESS)
        self.write("keep.txt", b"k")
        self.ok("put", "keep.txt")

    def _as_a_new_run(self) -> None:
        """A real run has a new store object: the fixture keeps one, which has already seen the marker."""
        self.store._marker_checked, self.store.marker = False, {}

    def _gone(self, part: str):
        real = self.store.client.list_dir_listing

        def listing(repo_id, path="/", **k):
            return None if part in path.rstrip("/") + "/" else real(repo_id, path, **k)

        return mock.patch.object(self.store.client, "list_dir_listing", listing)

    def test_a_record_folder_that_was_listed_and_is_gone_stops_status_and_ls(self):
        shard = next(p for p in self.stub.files[self.store.repo_id] if "/layers/" in p).rpartition("/")[0]
        for argv in (("status", "--verify"), ("ls",)):
            with self._gone(shard + "/"):
                code, out, err = self.sf(*argv)
            self.assertNotEqual(code, 0, (argv, out, err))
            self.assertIn("was listed a moment ago and is gone", out + err)

    def test_a_record_folder_deleted_right_after_its_parent_was_listed_is_not_an_empty_one(self):
        """The parent does not list it any more when it is asked again, so only what was seen a moment ago speaks."""
        files, real = self.stub.files[self.store.repo_id], self.store.client.list_dir_listing
        shard = next(p for p in files if "/layers/" in p).rpartition("/")[0]

        def listing(repo_id, path="/", **k):
            found = real(repo_id, path, **k)
            if path.rstrip("/") == shard.rpartition("/")[0]:
                for name in [p for p in files if p.startswith(shard + "/")]:
                    del files[name]
            return found

        with mock.patch.object(self.store.client, "list_dir_listing", listing):
            code, out, err = self.sf("ls")
        self.assertNotEqual(code, 0, (out, err))
        self.assertIn("was listed a moment ago and is gone", out + err)

    def test_a_store_that_was_removed_is_not_an_empty_store(self):
        files = self.stub.files[self.store.repo_id]
        for path in [p for p in files if p.startswith(self.store.root + "/")]:
            del files[path]
        with self._gone(self.store.root + "/"):
            for argv in (("ls",), ("get", "keep.txt")):
                self._as_a_new_run()
                code, out, err = self.sf(*argv)
                self.assertNotEqual(code, 0, (argv, out, err))
                self.assertNotIn("is empty", out + err)

    def test_a_marker_that_cannot_be_read_is_not_to_be_removed(self):
        from git_remote_seafile.client import SeafileAPIError

        real = self.store.client.get_file_bytes

        def read(repo_id, path, **k):
            if path.endswith("/.seafile-store"):
                raise SeafileAPIError("HTTP 500")
            return real(repo_id, path, **k)

        self._as_a_new_run()
        with mock.patch.object(self.store.client, "get_file_bytes", read):
            code, out, err = self.sf("status")
        self.assertNotEqual(code, 0)
        self.assertIn("could not be read", out + err)
        self.assertNotIn("remove", out + err)

    def test_a_fan_out_folder_that_was_listed_and_is_gone_is_not_a_store_with_fewer_objects(self):
        from git_remote_seafile.blob import freshness

        real = self.store._list_or_none
        with mock.patch.object(self.store, "_list_or_none", lambda path, **k: None if "/blobs/" in path else real(path, **k)):
            with self.assertRaises(freshness.NotFresh) as caught:
                self.store.objects()
        self.assertIn("was listed a moment ago and is gone", str(caught.exception))

    def test_a_trash_that_does_not_answer_is_said(self):
        import io
        from contextlib import redirect_stderr

        from git_remote_seafile.blob import recover

        said = io.StringIO()
        with mock.patch.object(self.store.client, "_json_or_none", return_value=None), mock.patch.object(recover, "_trash_is_readable", return_value=True, create=True), redirect_stderr(said):
            self.assertFalse(recover.restore_from_trash(self.store, "a" * 64))
        self.assertIn("could not be searched", said.getvalue())

    def test_runs_that_cannot_be_listed_are_unknown_not_never(self):
        from git_remote_seafile.blob import runs as runs_mod
        from git_remote_seafile.blob.store import StoreError

        with mock.patch.object(runs_mod, "runs", side_effect=StoreError("no")):
            out = self.ok("status")
        self.assertIn("space last freed: unknown (the freeing runs cannot be listed)", out)


class WhatCannotTakeEffectIsRefused(_Cli):
    """Scan of 2026-12-14, blob G3 and G6 (W146): accepted, ignored, exit 0."""

    def setUp(self) -> None:
        super().setUp()
        self.ok("init", ADDRESS)
        self.write("keep.txt", b"k")
        self.ok("put", "keep.txt")

    def test_each_combination_in_the_table_is_refused_with_its_options_named(self):
        for argv, named in ((("undo", "keep.txt", "--at", "abc123"), "paths"), (("ls", "keep.txt", "--deleted", "--history"), "path, --history"),
                            (("get", "sha256:abcdef12", "-o", "x", "--overwrite"), "--overwrite"),
                            (("cat", "sha256:abcdef12", "--at", "1d"), "--at")):
            with self.subTest(argv=argv):
                code, out, err = self.sf(*argv)
                self.assertNotEqual(code, 0, (out, err))
                self.assertIn(named, out + err)
                self.assertNotIn("Traceback", out + err)

    def test_every_verb_in_the_table_exists_and_has_those_options(self):
        parser = overlay_cli._parser()
        verbs = next(a for a in parser._actions if a.dest == "verb").choices
        for verb, _when, options, words in overlay_cli.NOT_WITH:
            dests = {a.dest for a in verbs[verb]._actions}
            self.assertEqual(sorted(set(options) - dests), [], verb)
            self.assertIn("{}", words)

    def test_a_root_this_machine_does_not_have_is_not_forgotten(self):
        code, out, err = self.sf("root", "wrok", "--remove")
        self.assertNotEqual(code, 0, out)
        self.assertIn("this machine has no root named wrok", out + err)

    def test_init_with_another_name_for_a_store_already_set_up_is_refused(self):
        code, out, err = self.sf("init", ADDRESS, "--store", "other")
        self.assertNotEqual(code, 0, out)
        self.assertIn("already set up here as store lib, not other", out + err)

    def test_verify_of_a_store_with_records_it_cannot_read_is_not_a_clean_bill(self):
        from git_remote_seafile.blob import format_v1

        with mock.patch.object(format_v1, "decode", side_effect=format_v1.TooNew("newer")):
            code, out, err = self.sf("status", "--verify")
        self.assertNotEqual(code, 0, out)
        self.assertIn("were not checked", out + err)


class TheRevertGuardThatCannotWork(_Cli):
    """Scan of 2026-12-14, blob G4 2 and 3 (W150): the only memory behind "the library may have been reverted" was in a cache allowed to fail in silence."""

    WARNING = "cannot check whether the library was reverted"

    def setUp(self) -> None:
        super().setUp()
        self.machine.cache_dir = self.work / "meta"
        self.ok("init", ADDRESS)
        self.write("keep.txt", b"k")
        self.ok("put", "keep.txt")
        (self.database,) = (self.work / "meta").glob("*.sqlite")

    def test_a_healthy_cache_says_nothing(self):
        code, out, err = self.sf("status")
        self.assertNotIn(self.WARNING, out + err)

    def test_a_damaged_cache_says_its_memory_is_gone(self):
        self.database.write_bytes(b"not a database" * 100)
        for name in ("-wal", "-shm"):
            pathlib.Path(str(self.database) + name).unlink(missing_ok=True)
        self.write("more.txt", b"m")
        code, out, err = self.sf("put", "more.txt")
        self.assertEqual(code, 0, out + err)
        self.assertIn(self.WARNING + ": its cache was damaged and has been made again", out + err)

    def test_a_put_where_the_store_was_moved_away_makes_no_second_store(self):
        """W383 was tested on the writer only: the command keys its memory by the marker's id, and a folder with no marker looked new."""
        files = self.stub.files[self.rid]
        root = self.store.root
        for key in [k for k in files if k.startswith(root + "/")]:          # renamed in the web interface
            files["/elsewhere" + key] = files.pop(key)
        self.stub.listing_cache.clear()
        self.next_command()
        self.write("more.txt", b"m")
        for dry in (["--dry-run"], []):          # a dry run must not promise what the put then refuses
            self.next_command()
            code, out, err = self.sf("put", *dry, "more.txt")
            self.assertEqual(code, 1, out + err)
            self.assertIn("holds no store now", err)
            self.assertIn("this machine has seen a store here", err)          # it may only have listed it
        self.assertEqual([k for k in files if k.startswith(root + "/")], [])
        self.next_command()
        self.ok("init", "--remove", "--store", "lib")          # what the refusal advises
        self.ok("init", ADDRESS)
        self.next_command()
        self.ok("put", "more.txt")

    def test_a_dry_put_into_a_folder_that_is_not_there_yet_is_no_refusal(self):
        """No store was ever seen here: the put makes one, and the dry run says what it would put."""
        for key in [k for k in self.stub.files[self.rid] if k.startswith(self.store.root + "/")]:
            del self.stub.files[self.rid][key]
        self.stub.listing_cache.clear()
        for name in (self.work / "meta").glob("*"):
            name.unlink()
        self.next_command()
        self.write("more.txt", b"m")
        self.assertIn("would put 1 file", self.ok("put", "--dry-run", "more.txt"))
        self.next_command()
        self.ok("put", "more.txt")

    def next_command(self) -> None:
        """A real command opens the store anew: it knows no marker yet."""
        self.store._marker_checked, self.store.marker = False, {}

    def test_a_locked_cache_says_so_and_never_that_it_forgot(self):
        import sqlite3

        holder = sqlite3.connect(str(self.database), isolation_level=None, timeout=0)
        self.addCleanup(holder.close)
        holder.execute("PRAGMA locking_mode=EXCLUSIVE")
        holder.execute("BEGIN EXCLUSIVE")
        real = sqlite3.connect
        with mock.patch.object(sqlite3, "connect", lambda path, **kw: real(path, **{**kw, "timeout": 0.1})), \
                mock.patch("git_remote_seafile.blob.metacache.MetaCache._connect", side_effect=sqlite3.OperationalError("database is locked")):
            code, out, err = self.sf("status", "--accept-revert", "--yes")
        self.assertNotEqual(code, 0, out + err)
        self.assertIn("could not forget the layers it has seen", out + err)
        self.assertNotIn("forgot the layers", out + err)


class ARefusedDeleteIsNotNothingDue(_Cli):
    def test_free_says_so_and_exits_one(self):
        from git_remote_seafile.blob import overlay_hk
        self.ok("init", ADDRESS)
        report = overlay_hk.Report(run="r1", refused_deletes=1, notes=["a delete was refused and its files stay for the next run: HTTP 403"])
        with patch.object(overlay_hk.Housekeeper, "free", return_value=report):
            code, out, err = self.sf("free")
        self.assertEqual(code, 1, (out, err))
        self.assertIn("a delete was refused, so something that was to go is still there", out + err)


class TheWayToAHiddenFile(_Cli):
    """Walk-through 2026-12-25, find 5: the "this put hides" warnings named `ls --at 30d`, a time before the store existed, which finds nothing.  Every advised command is run as printed."""

    def setUp(self) -> None:
        super().setUp()
        self.ok("init", ADDRESS)

    def follow(self, said: str, lost: str) -> None:
        looks = re.findall(r"`sfblob (ls [^`]*)`", said)
        self.assertEqual(len(looks), 1, said)
        history = self.ok(*shlex.split(looks[0]))
        earlier = re.findall(r"^([0-9a-f]{12}) ", history, re.M)[-1]          # newest first: the last line is the put that held it
        gets = re.findall(r"`sfblob (get [^`]*)`", said)
        self.assertEqual(len(gets), 1, said)
        self.ok(*[{"ID": earlier, "DIR/": str(self.elsewhere / "back") + "/"}.get(word, word) for word in shlex.split(gets[0])])
        self.assertTrue(list((self.elsewhere / "back").rglob(lost)), "the advised commands did not bring the file back")

    def test_the_advice_of_a_put_that_hides_most_of_a_folder_brings_the_files_back(self):
        for name in ("a.txt", "b.txt", "c.txt"):
            self.write(f"my c/{name}", name.encode())
        self.ok("put", "my c")
        for name in ("a.txt", "b.txt"):
            (self.home / "my c" / name).unlink()
        code, _out, err = self.sf("put", "my c")
        self.assertEqual(code, 0, err)
        self.assertIn("this put hides 2 of 3", err)
        self.follow(err, "a.txt")

    def test_the_advice_for_a_file_a_put_left_out_brings_it_back(self):
        for name in ("a.txt", "b.txt", "c.txt"):
            self.write(f"d/{name}", name.encode())
        self.ok("put", "d")
        code, _out, err = self.sf("put", "d", "--exclude", "a.txt")
        self.assertEqual(code, 0, err)
        self.assertIn("left out by --exclude, so this put hides it", err)
        self.follow(err, "a.txt")

    def test_the_advice_names_the_store_that_was_typed(self):
        self.ok("init", "seafile://other/store")
        for folder in ("d", "x --paths y", "how to run sfblob put notes"):          # W563: words of a folder's name were read as part of the command
            with self.subTest(folder):
                for name in ("a.txt", "b.txt"):
                    self.write(f"{folder}/{name}", (folder + name).encode())
                self.ok("put", folder, "--store", "other")          # not the default one: there the advice works without the name too
                (self.home / folder / "a.txt").unlink()
                _code, _out, err = self.sf("put", folder, "--store", "other")
                self.follow(err, "a.txt")
                shutil.rmtree(self.elsewhere / "back")

    def test_the_line_under_a_history_names_the_path_that_was_typed(self):
        self.write("my c/a.txt", b"one")
        self.ok("put", "my c")
        history = self.ok("ls", "--history", "my c")
        advised = re.findall(r"a version comes back with: sfblob (get .*)", history)
        self.assertEqual([shlex.split(x) for x in advised], [["get", "my c", "--at", "ID"]], history)
        (self.home / "my c" / "a.txt").unlink()
        earlier = re.findall(r"^([0-9a-f]{12}) ", history, re.M)[-1]
        self.ok(*[earlier if word == "ID" else word for word in shlex.split(advised[0])])
        self.assertEqual((self.home / "my c" / "a.txt").read_bytes(), b"one")

    def test_a_name_that_was_not_there_at_that_time_is_said_with_the_time(self):
        self.write("d/a.txt")
        self.ok("put", "d")
        code, _out, err = self.sf("ls", "d", "--at", "30d")
        self.assertEqual(code, 1)
        self.assertIn("d is not in the store as it was at 30d", err)


class TheStoresThisMachineKnows(_Cli):
    """Walk-through 2026-12-25, find 7: `init` of a mistyped address made a second store and read like a success, nothing could forget it, and `--store` before the command was a usage error."""

    GOOD, TYPO = "seafile://testlib/files", "seafile://testlib/fles"

    def setUp(self) -> None:
        super().setUp()
        self.machine.open_store = lambda address: self.make("/" + address.split("/", 3)[3].strip("/"))          # each address is its own folder

    def known(self) -> "dict[str, str]":
        return {name: entry["address"] for name, entry in overlay_session.load_config(self.machine)["stores"].items()}

    def in_the_library(self) -> "dict[str, bytes]":
        return dict(self.stub.files.get(self.rid, {}))

    def test_init_says_whether_it_made_a_store_or_found_one(self):
        out = self.ok("init", self.GOOD)
        self.assertIn("a new, empty store was made", out)
        self.assertNotIn("found the store", out)
        self.machine.config_dir = self.work / "second-machine"
        out = self.ok("init", self.GOOD)
        self.assertIn("found the store that is already there", out)
        self.assertNotIn("a new, empty store", out)

    def test_json_and_dry_run_say_it_too_and_the_dry_run_writes_nothing(self):
        before = self.in_the_library()
        self.assertIn("would make a new, empty store", self.ok("init", self.GOOD, "--dry-run"))
        self.assertEqual((self.in_the_library(), self.known()), (before, {}))
        self.assertIs(json.loads(self.ok("init", self.GOOD, "--json"))["new"], True)
        self.machine.config_dir = self.work / "second-machine"
        self.assertIn("is already there", self.ok("init", self.GOOD, "--dry-run"))
        self.assertIs(json.loads(self.ok("init", self.GOOD, "--json"))["new"], False)

    def test_a_dry_run_of_a_folder_that_is_refused_is_refused(self):
        self.stub.files.setdefault(self.rid, {})["/mine/letter.txt"] = b"x"
        for extra in ((), ("--dry-run",)):
            with self.subTest(extra=extra):
                code, out, err = self.sf("init", "seafile://testlib/mine", *extra)
                self.assertEqual(code, 1, out)
                self.assertIn("is not a blob store", err)

    def test_a_mistyped_address_is_noticed_and_the_advised_command_forgets_it(self):
        self.ok("init", self.GOOD)
        code, out, err = self.sf("init", self.TYPO)
        self.assertEqual(code, 0, err)
        self.assertIn("a new, empty store was made", out)
        self.assertIn(f"this machine already has store testlib in this library ({self.GOOD})", err)
        advised = re.findall(r"`sfblob (init --remove [^`]*)`", out)
        self.assertEqual([shlex.split(x) for x in advised], [["init", "--remove", "--store", "testlib-fles"]], out)
        before = self.in_the_library()
        self.ok(*shlex.split(advised[0]))
        self.assertEqual(self.known(), {"testlib": self.GOOD})
        self.assertEqual(self.in_the_library(), before, "forgetting touches nothing in the library")
        self.ok("ls")

    def test_forgetting_takes_a_name_or_an_address_and_never_asks_the_server(self):
        for argv in (("init", "--remove", "--store", "testlib-fles"), ("init", "--remove", "testlib-fles"), ("init", "--remove", self.TYPO), ("init", "--remove", self.TYPO + "/")):
            with self.subTest(argv=argv):
                self.ok("init", self.GOOD)
                self.ok("init", self.TYPO)
                real, self.machine.open_store = self.machine.open_store, lambda address: self.fail("forgetting opened the store: a wrong address could then not be forgotten")
                requests = len(self.stub.log)
                out = self.ok(*argv)
                self.assertEqual(len(self.stub.log), requests)
                self.machine.open_store = real
                self.assertEqual(self.known(), {"testlib": self.GOOD})
                self.assertIn("nothing in the library was changed", out)

    def test_a_password_in_the_address_is_not_kept_or_shown(self):
        """W641: `init` and `status` printed it, and it was in the list of stores."""
        typed = "seafile://https://me:pa55word@host.example/testlib/files"
        self.machine.open_store = lambda address: self.make("/files")
        said = "".join(self.sf("init", typed)[1:])
        path = self.machine.config_dir / overlay_session.CONFIG_FILE
        self.assertNotIn("pa55word", said + path.read_text(encoding="utf-8"))
        path.write_text(path.read_text(encoding="utf-8").replace("https://host", "https://me:pa55word@host"), encoding="utf-8")          # one written by an earlier version
        self.assertNotIn("pa55word", "".join(self.sf("status")[1:]) + str(self.known()))
        for address in (typed, "seafile://https:/me:12/pa55word@host.example/testlib/files", "seafile://https:me:12/pa55word@host.example/x", "seafile://https:me:pa55word@host.example/x"):
            self.machine.env["SFBLOB_STORE"] = address
            self.assertNotIn("pa55word", "".join(self.sf("status")[1:]), address)

    def test_forgetting_needs_to_be_told_which_and_a_dry_run_forgets_nothing(self):
        self.ok("init", self.GOOD)
        self.ok("init", self.TYPO)
        both = dict(self.known())
        for argv, says in ((("init", "--remove"), "which store"), (("init", "--remove", "nope"), "no store"), (("init", "--remove", "testlib", "--store", "testlib-fles"), "not the same store"),
                           (("init", "--remove", "--store", "nope"), "no store")):
            with self.subTest(argv=argv):
                code, out, err = self.sf(*argv)
                self.assertNotEqual(code, 0, out)
                self.assertIn(says, err)
                self.assertEqual(self.known(), both)
        self.assertIn("would forget", self.ok("init", "--remove", "testlib", "--dry-run"))
        self.assertEqual(self.known(), both)

    def test_another_spelling_of_the_address_is_the_same_store(self):
        self.ok("init", self.GOOD)
        for spelled in (self.GOOD + "/", "SEAFILE://testlib/files"):
            with self.subTest(spelled=spelled):
                self.assertIn("is already set up", self.ok("init", spelled))
                self.assertEqual(self.known(), {"testlib": self.GOOD})

    def test_the_options_every_command_has_work_before_and_after_it(self):
        self.ok("init", self.GOOD)
        self.ok("init", self.TYPO)
        for argv in (("--store", "testlib", "ls"), ("ls", "--store", "testlib"), ("--store=testlib", "ls")):
            with self.subTest(argv=argv):
                self.assertIn("store testlib is empty", self.ok(*argv))
        self.assertEqual(json.loads(self.ok("--json", "ls", "--store", "testlib"))["store"], "testlib")
        self.assertIn("would forget", self.ok("--dry-run", "--store", "testlib", "init", "--remove"))
        for argv in (("verify",), ("--store", "testlib", "verify"), ("--json", "--store=testlib", "gc")):
            with self.subTest(argv=argv):
                code, _out, err = self.sf(*argv)
                self.assertEqual(code, 2)
                self.assertIn("was removed in 0.12", err)

    def test_the_which_store_hint_can_be_followed_in_either_place(self):
        self.ok("init", self.GOOD)
        self.ok("init", self.TYPO)
        code, _out, err = self.sf("ls")
        self.assertEqual(code, 1)
        choice = shlex.split(re.findall(r"--store [\w-]+", err)[0])
        self.ok(*choice, "ls")
        self.ok("ls", *choice)


class NobodyToAsk(unittest.TestCase):
    def test_an_end_of_input_is_no_answer(self):
        """W361: Windows calls the NUL device a terminal, and the prompt ended in a traceback."""
        with patch("builtins.input", side_effect=EOFError):
            try:
                said = cli_common._ask_on_a_terminal("Go?")
            except EOFError:
                self.fail("the end of input was not taken as no answer")
        self.assertIsNone(said)


class NobodyAnswers(_Cli):
    """Walk-through 2026-12-25: on Windows the NUL device counts as a terminal, so `delete` with no terminal said only "nothing was changed" and never named --yes."""

    def setUp(self) -> None:
        super().setUp()
        self.machine.cache_dir = self.work / "meta"          # so that --accept-revert has something to forget, and asks
        self.ok("init", ADDRESS)
        self.write("a.txt")
        self.ok("put", "a.txt")

    def test_without_an_answer_the_refusal_names_yes_however_the_terminal_is_missing(self):
        for how, confirm in (("no terminal", None), ("end of input", cli_common._ask_on_a_terminal)):
            for argv in (("delete", "a.txt"), ("status", "--accept-revert")):
                with self.subTest(how=how, argv=argv), patch("builtins.input", side_effect=EOFError), patch("sys.stdout", io.StringIO()):
                    self.machine.confirm = confirm
                    code, _out, err = self.sf(*argv)
                    self.assertEqual(code, 1)
                    self.assertIn("there is no terminal to answer it", err)
                    self.assertIn("Hint: run it again with --yes", err)
        self.assertIn("a.txt", self.ok("ls"), "nothing was deleted")
        self.ok("delete", "a.txt", "--yes")

    def test_a_typed_no_is_still_a_no(self):
        self.machine.confirm = lambda question: False
        code, _out, err = self.sf("delete", "a.txt")
        self.assertEqual(code, 1)
        self.assertIn("nothing was changed", err)
        self.assertNotIn("--yes", err)


class OutsideHome(_Cli):
    def setUp(self) -> None:
        super().setUp()
        self.ok("init", ADDRESS)

    def test_a_bare_ls_says_what_is_stored_outside_home(self):
        """W358: it listed the home level alone, which read as the whole store."""
        self.write("at-home.txt")
        self.ok("put", "at-home.txt")
        self.ok("put", str(self.write("work/x.bin", b"xbytes", base=self.elsewhere)))
        out = self.ok("ls")
        self.assertIn("at-home.txt", out)
        self.assertIn("came from outside home: `sfblob ls /`", out)
        self.assertNotIn("outside home", self.ok("ls", "/"))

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
        self.assertEqual(sorted(self.writer.read_store().view_entries()), ["+work/a.txt"])

    def test_get_refuses_to_write_a_stored_root_marker(self):
        """Backlog C4: a .sfblob file stored by an older client or another account must not turn a folder into a root."""
        marker = self.write("marker-copy", names.marker_text("evil").encode("utf-8"), base=self.elsewhere)
        self.writer.put([overlay_put.FileSpec(f"docs/{names.MARKER}", marker, 0)])
        out = self.elsewhere / "restored"
        code, _out, err = self.sf("get", "docs", "-o", str(out))
        self.assertNotEqual(code, 0)
        self.assertIn(names.MARKER, err)
        self.assertFalse((out / "docs" / names.MARKER).exists())
        self.assertFalse((out / names.MARKER).exists())

        empty_marker_dir = self.elsewhere / "empty-dir-marker"
        self.writer.put([], folders={f"docs/{names.MARKER}": 0})
        code2, _out2, err2 = self.sf("get", "docs", "-o", str(empty_marker_dir))
        self.assertNotEqual(code2, 0)
        self.assertIn(names.MARKER, err2)
        self.assertFalse((empty_marker_dir / "docs" / names.MARKER).exists())

    def test_root_dry_run_refuses_invalid_targets_without_writing(self):
        """Backlog C5: sfblob root --dry-run must run the same checks as the real command."""
        missing = self.elsewhere / "does-not-exist"
        code, _out, err = self.sf("root", "new", str(missing), "--dry-run")
        self.assertEqual(code, 1)
        self.assertIn("is not a folder", err)

        afile = self.write("plain.txt", b"hi", base=self.elsewhere)
        code, _out, err = self.sf("root", "new", str(afile), "--dry-run")
        self.assertEqual(code, 1)
        self.assertIn("is not a folder", err)

        self.cwd = str(self.folder)
        self.ok("root", "work")
        other = self.elsewhere / "other"
        other.mkdir()
        code, _out, err = self.sf("root", "work", str(other), "--dry-run")
        self.assertEqual(code, 1)
        self.assertIn("already the root", err)
        self.assertFalse((other / names.MARKER).exists())

        code, _out, err = self.sf("root", "other", str(self.folder), "--dry-run")
        self.assertEqual(code, 1)
        self.assertIn("already", err)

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


class TheLibrarysOwnSharing(_Cli):
    """Round 24, B10 (measured on CE and Pro, tools/probe_sharing.py): nobody is named in the store; the server's permission and the writer it records are used."""

    def serve(self, *, mine: bool = True, permission: str = "rw", shared_with: int = 0, owner: str = "ci@grs.invalid") -> None:
        def answer(path: str, **_kw):
            if path.startswith("/api2/server-info"):
                return {"features": []}                                              # Community Edition: the non-owner guard of Pro does not apply
            if path.endswith("/dir/shared_items/?p=/&share_type=user"):
                return [{"share_type": "user"}] * shared_with
            if path.endswith("/dir/shared_items/?p=/&share_type=group"):
                return []
            if path.startswith("/api/v2.1/repos/"):
                return {"owner_email": owner, "permission": permission}
            if path.startswith("/api2/repos/"):
                return {"owner": "self" if mine else "share", "permission": permission}
            return None

        self.store.client._json_or_none = answer                                    # type: ignore[method-assign]

    def test_a_read_only_share_refuses_every_write_with_the_reason_before_anything_is_sent(self):
        self.ok("init", ADDRESS)
        self.write("a.txt")
        self.serve(mine=False, permission="r", owner="ci@grs.invalid")
        for argv in (("put", "a.txt"), ("delete", "a.txt", "--yes"), ("undo", "a.txt"), ("config", "wait", "3d")):
            code, _o, err = self.sf(*argv)
            self.assertEqual(code, 1, argv)
            self.assertIn("this library is shared with you read-only by ci@grs.invalid", err)
            self.assertIn("ask its owner for read-write", err)
        self.assertEqual(self.sf("ls")[0], 0, "reading is allowed")
        self.assertEqual(self.sf("put", "a.txt", "--dry-run")[0], 1, "a dry run must not predict a success the real run refuses")

    def test_init_in_a_library_that_belongs_to_someone_else_says_what_that_means_once(self):
        self.serve(mine=False, owner="ci@grs.invalid")
        code, out, err = self.sf("init", ADDRESS)
        self.assertEqual(code, 0, err)
        self.assertIn("this library belongs to ci@grs.invalid and is shared with you (read-write)", err)
        self.assertIn("common to everyone who uses this store", err)
        self.assertIn("sfblob init seafile://lib/YOURFOLDER", err)

    def test_init_in_a_library_the_owner_has_shared_says_so(self):
        self.serve(mine=True, shared_with=2)
        code, _o, err = self.sf("init", ADDRESS)
        self.assertIn("this library is shared with 2 other accounts", err)

    def test_get_overwrite_dry_run_refuses_folder_in_the_way(self):
        self.ok("init", ADDRESS)
        self.write("item.txt", b"hello")
        self.ok("put", "item.txt")
        (self.work / "item.txt").mkdir(parents=True, exist_ok=True)
        code, out, err = self.sf("get", "item.txt", "-o", str(self.work), "--overwrite", "--dry-run")
        self.assertNotEqual(code, 0)
        self.assertNotIn("would restore", out)
        self.assertIn("is a folder here", out + err)

    def test_a_library_nobody_else_uses_says_nothing(self):
        self.serve(mine=True, shared_with=0)
        code, _o, err = self.sf("init", ADDRESS)
        self.assertEqual(err, "")

    def test_a_put_that_replaces_another_accounts_newest_version_says_who_wrote_it(self):
        self.ok("init", ADDRESS)
        self.write("a.txt", b"one")
        self.ok("put", "a.txt")
        self.serve(mine=False, owner="ci@grs.invalid")
        real = self.store._listing

        def with_modifier(path, **k):
            listing = real(path, **k)
            if listing is not None and "/layers/" in path:
                for e in listing.entries:
                    e["modifier_email"], e["modifier_name"] = "alice-id@auth.local", "Alice"
            return listing

        self.store._listing = with_modifier                                            # type: ignore[method-assign]
        real_me = cli_common._me
        cli_common._me = cli_put._me = lambda store: "bob-id@auth.local"
        try:
            self.write("a.txt", b"changed")
            code, _o, err = self.sf("put", "a.txt")
        finally:
            cli_common._me = cli_put._me = real_me
            self.store._listing = real                                                 # type: ignore[method-assign]
        self.assertEqual(code, 0, err)
        self.assertIn("a.txt: this put replaces the newest version, written by Alice", err)

    def test_undo_does_not_claim_what_it_could_not_prove(self):
        """Second reviewer H8: when no proved read can be had, `undo` says it could not confirm, and exits non-zero."""
        from unittest.mock import patch
        from git_remote_seafile.blob import freshness, overlay_ops
        self.ok("init", ADDRESS)
        self.write("a.txt")
        self.ok("put", "a.txt")
        self.ok("delete", "a.txt", "--yes")
        real = overlay_ops.proved_read
        calls = []

        def flaky(writer, tries=3, witnesses=()):
            calls.append(1)
            if witnesses:
                raise freshness.NotFresh("test")
            return real(writer, witnesses=witnesses)

        with patch.object(overlay_ops, "proved_read", flaky):
            code, out, err = self.sf("undo", "a.txt")
        self.assertNotEqual(code, 0)
        self.assertIn("could not be confirmed", out + err)

    def test_no_name_in_the_store_ever_carries_a_person(self):
        self.ok("init", ADDRESS)
        self.write("docs/a.txt")
        self.ok("put", "docs/a.txt")
        self.assertEqual(sorted(self.writer.read_store().view_entries()), ["docs/a.txt"])
        self.assertNotIn("--shared", self.sf("init", "--help")[1] + self.sf("--help")[2])


class TheVerbsOf011(_Cli):
    def test_a_removed_verb_says_what_to_type_now(self):
        from git_remote_seafile.blob import overlay_cli
        for verb in overlay_cli.REMOVED_VERBS:
            code, out, err = self.sf(verb, "x")
            self.assertEqual(code, 2, verb)
            self.assertIn("was removed in 0.12", err)
            self.assertNotIn(verb, overlay_cli.VERBS)



class GetToStandardOutput(_Cli):
    def setUp(self) -> None:
        super().setUp()
        self.ok("init", ADDRESS)
        self.data = bytes(range(256)) * 20
        self.write("docs/blob.bin", self.data)
        self.write("docs/other.txt", b"two")
        self.ok("put", "docs")

    def raw(self, *argv: str) -> "tuple[int, bytes, str]":
        import io

        from git_remote_seafile.blob import overlay_cli
        buffer, err = io.BytesIO(), io.StringIO()
        out = io.TextIOWrapper(buffer, encoding="utf-8")
        code = overlay_cli.run(list(argv), self.machine, out, err)
        out.flush()
        return code, buffer.getvalue(), err.getvalue()

    def test_the_bytes_and_nothing_else_come_out(self):
        code, out, err = self.raw("get", "docs/blob.bin", "-o", "-")
        self.assertEqual((code, out), (0, self.data), err)

    def test_cat_is_the_same(self):
        code, out, err = self.raw("cat", "docs/blob.bin")
        self.assertEqual((code, out), (0, self.data), err)
        self.assertNotEqual(self.raw("cat", "docs")[0], 0)

    def test_a_folder_a_missing_name_and_json_are_refused_and_print_nothing(self):
        for argv in (("docs",), ("nothing-here",), ("docs/blob.bin", "docs/other.txt"), ("docs/blob.bin", "--json")):
            code, out, _err = self.raw("get", *argv, "-o", "-")
            self.assertNotEqual(code, 0, argv)
            self.assertNotIn(self.data, out, argv)



class TheVolumeThatFoldsCase(unittest.TestCase):
    def test_windows_and_macos_do_and_other_posix_does_not(self):
        import types
        from unittest import mock
        from git_remote_seafile.blob import cli_put
        posix, windows = types.SimpleNamespace(flavor="posix"), types.SimpleNamespace(flavor="windows")
        for platform, machine, folds in (("linux", posix, False), ("darwin", posix, True), ("win32", windows, True)):
            with self.subTest(platform=platform), mock.patch.object(cli_put.sys, "platform", platform):
                self.assertEqual(cli_put._volume_folds_case(machine), folds)

    def test_the_volume_is_looked_at_when_there_is_a_file_to_look_at(self):
        """Round 11b, Opus B8: ``put`` guessed from the platform and ``get`` probed; now both look, and nothing is written in the person's folder."""
        import tempfile
        import types
        from pathlib import Path
        from unittest import mock
        from git_remote_seafile.blob import cli_put
        posix = types.SimpleNamespace(flavor="posix")
        with tempfile.TemporaryDirectory() as d, mock.patch.object(cli_put.sys, "platform", "linux"):
            folder = Path(d)
            (folder / "Readme.txt").write_text("x")
            before = sorted(os.listdir(folder))
            source = folder / "Readme.txt"
            with mock.patch.object(Path, "exists", lambda self: False):          # (the temp volume's own rule is not the question here)
                self.assertFalse(cli_put._volume_folds_case(posix, [source]), "the other spelling is not there: a case-sensitive volume")
            with mock.patch.object(Path, "exists", lambda self: self.name == "rEADME.TXT"):
                self.assertTrue(cli_put._volume_folds_case(posix, [source]), "a folding volume answers for the other spelling")
                with mock.patch.object(os, "listdir", lambda p: ["Readme.txt", "rEADME.TXT"]):
                    self.assertFalse(cli_put._volume_folds_case(posix, [source]), "both are entries of the folder: it keeps them apart")
            self.assertFalse(cli_put._volume_folds_case(posix, [None, folder / "123"]), "no letters, nothing to look at: the platform's answer")
            self.assertEqual(sorted(os.listdir(folder)), before, "nothing was written")

    def test_sha256_file_refuses_non_regular_file(self):
        import tempfile
        from pathlib import Path
        from unittest import mock
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "file.bin"
            p.write_bytes(b"abc")
            if os.name == "nt":
                with mock.patch.object(os.path, "islink", return_value=True):
                    with self.assertRaises(OSError):
                        overlay_put.sha256_file(p)
            else:
                fifo = Path(d) / "pipe"
                os.mkfifo(fifo)
                with self.assertRaises(OSError):
                    overlay_put.sha256_file(fifo)

    def test_mid_walk_symlink_directory_is_skipped(self):
        import tempfile
        from pathlib import Path
        from unittest import mock
        from git_remote_seafile.blob import cli_put
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "sub").mkdir()
            (root / "sub" / "a.txt").write_bytes(b"x")
            m = mock.MagicMock(flavor="windows" if os.name == "nt" else "posix", home=str(root))
            m.typed.side_effect = lambda p: p
            m.realpath.side_effect = os.path.realpath
            with mock.patch.object(os, "walk", return_value=[(str(root), ["sub"], []), (str(root / "sub"), [], ["a.txt"])]), \
                 mock.patch.object(cli_put.os.path, "islink", side_effect=lambda p: str(p).endswith("sub")):
                plan = cli_put._plan_put(m, {}, [str(root)])
            self.assertEqual(plan.specs, [])
            self.assertTrue(any(s.endswith("sub") for s in plan.skipped), plan.skipped)


if __name__ == "__main__":
    unittest.main()
