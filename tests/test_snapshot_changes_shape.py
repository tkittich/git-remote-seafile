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

from git_remote_seafile.snapshot import hashing, payload_cli, prewrite, vault_store  # noqa: E402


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

    @unittest.skipUnless(os.name == "nt", "a disk that folds names")
    def test_a_folder_that_became_a_file_in_other_case(self):
        def change():
            shutil.rmtree(self.src / "sub")
            (self.src / "SUB").write_bytes(b"x")
        into = self._refused_and_whole_afterwards(change, "sub/big2.bin", "--payload-skip-changing")
        self.assertEqual((into / "SUB").read_bytes(), b"x")

    @unittest.skipUnless(os.name == "nt", "a disk that folds names")
    def test_a_folder_that_became_a_file_in_other_case_with_an_accent(self):
        """W697: git folds A to Z alone, the disk every letter."""
        (self.src / "sub").rename(self.src / "\u00dcx")

        def change():
            shutil.rmtree(self.src / "\u00dcx")
            (self.src / "\u00fcx").write_bytes(b"x")
        into = self._refused_and_whole_afterwards(change, "\u00dcx/big2.bin", "--payload-skip-changing")
        self.assertEqual((into / "\u00fcx").read_bytes(), b"x")

    def test_two_names_the_disk_keeps_apart_are_no_change(self):
        """Large ones beside small ones, in letters Python takes for one and the disk does not (Turkish, the two kinds of mu)."""
        for large, small in (("s\u0131n\u0131r.dat", "sinir.dat"), ("5\u00b5m.dat", "5\u03bcm.dat"), ("stra\u00dfe/a.dat", "strasse/a.dat")):
            for name, body in ((large, os.urandom(300_000)), (small, b"x")):
                (self.src / name).parent.mkdir(exist_ok=True)
                (self.src / name).write_bytes(body)
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)

    @unittest.skipUnless(os.name == "nt", "a disk that folds names")
    def test_a_large_file_that_became_a_folder_in_other_case(self):
        shutil.copy(self.src / "big1.bin", self.src / "BIG3.bin")

        def change():
            (self.src / "BIG3.bin").unlink()
            (self.src / "big3.bin").mkdir()
            (self.src / "big3.bin" / "part.txt").write_bytes(b"x")
        self._refused_and_whole_afterwards(change, "BIG3.bin")

    def test_small_files_that_went_between_the_list_and_the_staging_are_named(self):
        real = prewrite.prewrite_objects
        (self.src / "photos").mkdir()
        (self.src / "photos" / "p.txt").write_bytes(b"p")

        def renamed(*args, **kwargs):
            answer = real(*args, **kwargs)
            (self.src / "photos").rename(self.src / "photos2")
            return answer
        with unittest.mock.patch.object(prewrite, "prewrite_objects", renamed):
            rc, out, err = self.snapshot("--exclude", "nothing-of-this-name")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("1 file(s) were there when the run listed the tree and not when it stored them, and are not in this snapshot (first: photos/p.txt)", out)

    @unittest.skipIf(os.name == "nt", "no execute bit")
    def test_the_mode_is_read_with_the_bytes(self):
        real = hashing.run_hashing

        def made_runnable(*args, **kwargs):
            os.chmod(self.src / "big1.bin", 0o755)
            return real(*args, **kwargs)
        with unittest.mock.patch.object(hashing, "run_hashing", made_runnable):
            self.assertEqual(self.snapshot()[0], 0)
        into = self.restore("r")[3]
        self.assertTrue(os.stat(into / "big1.bin").st_mode & 0o100)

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


class WhileARestoreClones(_PayloadFixture):
    """The folder was empty when the restore began; the clone takes hours, and somebody saves a file there."""

    def _restore_while(self, files, *options):
        real = vault_store.ensure_byte_exact

        def after_the_clone(into, *args, **kwargs):
            for name, data in files.items():
                (into / name).parent.mkdir(parents=True, exist_ok=True)
                (into / name).write_bytes(data)
            return real(into, *args, **kwargs)
        with unittest.mock.patch.object(vault_store, "ensure_byte_exact", after_the_clone):
            return self.restore("r", *options)

    def setUp(self):
        super().setUp()
        (self.src / "docs").mkdir()
        (self.src / "docs" / "small.txt").write_bytes(b"the snapshot's")
        (self.src / "other.txt").write_bytes(b"other")
        self.assertEqual(self.snapshot()[0], 0)

    def test_a_file_where_one_of_the_snapshot_goes_is_kept(self):
        for name in ("docs/small.txt", "docs", "other.txt/inside.txt", "sub/big2.bin", "sub"):
            with self.subTest(name=name):
                rc, out, err, into = self._restore_while({name: b"mine", "mine.txt": b"also mine"})
                self.assertEqual(rc, 1, out + err)
                self.assertIn(f"while this restore was cloning, where files of the snapshot go (first: {name})", err)
                self.assertNotIn("delete it", err)
                self.assertNotIn("delete the folder", "".join(self.restore("r")[1:3]))          # nor the next run
                self.assertEqual(((into / name).read_bytes(), (into / "mine.txt").read_bytes()), (b"mine", b"also mine"))
                shutil.rmtree(into, onerror=self._writable)

    @staticmethod
    def _writable(func, path, _exc):
        os.chmod(path, 0o700)
        func(path)

    @unittest.skipUnless(os.name == "nt", "junctions")
    def test_a_junction_is_not_written_through(self):
        theirs = self.case / "theirs"
        theirs.mkdir()
        (theirs / "small.txt").write_bytes(b"mine")
        real = vault_store.ensure_byte_exact

        def after_the_clone(into, *args, **kwargs):
            subprocess.run(["cmd", "/c", "mklink", "/J", str(into / "docs"), str(theirs)], check=True, stdout=subprocess.DEVNULL)
            return real(into, *args, **kwargs)
        with unittest.mock.patch.object(vault_store, "ensure_byte_exact", after_the_clone):
            rc, out, err, into = self.restore("r")
        os.rmdir(into / "docs")
        self.assertEqual((rc, (theirs / "small.txt").read_bytes()), (1, b"mine"), out + err)

    def test_a_part_of_the_snapshot_too(self):
        rc, out, err, into = self._restore_while({"docs/small.txt": b"mine"}, "--only", "docs")
        self.assertEqual((rc, (into / "docs" / "small.txt").read_bytes()), (1, b"mine"), out + err)

    def test_a_file_that_is_not_in_the_way_stops_nothing(self):
        rc, out, err, into = self._restore_while({"mine.txt": b"mine", ".DS_Store": b"x", "docs/mine.txt": b"mine"})
        self.assertEqual((rc, (into / "mine.txt").read_bytes(), (into / "docs" / "small.txt").read_bytes()), (0, b"mine", b"the snapshot's"), out + err)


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
