"""A source in which a file becomes a folder, or a folder a link, while a run reads it or between two runs (release review 4: W679 to W681)."""
from __future__ import annotations

import os
import pathlib
import shutil
import subprocess
import sys
import unittest
import unittest.mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from test_snapshot_payload import _PayloadFixture  # noqa: E402

from git_remote_seafile.snapshot import payload_cli  # noqa: E402


class WhileTheLargeFilesUpload(_PayloadFixture):
    def _changing(self, change, *options):
        real = payload_cli.run_payload_step

        def step(*args, **kwargs):
            answer = real(*args, **kwargs)
            change()
            return answer
        with unittest.mock.patch.object(payload_cli, "run_payload_step", step):
            return self.snapshot(*options)

    def _refused_and_whole_afterwards(self, change, first, *options):
        rc, out, err = self._changing(change, *options)
        self.assertEqual(rc, 1, out + err)
        self.assertIn(f"were being replaced while the run read the tree (first: {first}); no snapshot was made: run again", err)
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        rc, out, err, into = self.restore("r")
        self.assertEqual(rc, 0, out + err)
        return into

    def test_a_large_file_that_became_a_folder(self):
        big = self.src / "big1.bin"

        def change():
            big.unlink()
            big.mkdir()
            (big / "part.txt").write_bytes(b"x")
        into = self._refused_and_whole_afterwards(change, "big1.bin")
        self.assertEqual((into / "big1.bin" / "part.txt").read_bytes(), b"x")

    def test_a_folder_that_became_a_file(self):
        def change():
            shutil.rmtree(self.src / "sub")
            (self.src / "sub").write_bytes(b"x")
        into = self._refused_and_whole_afterwards(change, "sub/big2.bin", "--payload-skip-changing")
        self.assertEqual((into / "sub").read_bytes(), b"x")

    def test_a_folder_that_became_a_link(self):
        def change():
            shutil.move(str(self.src / "sub"), self.case / "disk2")
            try:
                os.symlink(self.case / "disk2", self.src / "sub", target_is_directory=True)
            except (OSError, NotImplementedError):
                self.skipTest("symlinks need a privilege here")
        self._refused_and_whole_afterwards(change, "sub/big2.bin")

    def test_a_large_file_that_was_gone_and_is_back(self):
        big, data = self.src / "big1.bin", (self.src / "big1.bin").read_bytes()
        real = payload_cli.publish_payload

        def publish(*args, **kwargs):
            answer = real(*args, **kwargs)
            big.write_bytes(data)
            return answer
        real_step = payload_cli.run_payload_step

        def step(*args, **kwargs):
            big.unlink()
            return real_step(*args, **kwargs)
        with unittest.mock.patch.object(payload_cli, "publish_payload", publish), unittest.mock.patch.object(payload_cli, "run_payload_step", step):
            rc, out, err = self.snapshot()
        self.assertEqual(rc, 1, out + err)
        self.assertIn("(first: big1.bin)", err)
        self.assertEqual(self.snapshot()[0], 0)
        self.assertEqual((self.restore("r")[3] / "big1.bin").read_bytes(), data)


class BetweenTwoRuns(_PayloadFixture):
    def test_a_stored_folder_replaced_by_a_link_to_one_with_the_same_names(self):
        """W680: ``current`` -> ``v2``: "beyond a symbolic link", in every run from then on."""
        (self.src / "data").mkdir()
        (self.src / "data" / "s.txt").write_bytes(b"one")
        self.assertEqual(self.snapshot()[0], 0)
        shutil.rmtree(self.src / "data")
        (self.src / "v2").mkdir()
        (self.src / "v2" / "s.txt").write_bytes(b"two, longer")
        try:
            os.symlink("v2", self.src / "data", target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks need a privilege here")
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        listed = self.git_listing()
        self.assertIn("v2/s.txt", listed)
        self.assertIn("data", listed)
        self.assertNotIn("data/s.txt", listed)

    def test_a_file_replaced_by_a_repository_behind_a_link(self):
        """The same path is a folder with its own .git where the link leads."""
        (self.src / "data").mkdir()
        (self.src / "data" / "a").write_bytes(b"one")
        self.assertEqual(self.snapshot()[0], 0)
        shutil.rmtree(self.src / "data")
        (self.src / "v2" / "a").mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(self.src / "v2" / "a")], check=True)
        (self.src / "v2" / "a" / "f.txt").write_bytes(b"two")
        try:
            os.symlink("v2", self.src / "data", target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks need a privilege here")
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("v2/a/f.txt", self.git_listing())

    def git_listing(self):
        from git_remote_seafile.snapshot import gitrun, vault_store
        branch = "snapshot"
        git_dir = vault_store.ensure_vault(self.vault, branch)
        return gitrun.git(git_dir, None, ["ls-tree", "-r", "-z", "--name-only", branch], cwd=self.vault).stdout.split("\0")

    def test_verify_takes_every_size_an_earlier_version_wrote_for_an_object(self):
        """W681: beside the right size a larger one, from before the file shrank; the only copy was called damaged, with the advice to delete it."""
        (self.src / "dup.bin").write_bytes(self.big1)
        real = payload_cli.publish_payload

        def publish(remote, source, manifest, **kwargs):
            answer = real(remote, source, manifest, **kwargs)
            next(item for item in manifest["files"] if item["path"] == "dup.bin")["size"] += 1000
            return answer
        with unittest.mock.patch.object(payload_cli, "publish_payload", publish):
            self.assertIn("push complete", self.snapshot()[1])          # its own look afterwards sees the size, as an earlier version's did not
        rc, out, err = self.run_tool("payload", "verify", "all", "--remote", self.remote)
        self.assertEqual(rc, 0, out + err)
        self.assertNotIn("damaged", out + err)


del _PayloadFixture

if __name__ == "__main__":
    unittest.main()
