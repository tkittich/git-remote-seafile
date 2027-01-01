"""What the second release review found in the snapshot tool (W600 to W607): what is said of a large file, a set-aside branch, a file's time and a folder, when it is not what the tool took it for."""

from __future__ import annotations

import builtins
import contextlib
import dataclasses
import errno
import hashlib
import json
import os
import pathlib
import subprocess
import sys
import threading
import time
import types
import unittest
import unittest.mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import e2e_harness  # noqa: E402
from _helpers import remove_tree  # noqa: E402
from git_remote_seafile import children, gc2, payload2, repair2, repolog  # noqa: E402
from git_remote_seafile.client import SeafileClient  # noqa: E402
from git_remote_seafile.snapshot import common, gitrun, mtimes, payload_restore, remote_ops, restore_run  # noqa: E402
from test_snapshot_payload import REPO_ID, _git, _PayloadFixture, _sha  # noqa: E402


class OnlyACopyOutOfUseIsWhole(_PayloadFixture):
    """W600, W601: a restore takes a copy that a cleanup took out of use, so ``payload verify`` said OK of a file that ``gc`` was about to delete the last whole copy of."""

    def files(self) -> "dict[str, bytes]":
        return self.stub.files[REPO_ID]

    def used_again(self) -> "tuple[str, str]":
        """big1 was dropped, retired and stored again: ``(the copy out of use, the live one)``."""
        self.assertEqual(self.snapshot()[0], 0)
        old = self.object_key(self.big1)
        (self.src / "big1.bin").unlink()
        self.assertEqual(self.snapshot()[0], 0)
        self.assertEqual(self.gc("--payload-delete", "--payload-keep", "1", "--payload-accept-loss")[0], 0)
        (self.src / "big1.bin").write_bytes(self.big1)
        self.assertEqual(self.snapshot()[0], 0)
        names = [k for k in self.files() if _sha(self.big1) in k]
        self.assertEqual(len(names), 2)
        return old, next(k for k in names if k != old)

    def verify(self, *extra: object) -> "tuple[int, str, str]":
        return self.run_tool("payload", "verify", "all", "--remote", self.remote, *extra)

    def test_gc_does_not_delete_a_copy_that_a_lost_index_may_have_named(self):
        """W749: `repair` takes in no name that a retired list holds, so with the live copy gone nothing spoke of the file any more, and the last copy went without a word."""
        old, live = self.used_again()
        client, base = SeafileClient(server_url=self.stub.base_url, token="e2e-token"), self.base[:-len("/payload")]
        rid = client.get_repo_id("testlib")
        del self.files()[live]
        for index in repolog.read_head(client, rid, base).state.indexes:
            self.files()[f"{base}/lists2/{index.name}"] = b"damaged"
        self.stub.listing_cache.clear()
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.vault)
        repair2.repair(client, rid, base)
        for days in (40, 80):
            report = self.forget(days)
            self.assertIn(old, self.files())
            self.assertIn("because an index was lost after they were taken out of use", str(report.waiting))
            self.assertNotIn("delete", str(report.waiting))
            self.assertFalse(report.notes)
            if days == 40:          # the list that says so is lost in its turn
                for item in repolog.read_head(client, rid, base).state.retired:
                    if item.kind == "damaged":
                        self.files()[f"{base}/lists2/{item.name}"] = b"damaged"
                self.stub.listing_cache.clear()
                repair2.repair(client, rid, base)
            # A library that was put back, and `doctor --accept-rollback`: every list starts its month again under another entry.
            seq = repolog.read_head(client, rid, base).top + 1
            repolog.commit(client, rid, base, lambda state, seq=seq: dataclasses.replace(state, retired=tuple(r if r.kind == "damaged" else dataclasses.replace(r, since=seq, kind="removed") for r in state.retired)), started_from=None)

    def test_a_copy_restored_from_the_trash_while_gc_runs_is_judged_by_the_next_one(self):
        """W754: missing when it was asked about, there when the delete looked: the last whole copy was deleted, and its list forgotten."""
        old, live = self.used_again()
        data = self.files().pop(old)
        del self.files()[live]
        batches = gc2._delete_batches

        def restored(*args, **kwargs):
            self.files()[old] = data
            self.stub.listing_cache.clear()
            return batches(*args, **kwargs)
        with unittest.mock.patch.object(gc2, "_delete_batches", restored):
            self.forget(40)
        self.assertIn(old, self.files())
        report = self.forget(41)
        self.assertIn(old, self.files())
        self.assertIn("To bring the file back", str(report.notes))

    def test_a_lost_list_of_a_cleanup_keeps_no_file_of_another(self):
        """W749: only a lost index may have named a file; a retired list that was set aside made `gc` keep all that was out of use, for ever."""
        self.assertEqual(self.snapshot()[0], 0)
        client, base = SeafileClient(server_url=self.stub.base_url, token="e2e-token"), self.base[:-len("/payload")]
        rid = client.get_repo_id("testlib")
        old, before = self.object_key(self.big1), set()
        for data in (self.big1, self.big2):
            before = {r.name for r in repolog.read_head(client, rid, base).state.retired}
            next(p for p in self.src.rglob("*") if p.is_file() and p.read_bytes() == data).unlink()
            self.assertEqual(self.snapshot()[0], 0)
            self.assertEqual(self.gc("--payload-delete", "--payload-keep", "1", "--payload-accept-loss")[0], 0)
        for item in repolog.read_head(client, rid, base).state.retired:
            if item.name not in before:
                self.files()[f"{base}/lists2/{item.name}"] = b"damaged"
        self.stub.listing_cache.clear()
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.vault)
        repair2.repair(client, rid, base)
        self.forget(40)
        self.assertNotIn(old, self.files())

    def test_gc_does_not_delete_the_last_whole_copy_of_a_listed_file(self):
        for damage in ("another byte", "cut", "gone", "not readable"):
            with self.subTest(damage):
                self.setUp()
                old, live = self.used_again()
                there = self.files()[live]
                if damage == "gone":
                    del self.files()[live]
                elif damage != "not readable":
                    self.files()[live] = there[:-1] if damage == "cut" else bytes([there[0] ^ 1]) + there[1:]
                with unittest.mock.patch.object(payload2, "same_file", return_value=False) if damage == "not readable" else contextlib.nullcontext(), \
                        self.unreadable(live, False) if damage == "not readable" else contextlib.nullcontext():
                    report = self.forget(40)
                self.assertIn(old, self.files())
                self.assertEqual(len(report.notes), 1, report.notes)
                self.assertIn("run gc again" if damage == "not readable" else live.rsplit("/", 1)[-1], report.notes[0])
                self.assertEqual("add .old" in report.notes[0], damage in ("another byte", "cut"))
                self.assertIn("could not be looked at" if damage == "not readable" else "is gone or damaged", report.notes[0])
                if damage == "not readable":
                    self.assertEqual(self.forget(40).notes or [], [])
                else:          # what it says to do
                    if live in self.files():
                        self.files()[live + ".old"] = self.files().pop(live)
                    self.files()[live] = self.files().pop(old)
                    self.assertEqual(self.forget(40).notes or [], [])
                    self.assertEqual(self.verify()[0], 0)
                self.assertNotIn(old, self.files())
                self.assertIn(live, self.files())

    def test_gc_reads_a_listed_copy_that_the_server_calls_another_file(self):
        """One stored again can be cut up in another way, which gives it another id."""
        old, live = self.used_again()
        with unittest.mock.patch.object(payload2, "same_file", return_value=False):
            self.assertEqual(self.forget(40).notes or [], [])
        self.assertNotIn(old, self.files())
        self.assertIn(live, self.files())

    def test_verify_says_to_store_a_file_again_that_nothing_lists(self):
        self.assertEqual(self.snapshot()[0], 0)
        first = self.remote_ref("refs/heads/snapshot")
        old = self.object_key(self.big1)
        (self.src / "big1.bin").unlink()
        self.assertEqual(self.snapshot()[0], 0)
        self.assertEqual(self.gc("--payload-delete", "--payload-keep", "1", "--payload-accept-loss")[0], 0)
        self.set_ref("refs/heads/snapshot", first)
        rc, _out, err = self.verify()
        self.assertEqual(rc, 1)
        self.assertIn(f"whole: {old}", err)
        self.assertIn("Restore the files you need now", err)
        self.assertNotIn("its name should be", err)
        self.assertNotIn("In the web interface", err)

    def test_verify_fails_and_what_it_says_to_do_saves_the_file(self):
        for damage in ("another byte", "gone"):
            with self.subTest(damage):
                self.setUp()
                old, live = self.used_again()
                if damage == "gone":
                    del self.files()[live]
                else:
                    self.files()[live] = bytes([self.big1[0] ^ 1]) + self.big1[1:]
                rc, _out, err = self.verify()
                self.assertEqual(rc, 1)
                self.assertIn("were found whole only in a copy that is out of use", err)
                self.assertIn(f"whole: {old}\n    its name should be: {live}", err)
                self.assertEqual(f"damaged: {live}" in err, damage != "gone")
                rc, _out, err, into = self.restore("before")
                self.assertEqual((rc, (into / "big1.bin").read_bytes() == self.big1), (0, True), err)
                self.assertIn("restored from a copy that is out of use", err)
                # what it says to do
                if live in self.files():
                    self.files()[live + ".old"] = self.files().pop(live)
                self.files()[live] = self.files().pop(old)
                self.assertEqual(self.verify()[0], 0)
                self.forget(40)
                rc, _out, err, into = self.restore("after")
                self.assertEqual((rc, (into / "big1.bin").read_bytes() == self.big1), (0, True), err)
                self.assertNotIn("out of use", err)

    def unreadable(self, name: str, cut: bool):
        real, leaf, size = e2e_harness._Handler.do_GET, name.rsplit("/", 1)[-1], len(self.big1)

        def get(handler):
            if not (handler.path.startswith("/raw/") and leaf in handler.path):
                return real(handler)
            if not cut:
                return handler._send(500, b"x")
            handler.send_response(200)
            handler.send_header("Content-Length", str(size))
            handler.end_headers()
            handler.wfile.write(self.big1[:1000])
            handler.close_connection = True
        return unittest.mock.patch.object(e2e_harness._Handler, "do_GET", get)

    def test_verify_names_it_too_when_the_listed_one_cannot_be_read(self):
        """It said "run it again" for ever, and `gc` deleted the only whole copy meanwhile."""
        old, live = self.used_again()
        for cut in (False, True):
            with self.subTest(cut=cut), self.unreadable(live, cut), unittest.mock.patch.object(payload_restore, "_DOWNLOAD_WAITS", (0.0, 0.0)):
                rc, _out, err = self.verify()
                self.assertEqual(rc, 1)
                self.assertIn(f"not readable: {live}\n    whole: {old}\n    its name should be: {live}", err)
                self.assertNotIn("damaged:", err)
                self.assertIn("run this again first", err)
                rc, _out, err, _into = self.restore(f"r{cut}")
                self.assertEqual(rc, 0, err)
                self.assertIn("is gone, damaged or could not be read: run 'git seafile-snapshot payload verify all'", err)

    def test_what_it_says_to_do_saves_a_copy_in_the_old_folder(self):
        """A rename does not leave the folder: the whole copy ended under a name nothing looks for."""
        self.assertEqual(self.snapshot()[0], 0)
        live, sha = self.object_key(self.big1), _sha(self.big1)
        old = f"{live.split('/payload2/')[0]}/payload/objects/{sha[:2]}/{sha}"
        self.files().update({old: self.big1, live: bytes(len(self.big1))})
        err = self.verify()[2]
        self.assertIn(f"whole: {old}\n    its name should be: {live}", err)
        self.assertIn("add .old to that file's name. Then move the whole one into the folder it should be in, and give it that name", err)

    def test_a_damaged_copy_beside_a_whole_one_that_is_listed_is_named_and_nothing_is_missing(self):
        self.assertEqual(self.snapshot()[0], 0)
        first = self.object_key(self.big1)
        self.files()[first] = self.big1[:-1]
        self.assertEqual(self.snapshot("--payload-rehash")[0], 0)
        second = next(k for k in self.files() if _sha(self.big1) in k and k != first)
        self.files()[first] = bytes([self.big1[0] ^ 1]) + self.big1[1:]
        real = payload_restore.live_paths
        with unittest.mock.patch.object(payload_restore, "live_paths", lambda *args: [first, second] if args[-1] == _sha(self.big1) else real(*args)):
            rc, _out, err = self.verify("--exit-warnings")
        self.assertEqual(rc, 3, err)
        self.assertIn("is damaged, and another copy that the repository lists is whole", err)
        self.assertIn(first, err)

    def test_a_retired_list_that_could_not_be_read_is_no_answer(self):
        old, live = self.used_again()
        del self.files()[live]
        real = e2e_harness._Handler.do_GET

        def get(handler):
            return handler._send(503, b"x") if "removed-" in handler.path and "/file/" in handler.path else real(handler)

        with unittest.mock.patch.object(e2e_harness._Handler, "do_GET", get):
            rc, _out, err = self.verify()
            self.assertEqual(rc, 1)
            self.assertIn("could not be read, which says nothing about it", err)
            self.assertNotIn("are not on the server:", err)
            rc, _out, err, _into = self.restore("r")
        self.assertEqual(rc, 1)
        self.assertIn("a retired list, which may name another copy, could not be read", err)
        self.assertNotIn("If they are not found again", err, "the server did not say that they are gone")
        self.assertEqual(self.restore("r")[0], 0)
        self.assertIn(old, self.files())


class AnUploadInNoList(_PayloadFixture):
    def test_the_only_whole_copy_is_not_swept(self):
        """W640: a killed upload had sent the whole file, and the copy that is listed was damaged later."""
        self.assertEqual(self.snapshot()[0], 0)
        client = SeafileClient(server_url=self.stub.base_url, token="e2e-token")
        rid = client.get_repo_id("testlib")
        base = self.objects.rpartition("/")[0]
        head = repolog.read_head(client, rid, base)
        assert head is not None
        files = self.stub.files[rid]
        live = next(p for p in sorted(files) if f"/{hashlib.sha256(self.big1).hexdigest()}-" in p)
        folder, _, leaf = live.rpartition("/")
        sha, start, tail = leaf.split("-")
        state = dataclasses.replace(head.state, floor=int(start) + 100)
        unlisted = f"{folder}/{sha}-{start}-{'0' * len(tail)}"
        whole, damaged = files[live], bytes([files[live][0] ^ 1]) + files[live][1:]
        for listed, upload, kept in ((damaged, whole, True), (whole, whole, False), (damaged, whole[:-1], False)):
            with self.subTest(kept=kept):
                files[live], files[unlisted] = listed, upload
                self.stub.listing_cache.clear()
                report = gc2.Report()
                gc2._sweep_large_files(client, rid, base, state, set(), report, before=lambda: None)
                self.assertEqual((unlisted in files, "that the repository lists is gone or damaged" in str(report.notes)), (kept, kept))
                files.pop(unlisted, None)


class WhatTheCleanupReportCounts(_PayloadFixture):
    def test_a_file_of_another_size_is_not_held(self):
        """W605: a restore refuses it, and the report said that nothing was missing."""
        self.assertEqual(self.snapshot()[0], 0)
        key = self.object_key(self.big1)
        for data in (self.big1[:-1], b"", self.big1 + b"x"):
            with self.subTest(size=len(data)):
                self.stub.files[REPO_ID][key] = data
                rc, out, _err = self.gc()
                self.assertEqual(rc, 3, out)
                self.assertIn("object(s) named by a manifest are NOT on the server, or", out)
                self.assertIn("are there with another size, which is damage (such files: 1", out)
                self.assertIn("needs 1 of them: snapshot (big1.bin)", out)
        self.stub.files[REPO_ID][key] = self.big1
        rc, out, _err = self.gc()
        self.assertEqual((rc, "another size" in out), (0, False), out)

    def test_the_report_after_a_push_gives_no_number_of_unused_files_when_it_did_not_see_every_branch(self):
        """W604: it reads only this vault, so another machine's large files were "unused", with the option that deletes them."""
        other = self.case / "other"
        other.mkdir()
        _git(other, "init", "-q", ".")
        _git(other, "config", "user.name", "Other")
        _git(other, "config", "user.email", "other@example.com")
        (other / "theirs.bin").write_bytes(os.urandom(9000))
        self.assertEqual(self.snapshot()[0], 0)
        _git(self.vault, "config", "snapshot.payloadgcreport", "1")
        (self.src / "small.txt").write_bytes(b"new\n")
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, err)
        self.assertIn("unused : 0 object(s)", out, "this vault has every branch")
        self.assertEqual(self.run_tool(other, "--vault", self.case / "ov", "--remote", self.remote, "--payload-min-size", "1000", "--branch", "other")[0], 0)
        _git(self.vault, "config", "snapshot.payloadgcreport", "1")
        (self.src / "small.txt").write_bytes(b"newer\n")
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, err)
        self.assertIn("unused : not counted: this vault does not have the snapshots of 1 branch(es) or tag(s) of the remote (refs/heads/other)", out)
        self.assertNotIn("--payload-delete takes", out)


class StatusOfABranchSetAside(_PayloadFixture):
    def test_one_that_was_not_sent_is_a_warning_until_it_is(self):
        """W602: ``status`` said "pushed: yes" and exit 0 while snapshots were only on this machine."""
        self.assertEqual(self.snapshot()[0], 0)
        other = self.case / "other"
        other.mkdir()
        _git(other, "init", "-q", ".")
        _git(other, "config", "user.name", "Other")
        _git(other, "config", "user.email", "other@example.com")
        (other / "small.txt").write_bytes(b"theirs\n")
        self.assertEqual(self.run_tool(other, "--vault", self.case / "ov", "--remote", self.remote, "--payload-min-size", "1000")[0], 0)
        (self.src / "small.txt").write_bytes(b"offline\n")
        self.assertEqual(self.run_tool(self.src, "--vault", self.vault, "--no-push", "--no-payload")[0], 0)
        real = gitrun.git

        def git(git_dir, work_tree, args, **kw):
            if args[0] == "push" and "-kept-" in args[-1]:
                return subprocess.CompletedProcess(args, 1, "", "injected")
            return real(git_dir, work_tree, args, **kw)

        with unittest.mock.patch.object(gitrun, "git", git):
            self.assertEqual(self.snapshot()[0], 1)
        rc, _out, err = self.run_tool("status", self.src, "--vault", self.vault, "--exit-warnings")
        self.assertEqual(rc, 3)
        self.assertIn("1 branch(es) that this vault set aside are not recorded as sent", err)
        rc, out, _err = self.run_tool("status", self.src, "--vault", self.vault, "--json")
        self.assertEqual(rc, 0)
        kept = json.loads(out)["result"]["status"]["kept_unpushed"]
        self.assertEqual([name.startswith("snapshot-kept-") for name in kept], [True])
        self.assertEqual(self.snapshot()[0], 0)
        rc, out, err = self.run_tool("status", self.src, "--vault", self.vault, "--json", "--exit-warnings")
        self.assertEqual((rc, json.loads(out)["result"]["status"]["kept_unpushed"]), (0, []), err)


class TheTimeOfWhatWasStored(_PayloadFixture):
    """W603: the time and size recorded beside a file were those of the disk at the end of the run."""

    def changed_before_the_record(self, change) -> "tuple[int, str, str]":
        real = mtimes.record_mtimes_in_index

        def record(*args, **kw):
            change()
            return real(*args, **kw)

        with unittest.mock.patch.object(mtimes, "record_mtimes_in_index", record):
            return self.snapshot()

    def recorded(self) -> "dict[str, int]":
        return json.loads(_git(self.vault, "show", "snapshot:.seafile-payload/mtimes.json"))["files"]

    def test_a_file_changed_after_it_was_read_shows_as_changed_in_status(self):
        self.assertEqual(self.snapshot()[0], 0)
        path = self.src / "small.txt"
        path.write_bytes(b"version 2\n")
        rc, _out, err = self.changed_before_the_record(lambda: path.write_bytes(b"version 3, saved while the run was at work\n"))
        self.assertEqual(rc, 0, err)
        self.assertIn("1 file(s) changed after they were read, for example small.txt", err)
        self.assertEqual(_git(self.vault, "show", "snapshot:small.txt").strip(), "version 2")
        self.assertNotIn("small.txt", self.recorded())
        rc, out, _err = self.run_tool("status", self.src, "--vault", self.vault, "--json")
        status = json.loads(out)["result"]["status"]
        self.assertEqual(status["changed"] + status["new"], 1, "not 'unchanged'")

    def test_a_file_that_cannot_be_compared_gets_no_time(self):
        """Held, gone, a link's target that is no text, or changed and put back while it was read."""
        self.assertEqual(self.snapshot()[0], 0)
        path = self.src / "small.txt"
        real_open, real_lstat = builtins.open, os.lstat

        def held(name, *args, **kw):
            if str(name).endswith("small.txt"):
                raise PermissionError(13, "held")
            return real_open(name, *args, **kw)

        def another(name, *args, **kw):
            found = real_lstat(name, *args, **kw)
            return types.SimpleNamespace(st_mtime_ns=found.st_mtime_ns + 5, st_size=found.st_size, st_mode=found.st_mode) if str(name).endswith("small.txt") else found
        real = mtimes._changed_since_staged
        for n, (what, fault) in enumerate((("held", unittest.mock.patch.object(builtins, "open", held)), ("no text", unittest.mock.patch.object(builtins, "open", side_effect=UnicodeEncodeError("utf-8", "x", 0, 1, "no"))),
                                           ("put back", unittest.mock.patch.object(mtimes.os, "lstat", another)))):
            with self.subTest(what):
                path.write_bytes(b"version %d\n" % n)
                asked = []

                def look(git_dir, work_tree, *args, fault=fault, asked=asked, path=path):
                    os.utime(path, ns=(1_700_000_000_000_000_000 + len(asked),) * 2)          # git names it, and only its bytes tell
                    asked.append(1)
                    with fault:
                        return real(git_dir, work_tree, *args)
                with unittest.mock.patch.object(mtimes, "_changed_since_staged", look):
                    rc, _out, err = self.snapshot()
                self.assertEqual((rc, asked), (0, [1]), err)
                self.assertNotIn("small.txt", self.recorded())

    def test_a_file_that_only_got_another_time_keeps_its_record(self):
        self.assertEqual(self.snapshot()[0], 0)
        path = self.src / "small.txt"
        path.write_bytes(b"version 2\n")
        when = 1_700_000_000_000_000_000
        rc, _out, err = self.changed_before_the_record(lambda: os.utime(path, ns=(when, when)))
        self.assertEqual(rc, 0, err)
        self.assertNotIn("changed after they were read", err)
        self.assertEqual(self.recorded()["small.txt"], when)


    def test_a_link_that_was_switched_and_a_file_that_became_a_link_show_as_changed(self):
        link, config = self.src / "current", self.src / "config"
        (self.src / "releases").mkdir()
        try:
            os.symlink("releases/1", link)
        except OSError:
            self.skipTest("no links here")
        config.write_bytes(b"a")
        self.assertEqual(self.snapshot()[0], 0)
        self.assertIn("current", self.recorded())

        def switch(path: pathlib.Path, target: str) -> None:
            path.unlink()
            os.symlink(target, path)
        for path, target, moved in ((link, "releases/2", True), (config, "a", True), (link, "releases/2", False)):          # "a" is also what the file held
            with self.subTest(path.name, moved=moved):
                if path is config:
                    config.write_bytes(b"a")
                (self.src / "small.txt").write_bytes(os.urandom(8))
                rc, _out, err = self.changed_before_the_record(lambda path=path, target=target: switch(path, target))
                self.assertEqual(rc, 0, err)
                self.assertEqual(f"for example {path.name}" in err, moved, err)
                self.assertEqual(path.name in self.recorded(), not moved)
                rc, out, _err = self.run_tool("status", self.src, "--vault", self.vault, "--json")
                status = json.loads(out)["result"]["status"]
                self.assertEqual(status["changed"] + status["new"], int(moved))
                self.assertEqual(self.snapshot()[0], 0)


class AFailedRestoreAndTheFolder(_PayloadFixture):
    def test_a_clone_that_was_killed_is_taken_back_and_the_next_run_goes_on(self):
        """A killed git leaves its ``.git``: the run blamed another restore, and every later one found the folder "not empty"."""
        self.assertEqual(self.snapshot()[0], 0)
        (self.case / "empty").mkdir()
        real = e2e_harness._Handler.do_GET

        def slow(handler):
            time.sleep(6)
            return real(handler)
        for name in ("r", "empty"):
            with self.subTest(name), unittest.mock.patch.object(e2e_harness._Handler, "do_GET", slow), unittest.mock.patch.dict(os.environ, {"SEAFILE_SNAPSHOT_STALL_LIMIT": "3"}), \
                    unittest.mock.patch.object(gitrun, "STATUS_INTERVAL", 1), unittest.mock.patch.object(gitrun, "LIVE_STEP", 1):
                rc, _out, err, into = self.restore(name)
                self.assertEqual(rc, 1)
                self.assertIn("Nothing was written to", err)
                self.assertNotIn("Another restore", err)
                self.assertFalse(into.exists() and any(into.iterdir()))
            time.sleep(7)
            self.assertEqual(self.restore(name)[0], 0)

    def stalled(self, then) -> "tuple[int, str, pathlib.Path]":
        """A restore whose clone stalls and is killed.  Its ``.git`` is moved away from git just before (which would delete any part of it), and *then* puts there what the restore finds."""
        real_get, real, real_exit = e2e_harness._Handler.do_GET, gitrun._run, children.Child.__exit__
        over, folder, ours = threading.Event(), self.case / "r" / ".git", self.case / "ours"

        def slow(handler):
            over.wait(30)
            return real_get(handler)

        def leave(child, kind, *exc):
            if kind is not None and folder.exists() and "clone" in child.proc.args:
                folder.rename(ours)
            return real_exit(child, kind, *exc)

        def run(cmd, *args, **kw):
            try:
                return real(cmd, *args, **kw)
            except common.SnapshotError:
                if "clone" in cmd:
                    over.set()
                    folder.parent.mkdir(exist_ok=True)
                    then(folder, ours)
                raise
        with unittest.mock.patch.object(e2e_harness._Handler, "do_GET", slow), unittest.mock.patch.dict(os.environ, {"SEAFILE_SNAPSHOT_STALL_LIMIT": "3"}), \
                unittest.mock.patch.object(children.Child, "__exit__", leave), unittest.mock.patch.object(gitrun, "STATUS_INTERVAL", 1), unittest.mock.patch.object(gitrun, "_run", run):
            rc, _out, err, into = self.restore("r")
        self.assertIn("was killed (stalled?)", err)
        self.assertEqual(rc, 1)
        return rc, err, into

    def test_one_that_git_had_half_deleted_is_taken_back_too(self):
        """W622: ``taskkill`` ends the helper first, git takes that for a failure and deletes its clone, ``config`` first, and is killed at it: 25 of 300 on a busy machine."""
        self.assertEqual(self.snapshot()[0], 0)
        for gone in (("config", "HEAD"), ("HEAD",)):          # Windows deletes by name, Linux in any order
            with self.subTest(gone):
                def half(folder, ours, gone=gone):
                    for name in gone:
                        (ours / name).unlink()
                    ours.rename(folder)
                _rc, err, into = self.stalled(half)
                self.assertIn("Nothing was written to", err)
                self.assertFalse(into.exists())
        self.assertEqual(self.restore("r")[0], 0)

    def test_another_ones_folder_is_left_alone_when_ours_is_gone(self):
        """Ours was deleted whole and another clone begun in its place: with settings of its own, or (killed as well) with none.  Linux gives it the number that ours had."""
        self.assertEqual(self.snapshot()[0], 0)
        for settings in ("[core]\n\tbare = false\n", None):
            with self.subTest(settings):
                def others(folder, ours, settings=settings):
                    number = ours.stat().st_ino
                    remove_tree(ours)
                    tried = [folder.parent / str(n) for n in range(50)]          # until one has the number of ours: ext4 gives it to the next folder made here
                    for one in tried:
                        one.mkdir()
                        if one.stat().st_ino == number:
                            break
                    one.rename(folder)
                    for other in tried:
                        if other.exists():
                            other.rmdir()
                    (folder / "theirs").write_text("x", encoding="ascii")
                    if settings:
                        (folder / "config").write_text(settings, encoding="ascii")
                _rc, err, into = self.stalled(others)
                self.assertIn("holds files that this run did not make", err)
                self.assertTrue((into / ".git" / "theirs").exists())
                remove_tree(into)

    @unittest.skipIf(os.name == "nt", "NTFS never gives a folder's number to another")
    def test_the_folder_is_held_open_until_the_run_is_over(self):
        own = restore_run._OwnClone(self.case)
        (self.case / ".git").mkdir()
        self.assertFalse(own.look())
        (self.case / ".git" / "config").write_text(own.mark, encoding="ascii")
        self.assertTrue(own.look())
        held = own._held
        self.assertEqual(os.fstat(held).st_ino, (self.case / ".git").stat().st_ino)
        own.close()
        self.assertRaises(OSError, os.fstat, held)

    def test_a_clone_that_ends_soon_is_remembered_too(self):
        """The first of the usual looks is a minute after the start."""
        looks: "list[int]" = []
        gitrun._run([sys.executable, "-c", "import time; time.sleep(3)"], status="x", each_look=lambda: looks.append(1) or len(looks) == 2)
        self.assertEqual(len(looks), 2)
        looks.clear()
        with unittest.mock.patch.object(gitrun, "LIVE_STEP", 0.01), unittest.mock.patch.object(gitrun, "STATUS_INTERVAL", 0.5):          # a disk so slow that the first looks see nothing
            gitrun._run([sys.executable, "-c", "import time; time.sleep(3)"], status="x", each_look=lambda: bool(looks.append(1)))
        self.assertGreater(len(looks), 20)

    def test_one_that_was_killed_as_a_whole_is_named_as_an_earlier_restore(self):
        self.assertEqual(self.snapshot()[0], 0)
        real = gitrun._run

        def run(cmd, *args, **kw):
            done = real(cmd, *args, **kw)
            if "clone" in cmd:
                raise KeyboardInterrupt
            return done
        with unittest.mock.patch.object(gitrun, "_run", run), self.assertRaises(KeyboardInterrupt):
            self.restore("k")
        self.assertIn("An earlier restore made it", self.restore("k")[2])

    def test_another_clone_that_began_in_between_is_left_alone(self):
        """W606: git refused the folder, and the failed restore removed the other clone's ``.git``."""
        self.assertEqual(self.snapshot()[0], 0)
        into = self.case / "r"
        into.mkdir()
        real, begun = gitrun._run, []

        def run(cmd, *args, **kw):
            if "clone" in cmd and not begun:
                begun.append(subprocess.run(["git", "clone", "-q", "--no-checkout", self.remote, str(into)], env={**os.environ, **self.env}, capture_output=True).returncode)
            return real(cmd, *args, **kw)

        with unittest.mock.patch.object(gitrun, "_run", run):
            rc, _out, err = self.run_tool("restore", "--remote", self.remote, "--into", into)
        self.assertEqual((rc, begun), (1, [0]))
        self.assertIn("holds files that this run did not make, so it was left as it is", err)
        self.assertNotIn("delete it", err)
        self.assertEqual(_git(into, "rev-parse", "origin/snapshot").strip(), self.remote_ref("refs/heads/snapshot"))

    def test_its_own_clone_is_still_taken_back(self):
        self.assertEqual(self.snapshot()[0], 0)
        rc, _out, err, into = self.restore("r", "--ref", "no-such")
        self.assertEqual(rc, 1)
        self.assertIn("Nothing was written to", err)
        self.assertFalse(into.exists())

    def test_one_that_was_stopped_early_is_named_as_an_earlier_restore(self):
        self.assertEqual(self.snapshot()[0], 0)
        with unittest.mock.patch.object(payload_restore, "mark_restore_pending", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.restore("k")
        rc, _out, err, into = self.restore("k")
        self.assertEqual(rc, 1)
        self.assertIn("An earlier restore made it: if that one did not finish, delete the folder first", err)
        (self.case / "mine").mkdir()
        (self.case / "mine" / "file").write_bytes(b"x")
        self.assertNotIn("An earlier restore", self.restore("mine")[2])
        self.assertTrue(into.is_dir())
        self.assertEqual(restore_run._an_earlier_restore(self.case / "mine"), "")

    def test_a_full_disk_is_named_by_the_folder_that_is_on_it(self):
        self.assertEqual(self.snapshot()[0], 0)
        with unittest.mock.patch.object(SeafileClient, "download_file_to", side_effect=OSError(errno.ENOSPC, "No space left on device")):
            rc, _out, err = self.run_tool("payload", "verify", "all", "--remote", self.remote)
            self.assertEqual(rc, 1)
            self.assertRegex(err, r"the disk is full \(downloading into .*grs-payload-verify-[\w-]+\)")
            err = self.restore("d")[2]
        self.assertIn(f"the disk is full (downloading into {(self.case / 'd' / '.git').resolve()}", err)


class ARefusedPush(_PayloadFixture):
    def test_of_a_vault_that_is_ahead_blames_the_refusal_and_not_the_remote(self):
        """W607: the remote was at an older snapshot of the vault's own, and the run said that its tip is "not built on what this run started from"."""
        self.assertEqual(self.snapshot()[0], 0)
        (self.src / "small.txt").write_bytes(b"not pushed\n")
        self.assertEqual(self.run_tool(self.src, "--vault", self.vault, "--no-push", "--no-payload")[0], 0)
        (self.src / "small.txt").write_bytes(b"next\n")
        real = gitrun.git

        def git(git_dir, work_tree, args, **kw):
            if args[0] == "push":
                return subprocess.CompletedProcess(args, 1, "", "injected")
            return real(git_dir, work_tree, args, **kw)

        real_run = gitrun._run

        def run(cmd, *args, **kw):
            return subprocess.CompletedProcess(cmd, 1, "", "injected") if "push" in cmd else real_run(cmd, *args, **kw)

        with unittest.mock.patch.object(gitrun, "git", git), unittest.mock.patch.object(gitrun, "_run", run):
            rc, _out, err = self.snapshot()
        self.assertEqual(rc, 1)
        self.assertIn("The remote did not take it", err)
        self.assertNotIn("is not built on", err)
        self.assertIsNotNone(remote_ops.recorded_pushed_tip(pathlib.Path(self.vault) / ".git", self.src, "snapshot", self.remote))


del _PayloadFixture

if __name__ == "__main__":
    unittest.main()
