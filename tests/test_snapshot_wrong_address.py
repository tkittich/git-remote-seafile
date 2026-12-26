"""``restore``, ``drill`` and the payload tools pointed at the wrong place: the code repository, or an address with nothing at it."""

from __future__ import annotations

import pathlib
import subprocess
import sys
import tempfile
import unittest
import unittest.mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_snapshot_payload import _git, _PayloadFixture, snap  # noqa: E402
from test_snapshot_tool import _SnapshotFixture  # noqa: E402

from git_remote_seafile import upgrade2  # noqa: E402
from git_remote_seafile.client import SeafileAPIError, SeafileClient  # noqa: E402


class ARepositoryThatIsNoVault(_SnapshotFixture):
    """The remote is a code repository: ``main``, and no snapshot was ever pushed to it."""

    def setUp(self):
        super().setUp()
        self.push_code()

    def push_code(self, *branches: str) -> None:
        for branch in branches:
            _git(self.code, "branch", branch)
        subprocess.run(["git", "push", "-q", str(self.remote), "--all"], cwd=self.code, check=True, capture_output=True)

    def refused(self, *command: object) -> str:
        rc, out, err = self.run_tool(*command, "--remote", self.remote)
        self.assertEqual(rc, 1, out + err)
        self.assertIn("is not a snapshot vault", err)
        self.assertNotIn("byte-exact", out)
        return err

    def test_a_drill_does_not_pass_on_it(self):
        self.assertIn("(branches: main)", self.refused("drill"))

    def test_a_restore_refuses_it_and_the_ref_it_names_restores_the_branch(self):
        err = self.refused("restore", "--into", self.tmp / "refused")
        self.assertIn("name it with --ref main", err)
        rc, out, err = self.restore_to(self.restored, "--ref", "main")
        self.assertEqual(rc, 0, out + err)
        self.assertEqual((self.restored / "README.md").read_bytes(), b"hello\n")

    def test_several_branches_are_not_offered_as_snapshots(self):
        self.push_code("dev")
        self.assertIn("(branches: dev, main)", self.refused("drill"))

    def test_an_explicit_ref_may_name_any_branch_and_a_commit_before_it(self):
        (self.code / "README.md").write_bytes(b"second\n")
        _git(self.code, "commit", "-qam", "second")
        self.push_code("dev")
        for ref, content in (("dev", b"second\n"), ("dev~1", b"hello\n")):
            with self.subTest(ref=ref):
                into = self.tmp / ref
                rc, out, err = self.restore_to(into, "--ref", ref)
                self.assertEqual(rc, 0, out + err)
                self.assertEqual((into / "README.md").read_bytes(), content)

    def test_an_explicit_branch_restores_too(self):
        rc, out, err = self.run_tool("drill", "--remote", self.remote, "--branch", "main")
        self.assertEqual(rc, 0, out + err)


class AVaultWhoseBranchHasAnotherName(_SnapshotFixture):
    def test_its_only_branch_is_still_found(self):
        self.assertEqual(self.snapshot("--remote", self.remote, "--branch", "nightly", "--message", "before the holidays")[0], 0)
        rc, out, err = self.run_tool("drill", "--remote", self.remote)
        self.assertEqual(rc, 0, out + err)
        self.assertIn("restoring its only branch 'nightly'", out)

    def test_a_snapshot_from_before_the_version_trailer_counts(self):
        _git(self.code, "checkout", "-q", "-b", "nightly")
        _git(self.code, "commit", "-q", "--allow-empty", "-m", "snapshot 2026-09-01T02:30:00+07:00 on laptop")
        subprocess.run(["git", "push", "-q", str(self.remote), "nightly"], cwd=self.code, check=True, capture_output=True)
        rc, out, err = self.run_tool("drill", "--remote", self.remote)
        self.assertEqual(rc, 0, out + err)


class NothingAtTheAddress(_PayloadFixture):
    """A typing mistake in the address: git clones "an empty repository" with exit 0, and the run went on with it."""

    def setUp(self):
        super().setUp()
        self.typo = "seafile://testlib/pvualt"
        self.scratch = self.case / "tmp"
        self.scratch.mkdir()

    def run_there(self, *command: object) -> tuple[int, str, str]:
        with unittest.mock.patch.object(tempfile, "tempdir", str(self.scratch)):
            return self.run_tool(*command, "--remote", self.typo)

    def test_every_command_says_so_and_leaves_no_folder(self):
        into = self.case / "new" / "deeper" / "back"
        for command in (("restore", "--into", into), ("restore", "--into", into, "--ref", "snapshot~1"), ("restore", "--into", into, "--branch", "x"),
                        ("drill",), ("payload", "verify"), ("payload", "gc")):
            with self.subTest(command=command):
                rc, out, err = self.run_there(*command)
                self.assertEqual(rc, 1, out + err)
                self.assertIn(f"nothing is at {self.typo}", err)
                self.assertNotIn("upgrade", err)
                self.assertEqual(list(self.scratch.iterdir()), [])
                self.assertFalse((self.case / "new").exists())
        self.assertEqual([k for k in self.server_files() if "pvualt" in k], [])

    def test_the_command_it_advises_shows_the_right_address(self):
        self.assertEqual(self.snapshot()[0], 0)
        rc, out, err = self.run_tool("status", "--source", self.src, "--vault", self.vault)
        self.assertEqual(rc, 0, out + err)
        self.assertIn(self.remote, out)

    def test_an_empty_folder_that_was_there_stays_and_can_be_used_again(self):
        into = self.case / "mine"
        into.mkdir()
        self.assertEqual(self.run_there("restore", "--into", into)[0], 1)
        self.assertEqual(list(into.iterdir()), [])
        self.assertEqual(self.snapshot()[0], 0)
        rc, out, err = self.run_tool("restore", "--remote", self.remote, "--into", into)
        self.assertEqual(rc, 0, out + err)

    def test_a_mistyped_branch_ref_or_path_leaves_nothing_either(self):
        self.assertEqual(self.snapshot()[0], 0)
        for option in (("--branch", "snapshto"), ("--ref", "no-such-tag"), ("--only", "no-such-file")):
            with self.subTest(option=option):
                into = self.case / "back"
                rc, out, err = self.run_tool("restore", "--remote", self.remote, "--into", into, *option)
                self.assertEqual(rc, 1, out + err)
                # Resolved: a Windows runner's temporary folder is a short (8.3) path, and the message names the long one.
                self.assertIn(f"Nothing was written to {into.resolve()}", err)
                self.assertFalse(into.exists())

    def test_a_folder_that_got_a_file_is_not_touched(self):
        into = self.case / "new" / "back"
        (into / ".git").mkdir(parents=True)
        (into / "kept.txt").write_bytes(b"x")
        self.assertFalse(snap.restore_run._take_back(into, self.case / "new"))
        self.assertTrue((into / ".git").is_dir())
        self.assertTrue((into / "kept.txt").is_file())


class AFolderWithoutALog(_PayloadFixture):
    """``payload gc`` where the log holds no entry: it says what ``upgrade`` would say of the same folder (restore review, 2026-12-27)."""

    def put(self, path: str, data: bytes = b"x") -> None:
        client = SeafileClient(server_url=self.stub.base_url, token="e2e-token")
        folder, _, name = path.rpartition("/")
        client.mkdir_p(client.get_repo_id("testlib"), folder)
        client.upload_file(client.get_repo_id("testlib"), folder, name, data, replace=True)

    def gc(self) -> str:
        rc, out, err = self.run_tool("payload", "gc", "--remote", self.remote)
        self.assertEqual(rc, 1, out + err)
        return err

    def test_a_log_folder_with_an_entry_that_was_set_aside_and_no_more_is_nothing(self):
        self.put("/pvault/log/0/0000000002.stray-7523fb4e")
        err = self.gc()
        self.assertIn(f"nothing is at {self.remote}", err)
        self.assertNotIn("upgrade", err)

    def test_a_repository_of_an_older_version_is_sent_to_upgrade(self):
        self.put("/pvault/refs/heads/snapshot", b"1" * 40 + b"\n")
        self.assertIn(f"'git-remote-seafile upgrade {self.remote}'", self.gc())

    def test_a_log_that_was_there_and_is_gone_is_not_nothing(self):
        self.put("/pvault/lists2/index-2-7b49ac58")
        err = self.gc()
        self.assertIn("a log was here and is gone", err)
        self.assertNotIn("nothing is at", err)

    def test_a_log_whose_entries_cannot_be_read_stays_an_error(self):
        self.put("/pvault/log/0/0000000000", b"damaged")
        self.put("/pvault/log/0/0000000001", b"damaged too")
        err = self.gc()
        self.assertNotIn("nothing is at", err)
        self.assertIn("log entr", err)

    def test_a_folder_that_cannot_be_listed_is_not_nothing(self):
        self.put("/pvault/log/0/0000000002.stray-7523fb4e")
        with unittest.mock.patch.object(upgrade2, "describe", side_effect=SeafileAPIError("HTTP 502")):
            err = self.gc()
        self.assertNotIn("nothing is at", err)
        self.assertIn("looking for the repository failed", err)


if __name__ == "__main__":
    unittest.main()
