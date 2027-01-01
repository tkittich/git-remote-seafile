"""test_git_util.py - Unit tests for git_util module using real and mocked Git environments."""

from __future__ import annotations

import contextlib
import io
import os
import re
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

try:  # top-level import under `unittest discover tests` and the parallel runner
    from _helpers import requires_non_ascii_names
except ImportError:  # run as ``python -m unittest tests.test_git_util``
    from tests._helpers import requires_non_ascii_names

from git_remote_seafile import git_util
from git_remote_seafile.git_util import (
    tips_are_locally_complete,
    GIT_TIMEOUT,
    HEX_SHA_RE,
    GitError,
    clean_git_env,
    create_packfile,
    filter_existing_objects,
    get_git_config,
    get_git_config_bool,
    get_git_config_int,
    get_git_dir,
    get_git_timeout,
    get_objects_to_push,
    get_trusted_git_config_bool,
    get_trusted_git_config_int,
    has_promisor_remote,
    install_packfile,
    is_ancestor,
    is_shallow_repository,
    objects_may_be_incomplete,
    rev_parse,
    run_git,
)


class TestGitUtilWithRealGit(unittest.TestCase):
    """Integration-style tests against a real temporary Git repository."""

    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.repo_dir = Path(self.td.name)
        # Initialize Git repo
        subprocess.run(["git", "init", str(self.repo_dir)], check=True, capture_output=True)
        # Configure test author
        subprocess.run(["git", "-C", str(self.repo_dir), "config", "user.name", "Test User"], check=True)
        subprocess.run(["git", "-C", str(self.repo_dir), "config", "user.email", "test@example.com"], check=True)

        # Initial commit
        self.file1 = self.repo_dir / "file1.txt"
        self.file1.write_text("Hello Git", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo_dir), "add", "file1.txt"], check=True)
        subprocess.run(["git", "-C", str(self.repo_dir), "commit", "-m", "Initial commit"], check=True)

        self.orig_cwd = os.getcwd()
        os.chdir(str(self.repo_dir))

    def tearDown(self):
        os.chdir(self.orig_cwd)
        self.td.cleanup()

    def test_run_git(self):
        # ``git status`` prints "On branch" only in an English locale; the Turkish leg of CI
        # (ROADMAP Z39) printed "Üzerinde bulunulan dal".  The porcelain form does not translate.
        out, err, code = run_git(["status", "--porcelain=v1", "--branch"])
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith(b"## "), out)

    def test_get_git_dir(self):
        git_dir = get_git_dir()
        self.assertTrue(git_dir.is_dir())
        self.assertEqual(git_dir.name, ".git")

    def test_rev_parse(self):
        sha = rev_parse("HEAD")
        self.assertIsNotNone(sha)
        self.assertEqual(len(sha), 40)
        self.assertIsNone(rev_parse("nonexistent_ref_12345"))

    def test_is_ancestor(self):
        c1 = rev_parse("HEAD")
        self.file1.write_text("Hello Git 2", encoding="utf-8")
        subprocess.run(["git", "commit", "-am", "Second commit"], check=True)
        c2 = rev_parse("HEAD")

        self.assertTrue(is_ancestor(c1, c2))
        self.assertFalse(is_ancestor(c2, c1))
        # An unknown object triggers exit >= 128 from git merge-base, raising GitError
        with self.assertRaises(GitError):
            is_ancestor("0" * 40, c2)

    def test_get_objects_to_push(self):
        c1 = rev_parse("HEAD")
        self.file1.write_text("Hello Git 2", encoding="utf-8")
        subprocess.run(["git", "commit", "-am", "Second commit"], check=True)
        c2 = rev_parse("HEAD")

        all_objs = get_objects_to_push(c2)
        self.assertGreater(len(all_objs), 0)

        # Excluding c1 should return only objects unique to c2
        new_objs = get_objects_to_push(c2, exclude_shas=[c1])
        self.assertGreater(len(new_objs), 0)
        self.assertLess(len(new_objs), len(all_objs))

        # Single string exclude
        new_objs_single = get_objects_to_push(c2, exclude_shas=c1)
        self.assertEqual(new_objs, new_objs_single)

        # Delta compression hint preservation: blob objects should have path hints ("<sha> <path>")
        self.assertTrue(any(" " in obj for obj in all_objs), "Path hints should be preserved for pack-objects")

        # Multi-spec / list of SHAs support
        multi_objs = get_objects_to_push([c1, c2])
        self.assertEqual(set(all_objs), set(multi_objs))

    @requires_non_ascii_names
    def test_get_objects_to_push_unicode_line_separator_in_path(self):
        # str.splitlines() breaks on U+2028 / U+0085 / \x0b, all legal in a file
        # name; the tail of the path then reached pack-objects as "garbage".
        names = ["a  โค.jpg", "b\u0085 x.jpg"]
        if os.name != "nt":
            names.append("c\x0b d.jpg")  # a control character Windows refuses
        for i, name in enumerate(names):
            p = Path(name)
            p.write_text(f"content {i}", encoding="utf-8")
            subprocess.run(["git", "add", "--", name], check=True)
        subprocess.run(["git", "commit", "-m", "odd names"], check=True)
        objs = get_objects_to_push(rev_parse("HEAD"))
        for line in objs:
            self.assertRegex(line, r"^[0-9a-f]{40}( |$)")
        create_packfile(objs)

    @requires_non_ascii_names
    def test_create_packfile_overlong_path_hint(self):
        # pack-objects --stdin splits a line longer than 40 + PATH_MAX on
        # git for Windows ("expected object ID, got garbage"); 100 Thai
        # characters are 300 bytes of path.
        # Two components: one 300-byte name cannot exist on POSIX (255-byte limit).
        name = "/".join(["โ" * 60, "โ" * 40 + ".jpg"])
        Path(name).parent.mkdir()
        Path(name).write_text("long", encoding="utf-8")
        subprocess.run(["git", "add", "--", name], check=True)
        subprocess.run(["git", "commit", "-m", "long name"], check=True)
        objs = get_objects_to_push(rev_parse("HEAD"))
        self.assertTrue(any(len(o.encode("utf-8")) > 302 for o in objs))
        pack_sha, _, _ = create_packfile(objs)
        self.assertTrue(pack_sha)

    def test_get_objects_to_push_multiple_exclusions(self):
        # Base commit
        c1 = rev_parse("HEAD")

        # Branch B
        subprocess.run(["git", "checkout", "-b", "branch-b"], check=True)
        (self.repo_dir / "b.txt").write_text("branch b content", encoding="utf-8")
        subprocess.run(["git", "add", "b.txt"], check=True)
        subprocess.run(["git", "commit", "-m", "Commit on B"], check=True)
        b_sha = rev_parse("HEAD")

        # Branch C branching off c1
        subprocess.run(["git", "checkout", c1, "-b", "branch-c"], check=True)
        (self.repo_dir / "c.txt").write_text("branch c content", encoding="utf-8")
        subprocess.run(["git", "add", "c.txt"], check=True)
        subprocess.run(["git", "commit", "-m", "Commit on C"], check=True)
        c_sha = rev_parse("HEAD")

        # Merge B and C
        subprocess.run(["git", "merge", "--no-ff", "-m", "Merge B and C", b_sha], check=True)
        merge_sha = rev_parse("HEAD")

        # With both b_sha and c_sha excluded, only the merge commit objects should be returned.
        # With git's --not toggle bug, repeating --not would have toggled c_sha back on.
        objs_both_excluded = get_objects_to_push(merge_sha, exclude_shas=[b_sha, c_sha])
        objs_b_only_excluded = get_objects_to_push(merge_sha, exclude_shas=[b_sha])
        self.assertLess(len(objs_both_excluded), len(objs_b_only_excluded))

    def test_get_objects_to_push_ignores_exclusions_it_does_not_have(self):
        """An exclusion absent locally must be ignored, not fatal.

        Over diverged history the remote tip is a commit this clone has never
        fetched, and handing it to "rev-list --not" fails with "bad object" --
        which made a legitimate force-push impossible.
        """
        head = rev_parse("HEAD")
        missing = "0" * 40
        self.assertEqual(
            get_objects_to_push(head, exclude_shas=[missing]),
            get_objects_to_push(head),
        )

    def test_filter_existing_objects(self):
        head = rev_parse("HEAD")
        missing = "0" * 40
        self.assertEqual(filter_existing_objects([head, missing]), [head])
        self.assertEqual(filter_existing_objects([head, head]), [head])  # de-duplicated
        self.assertEqual(filter_existing_objects(head), [head])          # bare string
        self.assertEqual(filter_existing_objects([missing]), [])
        self.assertEqual(filter_existing_objects([]), [])
        self.assertEqual(filter_existing_objects(None), [])

    def test_filter_existing_objects_ignores_input_that_is_not_a_sha(self):
        """A malformed SHA must not become an exclusion.

        The result feeds ``git rev-list ... ^<sha>``, so returning a bad value
        here would *exclude* the wrong objects from a push -- the direction that
        loses data rather than merely wasting bandwidth.  Garbage in has to mean
        "exclude nothing", and it should not reach a subprocess at all.
        """
        self.assertEqual(filter_existing_objects(["not-a-sha", "", "zzzz"]), [])
        # `$` also matches before a trailing newline, so `match` would take
        # this: 40 hex digits and a newline is not an object name (A12.2).
        self.assertEqual(filter_existing_objects(["a" * 40 + "\n"]), [])

    def test_create_and_install_packfile(self):
        c1 = rev_parse("HEAD")
        objs = get_objects_to_push(c1)
        self.assertGreater(len(objs), 0)

        # Empty objects returns empty
        self.assertEqual(create_packfile([]), ("", b"", b""))

        pack_sha, pack_bytes, idx_bytes = create_packfile(objs)
        self.assertTrue(pack_sha)
        self.assertGreater(len(pack_bytes), 0)
        self.assertGreater(len(idx_bytes), 0)

        # Test staged_dir creates and returns Path objects
        with tempfile.TemporaryDirectory() as stage_td:
            s_sha, s_pack, s_idx = create_packfile(objs, staged_dir=stage_td)
            self.assertEqual(s_sha, pack_sha)
            self.assertTrue(isinstance(s_pack, Path))
            self.assertTrue(isinstance(s_idx, Path))
            self.assertTrue(s_pack.is_file())
            self.assertTrue(s_idx.is_file())
            self.assertEqual(s_pack.read_bytes(), pack_bytes)

        # Create another bare repo and install packfile into it
        with tempfile.TemporaryDirectory() as td2, patch.dict(os.environ, {"GIT_DIR": td2}):          # by name, as git gives it to a helper: safe.bareRepository=explicit
            bare_dir = Path(td2)
            subprocess.run(["git", "init", "--bare", str(bare_dir)], check=True, capture_output=True)
            orig_cwd2 = os.getcwd()
            try:
                os.chdir(str(bare_dir))
                install_packfile(f"pack-{pack_sha}.pack", pack_bytes, idx_bytes)
                installed_pack = bare_dir / "objects" / "pack" / f"pack-{pack_sha}.pack"
                self.assertTrue(installed_pack.is_file())

                # Test install with automatic index generation (idx_bytes=None)
                install_packfile(f"pack-auto-{pack_sha}.pack", pack_bytes, idx_bytes=None)
                auto_idx = bare_dir / "objects" / "pack" / f"pack-auto-{pack_sha}.idx"
                self.assertTrue(auto_idx.is_file())

                # Test install with corrupted idx: must verify, discard bad idx, and regenerate locally (N-5)
                corrupt_idx_bytes = b"<html>502 Bad Gateway</html>"
                install_packfile(f"pack-corrupt-{pack_sha}.pack", pack_bytes, idx_bytes=corrupt_idx_bytes)
                corrupt_fixed_idx = bare_dir / "objects" / "pack" / f"pack-corrupt-{pack_sha}.idx"
                self.assertTrue(corrupt_fixed_idx.is_file())
                _, _, code = run_git(["verify-pack", "-v", str(corrupt_fixed_idx)])
                self.assertEqual(code, 0)
            finally:
                os.chdir(orig_cwd2)

    def test_installing_a_pack_over_an_existing_name_succeeds(self):
        """A re-install must not die on git's own read-only pack files.

        git writes pack and index files read-only (0444) to protect them, and
        on Windows ``os.replace`` onto a read-only destination fails with
        ``PermissionError: [WinError 5]``.  Re-installing a name that was
        already there -- a retry, or a forced re-fetch -- therefore raised a
        permission error naming neither git nor the cause.  Latent today
        (``cmd_fetch`` checks for the name before downloading) and fatal for
        the first caller that retries.

        The read-only bit is set explicitly so the test reproduces git's state
        on every platform rather than only where the failure happens.
        """
        head = rev_parse("HEAD")
        pack_sha, pack_bytes, idx_bytes = create_packfile(get_objects_to_push(head))

        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"GIT_DIR": td}):
            bare_dir = Path(td)
            subprocess.run(["git", "init", "--bare", str(bare_dir)], check=True, capture_output=True)
            orig_cwd = os.getcwd()
            try:
                os.chdir(str(bare_dir))
                pack_name = f"pack-{pack_sha}.pack"
                pack_dir = bare_dir / "objects" / "pack"
                install_packfile(pack_name, pack_bytes, idx_bytes)
                (pack_dir / pack_name).chmod(0o444)
                (pack_dir / f"pack-{pack_sha}.idx").chmod(0o444)

                install_packfile(pack_name, pack_bytes, idx_bytes)

                self.assertTrue((pack_dir / pack_name).is_file())
                _, _, code = run_git(["verify-pack", "-v", str(pack_dir / f"pack-{pack_sha}.idx")])
                self.assertEqual(code, 0)
            finally:
                os.chdir(orig_cwd)

    def test_git_config_helpers(self):
        # Set config
        subprocess.run(["git", "config", "test.key", "some_value"], check=True)
        subprocess.run(["git", "config", "test.booltrue", "true"], check=True)
        subprocess.run(["git", "config", "test.boolfalse", "false"], check=True)
        subprocess.run(["git", "config", "test.intval", "42"], check=True)
        subprocess.run(["git", "config", "test.badint", "not_a_number"], check=True)

        self.assertEqual(get_git_config("test.key"), "some_value")
        self.assertEqual(get_git_config("test.missing", default="def"), "def")

        self.assertTrue(get_git_config_bool("test.booltrue"))
        self.assertFalse(get_git_config_bool("test.boolfalse"))
        self.assertTrue(get_git_config_bool("test.missing", default=True))

        # git's own reading of a boolean, every spelling of it, and a key with no value at all (which git reads as true; round 8, W167)
        for spelling, wanted in (("on", True), ("yes", True), ("1", True), ("2", True), ("off", False), ("no", False), ("0", False)):
            subprocess.run(["git", "config", "test.spelled", spelling], check=True)
            self.assertEqual(get_git_config_bool("test.spelled"), wanted, spelling)
        with open(".git/config", "a", encoding="utf-8") as config:
            config.write("[test]\n\tvalueless\n\tblank =\n")
        self.assertTrue(get_git_config_bool("test.valueless"))
        self.assertFalse(get_git_config_bool("test.blank", default=True))

        self.assertEqual(get_git_config_int("test.intval", default=0), 42)
        self.assertEqual(get_git_config_int("test.badint", default=10), 10)
        self.assertEqual(get_git_config_int("test.missing", default=99), 99)


class TestTipsAreLocallyComplete(unittest.TestCase):
    """The fetch skip's new premise: presence of the tip implies its history.

    An interrupted multi-pack fetch leaves the newest pack installed and an
    older one missing; the tip resolves, the parents do not, and the skip then
    wedges every later fetch (REVIEW.sonnet-5.5 A2).  Closing the object list
    with rev-list detects the hole; the healthy case must stay cheap and quiet.
    """

    def setUp(self):
        import tempfile
        self.td = tempfile.TemporaryDirectory()
        self.repo = Path(self.td.name)
        r = subprocess.run

        def git(*args, **kw):
            return r(["git", "-C", str(self.repo), *args], capture_output=True, text=True, **kw)

        git("init", "-q", "-b", "main", ".")
        git("config", "user.email", "t@example.com")
        git("config", "user.name", "T")
        (self.repo / "a.txt").write_text("a" + chr(10), encoding="utf-8")
        git("add", "-A")
        git("commit", "-qm", "A")
        git("repack", "-adq")                      # pack 1: A's objects
        (self.repo / "b.txt").write_text("b" + chr(10), encoding="utf-8")
        git("add", "-A")
        git("commit", "-qm", "B")
        self.tip = git("rev-parse", "main").stdout.strip()
        parent = git("rev-parse", "main~1").stdout.strip()
        listed = git("rev-list", "--objects", self.tip, "--not", parent).stdout
        r(["git", "pack-objects", "-q", str(self.repo / ".git/objects/pack/pack2")],
          cwd=str(self.repo), input=listed, text=True, capture_output=True)
        packs = sorted((self.repo / ".git/objects/pack").glob("*.pack"))
        self.old_pack = [p for p in packs if not p.name.startswith("pack2")][0]
        self._cwd = os.getcwd()
        os.chdir(str(self.repo))

    def tearDown(self):
        os.chdir(self._cwd)
        self.td.cleanup()

    def test_a_healthy_store_answers_true(self):
        self.assertTrue(tips_are_locally_complete([self.tip]))

    def test_a_missing_parent_pack_answers_false(self):
        # Delete the pack that carries the parent: the tip still resolves from
        # the newer pack, which is exactly the interrupted-fetch state.
        for suffix in (".pack", ".idx", ".rev"):
            victim = self.old_pack.with_suffix(suffix)
            if victim.exists():
                os.chmod(victim, stat.S_IWRITE)   # git writes packs read-only
                victim.unlink()
        out = subprocess.run(
            ["git", "-C", str(self.repo), "cat-file", "-t", self.tip],
            capture_output=True, text=True,
        )
        self.assertEqual(out.stdout.strip(), "commit", "the tip must still resolve")
        self.assertFalse(tips_are_locally_complete([self.tip]))

    def test_garbage_answers_false(self):
        self.assertFalse(tips_are_locally_complete(["not-a-sha"]))


class TestGitUtilErrorHandling(unittest.TestCase):
    """Test error handling in git_util."""

    @patch("git_remote_seafile.git_util.run_git")
    def test_get_git_dir_failure(self, mock_run):
        mock_run.return_value = (b"", b"fatal: not a git repository", 128)
        with self.assertRaises(GitError):
            get_git_dir()

    @patch("git_remote_seafile.git_util.run_git")
    def test_get_objects_to_push_failure(self, mock_run):
        mock_run.return_value = (b"", b"fatal: bad object", 128)
        with self.assertRaises(GitError):
            get_objects_to_push("deadbeef")

    @patch("git_remote_seafile.git_util.run_git")
    def test_create_packfile_pack_objects_error(self, mock_run):
        mock_run.return_value = (b"", b"fatal: pack-objects failed", 1)
        with self.assertRaises(GitError):
            create_packfile(["abcd1234abcd1234abcd1234abcd1234abcd1234"])


class TestInstallPackfileAtomicity(unittest.TestCase):
    """A failed install must not leave a partial packfile at the final path.

    cmd_fetch decides whether to download a pack by checking whether a file of
    that *name* already exists.  A truncated .pack left behind by a failed
    install is therefore never retried and poisons the object store for good,
    so the final path must only ever be populated by a complete, verified pack.
    """

    def test_failed_install_leaves_no_packfile_behind(self):
        with tempfile.TemporaryDirectory() as td:
            with patch("git_remote_seafile.git_util.get_git_dir", return_value=Path(td)):
                with self.assertRaises(GitError):
                    install_packfile("pack-deadbeef.pack", b"this is not a packfile", None)

            pack_dir = Path(td) / "objects" / "pack"
            leftovers = sorted(p.name for p in pack_dir.glob("pack-deadbeef*")) if pack_dir.is_dir() else []
            self.assertEqual(leftovers, [], f"partial packfile left at the final path: {leftovers}")

    def test_failed_install_leaves_no_stray_temp_files(self):
        with tempfile.TemporaryDirectory() as td:
            with patch("git_remote_seafile.git_util.get_git_dir", return_value=Path(td)):
                with self.assertRaises(GitError):
                    install_packfile("pack-deadbeef.pack", b"still not a packfile", None)

            pack_dir = Path(td) / "objects" / "pack"
            all_files = sorted(p.name for p in pack_dir.iterdir()) if pack_dir.is_dir() else []
            self.assertEqual(all_files, [], f"stray files left in the pack directory: {all_files}")


class TestInstallPackfileStagedInputs(unittest.TestCase):
    """install_packfile also accepts paths, and must not silently copy them.

    The streaming fetch path stages a multi-gigabyte pack on disk precisely to
    avoid buffering it in memory.  Re-copying it at install time would undo the
    reason the staging exists, so ``move=True`` has to *consume* the staged
    files rather than leave duplicates behind -- a branch the in-memory tests
    never reach, because they pass ``bytes``.
    """

    def _bare_repo(self, td: str) -> Path:
        bare_dir = Path(td)
        subprocess.run(["git", "init", "--bare", str(bare_dir)], check=True, capture_output=True)
        return bare_dir

    def _stage(self, stage_td: str, objs: list[str]) -> tuple[str, Path, Path]:
        """Write a pack/idx pair into *stage_td*; return (name, pack, idx).

        Built from ``create_packfile``'s in-memory output rather than its
        ``staged_dir=`` argument on purpose.  That argument makes git stage the
        pack inside the *repository's* ``objects/pack`` and then rename it to
        the requested directory, which fails with "Improper link" (EXDEV)
        whenever that directory is on another drive -- the constraint
        ``git_util.py:217-219`` documents, and which the production caller
        avoids by staging inside the git dir (``helper.py:320``).  The subject
        here is ``install_packfile``'s handling of *paths*, so the files are
        written wherever the test wants them.
        """
        pack_sha, pack_bytes, idx_bytes = create_packfile(objs)
        pack_name = f"pack-{pack_sha}.pack"
        staged_pack = Path(stage_td) / pack_name
        staged_idx = Path(stage_td) / f"pack-{pack_sha}.idx"
        staged_pack.write_bytes(pack_bytes)
        staged_idx.write_bytes(idx_bytes)
        return pack_name, staged_pack, staged_idx

    def test_install_from_staged_paths_moves_them(self):
        objs = get_objects_to_push(rev_parse("HEAD"))

        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as stage_td:
            bare_dir = self._bare_repo(td)
            pack_name, staged_pack, staged_idx = self._stage(stage_td, objs)

            with patch("git_remote_seafile.git_util.get_git_dir", return_value=bare_dir):
                install_packfile(pack_name, staged_pack, staged_idx, move=True)

            pack_dir = bare_dir / "objects" / "pack"
            self.assertTrue((pack_dir / pack_name).is_file())
            self.assertTrue((pack_dir / staged_idx.name).is_file())
            self.assertFalse(staged_pack.exists(), "move=True left the staged pack behind")
            self.assertFalse(staged_idx.exists(), "move=True left the staged index behind")

    def test_install_from_staged_paths_copies_them_when_not_moving(self):
        """move=False must leave the caller's staged files alone.

        The fetch path may want to retry an install, so the default has to be
        non-destructive: the staged copy belongs to the caller, not to us.
        """
        objs = get_objects_to_push(rev_parse("HEAD"))

        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as stage_td:
            bare_dir = self._bare_repo(td)
            pack_name, staged_pack, staged_idx = self._stage(stage_td, objs)

            with patch("git_remote_seafile.git_util.get_git_dir", return_value=bare_dir):
                install_packfile(pack_name, staged_pack, staged_idx)

            pack_dir = bare_dir / "objects" / "pack"
            self.assertTrue((pack_dir / pack_name).is_file())
            self.assertTrue(staged_pack.exists(), "the default must not consume the staged pack")
            self.assertTrue(staged_idx.exists(), "the default must not consume the staged index")

    def test_a_pack_whose_index_cannot_be_rebuilt_is_rejected(self):
        """Discarding a bad index is best-effort; rebuilding it is not.

        When the supplied index fails verification it is thrown away and git is
        asked to regenerate one.  If that fails too there is nothing safe to
        publish, so the install must raise rather than leave an unindexed pack
        at the final path.  The discard is allowed to fail as well -- Windows
        can hold the file open -- and must not mask the real error.
        """
        with tempfile.TemporaryDirectory() as td:
            bare_dir = self._bare_repo(td)

            with patch("git_remote_seafile.git_util.get_git_dir", return_value=bare_dir), patch(
                "pathlib.Path.unlink", side_effect=OSError("in use")
            ):
                with self.assertRaises(GitError) as ctx:
                    install_packfile("pack-badcafe.pack", b"not a pack", b"not an index")

            self.assertIn("index-pack failed", str(ctx.exception))


class TestCleanGitEnv(unittest.TestCase):
    """git commands aimed at a scratch repository must not inherit GIT_DIR.

    A remote helper is launched by git, which exports GIT_DIR pointing at the
    caller's repository.  That variable overrides -C, so a compaction running
    inside a helper would otherwise try to repack the caller's repo instead of
    its own scratch copy and fail with "not a git repository".
    """

    def test_removes_repo_locating_vars(self):
        with patch.dict(
            os.environ,
            {"GIT_DIR": ".git", "GIT_WORK_TREE": "/w", "GIT_INDEX_FILE": "/i", "PATH": "/bin"},
            clear=True,
        ):
            env = clean_git_env()
        self.assertNotIn("GIT_DIR", env)
        self.assertNotIn("GIT_WORK_TREE", env)
        self.assertNotIn("GIT_INDEX_FILE", env)
        self.assertEqual(env.get("PATH"), "/bin")

    def test_removes_what_would_rewrite_the_history_a_scratch_repository_reads(self):
        """W14: a graft file, a shallow file or replace refs in the caller's environment would make `gc --full` see another history."""
        with patch.dict(
            os.environ,
            {"GIT_GRAFT_FILE": "/g", "GIT_SHALLOW_FILE": "/s", "GIT_REPLACE_REF_BASE": "refs/mine/", "PATH": "/bin"},
            clear=True,
        ):
            env = clean_git_env()
        for var in ("GIT_GRAFT_FILE", "GIT_SHALLOW_FILE", "GIT_REPLACE_REF_BASE"):
            self.assertNotIn(var, env)
        self.assertEqual(env.get("GIT_NO_REPLACE_OBJECTS"), "1")

    def test_keeps_unrelated_variables(self):
        with patch.dict(
            os.environ,
            {"GIT_AUTHOR_NAME": "someone", "SEAFILE_TOKEN": "tok"},
            clear=True,
        ):
            env = clean_git_env()
        self.assertEqual(env.get("GIT_AUTHOR_NAME"), "someone")
        self.assertEqual(env.get("SEAFILE_TOKEN"), "tok")


class TestHexShaValidation(unittest.TestCase):
    def test_valid_sha1_and_sha256(self):
        self.assertTrue(bool(HEX_SHA_RE.fullmatch("a" * 40)))
        self.assertTrue(bool(HEX_SHA_RE.fullmatch("F" * 40)))
        self.assertTrue(bool(HEX_SHA_RE.fullmatch("0123456789abcdef" * 4)))
        self.assertTrue(bool(HEX_SHA_RE.fullmatch("0123456789ABCDEF" * 4)))

    def test_invalid_sha(self):
        self.assertIsNone(HEX_SHA_RE.fullmatch("a" * 39))
        self.assertIsNone(HEX_SHA_RE.fullmatch("a" * 41))
        self.assertIsNone(HEX_SHA_RE.fullmatch("g" * 40))
        self.assertIsNone(HEX_SHA_RE.fullmatch("a" * 40 + "\n"))
        self.assertIsNone(HEX_SHA_RE.fullmatch(""))


class TestGitConfig(unittest.TestCase):
    def test_config_readers(self):
        with patch("git_remote_seafile.git_util.run_git", return_value=(b"true\n", b"", 0)):
            self.assertTrue(get_git_config_bool("seafile.autogc"))

        with patch("git_remote_seafile.git_util.run_git", return_value=(b"false\n", b"", 0)):
            self.assertFalse(get_git_config_bool("seafile.autogc"))

        with patch("git_remote_seafile.git_util.run_git", return_value=(b"", b"", 1)):          # unset: the default
            self.assertTrue(get_git_config_bool("seafile.autogc", default=True))
            self.assertFalse(get_git_config_bool("seafile.autogc", default=False))
        with patch("git_remote_seafile.git_util.get_git_config", return_value=None):
            self.assertEqual(get_git_config_int("seafile.gcthreshold", default=25), 25)

        with patch("git_remote_seafile.git_util.get_git_config", return_value="35"):
            self.assertEqual(get_git_config_int("seafile.gcthreshold", default=20), 35)

        with patch("git_remote_seafile.git_util.get_git_config", return_value="abc"):
            # A non-numeric value must not silently read as the default --
            # a typo'd setting looks exactly like an honoured one otherwise.
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                self.assertEqual(get_git_config_int("seafile.locklease", default=60), 60)
            self.assertIn("not an integer", stderr.getvalue())
            self.assertIn("seafile.locklease", stderr.getvalue())


class TestCloneCompletenessProbes(unittest.TestCase):
    """is_shallow_repository / has_promisor_remote / objects_may_be_incomplete.

    These three gate the fetch-skip heuristic, which reasons from tip-commit
    presence and is therefore sound only in a full clone.
    """

    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name)
        self.orig_cwd = os.getcwd()

    def tearDown(self):
        os.chdir(self.orig_cwd)
        self.td.cleanup()

    def _init(self, path: Path) -> Path:
        subprocess.run(["git", "init", str(path)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(path), "config", "user.name", "Test User"], check=True)
        subprocess.run(["git", "-C", str(path), "config", "user.email", "t@example.com"], check=True)
        return path

    def _commit(self, repo: Path, name: str, body: str) -> None:
        (repo / name).write_text(body, encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(repo), "commit", "-m", f"add {name}"],
            check=True, capture_output=True,
        )

    def _two_commit_source(self) -> Path:
        src = self._init(self.root / "src")
        self._commit(src, "a.txt", "a")
        self._commit(src, "b.txt", "b")
        return src

    def test_a_full_clone_is_not_reported_incomplete(self):
        src = self._two_commit_source()
        dst = self.root / "full"
        subprocess.run(["git", "clone", str(src), str(dst)], check=True, capture_output=True)

        os.chdir(str(dst))
        self.assertFalse(is_shallow_repository())
        self.assertFalse(has_promisor_remote())
        self.assertFalse(objects_may_be_incomplete())

    def test_a_shallow_clone_is_reported_incomplete(self):
        """`--depth 1` has the tip but a truncated history."""
        src = self._two_commit_source()
        dst = self.root / "shallow"
        subprocess.run(
            ["git", "clone", "--depth", "1", src.as_uri(), str(dst)],
            check=True, capture_output=True,
        )

        os.chdir(str(dst))
        self.assertTrue(is_shallow_repository())
        self.assertTrue(objects_may_be_incomplete())

    def test_a_clone_that_borrows_objects_is_reported_incomplete(self):
        """`git clone --shared` (objects/info/alternates) resolves the tip through another
        store; a skipped download would leave this clone depending on it (DS A3)."""
        src = self._two_commit_source()
        dst = self.root / "borrowing"
        subprocess.run(["git", "clone", "--shared", str(src), str(dst)],
                       check=True, capture_output=True)
        self.assertTrue((dst / ".git" / "objects" / "info" / "alternates").is_file())

        os.chdir(str(dst))
        self.assertFalse(is_shallow_repository())
        self.assertFalse(has_promisor_remote())
        self.assertTrue(objects_may_be_incomplete())

    def test_borrowing_through_the_environment_is_reported_incomplete(self):
        src = self._two_commit_source()
        dst = self.root / "full-env"
        subprocess.run(["git", "clone", str(src), str(dst)], check=True, capture_output=True)
        os.chdir(str(dst))
        self.assertFalse(objects_may_be_incomplete())
        with patch.dict(os.environ, {"GIT_ALTERNATE_OBJECT_DIRECTORIES": str(src / ".git" / "objects")}):
            self.assertTrue(objects_may_be_incomplete())

    def test_a_promisor_remote_is_reported_incomplete(self):
        """The key `git clone --filter=blob:none` records on its remote."""
        src = self._two_commit_source()
        dst = self.root / "partial"
        subprocess.run(["git", "clone", str(src), str(dst)], check=True, capture_output=True)
        # Set the key directly: the probe is being tested for what it *reads*,
        # not for git's own clone plumbing.
        subprocess.run(
            ["git", "-C", str(dst), "config", "remote.origin.promisor", "true"],
            check=True, capture_output=True,
        )

        os.chdir(str(dst))
        self.assertTrue(has_promisor_remote())
        self.assertTrue(objects_may_be_incomplete())

    def test_a_promisor_key_set_to_false_is_not_incomplete(self):
        src = self._two_commit_source()
        dst = self.root / "notpartial"
        subprocess.run(["git", "clone", str(src), str(dst)], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(dst), "config", "remote.origin.promisor", "false"],
            check=True, capture_output=True,
        )

        os.chdir(str(dst))
        self.assertFalse(has_promisor_remote())
        self.assertFalse(objects_may_be_incomplete())

    def test_a_question_git_could_not_answer_is_not_a_no(self):
        """W568: each of the two failing by itself, in a clone that is whole."""
        os.chdir(str(self._two_commit_source()))
        real = git_util.run_git
        for question, part in ((is_shallow_repository, "--is-shallow-repository"), (has_promisor_remote, "--get-regexp")):
            with self.subTest(part), patch.object(git_util, "run_git", lambda args, *a, part=part, **k: (b"", b"fatal: injected", 128) if part in args else real(args, *a, **k)):
                with self.assertRaisesRegex(git_util.GitError, "injected"):
                    question()
                self.assertTrue(objects_may_be_incomplete())

    def test_a_mirror_whose_refspecs_cannot_be_read_does_not_track_nothing(self):
        """Review of W568: "tracks nothing" lets a ``fetch --prune`` of an empty listing delete every branch."""
        src, dst = self._two_commit_source(), self.root / "mirror"
        subprocess.run(["git", "clone", "--mirror", str(src), str(dst)], check=True, capture_output=True)
        os.chdir(str(dst))
        self.assertTrue(git_util.remote_tracking_refs("origin"))
        real = git_util.run_git
        for part in ("remote.origin.fetch", "for-each-ref"):
            with self.subTest(part), patch.object(git_util, "run_git", lambda args, *a, part=part, **k: (b"", b"fatal: injected", 128) if part in args else real(args, *a, **k)):
                for ask in (git_util.remote_tracking_refs, git_util.tracked_remote_names):
                    with self.assertRaisesRegex(git_util.GitError, "injected"):
                        ask("origin")

    def test_no_home_folder_is_no_setting_and_no_warning(self):
        os.chdir(str(self._two_commit_source()))
        with patch.object(git_util, "run_git", return_value=(b"", b"fatal: $HOME not set\n", 128)), patch("sys.stderr", io.StringIO()) as err:
            self.assertIsNone(git_util._config_text("seafile.gittimeout", "--global"))
        self.assertEqual(err.getvalue(), "")

    def test_a_setting_git_could_not_read_is_said(self):
        os.chdir(str(self._two_commit_source()))
        real = git_util.run_git
        with patch.object(git_util, "run_git", lambda args, *a, **k: (b"", b"fatal: injected", 128) if "--get" in args else real(args, *a, **k)), \
                patch("sys.stderr", io.StringIO()) as err:
            self.assertEqual(get_git_config("seafile.gcthreshold", "7"), "7")
        self.assertIn("Warning: git could not read the setting seafile.gcthreshold (fatal: injected)", err.getvalue())

    def test_an_unanswerable_probe_fails_safe(self):
        """No git, no answer -- and "no answer" must mean "fetch", not "skip"."""
        os.chdir(str(self.root))  # not a repository
        with patch("git_remote_seafile.git_util.run_git", side_effect=OSError("no git")):
            self.assertTrue(objects_may_be_incomplete())


class TestSubprocessTimeouts(unittest.TestCase):
    """H-24 -- a git child that never returns is an error, not a wait.

    Covers both spawn sites: ``run_git`` (which every helper-side git command
    goes through) and ``filter_existing_objects`` (which dodges it, because it
    feeds the child on stdin).  The second must also stay *safe* when its wait is
    cut short -- it answers "nothing is present", the direction that costs a
    redundant download rather than a wrong skip -- but it says so on stderr
    instead of silently looking like an empty object store.
    """

    def test_run_git_kills_the_child_and_raises_on_timeout(self):
        with patch("git_remote_seafile.children.Child.wait", return_value=False), self.assertRaises(GitError) as ctx:
            run_git(["cat-file", "--batch"], input_bytes=b"", timeout=0.001)
        self.assertIn("did not finish within 0.001s", str(ctx.exception))

    def test_filter_existing_objects_warns_and_returns_empty_on_timeout(self):
        stderr = io.StringIO()
        with (
            patch("git_remote_seafile.git_util.get_git_dir", return_value=None),
            # The ceiling is resolved before the child is spawned, and resolving
            # it is itself a git call.  Pin it, or the Popen mock below is spent
            # on the config read instead of the cat-file this test is about.
            patch("git_remote_seafile.git_util.get_git_timeout", return_value=0.001),
            patch("git_remote_seafile.children.Child.wait", return_value=False),
            patch("sys.stderr", stderr),
        ):
            self.assertEqual(filter_existing_objects(["a" * 40]), [])
        self.assertIn("cat-file", stderr.getvalue())


class TestGitTimeoutCeiling(unittest.TestCase):
    """N2 -- the ceiling is raisable, but only by the machine owner.

    A hard cap protects the user from a wedged git child; a repository that could
    raise it could remove that protection, so it answers only to the environment
    and to the system and global git scopes.  That trust boundary is the point of
    this class, and the same reason ``get_trusted_git_config_bool`` exists.
    """

    @staticmethod
    def _empty_env():
        """Pin ``SEAFILE_GIT_TIMEOUT`` empty, so the config scope is the one asked."""
        return patch.dict(os.environ, {"SEAFILE_GIT_TIMEOUT": ""})

    def test_the_trusted_scope_sets_the_ceiling(self):
        with (
            patch("git_remote_seafile.git_util._GIT_TIMEOUT", None),
            self._empty_env(),
            patch(
                "git_remote_seafile.git_util.get_trusted_git_config_int",
                return_value=900,
            ),
        ):
            self.assertEqual(get_git_timeout(), 900)

    def test_the_environment_sets_the_ceiling(self):
        with (
            patch("git_remote_seafile.git_util._GIT_TIMEOUT", None),
            patch.dict(os.environ, {"SEAFILE_GIT_TIMEOUT": "900"}),
            patch(
                "git_remote_seafile.git_util.get_trusted_git_config_int",
                return_value=600,
            ) as reader,
        ):
            self.assertEqual(get_git_timeout(), 900)
        reader.assert_not_called()

    def test_a_non_integer_environment_value_is_ignored(self):
        stderr = io.StringIO()
        with (
            patch("git_remote_seafile.git_util._GIT_TIMEOUT", None),
            patch.dict(os.environ, {"SEAFILE_GIT_TIMEOUT": "soon"}),
            patch(
                "git_remote_seafile.git_util.get_trusted_git_config_int",
                return_value=GIT_TIMEOUT,
            ),
            patch("sys.stderr", stderr),
        ):
            self.assertEqual(get_git_timeout(), GIT_TIMEOUT)
        self.assertIn("not an integer", stderr.getvalue())

    def test_the_default_stands_when_nothing_is_configured(self):
        with (
            patch("git_remote_seafile.git_util._GIT_TIMEOUT", None),
            self._empty_env(),
            patch(
                "git_remote_seafile.git_util.get_trusted_git_config_int",
                return_value=GIT_TIMEOUT,
            ),
        ):
            self.assertEqual(get_git_timeout(), GIT_TIMEOUT)

    def test_a_non_positive_value_is_refused_out_loud(self):
        stderr = io.StringIO()
        with (
            patch("git_remote_seafile.git_util._GIT_TIMEOUT", None),
            self._empty_env(),
            patch(
                "git_remote_seafile.git_util.get_trusted_git_config_int",
                return_value=0,
            ),
            patch("sys.stderr", stderr),
        ):
            self.assertEqual(get_git_timeout(), GIT_TIMEOUT)
        self.assertIn("is not positive", stderr.getvalue())

    def test_a_huge_value_is_clamped_with_a_warning_instead_of_overflowing(self):
        """gemini-4-hydrogen-2-B4: SEAFILE_GIT_TIMEOUT=99999999999 reached Popen.communicate and
        raised OverflowError."""
        stderr = io.StringIO()
        with (
            patch("git_remote_seafile.git_util._GIT_TIMEOUT", None),
            self._empty_env(),
            patch(
                "git_remote_seafile.git_util.get_trusted_git_config_int",
                return_value=99999999999,
            ),
            patch("sys.stderr", stderr),
        ):
            value = get_git_timeout()
        self.assertEqual(value, 10_000_000)
        self.assertIn("a git timeout of 99999999999s is more than", stderr.getvalue())

    def test_a_repository_cannot_raise_its_own_ceiling(self):
        # The real reader against a real repository-local setting: if the
        # ceiling ever grew a `--local` fallback, this is what would catch it.
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run(["git", "init", "-q", tmp], check=True)
            subprocess.run(
                ["git", "-C", tmp, "config", "seafile.gittimeout", "99999"],
                check=True,
            )
            previous = os.getcwd()
            os.chdir(tmp)
            try:
                with (
                    patch("git_remote_seafile.git_util._GIT_TIMEOUT", None),
                    self._empty_env(),
                ):
                    self.assertNotEqual(get_git_timeout(), 99999)
            finally:
                os.chdir(previous)

    def test_run_git_resolves_the_ceiling_when_none_is_given(self):
        with (
            patch(
                "git_remote_seafile.git_util.get_git_timeout", return_value=42
            ) as ceiling,
        ):
            run_git(["--version"])
        ceiling.assert_called_once()

    def test_the_config_is_read_once_per_process(self):
        with (
            patch("git_remote_seafile.git_util._GIT_TIMEOUT", None),
            self._empty_env(),
            patch(
                "git_remote_seafile.git_util.get_trusted_git_config_int",
                return_value=600,
            ) as reader,
        ):
            get_git_timeout()
            get_git_timeout()
        self.assertEqual(reader.call_count, 1)


class TheConfigInjectionIsScrubbedForScratchGitOnly(unittest.TestCase):
    """Round 8: ``GIT_CONFIG_PARAMETERS`` and ``GIT_CONFIG_COUNT`` do not reach the library's scratch repositories, and DO reach the snapshot tool's git (it pins its own settings through them)."""

    def test_the_two_lists(self):
        from unittest import mock
        from git_remote_seafile import snapshot as module
        from git_remote_seafile.git_util import clean_git_env
        with mock.patch.dict("os.environ", {"GIT_CONFIG_PARAMETERS": "'a=b'", "GIT_CONFIG_COUNT": "1"}):
            env = clean_git_env()
        self.assertNotIn("a=b", env["GIT_CONFIG_PARAMETERS"], "the caller's is dropped; only the no-hooks pin is set")
        hooks = subprocess.run(["git", "config", "core.hooksPath"], env=env, capture_output=True, text=True, encoding="utf-8").stdout.strip()
        self.assertTrue(os.path.isfile(hooks), f"{hooks}: a folder there, or one that can be made, is where a program of another user can be (W642)")
        self.assertNotIn("GIT_CONFIG_COUNT", env)
        self.assertNotIn("GIT_CONFIG_PARAMETERS", module._REPO_ENV_VARS)
        self.assertNotIn("GIT_CONFIG_COUNT", module._REPO_ENV_VARS)

    def test_a_value_that_is_not_a_boolean_is_said_and_the_default_used(self):
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run(["git", "init", "-q", tmp], check=True)
            subprocess.run(["git", "-C", tmp, "config", "seafile.x", "maybe"], check=True)
            err, value = self._read_in(tmp, {}, lambda: get_git_config_bool("seafile.x", default=True))
        self.assertTrue(value)
        self.assertIn("seafile.x is not a boolean; using True", err)

    def _read_in(self, folder, env, read):
        import contextlib
        import io
        from unittest import mock
        before, err = os.getcwd(), io.StringIO()
        os.chdir(folder)
        try:
            with mock.patch.dict(os.environ, env), contextlib.redirect_stderr(err):
                value = read()
                return err.getvalue(), value
        finally:
            os.chdir(before)

    def test_a_repository_git_cannot_read_does_not_hide_the_settings_of_the_account(self):
        """Walk-through of 2026-12-25: under a ``.git`` file that points nowhere every ``git config`` ends with 128, and doctor warned that a setting nobody had made "is not a boolean"."""
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, ".git").write_text("gitdir: Z:/nowhere/at/all\n", encoding="utf-8")
            settings = Path(tmp, "gitconfig")
            settings.write_text("[seafile]\n\tskipsafetychecks = yes\n\tgittimeout = 77\n\tbad = maybe\n", encoding="utf-8")
            env = {"GIT_CONFIG_GLOBAL": str(settings), "GIT_CONFIG_NOSYSTEM": "1"}
            err, values = self._read_in(tmp, env, lambda: (
                get_trusted_git_config_bool("seafile.skipsafetychecks"), get_trusted_git_config_bool("seafile.unset"), get_git_config_bool("seafile.unset", default=True),
                get_git_config("seafile.gittimeout"), get_trusted_git_config_int("seafile.gittimeout", 5)))
            self.assertEqual(values, (True, False, True, "77", 77))
            self.assertEqual(err, "")
            err, _value = self._read_in(tmp, env, lambda: get_trusted_git_config_bool("seafile.bad"))
            self.assertIn("seafile.bad is not a boolean; using False", err)
            settings.write_text("[seafile\n", encoding="utf-8")
            err, _value = self._read_in(tmp, env, lambda: get_trusted_git_config_bool("seafile.bad"))
            self.assertIn("Warning: git could not read the setting seafile.bad (", err)


class SnapshotEnvScrubListTests(unittest.TestCase):
    def test_the_snapshot_tool_scrubs_the_same_variables_as_the_library(self):
        from git_remote_seafile import snapshot as module
        from git_remote_seafile.git_util import _GIT_REPO_ENV_VARS

        self.assertEqual(tuple(module._REPO_ENV_VARS), tuple(_GIT_REPO_ENV_VARS))


class SweepStaleScratchTests(unittest.TestCase):
    def test_only_old_scratch_dirs_with_our_prefixes_are_removed(self):
        import os
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        from git_remote_seafile import git_util

        with tempfile.TemporaryDirectory() as td:
            git_dir = Path(td)
            old = git_dir / "grs-push-old"
            new = git_dir / "grs-fetch-new"
            other = git_dir / "objects"
            foreign = git_dir / "grs-other-old"
            for d in (old, new, other, foreign):
                d.mkdir()
            (old / "pack").write_bytes(b"x")
            stale = 1_000_000.0
            for d in (old / "pack", old, other, foreign):
                os.utime(d, (stale, stale))
            with patch.object(git_util, "get_git_dir", return_value=git_dir):
                removed = git_util.sweep_stale_scratch(max_age_seconds=3600)
            self.assertEqual(removed, 1)
            self.assertFalse(old.exists())
            self.assertTrue(new.exists())
            self.assertTrue(other.exists())
            self.assertTrue(foreign.exists())

    def test_the_folder_of_a_push_that_is_still_sending_stays(self):
        """W742: a push that sends for more than a day lost its packfiles to the next `git fetch` in the same repository."""
        from unittest.mock import patch

        from git_remote_seafile import git_util

        with tempfile.TemporaryDirectory() as td:
            git_dir = Path(td)
            running = [git_util.push_staging(git_dir)]
            self.assertEqual(len(running[0].name), len("grs-push-") + 8, "git opens paths below it that are at their limit on Windows")
            ended = git_dir / "grs-push-ab12cd_9"
            written = git_dir / "grs-fetch-ab12cd_9"          # carries no process, and was written to a moment ago
            for folder in (*running, ended, written):
                folder.mkdir(exist_ok=True)
                (folder / "pack").write_bytes(b"x")
                if folder == ended:
                    (folder / "process").write_text("7")
                for file in folder.iterdir() if folder != written else ():
                    os.utime(file, (1_000_000.0, 1_000_000.0))
                os.utime(folder, (1_000_000.0, 1_000_000.0))
            with patch.object(git_util, "get_git_dir", return_value=git_dir), patch.object(git_util.children, "pid_is_alive", side_effect=lambda pid: pid == os.getpid()):
                self.assertEqual(git_util.sweep_stale_scratch(), 1)
            self.assertEqual({p.name for p in git_dir.iterdir()}, {p.name for p in (*running, written)})

    def test_a_push_whose_process_cannot_be_read_stays(self):
        from unittest.mock import patch

        from git_remote_seafile import git_util

        with tempfile.TemporaryDirectory() as td:
            folder = git_util.push_staging(Path(td))
            for path in (folder / "process", folder):
                os.utime(path, (1_000_000.0, 1_000_000.0))
            with patch.object(git_util, "get_git_dir", return_value=Path(td)), patch.object(Path, "read_text", side_effect=PermissionError("held")):
                self.assertEqual(git_util.sweep_stale_scratch(), 0)
            self.assertTrue(folder.exists())
            with patch.object(Path, "write_text", side_effect=OSError("no space")), self.assertRaises(OSError):
                git_util.push_staging(Path(td))
            self.assertEqual(list(Path(td).iterdir()), [folder])

    def test_outside_a_repository_it_is_a_silent_no_op(self):
        from unittest.mock import patch

        from git_remote_seafile import git_util

        with patch.object(git_util, "get_git_dir", side_effect=git_util.GitError("not a repo")):
            self.assertEqual(git_util.sweep_stale_scratch(), 0)


class TrustedConfigPrecedenceTests(unittest.TestCase):
    def _run(self, system, global_):
        from unittest.mock import patch

        from git_remote_seafile import git_util

        values = {"--system": system, "--global": global_}
        calls = []

        def fake(args, *a, **k):
            scope = args[1]
            calls.append(scope)
            v = values[scope]
            return (v.encode() if v is not None else b""), b"", (0 if v is not None else 1)

        with patch.object(git_util, "run_git", side_effect=fake):
            return git_util.get_trusted_git_config_int("seafile.gittimeout", 300), calls

    def test_global_overrides_system_as_git_itself_does(self):
        value, calls = self._run(system="111", global_="222")
        self.assertEqual(value, 222)
        self.assertEqual(calls, ["--global"])

    def test_system_is_the_fallback(self):
        value, calls = self._run(system="111", global_=None)
        self.assertEqual(value, 111)
        self.assertEqual(calls, ["--global", "--system"])

    def test_unset_everywhere_is_the_default(self):
        self.assertEqual(self._run(None, None)[0], 300)



class TestRevParseOptionLookingRefs(unittest.TestCase):
    def test_a_ref_that_looks_like_an_option_is_not_passed_to_git(self):
        from git_remote_seafile.git_util import rev_parse

        with patch("git_remote_seafile.git_util.run_git") as run:
            self.assertIsNone(rev_parse("-foo"))
        run.assert_not_called()



class TestLinesOfGitOutput(unittest.TestCase):
    """Review of the classes H (W157): ``splitlines()`` broke a path at U+2028 and made the tail an object id."""

    def test_only_a_newline_ends_a_line(self):
        from git_remote_seafile.git_util import lines

        text = "aaaa a\u2028b.txt\nbbbb x\u0085y\x0cz\n"
        self.assertEqual(lines(text), ["aaaa a\u2028b.txt", "bbbb x\u0085y\x0cz"])
        self.assertEqual(lines(""), [])
        self.assertEqual(lines("one"), ["one"])
        self.assertEqual([line.split()[0] for line in lines(text)], ["aaaa", "bbbb"])


class TestRemoveTree(unittest.TestCase):
    def test_a_tree_of_read_only_files_is_actually_removed(self):
        import stat as stat_mod

        from git_remote_seafile.git_util import remove_tree

        with tempfile.TemporaryDirectory() as td:
            tree = Path(td) / "grs-push-x"
            (tree / "sub").mkdir(parents=True)
            for name in ("a.idx", "sub/b.pack"):
                f = tree / name
                f.write_bytes(b"x")
                os.chmod(f, stat_mod.S_IREAD)
            self.assertTrue(remove_tree(tree))
            self.assertFalse(tree.exists())

    def test_a_folder_that_cannot_be_deleted_is_named(self):
        import io
        from contextlib import redirect_stderr

        from git_remote_seafile.git_util import remove_tree

        with tempfile.TemporaryDirectory() as td:
            said = io.StringIO()
            with patch("shutil.rmtree", side_effect=OSError("in use")), redirect_stderr(said):
                self.assertFalse(remove_tree(td))
            self.assertIn(f"could not delete the folder {td}", said.getvalue())

    def test_a_missing_tree_is_already_gone(self):
        from git_remote_seafile.git_util import remove_tree

        with tempfile.TemporaryDirectory() as td:
            self.assertTrue(remove_tree(Path(td) / "never-existed"))

    def test_the_sweeper_counts_only_what_it_removed(self):
        import time

        from git_remote_seafile import git_util

        with tempfile.TemporaryDirectory() as td:
            git_dir = Path(td)
            keep, gone = git_dir / "grs-push-keep", git_dir / "grs-push-gone"
            keep.mkdir()
            gone.mkdir()
            old = time.time() - 3 * 24 * 3600
            os.utime(keep, (old, old))
            os.utime(gone, (old, old))
            def stubborn_remove(path):
                # one directory cannot be removed, however hard we try
                if path.name == "grs-push-keep":
                    return False
                path.rmdir()
                return True

            with patch.object(git_util, "get_git_dir", return_value=git_dir), \
                    patch.object(git_util, "remove_tree", side_effect=stubborn_remove):
                removed = git_util.sweep_stale_scratch()
            self.assertEqual(removed, 1)
            self.assertTrue(keep.exists())



class TestPushPackSkipsDeltaSearchForBigBlobs(unittest.TestCase):
    """Push-time ``pack-objects`` must not delta-search raw-data blobs.

    Measured: 1 GiB of 256 MiB random files plus 300 similar text files took
    50 s with the default window and 5.1 s with ``core.bigFileThreshold=50m``,
    at an identical pack size.  The default threshold (512 MiB) sends every
    50-500 MB raw file through a window of neighbours it will never deltify
    against, which is what made a 20 GB push exceed its timeout at any
    compression level.
    """

    def test_the_threshold_is_on_the_pack_objects_command_line(self):
        from git_remote_seafile import git_util

        seen: list[list[str]] = []
        real = git_util.run_git

        def spy(args, *a, **kw):
            seen.append(list(args))
            return real(args, *a, **kw)

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            (repo / "a.txt").write_text("hello\n")
            subprocess.run(["git", "-C", str(repo), "add", "a.txt"], check=True)
            sha = subprocess.run(
                ["git", "-C", str(repo), "ls-files", "-s"], capture_output=True, text=True, check=True
            ).stdout.split()[1]
            old = os.getcwd()
            os.chdir(repo)
            try:
                with patch.object(git_util, "run_git", spy):
                    pack_sha, pack, idx = git_util.create_packfile(
                        [sha], staged_dir=repo / "stage"
                    )
            finally:
                os.chdir(old)
            self.assertTrue(Path(pack).is_file())
            self.assertTrue(Path(idx).is_file())

        packs = [a for a in seen if "pack-objects" in a]
        self.assertEqual(len(packs), 1, seen)
        argv = packs[0]
        self.assertLess(argv.index("-c"), argv.index("pack-objects"))
        self.assertIn(f"core.bigFileThreshold={git_util.PACK_BIG_FILE_THRESHOLD}", argv)



class TestRemoteTrackingRefs(unittest.TestCase):
    """What cmd_list asks before calling an empty remote a vanished one (ROADMAP B1)."""

    def test_tracked_names_for_an_ordinary_clone_and_a_mirror(self):
        """AA13: a mirror stores ``refs/heads/x`` as itself; the names were cut to
        ``heads/x``, filtered out, and the hidden-branch warning never fired."""
        from git_remote_seafile.git_util import tracked_remote_names

        with tempfile.TemporaryDirectory(prefix="grs-tracked-") as tmp:
            env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}

            def git(*args):
                return subprocess.run(["git", "-C", tmp, *args], check=True, env=env,
                                      capture_output=True, text=True).stdout.strip()
            git("init", "-q")
            git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "c")
            sha = git("rev-parse", "HEAD")
            git("update-ref", "refs/remotes/origin/feature/x", sha)
            git("update-ref", "refs/remotes/origin/HEAD", sha)
            git("update-ref", "refs/heads/mine", sha)
            git("update-ref", "refs/tags/v1", sha)
            git("config", "remote.mirror.fetch", "+refs/*:refs/*")
            with patch("git_remote_seafile.git_util.get_git_dir", return_value=Path(tmp) / ".git"):
                self.assertEqual(tracked_remote_names("origin"), {"refs/heads/feature/x"})
                self.assertEqual(tracked_remote_names("mirror"), {"refs/heads/mine", "refs/tags/v1",
                                  "refs/heads/" + git("branch", "--show-current")})
                self.assertEqual(tracked_remote_names("seafile://lib/repo"), set())

    def test_the_remote_s_tracking_refs_and_nothing_for_a_url_or_another_remote(self):
        from git_remote_seafile.git_util import remote_tracking_refs

        with tempfile.TemporaryDirectory(prefix="grs-tracking-") as tmp:
            env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
            def git(*args):
                return subprocess.run(["git", "-C", tmp, *args], check=True, env=env,
                                      capture_output=True, text=True).stdout.strip()
            git("init", "-q")
            git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "c")
            sha = git("rev-parse", "HEAD")
            git("update-ref", "refs/remotes/origin/main", sha)
            git("update-ref", "refs/remotes/up/stream/main", sha)
            with patch("git_remote_seafile.git_util.get_git_dir", return_value=Path(tmp) / ".git"):
                self.assertEqual(remote_tracking_refs("origin"), ["refs/remotes/origin/main"])
                self.assertEqual(remote_tracking_refs("up/stream"), ["refs/remotes/up/stream/main"])
                self.assertEqual(remote_tracking_refs("other"), [])
                self.assertEqual(remote_tracking_refs("seafile://lib/repo"), [])
                self.assertEqual(remote_tracking_refs("--all"), [])
                self.assertEqual(remote_tracking_refs(""), [])
                # The remote's own fetch refspecs decide: a mirror stores every ref,
                # a custom destination is read where it points, and a negative
                # refspec stores nothing (so the default is used).
                git("config", "remote.mirror.fetch", "+refs/*:refs/*")
                self.assertIn("refs/heads/" + git("branch", "--show-current"),
                              remote_tracking_refs("mirror"))
                git("update-ref", "refs/backup/main", sha)
                git("config", "remote.custom.fetch", "+refs/heads/*:refs/backup/*")
                self.assertEqual(remote_tracking_refs("custom"), ["refs/backup/main"])
                git("config", "remote.origin.fetch", "^refs/heads/skip")
                self.assertEqual(remote_tracking_refs("origin"), ["refs/remotes/origin/main"])


class AdvertisedRecordTests(unittest.TestCase):
    """ROADMAP Z27: what a remote advertised is remembered per remote and per URL."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="grs-adv-")
        self.addCleanup(self.tmp.cleanup)
        self.git_dir = Path(self.tmp.name).resolve()
        # git sets GIT_DIR for a remote helper; the record is kept only where it is set.
        patcher = patch.dict(os.environ, {"GIT_DIR": str(self.git_dir)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_what_was_written_is_read_back_for_the_same_url_only(self):
        from git_remote_seafile.git_util import read_advertised_refs, write_advertised_refs

        write_advertised_refs("origin", "seafile://lib/a", ["refs/tags/v1", "refs/heads/main", "refs/heads/main"])
        self.assertEqual(read_advertised_refs("origin", "seafile://lib/a"), ["refs/heads/main", "refs/tags/v1"])
        self.assertEqual(read_advertised_refs("origin", "seafile://lib/other"), [], "another URL is another repository")
        self.assertEqual(read_advertised_refs("mirror", "seafile://lib/a"), [], "records are per remote")

    def test_an_empty_advertisement_and_a_url_leave_no_record(self):
        from git_remote_seafile.git_util import advertised_record_path, write_advertised_refs

        write_advertised_refs("origin", "seafile://lib/a", [])
        write_advertised_refs("seafile://lib/a", "seafile://lib/a", ["refs/heads/main"])
        self.assertEqual(list(self.git_dir.iterdir()), [])
        self.assertIsNone(advertised_record_path("seafile://lib/a"))
        self.assertIsNone(advertised_record_path("-x"))
        self.assertIsNone(advertised_record_path(""))

    def test_a_remote_name_with_a_slash_stays_one_file(self):
        from git_remote_seafile.git_util import advertised_record_path

        path = advertised_record_path("team/mirror")
        self.assertEqual(path.parent, self.git_dir / "seafile-advertised")
        self.assertEqual(path.name, "team%2Fmirror")

    def test_no_two_remote_names_share_a_record_file_on_a_volume_that_ignores_case(self):
        """fable-G9.2 (review 9fe723f): ``Origin`` and ``origin`` were one file on NTFS/APFS, a
        remote named ``nul`` had none on Windows, and ``a.`` was ``a``."""
        from git_remote_seafile.git_util import advertised_record_path

        names = ["origin", "Origin", "ORIGIN", "nul", "NUL", "con.txt", "a", "a.", "team/mirror"]
        files = [advertised_record_path(n).name for n in names]
        self.assertEqual(len({f.lower() for f in files}), len(names), files)
        for f in files:
            self.assertFalse(f.endswith("."), f)
        self.assertEqual(advertised_record_path("origin").name, "origin")     # existing records match
        self.assertNotIn(advertised_record_path("nul").name.lower(), {"nul", "con", "aux", "prn"})

    def test_a_linked_worktree_shares_the_record_of_the_main_git_directory(self):
        # fable-G9.1: git gives the helper the worktree's private directory as GIT_DIR.
        from git_remote_seafile.git_util import advertised_record_path

        private = self.git_dir / "worktrees" / "linked"
        private.mkdir(parents=True)
        (private / "commondir").write_text("../..\n", encoding="utf-8", newline="\n")
        with patch.dict(os.environ, {"GIT_DIR": str(private)}):
            path = advertised_record_path("origin")
        self.assertEqual(path.parent, self.git_dir.resolve() / "seafile-advertised")

    def test_an_unchanged_record_is_not_rewritten_and_an_unreadable_one_is_an_error(self):
        from git_remote_seafile.git_util import GitError, advertised_record_path, read_advertised_refs, write_advertised_refs

        write_advertised_refs("origin", "u", ["refs/heads/main"])
        path = advertised_record_path("origin")
        first = path.stat().st_mtime_ns
        write_advertised_refs("origin", "u", ["refs/heads/main"])
        self.assertEqual(path.stat().st_mtime_ns, first)
        path.write_bytes(b"\xff\xfe not text")
        with self.assertRaisesRegex(GitError, "cannot be read"):          # not "nothing was advertised": it guards a fetch --prune
            read_advertised_refs("origin", "u")
        for damaged in (b"", b"\0\0\0\0", b"refs/heads/main\n"):
            path.write_bytes(damaged)
            with self.assertRaisesRegex(GitError, "is damaged"):          # W633: was "nothing was advertised"
                read_advertised_refs("origin", "u")

    def test_a_write_that_cannot_happen_does_not_raise(self):
        from git_remote_seafile.git_util import write_advertised_refs

        (self.git_dir / "seafile-advertised").write_bytes(b"a file where the folder belongs")
        write_advertised_refs("origin", "u", ["refs/heads/main"])      # must not raise

    def test_without_git_dir_nothing_is_read_or_written(self):
        """A process git did not launch (a unit test, a script) must not touch the repository it runs in."""
        from git_remote_seafile.git_util import advertised_record_path, read_advertised_refs, write_advertised_refs

        with patch.dict(os.environ):
            os.environ.pop("GIT_DIR", None)
            write_advertised_refs("origin", "u", ["refs/heads/main"])
            self.assertIsNone(advertised_record_path("origin"))
            self.assertEqual(read_advertised_refs("origin", "u"), [])
        self.assertEqual(list(self.git_dir.iterdir()), [])


class TestExecuteBitsObeyTheUmask(unittest.TestCase):
    def test_execute_goes_only_where_read_already_is(self):
        from git_remote_seafile.git_util import with_execute_bits

        for before, after in ((0o644, 0o755), (0o600, 0o700), (0o640, 0o750), (0o400, 0o500), (0o200, 0o300)):
            self.assertEqual(oct(with_execute_bits(before)), oct(after))



class OwnRepositoriesAreNamed(unittest.TestCase):
    """W561: with ``safe.bareRepository=explicit`` git before 2.45 (Ubuntu 24.04 has 2.43) refuses a vault's ``.git`` too, which no test on a newer git can see: so the source is read."""

    ENTERED = re.compile(r'"-C", str\((?:[\w.]*\b(?:bare|bare_repo|git_dir)|[^()]*"\.git")\)')

    def test_no_module_enters_a_git_folder_without_naming_it(self):
        package = Path(git_util.__file__).parent
        found = [f"{path.name}: {line.strip()}" for path in sorted(package.rglob("*.py")) for line in path.read_text(encoding="utf-8").splitlines() if self.ENTERED.search(line)]
        self.assertEqual(found, [], "use git_util.inside")

    def test_every_way_to_write_it_is_seen(self):
        for line in ('["-C", str(walk.bare), "log"]', '["git", "-C", str(git_dir), "show"]', '["-C", str(vault / ".git")]'):
            self.assertRegex(line, self.ENTERED)
        self.assertNotRegex('["git", "-C", str(source), "push"]', self.ENTERED)

    def test_a_bare_repository_is_named_and_a_folder_with_a_repository_in_it_is_not(self):
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / ".git").mkdir()
            self.assertEqual(git_util.inside(folder), ["-C", folder])
            self.assertEqual(git_util.inside(Path(folder) / ".git")[2:], ["--git-dir=."])


class AGitThatWasStopped(unittest.TestCase):
    """W720: no memory, no room, or ended by somebody: the exit code was read as git's answer ("no such object", "not set", "not a commit")."""

    def _ends(self, code, words):
        return patch.object(git_util, "_communicate", return_value=(b"", words, code))

    def test_has_given_no_answer(self):
        for code, words in ((128, b"fatal: Out of memory, malloc failed"), (128, b"fatal: packfile x cannot be mapped: Invalid argument"), (-9, b""), (0xC0000005, b"")):
            with self.subTest(code=code, words=words), self._ends(code, words), self.assertRaises(git_util.GitStopped):
                git_util.run_git(["cat-file", "-e", "x"])
        with self._ends(1, b"fatal: Not a valid object name"):
            self.assertEqual(git_util.run_git(["cat-file", "-e", "x"])[2], 1)

    def test_is_asked_in_the_language_its_words_are_read_in(self):
        with patch.dict(os.environ, {"LANGUAGE": "de", "LC_ALL": "de_DE.UTF-8"}):
            os.environ.pop("LC_CTYPE", None)          # GitHub's macOS machines have it set, and one that is set is kept
            for env in (git_util.clean_git_env(), git_util.c_messages_env()):
                self.assertEqual(tuple(map(env.get, ("LC_MESSAGES", "LANGUAGE", "LC_CTYPE", "LC_ALL"))), ("C", "C", "de_DE.UTF-8", None))
            with patch.object(git_util, "_communicate", return_value=(b"", b"", 0)) as asked:
                git_util.run_git(["version"])
                self.assertEqual(asked.call_args.kwargs["env"]["LANGUAGE"], "C")

    def test_a_damaged_object_that_claims_too_much_memory_is_lacking(self):
        for words, lacking in ((b"fatal: Out of memory, malloc failed", False), (b"error: Out of memory, malloc failed\nfatal: loose object x is corrupt", True)):
            with self.subTest(words), self._ends(128, words):
                self.assertIs(git_util.tips_lack_history(["a" * 40]), lacking)

    def test_leaves_a_setting_unset_and_says_so(self):
        said = io.StringIO()
        with self._ends(128, b"fatal: Out of memory"), contextlib.redirect_stderr(said):
            self.assertIsNone(git_util.get_git_config("seafile.server"))
        self.assertIn("could not read the setting seafile.server", said.getvalue())

    def test_out_of_diskspace_is_recognized_as_stopped(self):
        self.assertTrue(git_util.was_stopped(128, "fatal: Out of diskspace"))

    def test_filter_existing_objects_sets_git_no_lazy_fetch(self):
        sha = "a" * 40
        seen_envs: list[dict[str, str] | None] = []

        def fake_comm(cmd, stdin_bytes, timeout, *, env=None):
            seen_envs.append(env)
            return f"{sha} blob 1\n".encode("utf-8"), b"", 0

        with unittest.mock.patch.object(git_util, "_communicate", side_effect=fake_comm):
            self.assertEqual(git_util.filter_existing_objects([sha]), [sha])
        self.assertGreaterEqual(len(seen_envs), 1)
        self.assertIsNotNone(seen_envs[-1])
        self.assertEqual(seen_envs[-1]["GIT_NO_LAZY_FETCH"], "1")


if __name__ == "__main__":
    unittest.main()
