"""A run whose listings do not agree with the disk leaves nothing out in silence (release review 18, the first on Linux: W768 to W771)."""

from __future__ import annotations

import contextlib
import io
import os
import pathlib
import shutil
import subprocess
import sys
import types
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_snapshot_payload import _PayloadFixture, _git  # noqa: E402

from git_remote_seafile.snapshot import cli_checks, common, embedded, first_run, gitrun, payload_cli, payload_manifest, payload_restore, payload_upload, prewrite, run_settings, stage, vault_store  # noqa: E402

_ROOT = pathlib.Path(__file__).resolve().parent.parent
_NO_RIGHTS = os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0)


class AListingThatIsWrongForAMoment(_PayloadFixture):
    def setUp(self):
        super().setUp()
        (self.src / "d").mkdir()
        (self.src / "d" / "a.txt").write_bytes(b"one\n")

    def stored(self) -> "list[str]":
        done = subprocess.run(["git", "-C", str(self.vault), "ls-tree", "-r", "--name-only", "snapshot"], capture_output=True, text=True, check=True, env=self.env)
        return done.stdout.splitlines()

    def test_a_new_file_that_only_the_first_listing_saw_is_not_left_out(self):
        with patch.object(prewrite, "_listed_changes", lambda *args, **kwargs: {}):
            rc, out, err = self.snapshot("--exclude", "nothing")
        self.assertEqual(rc, 0, out + err)          # it is there again: stored in the second try
        self.assertIn("d/a.txt", self.stored())

    def test_nor_one_whose_path_is_longer_than_260(self):
        """The second look at the disk took the plain form of the path, which Windows does not open."""
        name = "/".join(["deep" + "x" * 60] * 5) + "/new.txt"
        made = payload_restore.extended_path(self.src.resolve() / name)
        os.makedirs(os.path.dirname(made))
        self.addCleanup(shutil.rmtree, payload_restore.extended_path(self.src.resolve() / name.split("/")[0]), True)
        with open(made, "wb") as out_file:
            out_file.write(b"new")
        looked = []
        real = os.path.isfile
        with patch.object(prewrite, "_listed_changes", lambda *args, **kwargs: {}), patch.object(stage.os.path, "isfile", lambda p: looked.append(str(p)) or real(p)):
            rc, out, err = self.snapshot("--exclude", "nothing")
        self.assertEqual(rc, 0, out + err)
        self.assertIn(name, self.stored())
        if os.name == "nt":
            self.assertEqual([p for p in looked if p.endswith("new.txt") and not p.startswith("\\\\?\\")], [])

    def test_a_new_repository_that_cannot_be_looked_at_is_not_empty(self):
        """W783: ``is_dir`` says no for any error, and the files of a nested repository were left out with exit 0."""
        repo = self.src / "d" / "rep"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True, env=self.env)
        (repo / "work.txt").write_bytes(b"work\n")
        real = embedded._folder_is_there
        for error in (PermissionError(13, "Permission denied"), OSError(5, "Input/output error")):
            def looked(root, link, unreadable, error=error):
                with patch.object(embedded.os, "stat", side_effect=error), patch.object(prewrite.os, "lstat", side_effect=error):
                    return real(root, link, unreadable)

            with self.subTest(error=error), patch.object(embedded, "_folder_is_there", looked):
                rc, out, err = self.snapshot()
                self.assertEqual(rc, 1, out + err)
                self.assertIn("d/rep", err)
                self.assertNotIn("push complete", out)
        self.assertEqual(self.snapshot()[0], 0)
        self.assertIn("d/rep/work.txt", self.stored())

    def test_large_files_that_cannot_be_looked_for_stop_the_run(self):
        """W784: a folder or file that could not be read while the run looked for large files was stored by git a moment later, in its history for good."""
        (self.src / "film").mkdir()
        (self.src / "film" / "one.bin").write_bytes(os.urandom(300_000))
        from git_remote_seafile.snapshot import fsutil
        real_lstat, real_walk, denied = os.lstat, fsutil.walk_long, PermissionError(13, "Permission denied")

        def lstat_of(name):
            def lstat(path, *args, **kwargs):
                if str(path).replace("\\", "/").endswith(name) and sys._getframe(1).f_code.co_name in ("_walk_sizes", "_keep", "find_payload_files"):
                    raise denied
                return real_lstat(path, *args, **kwargs)
            return patch.object(os, "lstat", lstat)

        def walk(root, onerror=None):
            for dirpath, folders, files in real_walk(root, onerror=onerror):
                if dirpath.endswith("film") and onerror is not None:
                    onerror(PermissionError(13, "Permission denied", dirpath))
                    continue
                yield dirpath, folders, files

        for name, fault in (("the file", lambda: lstat_of("/one.bin")), ("the folder", lambda: lstat_of("/film")), ("the listing", lambda: patch.object(payload_restore, "walk_long", walk))):
            with self.subTest(name), fault():
                with self.assertRaisesRegex(common.SnapshotError, "could not be read while the run looked for large files: film"):
                    payload_upload.find_payload_files(self.src, [], 100_000)
                self.assertEqual(payload_upload.find_payload_files(self.src, ["film"], 100_000), {})          # left out on purpose: nobody needs to read it
        with patch.object(payload_upload, "_AUTO_LOWER", 100_000), patch.object(payload_upload, "_sample_ratio", return_value=None), self.assertRaises(common.SnapshotError):
            payload_upload.find_payload_files(self.src, [], 100_000, True)
        self.assertEqual(list(payload_upload.find_payload_files(self.src, [], 100_000)), ["film/one.bin"])

    def test_a_file_that_becomes_a_folder_between_two_listings(self):
        """W788: the old file was dropped for its folder, which the listing before it had not seen: neither was in the snapshot, with no word."""
        (self.src / "t").write_bytes(b"old\n")
        (self.src / "u").mkdir()
        (self.src / "u" / "x.txt").write_bytes(b"x\n")
        self.assertEqual(self.snapshot()[0], 0)
        real, done = gitrun.git, []

        def to_folder():
            (self.src / "t").unlink()
            (self.src / "t").mkdir()
            (self.src / "t" / "n.txt").write_bytes(b"new\n")

        def to_file():
            shutil.rmtree(self.src / "u")
            (self.src / "u").write_bytes(b"a file\n")

        for change, after, name in ((to_folder, ["ls-files", "-z", "-c"], "t/n.txt"), (to_file, ["ls-files", "-z", "-c"], "u")):
            done.clear()

            def git(git_dir, work_tree, args, change=change, after=after, **kwargs):
                out = real(git_dir, work_tree, args, **kwargs)
                if args[:3] == after and "-o" in args and not done:
                    done.append(1)
                    change()
                return out
            with self.subTest(name), patch.object(gitrun, "git", git):
                rc, out, err = self.snapshot()
                self.assertEqual(rc, 0, out + err)
                self.assertEqual(done, [1])
                self.assertIn(name, self.stored())

    def test_a_second_one_that_changes_during_the_second_listing(self):
        """Check of W788: the tree was listed once more, and what changed during that was left out as before."""
        for name in ("t0", "t1", "t2", "t3", "t4", "t5", "t6"):
            (self.src / name).write_bytes(b"old\n")
        self.assertEqual(self.snapshot()[0], 0)
        real = gitrun.git
        for many in (2, 7):
            left = [f"t{n}" for n in range(many)]

            def git(git_dir, work_tree, args, left=left, **kwargs):
                out = real(git_dir, work_tree, args, **kwargs)
                if args[:3] == ["ls-files", "-z", "-c"] and "-o" in args and left:
                    name = left.pop(0)
                    if (self.src / name).is_dir():
                        shutil.rmtree(self.src / name)
                        (self.src / name).write_bytes(b"a file again\n")
                    else:
                        (self.src / name).unlink()
                        (self.src / name).mkdir()
                        (self.src / name / "n.txt").write_bytes(b"new\n")
                return out
            with self.subTest(many=many), patch.object(gitrun, "git", git):
                rc, out, err = self.snapshot()
            if many == 2:
                self.assertEqual(rc, 0, out + err)
                self.assertLess({"t0/n.txt", "t1/n.txt"}, set(self.stored()))
            else:
                self.assertEqual(rc, 1, out + err)
                self.assertIn("files keep becoming folders", err)

    def test_status_and_maintain_go_on_when_a_folder_cannot_be_listed(self):
        """Check of W789: they store nothing, and with a remembered --default-excludes both failed; then `status` called every build folder new."""
        (self.src / "app" / "__pycache__").mkdir(parents=True)
        (self.src / "app" / "__pycache__" / "m.pyc").write_bytes(b"x")
        self.assertEqual(self.snapshot("--default-excludes")[0], 0)
        with self._closed(self.src / "d"):
            for command in ("status", "maintain"):
                with self.subTest(command):
                    rc, out, err = self.run_tool(command, self.src, "--vault", self.vault)
                    self.assertEqual(rc, 0, out + err)
                    self.assertNotIn("--default-excludes keeps", out + err)
                    if command == "status":
                        self.assertIn("__pycache__", next(line for line in out.splitlines() if "excludes" in line))
            self.assertEqual(self.snapshot()[0], 1)          # a run stores something

    def test_a_folder_that_became_a_file_was_listed_by_nobody_and_stops_nothing(self):
        (self.src / "u").write_bytes(b"a file\n")
        prewrite.stop_if_unlisted(self.src, [])(NotADirectoryError(20, "Not a directory", str(self.src / "u")))
        with self.assertRaises(common.SnapshotError):
            prewrite.stop_if_unlisted(self.src, [])(PermissionError(13, "Permission denied", str(self.src / "d")))

    def test_an_empty_folder_in_place_of_a_file_is_no_reason_to_stop(self):
        (self.src / "t").write_bytes(b"old\n")
        self.assertEqual(self.snapshot()[0], 0)
        (self.src / "t").unlink()
        (self.src / "t").mkdir()
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertNotIn("t", self.stored())

    def test_a_git_folder_that_cannot_be_looked_at_is_not_absent(self):
        """W788: a file that became a repository was left out whole when the one look at its ``.git`` failed."""
        (self.src / "t").write_bytes(b"old\n")
        self.assertEqual(self.snapshot()[0], 0)
        (self.src / "t").unlink()
        subprocess.run(["git", "init", "-q", str(self.src / "t")], check=True, env=self.env)
        (self.src / "t" / "work.txt").write_bytes(b"work\n")
        real = prewrite.lstat_says
        with patch.object(prewrite, "lstat_says", lambda path: "unreadable" if pathlib.Path(path).name == ".git" else real(path)):
            rc, out, err = self.snapshot()
        self.assertEqual(rc, 1, out + err)
        self.assertEqual(self.snapshot()[0], 0)
        self.assertIn("t/work.txt", self.stored())

    def _closed(self, folder: pathlib.Path):
        """The listing of *folder* fails, for every walk; the rest is as it is."""
        real = os.scandir

        def scandir(path="."):
            if pathlib.Path(str(path).removeprefix("\\\\?\\")) == folder.resolve():
                raise PermissionError(13, "Permission denied", str(path))
            return real(path)
        return patch.object(os, "scandir", scandir)

    def test_every_walk_whose_answer_decides_what_is_stored_stops(self):
        """W789: a folder that could not be listed for a moment was taken for an empty one: a pair of names, a folder named like a default exclude, a repository in it were not seen."""
        locked = self.src / "d"
        src = self.src.resolve()
        walks = {"pair": lambda ex: vault_store.folder_with_case_pair(src, ex), "named": lambda ex: first_run.folders_named_like(src, "*.pyc", ex),
                 "candidates": lambda ex: first_run.default_exclude_candidates(src, [], ex), "tracked": lambda ex: embedded.embedded_tracked_paths_walk(src, excludes=ex),
                 "look over": lambda ex: embedded.look_over(src, lambda path: stage.is_left_out(path, ex), prewrite.stop_if_unlisted(src, ex))}
        with self._closed(locked):
            for name, walk in walks.items():
                with self.subTest(name):
                    with self.assertRaisesRegex(common.SnapshotError, "the folder d could not be listed"):
                        walk([])
                    walk(["d"])          # left out on purpose: nobody needs to read it
            self.assertIsNone(first_run.folders_named_like(src, "*.pyc"))          # for a question or `status`: they store nothing, and the run that does stops
            self.assertNotIn(embedded.CANNOT_TELL, embedded.embedded_tracked_paths_walk(src))

    def test_the_folder_of_the_tools_own_records_is_not_called_empty(self):
        own = self.src / ".seafile-payload"
        own.mkdir()
        (own / "mine.txt").write_bytes(b"x")
        said = io.StringIO()
        with self._closed(own), contextlib.redirect_stdout(said):
            payload_manifest.say_reserved_folder_files(self.src.resolve())
        self.assertIn("it cannot be listed", said.getvalue())

    @unittest.skipUnless(os.name == "nt", "git sees the change time elsewhere")
    def test_what_may_have_changed_in_a_folder_that_cannot_be_listed_is_said(self):
        """W789 beside W646: the file was stored as it was, with no word."""
        self.assertEqual(self.snapshot()[0], 0)
        real = embedded._names

        def names(folder):
            if folder.replace("\\", "/").endswith("/d"):
                raise PermissionError(13, "Permission denied", folder)
            return real(folder)
        with patch.object(embedded, "_names", names):
            rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("may have been written since the last snapshot", err)

    def _add_exclude(self, value: str) -> None:
        subprocess.run(["git", "-C", str(self.vault), "config", "--add", "snapshot.exclude", value], check=True, env=self.env)

    def _remembered(self) -> "list[str]":
        return subprocess.run(["git", "-C", str(self.vault), "config", "--get-all", "snapshot.exclude"], capture_output=True, text=True, env=self.env).stdout.split()

    def test_an_exclude_that_another_run_stored_meanwhile_is_kept(self):
        """W787: a scheduled run that was looking at the source took it out of the vault's memory at its end, and the private files went to the server for good."""
        self.assertEqual(self.snapshot("--exclude", "old")[0], 0)
        (self.src / "private").mkdir()
        (self.src / "private" / "key.txt").write_bytes(b"secret\n")
        real_plan, real_build = payload_cli.plan_payload, stage.build_snapshot

        def plan(*args, **kwargs):
            self._add_exclude("private")
            return real_plan(*args, **kwargs)
        for typed in ([], ["--exclude", "other"]):
            with self.subTest(typed=typed), patch.object(payload_cli, "plan_payload", plan):
                rc, out, err = self.snapshot(*typed)
            self.assertEqual(rc, 1, out + err)
            self.assertIn("another one made the vault remember more to leave out (private)", err)
            self.assertIn("private", self._remembered())
            self.assertNotIn("private/key.txt", self.stored())
            subprocess.run(["git", "-C", str(self.vault), "config", "--unset-all", "snapshot.exclude", "private"], check=True, env=self.env)

        def build(*args, **kwargs):          # after the question: too late for this snapshot, and never forgotten
            self._add_exclude("late")
            return real_build(*args, **kwargs)
        with patch.object(stage, "build_snapshot", build):
            rc, out, err = self.snapshot("--exclude", "private")
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(sorted(self._remembered()), ["late", "private"])          # what was typed takes the place of what this run found

    @unittest.skipIf(os.name != "nt" and _NO_RIGHTS, "every folder can be read")
    def test_a_folder_that_really_cannot_be_listed(self):
        """Check of W784: Windows names it with its long prefix, and the run ended in a traceback, for an excluded folder too."""
        locked = self.src / "film" / "locked"
        locked.mkdir(parents=True)
        (self.src / "film" / "one.bin").write_bytes(os.urandom(300_000))
        if os.name == "nt":          # held by another program that shares nothing
            import ctypes
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.CreateFileW.restype = ctypes.c_void_p
            handle = kernel.CreateFileW(str(locked), 0x80000000, 0, None, 3, 0x02000000, None)
            self.assertNotEqual(handle, ctypes.c_void_p(-1).value)
            self.addCleanup(kernel.CloseHandle, ctypes.c_void_p(handle))
        else:
            locked.chmod(0)
            self.addCleanup(locked.chmod, 0o700)
        with self.assertRaises(PermissionError):
            os.listdir(locked)
        with self.assertRaisesRegex(common.SnapshotError, "looked for large files: film/locked[.] "):
            payload_upload.find_payload_files(self.src, [], 100_000)
        for exclude in ("locked", "film/locked", "/film/locked", "film/l*"):
            self.assertEqual(list(payload_upload.find_payload_files(self.src, [exclude], 100_000)), ["film/one.bin"], exclude)

    def test_a_file_renamed_while_the_tree_is_listed(self):
        """W801: the listing had passed the new name and the old one was gone a moment later: neither was in the snapshot, with no word."""
        (self.src / "d" / "b.txt").write_bytes(b"two\n")
        self.assertEqual(self.snapshot()[0], 0)
        real = gitrun.git
        for many in (1, 2, 9):
            left = [f"{n}.txt" for n in range(many)]
            (self.src / "d" / left[0]).write_bytes(b"three\n")
            for name in left[1:]:
                (self.src / name).write_bytes(b"gone soon\n")
            self.assertEqual(self.snapshot()[0], 0)

            def git(git_dir, work_tree, args, left=left, **kwargs):
                out = real(git_dir, work_tree, args, **kwargs)
                if args[:3] == ["ls-files", "-z", "-c"] and "-o" in args and left:
                    name = left.pop(0)
                    if name == "0.txt":
                        (self.src / "d" / name).replace(self.src / "d" / "new.txt")
                    else:
                        (self.src / name).unlink()
                return out
            with self.subTest(many=many), patch.object(gitrun, "git", git):
                rc, out, err = self.snapshot()
                self.assertEqual(rc, 0, out + err)
                self.assertIn("d/new.txt", self.stored())
                self.assertEqual(out.count("files kept going away"), many == 9)
                self.assertEqual(bool(left), many == 9)          # not listed again for every one
            for name in range(1, many):
                (self.src / f"{name}.txt").unlink(missing_ok=True)

    def test_a_rename_after_many_other_changes_is_told(self):
        """Check of W801: rounds that a file turned folder caused were counted as deletions, and past the third nothing was listed again and nothing said."""
        real = gitrun.git
        for kinds in (2, 4):
            names = ["gone.txt", *(f"k{n}" for n in range(kinds)), "old.txt"]
            for name in names:
                if (self.src / name).is_dir():
                    (self.src / name / "in").unlink()
                    (self.src / name).rmdir()
                (self.src / name).write_bytes(name.encode())
            (self.src / "new.txt").unlink(missing_ok=True)
            self.assertEqual(self.snapshot()[0], 0)

            def git(git_dir, work_tree, args, names=names, **kwargs):
                out = real(git_dir, work_tree, args, **kwargs)
                if args[:3] == ["ls-files", "-z", "-c"] and "-o" in args and names:
                    name = names.pop(0)
                    if name == "old.txt":
                        (self.src / name).replace(self.src / "new.txt")
                    else:
                        (self.src / name).unlink()
                        if name != "gone.txt":
                            (self.src / name).mkdir()
                            (self.src / name / "in").write_bytes(b"in")
                return out
            with self.subTest(kinds=kinds), patch.object(gitrun, "git", git):
                rc, out, err = self.snapshot()
                self.assertEqual((rc, names), (0, []), out + err)
                self.assertTrue("new.txt" in self.stored() or "files kept going away" in out, out)

    def test_the_note_of_files_that_go_away_is_given_once(self):
        real, turns = gitrun.git, list(range(5))
        for n in turns:
            (self.src / f"g{n}").write_bytes(b"g")
            (self.src / f"k{n}").write_bytes(b"k")
        self.assertEqual(self.snapshot()[0], 0)

        def git(git_dir, work_tree, args, **kwargs):
            out = real(git_dir, work_tree, args, **kwargs)
            if args[:3] == ["ls-files", "-z", "-c"] and "-o" in args and turns:
                n = turns.pop(0)
                (self.src / f"g{n}").unlink()
                (self.src / f"k{n}").unlink()
                (self.src / f"k{n}").mkdir()
                (self.src / f"k{n}" / "in").write_bytes(b"in")
            return out
        with patch.object(gitrun, "git", git):
            rc, out, err = self.snapshot()
        self.assertEqual((rc, turns), (0, []), out + err)
        self.assertEqual(out.count("files kept going away"), 1, out)

    def renamed_in_a_nested_repository(self, old, new):
        """W815: git names a nested repository only as a whole, so a new file that moved to a folder the walk had passed was in neither place, with exit 0 and no word."""
        for big in ("big1.bin", "sub/big2.bin"):          # nothing to upload: this is about git's files
            (self.src / big).unlink()
        for name in ("aa", "mm", "zz", "rep/aa", "rep/mm", "rep/zz"):
            (self.src / name).mkdir(parents=True)
            (self.src / name / "keep.txt").write_bytes(name.encode())
        subprocess.run(["git", "init", "-q", str(self.src / "rep")], check=True, env=self.env)
        name, now = (path if path.endswith(".txt") else path + "/f.txt" for path in (old, new))
        real, scandir, first = embedded._files_of_repository, os.scandir, self.remote
        for at in (3, 7, 8):          # before the at-th folder that a walk of the nested repository lists: in the first walk, and in the second one behind the new name
            self.vault, self.remote = self.case / f"v-{at}", f"{first}-{at}"          # the first snapshot of the repository: git lists the files of a stored one itself
            for path in (old, new):
                if (self.src / path).is_dir():
                    shutil.rmtree(self.src / path)
                (self.src / path).unlink(missing_ok=True)
            (self.src / name).parent.mkdir(exist_ok=True)
            (self.src / name).write_bytes(b"precious")
            listed = [0]

            def scan(path=".", listed=listed, at=at):
                listed[0] += 1
                if listed[0] == at:
                    (self.src / old).replace(self.src / new)
                return scandir(path)

            def files(*args, scan=scan, **kwargs):
                with patch.object(os, "scandir", scan):
                    return real(*args, **kwargs)
            with self.subTest(at=at), patch.object(embedded, "_files_of_repository", files):
                rc, out, err = self.snapshot("--exclude", "nothing")
                self.assertGreaterEqual(listed[0], 8, "walked twice")
                if rc == 1 and not old.endswith(".txt"):          # the folder went while it was being listed (the order of a listing is the disk's): said, and nothing stored
                    self.assertIn("could not be read", err)
                    continue
                self.assertEqual(rc, 0, out + err)
                if old.startswith("aa"):          # git may have stored it before it moved
                    self.assertTrue({name, now} & set(self.stored()))
                elif new.startswith("rep") or at == 3:
                    self.assertIn(now, self.stored())
                else:          # out of the repository, when git had listed the rest
                    self.assertIn(f"not in this snapshot under that name (first: {name})", out)

    def test_a_file_renamed_while_a_nested_repository_is_walked(self):
        self.renamed_in_a_nested_repository("rep/zz/f.txt", "rep/aa/f.txt")

    def test_a_file_renamed_to_a_later_folder_of_it(self):
        self.renamed_in_a_nested_repository("rep/aa/f.txt", "rep/zz/f.txt")

    def test_a_folder_renamed_while_it_is_walked(self):
        self.renamed_in_a_nested_repository("rep/zz/d", "rep/aa/d")

    def test_a_file_moved_out_of_it(self):
        self.renamed_in_a_nested_repository("rep/zz/f.txt", "aa/f.txt")

    def test_a_file_moved_into_it(self):
        self.renamed_in_a_nested_repository("aa/f.txt", "rep/zz/f.txt")

    def test_a_nested_file_that_goes_before_it_is_stored_ends_nothing(self):
        """W815: ``update-index`` without ``--remove`` ended the run for it."""
        (self.src / "rep").mkdir()
        subprocess.run(["git", "init", "-q", str(self.src / "rep")], check=True, env=self.env)
        (self.src / "rep" / "keep.txt").write_bytes(b"keep")
        (self.src / "rep" / "new.txt").write_bytes(b"new")
        real = gitrun.git

        def git(git_dir, work_tree, args, **kwargs):
            if args[:2] == ["update-index", "--add"]:
                (self.src / "rep" / "new.txt").unlink(missing_ok=True)
            return real(git_dir, work_tree, args, **kwargs)
        with patch.object(gitrun, "git", git):
            rc, out, err = self.snapshot("--exclude", "nothing")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("rep/keep.txt", self.stored())
        self.assertIn("not in this snapshot under that name (first: rep/new.txt)", out)

    def test_a_large_file_that_came_after_the_look_for_them_is_stored_and_named(self):
        """W814: a download that got its name while another large file was on its way was stored in git's history without a word; W823: left out, it was in no snapshot."""
        subprocess.run(["git", "init", "-q", str(self.src / "rep")], check=True, env=self.env)
        (self.src / "rep" / "keep.txt").write_bytes(b"keep")
        real = payload_cli.run_payload_step
        saved_vault, saved_remote = self.vault, self.remote
        try:
            self.vault, self.remote = self.case / "v-fresh-nested", f"{saved_remote}-fresh-nested"

            def fresh_step(*args, **kwargs):
                done = real(*args, **kwargs)
                with open(self.src / "rep" / "film.dat", "wb") as film:
                    film.truncate(5000)
                return done
            with self.subTest("fresh_nested"), patch.object(payload_cli, "run_payload_step", fresh_step):
                rc, out, err = self.snapshot()
                self.assertEqual(rc, 0, out + err)
                self.assertIn("are stored in the vault's git history, not as large files: rep/film.dat", err)
                self.assertIn("rep/film.dat", self.stored())
        finally:
            (self.src / "rep" / "film.dat").unlink(missing_ok=True)
            self.vault, self.remote = saved_vault, saved_remote
        self.assertEqual(self.snapshot()[0], 0)
        for rule in ("1000", "auto"):
            _git(self.vault, "config", "snapshot.payload", rule)
            for path in ("film.dat", "rep/film.dat"):
                size = 70 << 20 if rule == "auto" else 5000

                def step(*args, path=path, size=size, **kwargs):
                    done = real(*args, **kwargs)
                    with open(self.src / path, "wb") as film:
                        film.truncate(size)
                    return done
                with self.subTest(path=path, rule=rule), patch.object(payload_cli, "run_payload_step", step):
                    rc, out, err = self.run_tool(self.src, "--vault", self.vault, "--remote", self.remote)
                    self.assertEqual(rc, 0, out + err)
                    self.assertIn(f"are stored in the vault's git history, not as large files: {path}", err)
                    self.assertIn(path, self.stored())
                (self.src / path).unlink()
        for path in ("small.dat", "rep/small.dat"):
            (self.src / path).write_bytes(b"small")
            self.assertEqual(self.snapshot()[0], 0)

            def grow(*args, path=path, **kwargs):
                done = real(*args, **kwargs)
                (self.src / path).write_bytes(b"x" * 5000)
                return done
            with self.subTest(path=path), patch.object(payload_cli, "run_payload_step", grow):
                rc, out, err = self.snapshot()
                self.assertEqual(rc, 0, out + err)
                self.assertIn(f"not as large files: {path}", err)
                self.assertIn(path, self.stored())
            self.assertEqual(self.snapshot()[0], 0)
        real_find = payload_upload.find_payload_files
        self.assertEqual(self.snapshot()[0], 0)
        (self.src / "dump.dat").write_bytes(b"D" * 5000)
        self.assertEqual(self.snapshot()[0], 0)          # held as a large file

        def away(*args, **kwargs):          # saved anew by its program at that moment
            (self.src / "dump.dat").rename(self.vault.parent / "dump")
            found = real_find(*args, **kwargs)
            (self.vault.parent / "dump").rename(self.src / "dump.dat")
            return found
        with patch.object(payload_upload, "find_payload_files", away):
            rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("dump.dat", self.stored())

    def test_excludes_that_are_forgotten_are_named(self):
        """W813: ``--exclude log.txt`` uploaded what ``--exclude private`` had kept off the server, with no word."""
        (self.src / "private").mkdir()
        (self.src / "private" / "k").write_bytes(b"key")
        self.assertNotIn("takes the place", self.snapshot("--exclude", "private")[2])
        self.assertNotIn("takes the place", self.snapshot()[2])
        self.assertNotIn("takes the place", self.snapshot("--exclude", "private", "--exclude", "log.txt")[2])
        for same in ("private/", "PRIVATE"):
            self.assertNotIn("takes the place", self.snapshot("--exclude", same, "--exclude", "log.txt")[2])
        self.assertEqual(self.snapshot("--exclude", "private")[0], 0)
        self.assertNotIn("private/k", self.stored())
        rc, _out, err = self.snapshot("--exclude", "log.txt")
        self.assertEqual(rc, 0)
        self.assertIn("so this snapshot holds what only these left out: private.", err)
        self.assertNotIn("takes the place", self.snapshot("--exclude", "log.txt")[2])

    def test_a_new_file_that_went_away_is_named(self):
        """Check of W801: git's list of deleted files knows only stored ones, so a new file that was renamed while the run looked was in no snapshot and in no message."""
        self.assertEqual(self.snapshot()[0], 0)
        real = gitrun.git
        for after in (["ls-files", "-z", "-c"], ["ls-files", "-z", "-m"]):
            (self.src / "new.txt").write_bytes(b"new\n")
            done: "list[int]" = []

            def git(git_dir, work_tree, args, done=done, after=after, **kwargs):
                out = real(git_dir, work_tree, args, **kwargs)
                if args[:3] == after and not done:
                    done.append(1)
                    (self.src / "new.txt").replace(self.src / "a.new")
                return out
            with self.subTest(after=after), patch.object(gitrun, "git", git):
                rc, out, err = self.snapshot("--exclude", "nothing")
                self.assertEqual((rc, done), (0, [1]), out + err)
                self.assertIn("were there when the run listed the tree and not when it stored them, and are not in this snapshot under that name (first: new.txt)", out)
            (self.src / "a.new").unlink()

    @unittest.skipIf(os.name == "nt", "no colon in a name")
    def test_a_colon_in_the_path_changes_nothing_for_a_broken_repository(self):
        self.src = self.src.rename(self.src.with_name("a:b"))
        self.test_a_repository_whose_own_git_is_broken_is_not_answered_by_the_one_around_it()

    def test_a_repository_whose_own_git_is_broken_is_not_answered_by_the_one_around_it(self):
        """Check of W802: git went on to the outer repository, which tracks nothing there, and the committed file was left out as build output with no word."""
        subprocess.run(["git", "init", "-q", str(self.src)], check=True, env=self.env)
        app = self.src / "app"
        (app / ".git").mkdir(parents=True)
        (app / "legacy.pyc").write_bytes(b"committed\n")
        rc, out, err = self.snapshot("--default-excludes")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("app/legacy.pyc", self.stored())
        self.assertIn("app", err)

    def test_what_a_person_typed_is_remembered_though_a_default_says_the_same(self):
        """W800: a typed exclude that equalled one found by ``--default-excludes`` was not taken for typed, and the run said that another one had stored it."""
        args = types.SimpleNamespace(default_excludes_on=True)
        exclude = ["env "]
        with patch.object(first_run, "scan_first_run_candidates", return_value=([("env ", ""), ("dist", "")], None)), patch.object(stage, "is_left_out", return_value=False):
            cli_checks.add_default_excludes(args, self.src, exclude)
        self.assertEqual(run_settings._typed_excludes(exclude, args.derived_excludes), ["env "])
        self.assertIn("dist", exclude)

    def test_an_exclude_that_is_no_text_is_read_back_as_it_was_stored(self):
        """W800: the vault's memory gave another name for it, that matches nothing, and the next run uploaded the private files."""
        self.assertEqual(self.snapshot()[0], 0)
        with open(self.vault / ".git" / "config", "ab") as config:
            config.write(b"[snapshot]\n\texclude = priv\xe9\n")
        self.assertIn("priv\udce9", run_settings._read_local_config_map(self.vault)["snapshot.exclude"])
        self.assertEqual(vault_store._config(self.vault, "snapshot.exclude"), "priv\udce9")
        stage.note_unmatched(self.vault, [("priv\udce9", "priv\udce9", True)])
        self.assertEqual(stage.noted_unmatched(self.vault), ["priv\udce9"])

    @unittest.skipUnless(sys.platform.startswith("linux"), "a file name that is no text")
    def test_a_private_folder_whose_name_is_no_text_stays_off_the_server(self):
        """W800, by the command: the first run left it out, and the next, with nothing typed, uploaded it."""
        name = os.fsdecode(b"priv\xe9")
        (self.src / name).mkdir()
        (self.src / name / "secret.txt").write_bytes(b"secret\n")
        for typed in (("--exclude", name), (), ()):
            rc, out, err = self.snapshot(*typed)
            self.assertEqual(rc, 0, out + err)
            self.assertNotIn("secret.txt", " ".join(self.stored()))
        self.assertEqual(run_settings._read_local_config_map(self.vault)["snapshot.exclude"], [name])
        rc, out, err = self.snapshot("--exclude", name, "--exclude", os.fsdecode(b"none\xe9"))
        self.assertEqual(rc, 0, out + err)

    def test_one_failed_look_does_not_hide_a_repository(self):
        """W802: Python 3.14 answers "not there" for any error, and what a repository in the source tracks was then left out as build output."""
        for outer in (False, True):
            with self.subTest(outer=outer):
                repo = self.src / f"nested{outer}"
                repo.mkdir()
                if outer:
                    subprocess.run(["git", "init", "-q", str(self.src)], check=True, env=self.env)
                (repo / "legacy.pyc").write_bytes(b"committed\n")
                for args in (["init", "-q"], ["add", "-f", "."]):
                    subprocess.run(["git", "-C", str(repo), *args], check=True, env=self.env)
                real, failed = os.lstat, []

                def lstat(path, *args, repo=repo, failed=failed, real=real, **kwargs):
                    if str(path).replace("\\", "/").endswith(f"{repo.name}/.git") and not failed:
                        failed.append(1)
                        raise PermissionError(13, "Permission denied", str(path))
                    return real(path, *args, **kwargs)
                with patch.object(prewrite.os, "lstat", lstat):
                    tracked = embedded.embedded_tracked_paths(self.src) if outer else embedded.embedded_tracked_paths_walk(self.src)
                self.assertEqual(failed, [1])
                self.assertIn(f"{repo.name}/legacy.pyc", tracked)

    def test_one_that_cannot_be_stored_ends_the_run_and_says_why(self):
        real = gitrun.git

        def git(git_dir, work_tree, args, **kwargs):          # the second try does nothing, as for a file that is a folder now
            return subprocess.CompletedProcess(args, 0, "", "") if args[:2] == ["update-index", "--add"] else real(git_dir, work_tree, args, **kwargs)

        with patch.object(prewrite, "_listed_changes", lambda *args, **kwargs: {}), patch.object(gitrun, "git", git):
            rc, out, err = self.snapshot("--exclude", "nothing")
        self.assertEqual(rc, 1, out + err)
        self.assertIn("changed while the run was in progress (a file that became a folder", err)
        self.assertIn("d/a.txt", err)
        self.assertNotIn("push complete", out)

    @unittest.skipUnless(os.name == "nt", "a name that Windows cannot open")
    def test_a_folder_named_as_left_out_does_not_stop_the_run(self):
        """Check of W769: the second listing warned of ``dir.`` again, and every run was refused."""
        folder = "\\\\?\\" + str(self.src.resolve()) + "\\dir."
        os.mkdir(folder)
        self.addCleanup(lambda: (os.unlink(folder + "\\x"), os.rmdir(folder)))
        with open(folder + "\\x", "wb") as made:
            made.write(b"x")
        for _ in range(2):
            rc, out, err = self.snapshot()
            self.assertEqual(rc, 0, out + err)
            self.assertIn("have a name Windows cannot open", out + err)

    def test_a_stored_file_that_git_calls_deleted_and_the_disk_does_not_stays(self):
        self.assertEqual(self.snapshot("--exclude", "nothing")[0], 0)
        (self.src / "small.txt").write_bytes(b"changed\n")
        real = gitrun.git

        def git(git_dir, work_tree, args, **kwargs):
            done = real(git_dir, work_tree, args, **kwargs)
            return subprocess.CompletedProcess(done.args, 0, done.stdout + "d/a.txt\0", done.stderr) if "--deleted" in args else done

        with patch.object(gitrun, "git", git):
            rc, out, err = self.snapshot("--exclude", "nothing")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("d/a.txt", self.stored())

    @unittest.skipIf(_NO_RIGHTS, "needs POSIX rights and an ordinary user")
    def test_a_folder_that_loses_its_rights_at_any_git_command(self):
        """The folder is closed at one git command after another: the run stores what is in it, or fails."""
        folder = self.src / "d"
        self.addCleanup(folder.chmod, 0o755)
        real = gitrun._run
        at, stopped = 0, True
        while stopped:
            at += 1
            stopped = False
            calls = 0
            (folder / f"new{at}.txt").write_bytes(b"%d\n" % at)

            def run(cmd, *args, **kwargs):
                nonlocal calls, stopped
                calls += 1
                if calls == at:  # noqa: B023 - called within this round
                    folder.chmod(0)
                    stopped = True
                return real(cmd, *args, **kwargs)

            with patch.object(gitrun, "_run", run):
                rc, out, err = self.snapshot("--exclude", "nothing")
            folder.chmod(0o755)
            if rc == 0:
                with self.subTest(at=at):
                    self.assertLessEqual({"d/a.txt", f"d/new{at}.txt"}, set(self.stored()), out + err)
        self.assertGreater(at, 20)

    @unittest.skipIf(os.name == "nt", "POSIX")
    def test_a_folder_that_is_a_link_to_itself_now_is_a_folder_that_is_gone(self):
        """W771: every later run was refused, "1 path(s) could not be read"."""
        self.assertEqual(self.snapshot()[0], 0)
        (self.src / "d" / "a.txt").unlink()
        (self.src / "d").rmdir()
        os.symlink("d", self.src / "d")
        for extra in ((), ("--exclude", "nothing")):
            rc, out, err = self.snapshot(*extra)
            self.assertEqual(rc, 0, out + err)
        self.assertIn("d", self.stored())

    def test_a_warning_that_git_cut_short_counts(self):
        """W770: git ends the line at 4,096 bytes, and the folder was left out with exit 0."""
        long = "x/" * 2050
        self.assertEqual(stage.unreadable_directories(f"warning: could not open directory '{long}\n"), [long.rstrip("/")])
        self.assertEqual(stage.unreadable_directories("warning: could not open directory 'aaa/yyy\nwarning: could not open directory 'secret/': Permission denied\n"), ["aaa/yyy", "secret"])

    @unittest.skipIf(os.name == "nt", "a path longer than the system takes")
    def test_the_folder_with_too_long_a_path_can_be_left_out(self):
        at = os.open(self.src, os.O_RDONLY)
        for name in ("long", *["y" * 200] * 21):
            os.mkdir(name, dir_fd=at)
            down = os.open(name, os.O_RDONLY, dir_fd=at)
            os.close(at)
            at = down
        os.close(os.open("deep", os.O_CREAT | os.O_WRONLY, dir_fd=at))
        os.close(at)
        self.addCleanup(subprocess.run, ["rm", "-rf", str(self.src / "long")], check=False)
        self.assertEqual(self.snapshot()[0], 1)
        rc, out, err = self.snapshot("--exclude", "long")
        self.assertEqual(rc, 0, out + err)

    @unittest.skipIf(os.name == "nt", "the locale names files on POSIX only")
    def test_a_locale_that_is_not_utf_8_leaves_nothing_out(self):
        """W768: git names files in UTF-8 and the disk was asked for them in the locale; the installed command never switched."""
        def named(name):          # this test may itself run in the C locale
            return self.src / os.fsdecode(name.encode("utf-8"))

        if sys.platform != "darwin":
            named("\u0e44\u0e17\u0e22.txt").write_bytes(b"thai\n")
        named("caf\u00e9").mkdir()
        (named("caf\u00e9") / "x.txt").write_bytes(b"x\n")
        env = {k: v for k, v in self.env.items() if k not in ("LC_ALL", "LANG", "LC_CTYPE", "PYTHONUTF8", "PYTHONIOENCODING")}
        env.update(LC_ALL="C", PYTHONUTF8="0", PYTHONCOERCECLOCALE="0")
        done = subprocess.run([sys.executable, "-W", "ignore", str(_ROOT / "tools" / "seafile_snapshot.py"), str(self.src), "--vault", str(self.vault), "--remote", self.remote],
                              env=env, capture_output=True, text=True, encoding="utf-8", errors="replace")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        listed = subprocess.run(["git", "-C", str(self.vault), "ls-tree", "-r", "-z", "--name-only", "snapshot"], capture_output=True, check=True, env=self.env).stdout.decode("utf-8").split("\0")
        self.assertIn("caf\u00e9/x.txt", listed)
        if sys.platform != "darwin":
            self.assertIn("\u0e44\u0e17\u0e22.txt", listed)


class SingleFirstRunWalkTests(unittest.TestCase):
    """P2.2: ``scan_first_run_candidates`` matches both separate walks in one ``walk_long`` pass."""

    def test_matches_separate_walks_in_a_single_pass(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            (root / "node_modules" / "data.pyc").mkdir(parents=True)
            (root / "node_modules" / "data.pyc" / "x.txt").write_bytes(b"x")
            (root / "myenv").mkdir()
            (root / "myenv" / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
            (root / "keep.txt").write_bytes(b"ok")

            sep_candidates = first_run.default_exclude_candidates(root, tracked=[])
            sep_folder = first_run.folders_named_like(root, "*.pyc")

            calls = 0
            from git_remote_seafile.snapshot import fsutil
            real_walk = fsutil.walk_long

            def counted_walk(*args, **kwargs):
                nonlocal calls
                calls += 1
                return real_walk(*args, **kwargs)

            with patch.object(payload_restore, "walk_long", counted_walk):
                combined_candidates, combined_folder = first_run.scan_first_run_candidates(root, tracked=[], folder_pattern="*.pyc")

        self.assertEqual(calls, 1)
        self.assertEqual(combined_candidates, sep_candidates)
        self.assertEqual(combined_folder, sep_folder)
        self.assertEqual(combined_folder, "node_modules/data.pyc")


if __name__ == "__main__":
    unittest.main()
