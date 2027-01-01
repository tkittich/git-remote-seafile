"""Guards that broke without a test noticing, found by breaking the package one place at a time (the test scan of 2026-12-27, second pass).

Most have a second check behind them, which is why nothing failed; what each says, and when, is held here."""

from __future__ import annotations

import contextlib
import io
import os
import pathlib
import subprocess
import sys
import tempfile
import unicodedata
import unittest
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from _helpers import requires_non_ascii_names  # noqa: E402
from test_overlay_cli import ADDRESS, _Cli  # noqa: E402
from test_snapshot_payload import _git, _PayloadFixture  # noqa: E402
import test_upgrade2  # noqa: E402

from git_remote_seafile import cli, upgrade2  # noqa: E402
from git_remote_seafile import snapshot as snap  # noqa: E402
from git_remote_seafile.blob import overlay_ops  # noqa: E402
from git_remote_seafile.blob import store as blob_store  # noqa: E402
from git_remote_seafile.client import SeafileClient  # noqa: E402


class TwoFilesOneStoredName(_Cli):
    @requires_non_ascii_names
    def test_two_spellings_of_one_name_are_refused_and_nothing_is_uploaded(self):
        self.ok("init", ADDRESS)
        name = "caf\u00e9.txt"
        (self.home / "d").mkdir()
        for form, data in (("NFC", b"one"), ("NFD", b"two")):
            (self.home / "d" / unicodedata.normalize(form, name)).write_bytes(data)
        if len(os.listdir(self.home / "d")) != 2:
            self.skipTest("this volume keeps both spellings as one file")
        before = set(self.stub.files[self.rid])
        code, _out, err = self.sf("put", "d")
        self.assertNotEqual(code, 0)
        self.assertIn("would have one stored name", err)
        self.assertEqual(set(self.stub.files[self.rid]), before)


class APayloadVaultWithoutItsFlag(_PayloadFixture):
    def test_the_run_is_refused_before_the_code_repository_is_pushed(self):
        code = self.case / "code.git"
        subprocess.run(["git", "init", "-q", "--bare", str(code)], check=True, capture_output=True)
        _git(self.src, "remote", "add", "code", str(code))
        _git(self.src, "push", "-q", "-u", "code", "main")
        subprocess.run(["git", "init", "-q", str(self.vault)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.vault), "config", "snapshot.coderemote", "code"], check=True, capture_output=True)
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        pushed = subprocess.run(["git", "-C", str(code), "for-each-ref"], check=True, capture_output=True).stdout
        self.assertTrue(pushed)
        (self.src / "small.txt").write_bytes(b"changed\n")
        _git(self.src, "commit", "-qam", "more")
        with patch.object(snap.payload_cli, "plan_payload", return_value=(None, {}, None)):          # as every run that ends up with no payload rule
            rc, out, err = self.run_tool(self.src, "--vault", self.vault, "--remote", self.remote)
        self.assertNotEqual(rc, 0)
        self.assertIn("would stage them into git instead", out + err)
        self.assertEqual(subprocess.run(["git", "-C", str(code), "for-each-ref"], check=True, capture_output=True).stdout, pushed)


class AFolderWhereAFileGoes(_Cli):
    def test_get_says_so_and_leaves_the_folder(self):
        self.ok("init", ADDRESS)
        self.write("a.txt")
        self.ok("put", "a.txt")
        (self.home / "a.txt").unlink()
        self.write("a.txt/mine.txt", b"mine")
        code, _out, err = self.sf("get", "a.txt", "--overwrite")
        self.assertNotEqual(code, 0)
        self.assertIn("is a folder here and a file in the store", err)
        self.assertEqual((self.home / "a.txt" / "mine.txt").read_bytes(), b"mine")


class AnUpgradeBesideAnOlderVersion(test_upgrade2.UpgradeCase):
    def test_branches_written_again_during_the_move_stop_the_upgrade(self):
        move = SeafileClient.rename_dir

        def and_a_push(client, rid, path, new):
            done = move(client, rid, path, new)
            self.files[f"{test_upgrade2.REPO}/refs/heads/late"] = self.sha("main").encode() + b"\n"
            return done
        with patch.object(SeafileClient, "rename_dir", and_a_push), self.assertRaisesRegex(upgrade2.UpgradeError, "wrote refs/ again while it was being moved"):
            upgrade2._rename_refs(self.client, self.rid, test_upgrade2.REPO)

    def test_a_push_of_the_last_hour_is_mentioned_and_an_older_one_is_not(self):
        listed = [{"name": "main", "type": "file", "mtime": 10_000}]
        for now, said in ((10_000 + 120, "something was pushed 2 minute(s) ago"), (10_000 + upgrade2.RECENT + 1, None)):
            with self.subTest(now=now), patch.object(upgrade2, "_listed", return_value=listed), patch.object(self.client, "get_server_time", return_value=now):
                got = upgrade2._just_pushed(self.client, self.rid, test_upgrade2.REPO)
                self.assertTrue(got == said if said is None else (got or "").startswith(said), got)

    def test_repair_by_an_account_that_cannot_see_the_history_writes_nothing(self):
        self.upgrade()
        before = dict(self.files)
        said = io.StringIO()
        with patch.dict(os.environ, self.env), patch.object(SeafileClient, "hidden_history_risk", return_value="this account is not the library's owner"), \
                contextlib.redirect_stderr(said), contextlib.redirect_stdout(said):
            code = cli._cmd_repair([f"seafile://testlib{test_upgrade2.REPO}"])
        self.assertNotEqual(code, 0)
        self.assertIn("run it as the library's owner", said.getvalue())
        self.assertEqual(self.files, before)


class NamesGitCannotHoldTogether(unittest.TestCase):
    def test_a_branch_inside_another_and_one_that_contains_another(self):
        from git_remote_seafile import repolog
        a = "a" * 40
        for held, new, wrong in (("refs/heads/x", "refs/heads/x/y", True), ("refs/heads/x/y", "refs/heads/x", True), ("refs/heads/x", "refs/heads/xy", False)):
            with self.subTest(new=new):
                parent = SimpleNamespace(refs={held: a})
                self.assertEqual(repolog._new_nested_ref(parent, SimpleNamespace(refs={held: a, new: a})), new if wrong else None)


class AnAnswerGitDidNotGive(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.repo = pathlib.Path(folder.name) / "r"
        self.repo.mkdir()
        _git(self.repo, "init", "-q", "-b", "main")
        for name in ("a", "b"):
            (self.repo / name).write_text(name)
        _git(self.repo, "add", ".")
        _git(self.repo, "-c", "user.name=T", "-c", "user.email=t@example.com", "commit", "-q", "-m", "c")

    def test_a_fetched_branch_that_cannot_be_read_is_not_a_new_vault(self):
        """``None`` would say "the remote has no such branch", and the run would start a second history."""
        real = snap.gitrun.git

        def unreadable(git_dir, work_tree, args, **k):
            done = real(git_dir, work_tree, args, **k)
            return subprocess.CompletedProcess(args, 128, "", "bad object") if "FETCH_HEAD^{commit}" in args else done
        fetch = lambda branch="main": snap.branches.fetch_remote_tip(self.repo / ".git", self.repo, str(self.repo), branch)          # noqa: E731
        self.assertEqual(len(fetch() or ""), 40)
        self.assertIsNone(fetch("nothing"))
        with patch.object(snap.gitrun, "git", unreadable), self.assertRaisesRegex(snap.SnapshotError, "could not read what arrived"):
            fetch()

    def test_the_byte_check_of_a_restore_needs_a_hash_for_every_file(self):
        real = snap.gitrun._run
        self.assertEqual(snap.verify_restore(self.repo, "HEAD"), [])
        for why, code, keep in (("could not hash the restored files", 1, 2), ("returned 1 hashes for 2", 0, 1)):
            def broken(cmd, *a, code=code, keep=keep, **k):
                done = real(cmd, *a, **k)
                if "hash-object" in cmd:
                    return subprocess.CompletedProcess(cmd, code, b"\n".join(done.stdout.split()[:keep]) + b"\n", b"")
                return done
            with self.subTest(why), patch.object(snap.gitrun, "_run", broken):
                with self.assertRaises(Exception) as stopped:
                    snap.verify_restore(self.repo, "HEAD")
                self.assertIsInstance(stopped.exception, snap.SnapshotError)          # a sentence, not the traceback of the line behind it
                self.assertIn(why, str(stopped.exception))

    def test_a_branch_that_moved_meanwhile_is_not_overwritten(self):
        def tip():
            return _git(self.repo, "rev-parse", "refs/heads/main").strip()
        was = tip()
        _git(self.repo, "-c", "user.name=T", "-c", "user.email=t@example.com", "commit", "-q", "--allow-empty", "-m", "another run")
        now = tip()
        with self.assertRaises(snap.SnapshotError):
            snap.branches.set_branch(self.repo / ".git", self.repo, "main", was, was)          # decided when it stood at *was*
        self.assertEqual(tip(), now)
        snap.branches.set_branch(self.repo / ".git", self.repo, "main", was, now)
        self.assertEqual(tip(), was)

    def test_a_leftover_pack_that_cannot_be_removed_is_named(self):
        leftover = self.repo / ".git" / "objects" / "pack" / "tmp_pack_Old"
        leftover.write_bytes(b"x")
        os.utime(leftover, (1, 1))
        said = io.StringIO()
        with patch.object(pathlib.Path, "unlink", side_effect=PermissionError(13, "in use")), contextlib.redirect_stdout(said):
            self.assertEqual(snap.sweep_temp_packs(self.repo / ".git"), 0)
        self.assertIn("Warning: could not remove leftover temporary pack file(s): tmp_pack_Old (in use)", said.getvalue())


class WhatIsCounted(unittest.TestCase):
    def test_two_lists_of_files_that_differ_in_anything_have_two_ids(self):
        one = {"path": "a", "size": 1, "mode": "100644", "sha256": "a" * 64}
        others = [{**one, **change} for change in ({"path": "b"}, {"size": 2}, {"mode": "100755"}, {"sha256": "b" * 64})]
        ids = [snap.manifest_snapshot_id(files) for files in ([], [one], [one, others[0]], *([x] for x in others))]
        self.assertEqual(len(set(ids)), len(ids), ids)

    def test_a_delete_frees_only_the_bytes_nothing_else_names_and_each_once(self):
        view = {"d/a": ("h1", 10, 0, False), "d/copy": ("h1", 10, 0, False), "d/shared": ("h2", 20, 0, False), "e": ("h2", 20, 0, False), "dd": ("h3", 40, 0, False)}
        for targets, bytes_ in ((["d"], 10), (["d", "e"], 30), (["e"], 0), (["d/a"], 0), (["dd"], 40)):
            with self.subTest(targets):
                self.assertEqual(overlay_ops.unique_bytes(view, targets), bytes_)

    def test_only_what_is_already_restored_needs_no_room(self):
        with tempfile.TemporaryDirectory() as tmp:
            into = pathlib.Path(tmp)
            (into / "whole").write_bytes(b"12345")
            (into / "short").write_bytes(b"1")
            files = [{"path": name, "size": 5} for name in ("whole", "short", "absent")]
            for free, fits in ((10 ** 12, True), (9, False)):
                with self.subTest(free=free), patch.object(snap.payload_guards.shutil, "disk_usage", return_value=SimpleNamespace(free=free)):
                    said = snap.payload_guards.restore_space_problem(files, into, allow_low_disk=False)
                    self.assertEqual(said is None, fits, said)

    def test_a_link_out_of_the_restore_carries_no_file_time(self):
        import json
        with tempfile.TemporaryDirectory() as tmp:
            into, outside = pathlib.Path(tmp) / "into", pathlib.Path(tmp) / "outside"
            (into / ".seafile-payload").mkdir(parents=True)
            outside.mkdir()
            (outside / "f").write_bytes(b"not ours")
            os.utime(outside / "f", ns=(10 ** 18, 10 ** 18))
            try:
                os.symlink(outside, into / "link", target_is_directory=True)
            except OSError:
                self.skipTest("this account cannot make links")
            (into / ".seafile-payload" / "mtimes.json").write_text(json.dumps({"format": 1, "files": {"link/f": 5 * 10 ** 17}}), encoding="utf-8")
            self.assertEqual(snap.mtimes.apply_recorded_mtimes(into), (0, 1))
            self.assertEqual((outside / "f").stat().st_mtime_ns, 10 ** 18)


class AStoreBesideAVault(unittest.TestCase):
    def test_a_store_under_the_view_folder_of_a_vault_is_refused(self):
        """A payload view replaces that folder, and would take the store with it."""
        listings = {"/v": [{"name": "refs", "type": "dir"}], "/plain": [{"name": "photos", "type": "dir"}]}
        for root, refused in (("/v-view/files", True), ("/v-view", True), ("/plain-view/files", False), ("/-view", False), ("/v/payload", True)):
            store = SimpleNamespace(root=root, _list=lambda path: listings.get(path, []))
            with self.subTest(root=root):
                if refused:
                    with self.assertRaisesRegex(blob_store.StoreError, "hoose another folder"):
                        blob_store.Store._refuse_vault_neighbours(store)
                else:
                    blob_store.Store._refuse_vault_neighbours(store)


if __name__ == "__main__":
    unittest.main()
