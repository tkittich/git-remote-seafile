"""Guards that broke without a test noticing, found by breaking the package one place at a time (the test scan of 2026-12-27, second pass).

Most have a second check behind them, which is why nothing failed; what each says, and when, is held here."""

from __future__ import annotations

import os
import pathlib
import subprocess
import sys
import unicodedata
import unittest
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_overlay_cli import ADDRESS, _Cli  # noqa: E402
from test_snapshot_payload import _git, _PayloadFixture  # noqa: E402

from git_remote_seafile import snapshot as snap  # noqa: E402
from git_remote_seafile.blob import store as blob_store  # noqa: E402


class TwoFilesOneStoredName(_Cli):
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
        rc, out, err = self.snapshot("--code-remote", "code")
        self.assertEqual(rc, 0, out + err)
        pushed = subprocess.run(["git", "-C", str(code), "for-each-ref"], check=True, capture_output=True).stdout
        self.assertTrue(pushed)
        (self.src / "small.txt").write_bytes(b"changed\n")
        _git(self.src, "commit", "-qam", "more")
        with patch.object(snap.payload_cli, "plan_payload", return_value=(None, {}, None)):          # as every run that ends up with no payload rule
            rc, out, err = self.run_tool(self.src, "--vault", self.vault, "--remote", self.remote, "--code-remote", "code")
        self.assertNotEqual(rc, 0)
        self.assertIn("would stage them into git instead", out + err)
        self.assertEqual(subprocess.run(["git", "-C", str(code), "for-each-ref"], check=True, capture_output=True).stdout, pushed)


class WhatIsCounted(unittest.TestCase):
    def test_two_lists_of_files_that_differ_in_anything_have_two_ids(self):
        one = {"path": "a", "size": 1, "mode": "100644", "sha256": "a" * 64}
        others = [{**one, **change} for change in ({"path": "b"}, {"size": 2}, {"mode": "100755"}, {"sha256": "b" * 64})]
        ids = [snap.manifest_snapshot_id(files) for files in ([], [one], [one, others[0]], *([x] for x in others))]
        self.assertEqual(len(set(ids)), len(ids), ids)

    def test_only_what_is_already_restored_needs_no_room(self):
        import tempfile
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
        import tempfile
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
