"""Guards and answers of the snapshot tool that worked and that no test noticed when they were broken (test scan, 2026-12-27)."""

from __future__ import annotations

import contextlib
import io
import os
import pathlib
import socket
import sys
import tempfile
import time
import unittest
import unittest.mock
from unittest.mock import patch

_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "tools"))
sys.path.insert(0, str(_ROOT / "tests"))

import seafile_snapshot as snap  # noqa: E402
from test_snapshot_payload import _git, _PayloadFixture  # noqa: E402

from git_remote_seafile.snapshot import embedded, first_run, guards, lock, payload_gc_run, payload_restore, payload_upload, restore_only, restore_run, vault_store  # noqa: E402


class _Folder(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(holder.cleanup)
        self.tmp = pathlib.Path(holder.name).resolve()


class ALargeFileThatWentMissingBeforeThePush(_PayloadFixture):
    def test_a_snapshot_whose_large_file_is_nowhere_is_not_pushed(self):
        self.assertEqual(self.snapshot()[0], 0)
        git_dir = self.vault / ".git"
        tip = _git(self.vault, "rev-parse", "snapshot").strip()
        manifest = snap.payload_manifest.load_manifest(git_dir, self.src, tip)
        gone = patch.object(payload_upload, "_remote_objects", return_value={})
        with unittest.mock.patch.dict(os.environ, self.env), gone, patch.object(payload_upload, "_unchanged", return_value=False), \
                patch.object(payload_upload, "_recover_retired", return_value=set()):
            with self.assertRaisesRegex(snap.common.SnapshotError, r"2 payload object\(s\) named by .* missing from the server .*big1\.bin.*Not pushing"):
                payload_upload.verify_payload_before_push(git_dir, self.src, self.remote, None, tip, manifest)

    def test_what_status_says_before_and_after_each_kind_of_change(self):
        status = ("status", self.src, "--vault", self.vault, "--remote", self.remote)
        rc, out, _err = self.run_tool(*status, "--exclude", "no-such-name")
        self.assertEqual(rc, 0)
        self.assertIn("nothing has been snapshotted", out)
        self.assertEqual(self.snapshot()[0], 0)
        self.assertIn("changed since: 0 file(s), 0 new, 0 deleted", self.run_tool(*status)[1])
        big = self.src / "big1.bin"
        before = big.stat()
        big.write_bytes(self.big1 + b"more")
        os.utime(big, ns=(before.st_atime_ns, before.st_mtime_ns))
        rc, out, err = self.run_tool(*status, "--exclude", "no-such-name")
        self.assertIn("changed: big1.bin", out, "only its size tells")
        self.assertIn("no-such-name", out + err, "a misspelt --exclude is said by status too")
        with patch.object(snap.status, "_status_inventory", lambda _g, _s, _e: (["small.txt", ".gitignore", "big1.bin"], [], ["sub"])):
            out = self.run_tool(*status)[1]
        self.assertIn("0 deleted", out, "what is under a folder that cannot be read is not deleted")
        self.assertIn("unreadable: sub/", out)
        self.assertIn("could not be read, so it cannot be told whether they changed", out)
        with patch.object(snap.status, "_status_inventory", lambda _g, _s, _e: (["small.txt", ".gitignore", "big1.bin"], [], ["other"])):
            self.assertIn("deleted: sub/big2.bin", self.run_tool(*status)[1])
        with patch.object(snap.payload_manifest, "load_manifest", return_value=None), patch.object(snap.mtimes, "_recorded_mtimes", return_value={}), \
                patch.object(snap.mtimes, "has_usable_mtimes", return_value=False):
            out = self.run_tool(*status)[1]
        self.assertIn("carries no change records", out)
        self.assertNotIn("changed since:", out)

    def test_status_of_a_vault_without_a_snapshot(self):
        _git(self.case, "init", "-q", str(self.vault))
        rc, out, _err = self.run_tool("status", self.src, "--vault", self.vault, "--remote", self.remote)
        self.assertEqual(rc, 0)
        self.assertRegex(out, "last snapshot : none -- branch .* has no commits yet")


class ALinkThatPointsElsewhere(_Folder):
    def test_the_byte_check_names_it(self):
        _git(self.tmp, "init", "-q", ".")
        blob = self.tmp / "text"
        blob.write_bytes(b"target")
        sha = _git(self.tmp, "hash-object", "-w", "--no-filters", "text").strip()
        _git(self.tmp, "update-index", "--add", "--cacheinfo", f"120000,{sha},link")
        tree = _git(self.tmp, "write-tree").strip()
        for now, wrong in (("target", []), ("elsewhere", ["link"])):
            with self.subTest(now), patch.object(restore_run.os, "readlink", return_value=now):
                self.assertEqual(restore_run.verify_restore(self.tmp, tree), wrong)


class WhatStandsInTheWay(_Folder):
    def test_each_kind_is_called_what_it_is(self):
        (self.tmp / "folder").mkdir()
        (self.tmp / "edited.txt").write_bytes(b"x")
        (self.tmp / "Name.txt").write_bytes(b"x")
        said = lambda name: payload_restore._what_is_in_the_way(self.tmp / name, {}, name)          # noqa: E731
        self.assertEqual(said("folder"), "a folder")
        self.assertIn("edited since the first run", said("edited.txt"))
        self.assertIn("the same as Name.txt", said("name.txt"))
        with patch.object(pathlib.Path, "is_symlink", return_value=True):
            self.assertEqual(said("folder"), "a link")


class ALockOfAnotherMachineWithThisName(_Folder):
    """Two containers with one host name: the pid says nothing here."""

    def setUp(self):
        super().setUp()
        self.lock = lock.VaultLock(self.tmp)
        self.lock.path.write_text(f"{socket.gethostname()} 999999 token elsewhere", encoding="utf-8")

    def test_it_is_never_taken_over(self):
        with patch.object(lock, "machine_token", return_value="here"), patch.object(lock, "lock_from_here", return_value=False), \
                patch.object(lock, "pid_is_alive", return_value=False):
            self.assertFalse(self.lock._reclaim_if_stale())
            self.assertFalse(self.lock._remove_if_still((socket.gethostname(), 999999, "token")))
            with self.assertRaisesRegex(snap.common.SnapshotError, "on another machine or container with this host name"), self.lock:
                pass
        self.assertTrue(self.lock.path.exists())

    def test_a_dead_run_of_this_machine_is_taken_over(self):
        with patch.object(lock, "machine_token", return_value="here"), patch.object(lock, "lock_from_here", return_value=True), \
                patch.object(lock, "pid_is_alive", return_value=False), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertTrue(self.lock._reclaim_if_stale())
        self.assertIn("reclaiming a stale lock left by pid 999999", out.getvalue())

    def test_a_live_process_keeps_it_unless_it_is_another_process_with_that_number(self):
        with patch.object(lock, "machine_token", return_value=None), patch.object(lock, "pid_is_alive", return_value=True), contextlib.redirect_stdout(io.StringIO()):
            for now in ("token", None):
                with self.subTest(now=now), patch.object(lock, "process_start_token", return_value=now):
                    self.assertFalse(self.lock._reclaim_if_stale())
            with patch.object(lock, "process_start_token", return_value="another"):
                self.assertTrue(self.lock._reclaim_if_stale())

    def test_one_with_nothing_in_it_waits_for_its_age(self):
        self.lock.path.write_text("", encoding="utf-8")
        self.assertFalse(self.lock._reclaim_if_stale())
        self.assertTrue(self.lock.path.exists())
        old = time.time() - snap.common._UNPARSEABLE_LOCK_GRACE_SECONDS - 5
        os.utime(self.lock.path, (old, old))
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertTrue(self.lock._reclaim_if_stale())
        self.assertIn("unparseable lock file", out.getvalue())


class AFolderTheSeafileClientSyncs(_Folder):
    def test_no_drill_and_no_maintenance_in_it(self):
        from git_remote_seafile.snapshot import cli
        refused = snap.common.SnapshotError("synced")
        with patch.object(guards, "check_paths_are_unsynced", side_effect=refused), patch.object(tempfile, "mkdtemp", return_value=str(self.tmp / "drill")):
            (self.tmp / "drill").mkdir()
            with self.assertRaisesRegex(snap.common.SnapshotError, "synced"):
                restore_run.restore_drill("seafile://a/b", "snapshot", None, 1, branch_explicit=False)
            self.assertFalse((self.tmp / "drill").exists(), "the folder it made goes again")
            with patch.object(cli.profile, "maintain_vault") as maintain, contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertNotEqual(cli.main(["maintain", "--vault", str(self.tmp)]), 0)
            maintain.assert_not_called()
            self.assertIn("synced", err.getvalue())


class SmallAnswers(_Folder):
    def test_a_path_inside_an_embedded_repository_cannot_be_selected(self):
        with patch.object(restore_only, "_list_tree", return_value={"lib": "160000", "library.txt": "100644"}), patch.object(restore_only, "read_manifest", return_value=None):
            with self.assertRaisesRegex(snap.common.SnapshotError, "is inside an embedded repository"):
                restore_only.select(self.tmp, "HEAD", ["lib/a.txt"])
            restore_only.select(self.tmp, "HEAD", ["library.txt"])

    def test_the_option_to_paste_is_quoted_for_the_shell_it_is_pasted_into(self):
        def option(name, ref):
            with patch.object(payload_gc_run.os, "name", name):
                return payload_gc_run._LostRef(ref, "a" * 40, "deleted").option().removeprefix("--payload-accept-rewrite ")
        self.assertEqual(option("nt", "refs/heads/a"), "refs/heads/a=aaaaaaaaaaaa")
        self.assertEqual(option("nt", "refs/heads/a&b"), '"refs/heads/a&b=aaaaaaaaaaaa"')
        self.assertEqual(option("nt", "refs/heads/a$b"), "'refs/heads/a$b=aaaaaaaaaaaa'")
        self.assertEqual(option("posix", "refs/heads/a&b"), "'refs/heads/a&b=aaaaaaaaaaaa'")

    def test_a_case_pair_is_looked_for_in_every_folder_the_snapshot_holds(self):
        tree = [(str(self.tmp), ["sub", ".git", "Skip"], []), (str(self.tmp / "sub"), [], ["a.txt", "A.txt", "keep.TXT", "KEEP.txt"])]
        walked = []

        def walk(_root, **_k):
            for folder, dirs, files in tree:
                yield folder, dirs, files
                walked.append(list(dirs))

        for name in ("sub", ".git", "Skip"):
            (self.tmp / name).mkdir()
        with patch.object(payload_restore, "walk_long", walk):
            self.assertEqual(vault_store.folder_with_case_pair(self.tmp, ["Skip"]), ("sub", "a.txt", "A.txt"))
            self.assertEqual(walked[0], ["sub"], "neither .git nor what is left out is entered")
            for left_out in ("a.txt", "A.txt"):
                with self.subTest(left_out):
                    self.assertEqual(vault_store.folder_with_case_pair(self.tmp, [f"sub/{left_out}", "Skip"]), ("sub", "keep.TXT", "KEEP.txt"))

    def test_an_exclude_that_reached_deeper_than_it_reads_is_said(self):
        said = embedded.deeper_exclude_note(["private/a", "work/private/b", "work/x/private/c", "other/d"], ["/private"])
        self.assertIn("also left out work/private, work/x/private:", said)
        self.assertEqual(embedded.deeper_exclude_note(["work/private/b"], ["/work/private"]), "")
        self.assertEqual(embedded.deeper_exclude_note(["private/x/private"], ["/private"]), "")

    def test_a_cache_folder_with_anything_else_in_it_is_kept(self):
        cache = self.tmp / "__pycache__"
        (cache / "deep").mkdir(parents=True)
        (cache / "deep" / "a.pyc").write_bytes(b"")
        self.assertIsNone(first_run.why_kept(self.tmp, "__pycache__", []))
        (cache / "deep" / "thesis.txt").write_bytes(b"")
        self.assertIsNotNone(first_run.why_kept(self.tmp, "__pycache__", []))


if __name__ == "__main__":
    unittest.main()
