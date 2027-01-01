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
from _helpers import requires_non_ascii_names  # noqa: E402
from test_snapshot_payload import _PayloadFixture  # noqa: E402

from git_remote_seafile.snapshot import branches, common, first_run, gitrun, hashing, payload_cli, payload_upload, prewrite, restore_run, run_settings, stage, vault_store  # noqa: E402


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

    @requires_non_ascii_names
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
        self.assertIn("1 file(s) were there when the run listed the tree and not when it stored them, and are not in this snapshot under that name (first: photos/p.txt)", out)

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


@requires_non_ascii_names
class WhileARestoreWrites(_PayloadFixture):
    """W698: the look for files in the way was before git wrote for minutes, and git wrote over what was saved meanwhile."""

    def setUp(self):
        super().setUp()
        (self.src / "docs").mkdir()
        (self.src / "docs" / "small.txt").write_bytes(b"the snapshot's")
        (self.src / "docs" / "\u00e9 \u2028.txt").write_bytes(b"odd name")
        (self.src / "last.txt").write_bytes(b"last")
        self.assertEqual(self.snapshot()[0], 0)

    def _restore_while(self, files, *options):
        real = restore_run._refuse_to_write_over

        def and_then(repo, *args):
            real(repo, *args)
            for name, data in files.items():
                (repo / name).parent.mkdir(parents=True, exist_ok=True)
                (repo / name).write_bytes(data)
        with unittest.mock.patch.object(restore_run, "_refuse_to_write_over", and_then):
            return self.restore("r", *options)

    def test_a_file_saved_meanwhile_is_kept(self):
        for name, options in (("docs/small.txt", ()), ("docs/\u00e9 \u2028.txt", ()), ("docs", ()), ("docs/small.txt", ("--only", "docs"))):
            with self.subTest(name=name, options=options):
                rc, out, err, into = self._restore_while({name: b"mine"}, *options)
                self.assertEqual((rc, (into / name).read_bytes()), (1, b"mine"), out + err)
                self.assertIn(f"while this restore was writing, where files of the snapshot go (first: {name})", err)
                self.assertNotIn("delete", err)
                shutil.rmtree(into, onerror=WhileARestoreClones._writable)

    def test_a_file_saved_meanwhile_is_told_from_what_git_says_not_from_its_exit_code(self):
        """W704: before Git 2.30 ``checkout-index --stdin`` ends with 0 when it could not write a file, and the advice was to delete the folder that holds the person's own."""
        real = gitrun._run

        def old_git(args, **kwargs):
            done = real(args, **kwargs)
            return subprocess.CompletedProcess(done.args, 0, done.stdout, done.stderr) if "--stdin" in args and "checkout-index" in args else done
        with unittest.mock.patch.object(gitrun, "_run", old_git):
            rc, out, err, into = self._restore_while({"docs/small.txt": b"mine"}, "--only", "docs")
        self.assertEqual((rc, (into / "docs/small.txt").read_bytes()), (1, b"mine"), out + err)
        self.assertIn("while this restore was writing", err)
        self.assertNotIn("delete", err)

    def _in_the_way(self, names, saved, *, folds):
        """git itself writes a tree of *names* that no disk here need hold, with the file *saved* put there first."""
        repo = self.case / "by-hand"
        repo.mkdir()

        def run(*args, **kwargs):
            return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, **kwargs).stdout
        run("init", "-q")
        run("config", "core.ignorecase", "true" if folds else "false")
        blob = run("hash-object", "-w", "--stdin", input=b"the snapshot's").decode().strip()
        run("update-index", "-z", "--add", "--index-info", input="".join(f"100644 {blob}\t{name}\0" for name in names).encode())
        (repo / saved).write_bytes(b"mine")
        with self.assertRaisesRegex(restore_run._InTheWay, "while this restore was writing"):
            restore_run._write_out(repo, "HEAD", None)
        self.assertEqual((repo / saved).read_bytes(), b"mine")
        shutil.rmtree(repo, onerror=WhileARestoreClones._writable)

    def test_names_that_meet_put_no_other_file_at_risk(self):
        """A file and a folder of one name on this disk end git at once, and everything was written again, over what was saved too."""
        self._in_the_way(["A", "a/x", "z"], "z", folds=True)
        self._in_the_way(["Foo.txt", "foo.txt"], "foo.txt", folds=False)          # a disk that keeps them apart
        self._in_the_way(["photos/Thumbs.db"], "photos", folds=True)

    def test_another_failure_is_not_hidden_by_a_file_managers_file(self):
        real = gitrun._run

        def run(args, **kwargs):
            done = real(args, **kwargs)
            if "checkout-index" in args and "-f" not in args:
                return subprocess.CompletedProcess(args, 128, b"error: unable to create file docs/small.txt: Permission denied\n")
            return done
        (self.src / "Thumbs.db").write_bytes(b"x")
        self.assertEqual(self.snapshot()[0], 0)
        with unittest.mock.patch.object(gitrun, "_run", run):
            rc, out, err, _into = self._restore_while({"Thumbs.db": b"new"})
        self.assertEqual(rc, 1, out + err)
        self.assertIn("Permission denied", err)

    def test_what_a_file_manager_puts_there_stops_nothing(self):
        (self.src / "docs" / "Thumbs.db").write_bytes(b"the snapshot's own")
        self.assertEqual(self.snapshot()[0], 0)
        rc, out, err, into = self._restore_while({"docs/Thumbs.db": b"new"})
        self.assertEqual((rc, (into / "docs" / "Thumbs.db").read_bytes()), (0, b"the snapshot's own"), out + err)

    def test_git_sees_a_clean_tree_afterwards(self):
        rc, out, err, into = self.restore("r")
        self.assertEqual(rc, 0, out + err)
        said = subprocess.run(["git", "-C", str(into), "status", "--porcelain", "-uno"], capture_output=True, check=True).stdout
        self.assertEqual(said, b"")


class ARunThatFails(_PayloadFixture):
    """W699: an ``--exclude`` typed on a run that failed was forgotten, and the next run with nothing typed uploaded the private file."""

    def _push_lost(self):
        real = gitrun.git

        def git(git_dir, work_tree, args, **kwargs):
            if args[0] == "push":
                return subprocess.CompletedProcess(args, 1, "", "connection lost")
            return real(git_dir, work_tree, args, **kwargs)
        return unittest.mock.patch.object(gitrun, "git", git)

    def _excludes(self):
        return subprocess.run(["git", "-C", str(self.vault), "config", "--get-all", "snapshot.exclude"], capture_output=True, text=True).stdout.split("\n")[:-1]

    def test_its_excludes_are_remembered(self):
        self.assertEqual(self.snapshot("--exclude", "tmp")[0], 0)
        (self.src / "private").mkdir()
        (self.src / "private" / "key.txt").write_bytes(b"secret")
        for options in (("--dry-run",), ("--no-push", "--no-payload")):
            rc, out, err = self.run_tool(self.src, "--vault", self.vault, "--exclude", "tmp", "--exclude", "other", *options)
            self.assertEqual(rc, 0, out + err)
            self.assertEqual(self._excludes(), ["tmp"], options)
        with self._push_lost():
            self.assertEqual(self.snapshot("--exclude", "tmp", "--exclude", "private", "--exclude", "/top")[0], 1)
        self.assertEqual(self._excludes(), ["tmp", "private", "/top"])
        rc, out, err = self.run_tool(self.src, "--vault", self.vault)
        self.assertEqual(rc, 0, out + err)
        listed = subprocess.run(["git", "-C", str(self.vault), "ls-tree", "-r", "--name-only", "snapshot"], capture_output=True, text=True, check=True).stdout
        self.assertIn("small.txt", listed)
        self.assertNotIn("private/key.txt", listed)

    def test_its_excludes_are_remembered_when_the_walk_over_the_source_stops_it(self):
        """W703: a file that is only in the cloud, or Ctrl-C, ended the run before they were kept."""
        self.assertEqual(self.snapshot("--exclude", "tmp")[0], 0)
        for number, stop in enumerate((common.SnapshotError("1 payload file(s) are cloud placeholders"), KeyboardInterrupt())):
            with self.subTest(stop=stop), unittest.mock.patch.object(payload_upload, "find_payload_files", side_effect=stop):
                try:
                    rc = self.snapshot("--exclude", "tmp", "--exclude", f"private{number}")[0]
                except KeyboardInterrupt:
                    rc = 130
                self.assertNotEqual(rc, 0)
                self.assertIn(f"private{number}", self._excludes())
        self.assertEqual(self._excludes(), ["tmp", "private0", "private1"])

    def test_a_command_line_that_is_refused_is_remembered_in_nothing(self):
        self.assertEqual(self.snapshot("--exclude", "tmp")[0], 0)
        for wrong in (("--branch", "HEAD"), ("--no-push", "--remote", self.remote)):
            rc, _out, err = self.run_tool(self.src, "--vault", self.vault, "--exclude", "small.txt", *wrong)
            self.assertNotEqual(rc, 0, err)
            self.assertEqual(self._excludes(), ["tmp"], wrong)

    def test_a_run_stopped_in_any_walk_remembers_its_excludes(self):
        """W718: the walk for ``--default-excludes`` comes first, and a first run had no vault yet to remember them in."""
        with unittest.mock.patch.object(payload_upload, "find_payload_files", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.snapshot("--exclude", "tmp")
        self.assertEqual(self._excludes(), ["tmp"])
        self.assertEqual(self.snapshot("--default-excludes")[0], 0)
        with unittest.mock.patch.object(first_run, "scan_first_run_candidates", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.snapshot("--exclude", "tmp", "--exclude", "private")
        self.assertEqual(self._excludes(), ["tmp", "private"])
        with unittest.mock.patch.object(stage, "source_tracked_paths", side_effect=common.SnapshotError("git could not read the repository")):
            self.assertEqual(self.snapshot("--exclude", "tmp", "--exclude", "private", "--exclude", "more")[0], 1)
        self.assertEqual(self._excludes(), ["tmp", "private", "more"])

    def test_the_excludes_of_a_first_run_are_remembered_when_it_stops_at_its_identity(self):
        with unittest.mock.patch.object(vault_store, "ensure_identity", side_effect=common.SnapshotError("no identity")):
            self.assertEqual(self.snapshot("--exclude", "private")[0], 1)
        self.assertEqual(self._excludes(), ["private"])

    def test_a_server_that_does_not_answer(self):
        self.assertEqual(self.snapshot("--exclude", "tmp")[0], 0)
        with unittest.mock.patch.object(branches, "fetch_remote_tip", side_effect=common.SnapshotError("no answer")):
            self.assertEqual(self.snapshot("--exclude", "tmp", "--exclude", "private", "--default-excludes")[0], 1)
        self.assertEqual(self._excludes(), ["tmp", "private"])
        self.assertEqual(subprocess.run(["git", "-C", str(self.vault), "config", "snapshot.defaultexcludes"], capture_output=True, text=True).stdout, "true\n")

    def test_two_spellings_of_one_name_are_both_remembered(self):
        """W721: as patterns ``/private`` and ``private`` compare equal, and the first was kept: the next bare run uploaded ``sub/private``."""
        self.assertEqual(self.snapshot("--exclude", "private")[0], 0)
        for typed in (("/private", "private"), ("private", "/private")):
            self.assertEqual(self.snapshot("--exclude", typed[0], "--exclude", typed[1])[0], 0)
            self.assertEqual(sorted(self._excludes()), ["/private", "private"])
        (self.src / "new.txt").write_bytes(b"new")
        self.assertEqual(self.run_tool(self.src, "--vault", self.vault)[0], 0)
        self.assertEqual(sorted(self._excludes()), ["/private", "private"])

    def test_what_a_run_takes_out_waits_for_a_complete_one(self):
        self.assertEqual(self.snapshot("--exclude", "tmp")[0], 0)
        (self.src / "new.txt").write_bytes(b"new")
        with self._push_lost():
            self.assertEqual(self.snapshot("--exclude", "private")[0], 1)
        self.assertEqual(self._excludes(), ["tmp", "private"])
        self.assertEqual(self.snapshot("--exclude", "private")[0], 0)
        self.assertEqual(self._excludes(), ["private"])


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


class ARepositoryOfThePersonsOwn(_PayloadFixture):
    """W717: ``<source>-vault`` is the default name of the vault, and a clone of that name was taken for it: its index was replaced,
    what was staged there pruned, and the next commit deleted every file."""

    def _git(self, *args: str) -> str:
        return subprocess.run(["git", "-C", str(self.own), *args], capture_output=True, text=True, check=True).stdout

    def setUp(self):
        super().setUp()
        self.own = self.case / "own"
        self.own.mkdir()
        self._git("init", "-q")
        self._git("symbolic-ref", "HEAD", "refs/heads/main")
        (self.own / "a.md").write_text("mine\n")
        self._git("add", ".")

    def _refused(self) -> None:
        before, config, status = self._git("status", "--porcelain"), (self.own / ".git" / "config").read_bytes(), self._git("ls-files", "-s")
        for command in ((self.src, "--vault", self.own, "--remote", self.remote, "--exclude", "x"), ("maintain", "--vault", self.own, "--full-repack")):
            rc, _out, err = self.run_tool(*command)
            self.assertEqual(rc, 1, err)
            self.assertIn("a git repository of your own and not a vault", err)
        self.assertEqual((self._git("status", "--porcelain"), (self.own / ".git" / "config").read_bytes(), self._git("ls-files", "-s")), (before, config, status))

    def test_is_not_the_vault(self):
        self._refused()          # nothing committed yet
        self._git("-c", "user.name=x", "-c", "user.email=x@example.invalid", "commit", "-qm", "mine")
        self._refused()
        self._git("remote", "add", "origin", "https://example.invalid/x.git")
        self._git("tag", "snapshot")          # a name that only ends like a vault's branch
        self._git("branch", "team/snapshot")
        self._refused()

    def test_a_worktree_is_not_the_vault_either(self):
        self._git("-c", "user.name=x", "-c", "user.email=x@example.invalid", "commit", "-qm", "mine")
        self._git("worktree", "add", "-q", str(self.case / "tree"))
        rc, _out, err = self.run_tool(self.src, "--vault", self.case / "tree", "--remote", self.remote)
        self.assertEqual(rc, 1)
        self.assertIn("a git repository of your own and not a vault", err)

    def test_what_a_run_made_is_a_vault(self):
        """An empty repository, one whose first run was stopped before its commit or before its settings were written, and a clone of one with a branch of another name."""
        self._git("rm", "-q", "--cached", "a.md")
        (self.own / ".git" / "index").unlink()
        run_settings.refuse_another_repository(self.own)
        with unittest.mock.patch.object(run_settings, "remember_settings", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.snapshot("--branch", "nightly")
        self.assertNotIn("snapshot.source", subprocess.run(["git", "-C", str(self.vault), "config", "--local", "--list"], capture_output=True, text=True).stdout)
        run_settings.refuse_another_repository(self.vault)
        subprocess.run(["git", "clone", "-q", str(self.vault), str(self.case / "clone")], check=True, capture_output=True)
        run_settings.refuse_another_repository(self.case / "clone")
        subprocess.run(["git", "-C", str(self.vault), "update-ref", "-d", "refs/heads/nightly"], check=True)
        subprocess.run(["git", "-C", str(self.vault), "config", "--local", "--remove-section", "snapshot"], check=True)
        (self.vault / "desktop.ini").write_text("")          # the system's own
        run_settings.refuse_another_repository(self.vault)
        (self.vault / "desktop.ini").unlink()
        subprocess.run(["git", "-C", str(self.vault), "config", "--local", "--unset-all", "core.quotepath"], check=True)          # as a --dry-run of 0.8 to 0.11 left it
        run_settings.refuse_another_repository(self.vault)


del _PayloadFixture

if __name__ == "__main__":
    unittest.main()
