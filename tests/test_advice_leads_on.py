"""What one command advises must be something the next command can do, and what it says of a file must be true of it (scan of the fixes W364 to W489, 2026-12-26)."""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import format1  # noqa: E402
from e2e_harness import SeafileStub, commit_file, init_repo, make_helper_env, run_git, run_helper  # noqa: E402

from git_remote_seafile import backup, doctor2, repair2, repolog, upgrade2  # noqa: E402
from git_remote_seafile.client import SeafileClient  # noqa: E402

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
REPO = "/rep"
URL = f"seafile://testlib{REPO}"


class AdviceLeadsOn(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.stub = SeafileStub().start()
        cls._tmp = tempfile.TemporaryDirectory(prefix="grs-ways-")
        cls.work = pathlib.Path(cls._tmp.name)
        cls.env = make_helper_env(cls.work / "bin", cls.stub.base_url, REPO_ROOT)

    @classmethod
    def tearDownClass(cls):
        cls.stub.stop()
        cls._tmp.cleanup()

    def setUp(self):
        self.stub.reset()
        self.stub.explicit_dirs = True          # as on a real server, a folder made empty is there
        self.client = SeafileClient(server_url=self.stub.base_url, token="e2e-token")
        self.rid = self.client.get_repo_id("testlib")
        self.files = self.stub.files.setdefault(self.rid, {})
        self.src = init_repo(self.work / f"src-{self.id().rsplit('.', 1)[-1]}", self.env)
        commit_file(self.src, "a.txt", "one\n", "first", self.env)
        run_git(["remote", "add", "origin", URL], self.src, self.env)

    def tearDown(self):
        self.stub.explicit_dirs = False

    def pushed(self):
        run_git(["push", "-q", "origin", "main"], self.src, self.env)
        return self.head().state

    def head(self):
        found = repolog.read_head(self.client, self.rid, REPO)
        assert found is not None
        return found

    def command(self, *args, url=URL, check=True):
        done = run_helper([args[0], url, *args[1:]], self.src, self.env, check=check)
        return done.returncode, done.stdout + done.stderr

    def test_a_pack_of_another_size_is_repaired_and_not_only_refused(self):
        """``gc`` and ``push`` refused it and advised ``repair``, which said "run repair again" for ever."""
        for change in (lambda data: b"", lambda data: data + b"\r"):
            with self.subTest(size=len(change(b"1234"))):
                state = self.pushed()
                path = f"{REPO}/objects/pack2/{state.packs[-1].name}"
                self.files[path] = change(self.files[path])
                self.stub.listing_cache.clear()
                code, said = self.command("gc", check=False)
                self.assertEqual(code, 1)
                self.assertIn("a damaged file", said)
                with patch.dict(os.environ, {"GIT_DIR": str(self.src / ".git")}):
                    self.assertIn("damaged packfile(s) were taken out of use", repair2.repair(self.client, self.rid, REPO))
                commit_file(self.src, "a.txt", f"again {len(self.files)}\n", "next", self.env)
                self.pushed()
                self.command("gc")

    def test_an_empty_folder_under_refs_is_not_work_of_an_older_version(self):
        """``gc`` refused it and advised ``upgrade``, which found nothing to take in."""
        self.pushed()
        for folder in ("refs/heads/feature/deep", "refs/tags"):
            self.client.mkdir_p(self.rid, f"{REPO}/{folder}")
        self.command("gc")
        self.client.upload_file(self.rid, f"{REPO}/refs/heads/feature/deep", "x", b"1" * 40, replace=False)
        code, said = self.command("gc", check=False)
        self.assertEqual(code, 1)
        self.assertIn("refs/heads/feature", said, "a file at any depth is still seen")

    def late(self) -> str:
        return " ".join(text for _level, text in doctor2.check(self.client, self.rid, REPO) or () if "payload/objects" in text)

    def test_doctor_blames_no_machine_for_files_the_upgrade_left_or_took_over(self):
        big = b"large" * 50
        sha = hashlib.sha256(big).hexdigest()
        format1.push(self.client, self.rid, REPO, self.src, self.env, ["refs/heads/main"])
        self.client.mkdir_p(self.rid, f"{REPO}/payload/objects/{sha[:2]}")
        self.client.upload_file(self.rid, f"{REPO}/payload/objects/{sha[:2]}", sha, big, replace=False)
        self.client.upload_file(self.rid, f"{REPO}/payload/objects/{sha[:2]}", f"{sha[:2]}{'0' * 62}.part-0a1b2c3d", b"part", replace=False)
        upgrade2.upgrade(self.client, self.rid, REPO, say=lambda text: None)
        self.assertEqual(self.late(), "", "a killed upload of an older version is not a large file")
        repolog.commit(self.client, self.rid, REPO, lambda state: repolog.replace(state, retired=()), started_from=None)          # what ``repair`` does to a retired list that is damaged
        self.assertEqual(self.late(), "", "the index holds its contents: the upgrade took it over")
        other = hashlib.sha256(b"other").hexdigest()
        self.client.mkdir_p(self.rid, f"{REPO}/payload/objects/{other[:2]}")
        self.client.upload_file(self.rid, f"{REPO}/payload/objects/{other[:2]}", other, b"other", replace=False)
        self.assertIn("1 large file(s) (5 bytes)", self.late())

    def test_an_sfblob_store_is_refused_alike_by_every_command(self):
        """The dry run said ok to a push that was then refused, two commands said to push, and git-lfs left a file in the store."""
        url = "seafile://testlib/st"
        self.client.mkdir_p(self.rid, "/st")
        self.client.upload_file(self.rid, "/st", ".seafile-store", b"{}", replace=False)
        before = dict(self.files)
        for extra in (["--dry-run"], []):
            done = run_git(["push", *extra, url, "main"], self.src, self.env, check=False)
            self.assertNotEqual(done.returncode, 0, extra)
            self.assertIn("is an sfblob store", done.stderr)
        for command in ("upgrade", "gc", "repair"):
            code, said = self.command(command, url=url, check=False)
            self.assertNotEqual(code, 0, said)
            self.assertIn("is an sfblob store", said)
        big = self.work / "big"
        big.write_bytes(b"hello")
        oid = hashlib.sha256(b"hello").hexdigest()
        lines = [{"event": "init", "operation": "upload", "remote": "origin", "concurrent": False}, {"event": "upload", "oid": oid, "size": 5, "path": str(big)}, {"event": "terminate"}]
        done = subprocess.run([sys.executable, "-m", "git_remote_seafile", "lfs-transfer", url], input="".join(json.dumps(x) + "\n" for x in lines), text=True, capture_output=True,
                              cwd=self.src, env={**self.env, "PYTHONPATH": str(REPO_ROOT)}, timeout=60)
        self.assertIn("is an sfblob store", done.stdout)
        self.assertEqual(self.files, before)

    def test_a_log_folder_of_the_persons_own_does_not_make_a_backup_a_used_repository(self):
        self.stub.clock = int(time.time())          # without one the stub gives each file the time of the listing, and two listings can lie in two seconds
        self.client.mkdir_p(self.rid, f"{REPO}/log")
        self.client.upload_file(self.rid, f"{REPO}/log", "diary.txt", b"x", replace=False)
        self.client.mkdir_p(self.rid, "/copy/log")
        self.client.upload_file(self.rid, "/copy/log", "diary.txt", b"x", replace=False)
        self.client.upload_file(self.rid, "/copy", backup.DONE_FILE, b"done", replace=False)
        self.assertFalse(backup.used(self.client, self.rid, "/copy"))
        self.client.mkdir_p(self.rid, "/copy/log/0")
        self.client.upload_file(self.rid, "/copy/log/0", "0000000000", b"x", replace=False)
        self.assertTrue(backup.used(self.client, self.rid, "/copy"))


if __name__ == "__main__":
    unittest.main()
