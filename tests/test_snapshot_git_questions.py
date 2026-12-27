"""A question git could not answer is not an empty answer.

git refuses a repository that another account owns, or one on a volume that records no owner.  Read as "no remotes", that refusal let a vault
be pushed to the source's own code remote with the files ``.gitignore`` keeps out of it (found 2026-12-14, in 0.10.23 too).
"""

from __future__ import annotations

import ast
import contextlib
import io
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from git_remote_seafile import snapshot as snap  # noqa: E402

SNAPSHOT = ROOT / "git_remote_seafile" / "snapshot"
#: direct git calls of each module: each reads its own exit code, so each is a place to get it wrong.  Only fewer: ask through
#: ``gitrun.git`` or ``gitrun.ask_repository``.
DIRECT_GIT_CALLS = {"cli.py": 1, "first_run.py": 1, "payload_cli.py": 3, "payload_history.py": 2, "remote_ops.py": 1, "restore_names.py": 3,
                    "restore_only.py": 1, "restore_run.py": 17, "run_settings.py": 4, "vault_store.py": 5}


class Folders(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.dir.cleanup)
        self.root = pathlib.Path(self.dir.name)
        config = self.root / "gitconfig"
        config.write_text("[user]\n\tname = t\n\temail = t@example.invalid\n[init]\n\tdefaultBranch = main\n", encoding="utf-8", newline="\n")
        env = patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(config), "GIT_CONFIG_NOSYSTEM": "1", "HOME": str(self.root), "USERPROFILE": str(self.root)})
        env.start()
        self.addCleanup(env.stop)
        self.config = config

    def git(self, *args: str, cwd: "pathlib.Path | None" = None) -> str:
        return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout

    def source(self) -> pathlib.Path:
        src = self.root / "src"
        self.git("init", "-q", str(src))
        (src / "a.txt").write_text("a\n", encoding="utf-8")
        self.git("add", "a.txt", cwd=src)
        self.git("commit", "-qm", "c", cwd=src)
        return src

    def refused(self):
        """git refuses every repository that is not listed as safe, as it does another account's."""
        return patch.dict(os.environ, {"GIT_TEST_ASSUME_DIFFERENT_OWNER": "1"})


class ARepositoryGitRefusesToRead(Folders):
    def test_is_not_one_without_remotes(self):
        src = self.source()
        with self.refused(), self.assertRaisesRegex(snap.SnapshotError, "git could not read the repository"):
            snap.remote_ops.source_remote_urls(src)

    def test_is_not_one_that_tracks_nothing(self):
        src = self.source()
        (src / ".git" / "index").write_bytes(b"not an index")
        with self.assertRaisesRegex(snap.SnapshotError, "git could not read the repository"):
            snap.stage.source_tracked_paths(src)

    def test_is_not_one_that_remembers_nothing(self):
        src = self.source()
        with self.refused(), self.assertRaisesRegex(snap.SnapshotError, "git could not read the repository"):
            snap.run_settings._read_local_config_map(src)

    def test_is_not_pushed_to_the_code_remote_with_its_ignored_files(self):
        src, code, vault = self.source(), self.root / "code.git", self.root / "vault.git"
        self.git("init", "-q", "--bare", str(code))
        self.git("remote", "add", "origin", code.as_posix(), cwd=src)
        self.git("push", "-q", "origin", "main", cwd=src)
        (src / ".env").write_text("SECRET=1\n", encoding="utf-8")
        (src / ".gitignore").write_text(".env\n", encoding="utf-8")
        with self.config.open("a", encoding="utf-8") as fh:
            fh.write(f"[safe]\n\tdirectory = {vault.as_posix()}\n\tdirectory = {code.as_posix()}\n")
        with self.refused():
            done = subprocess.run([sys.executable, str(ROOT / "tools" / "seafile_snapshot.py"), "--source", str(src), "--vault", str(vault), "--remote", code.as_posix()],
                                  capture_output=True, text=True, timeout=300)
        self.assertNotEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("git could not read the repository", done.stderr)
        self.assertNotIn(".env", self.git("-C", str(code), "log", "--all", "--name-only", "--format="))

    def test_a_folder_with_no_repository_is_still_one_without_remotes(self):
        plain = self.root / "plain"
        plain.mkdir()
        self.assertEqual(snap.remote_ops.source_remote_urls(plain), [])
        self.assertIsNone(snap.run_settings.repo_toplevel(plain))

    def test_a_nested_one_is_said_and_does_not_stop_the_run(self):
        src = self.source()
        nested = src / "lib"
        self.git("init", "-q", str(nested))
        (nested / ".git" / "index").write_bytes(b"not an index")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(snap.embedded.embedded_tracked_paths(src), [f"lib/{snap.embedded.CANNOT_TELL}"])          # unknown, so --default-excludes keeps (round 10, R10-4)
        self.assertIn("git cannot list what lib tracks", err.getvalue())

    def test_a_subdir_of_a_git_repo_protects_its_committed_files(self):
        src = self.source()
        sub = src / "sub" / "build"
        sub.mkdir(parents=True)
        (sub / "keep.py").write_text("x = 1\n", encoding="utf-8", newline="\n")
        self.git("add", "sub/build/keep.py", cwd=src)
        self.assertIn("build/keep.py", snap.stage.source_tracked_paths(src / "sub"))


    def test_a_subfolder_source_protects_what_a_repository_deeper_inside_committed(self):
        src = self.source()
        sub = src / "projects"
        lib = sub / "vendor" / "lib"
        lib.mkdir(parents=True)
        self.git("init", "-q", cwd=lib)
        (lib / "build").mkdir()
        (lib / "build" / "keep.py").write_text("x = 1\n", encoding="utf-8", newline="\n")
        self.git("add", "-f", "build/keep.py", cwd=lib)
        (src / ".gitignore").write_text("*\n", encoding="utf-8", newline="\n")          # the outer repository lists nothing of it
        self.assertIn("vendor/lib/build/keep.py", snap.stage.source_tracked_paths(sub))


class LookingForARepository(Folders):
    def test_a_folder_that_cannot_be_looked_at_counts_as_one(self):
        """``Path.is_file`` answers False for a permission error on Python 3.14."""
        plain = self.root / "plain"
        plain.mkdir()
        real = os.stat

        def denied(path, *args, **kwargs):
            if pathlib.Path(path).name == "HEAD":
                raise PermissionError(13, "denied", str(path))
            return real(path, *args, **kwargs)

        self.assertFalse(snap.gitrun.repository_at(plain))
        with patch("os.stat", denied):
            self.assertTrue(snap.gitrun.repository_at(plain))

    def test_a_disk_boundary_ends_the_search_where_git_sees_one(self):
        """Git for Windows reports no device numbers and crosses a mounted volume; elsewhere git stops there."""
        src = self.source()
        below = src / "mounted"
        below.mkdir()
        real = pathlib.Path.stat

        def other_disk(path, *args, **kwargs):
            seen = real(path, *args, **kwargs)
            return os.stat_result((*seen[:2], seen.st_dev + 1, *seen[3:10])) if path == below else seen

        with patch.object(pathlib.Path, "stat", other_disk):
            self.assertEqual(snap.gitrun.repository_at(below), os.name == "nt")

    def test_a_stale_pointer_is_said_once(self):
        stale = self.root / "stale"
        stale.mkdir()
        (stale / ".git").write_text("gitdir: /no/such/place\n", encoding="utf-8")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertFalse(snap.gitrun.repository_at(stale))
            self.assertFalse(snap.gitrun.repository_at(stale))
        self.assertEqual(err.getvalue().count("names no repository that is there"), 1, err.getvalue())

    def test_a_relative_path_inside_a_repo_subdir_finds_the_repo(self):
        src = self.source()
        sub = src / "sub"
        sub.mkdir()
        old = os.getcwd()
        try:
            os.chdir(sub)
            self.assertTrue(snap.gitrun.repository_at(pathlib.Path(".")))
        finally:
            os.chdir(old)

    def test_an_empty_gitdir_pointer_beside_a_head_file_is_not_a_repo(self):
        odd = self.root / "odd"
        odd.mkdir()
        (odd / ".git").write_text("gitdir:   \n", encoding="utf-8", newline="\n")
        (odd / "HEAD").write_text("not a git head\n", encoding="utf-8", newline="\n")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertFalse(snap.gitrun.repository_at(odd))
        self.assertIn("names no repository that is there", err.getvalue())

    def test_git_discovery_across_filesystem_zero_still_stops(self):
        src = self.source()
        below = src / "mounted"
        below.mkdir()
        real = pathlib.Path.stat

        def other_disk(path, *args, **kwargs):
            seen = real(path, *args, **kwargs)
            return os.stat_result((*seen[:2], seen.st_dev + 1, *seen[3:10])) if path == below else seen

        with patch.object(pathlib.Path, "stat", other_disk), patch.dict(os.environ, {"GIT_DISCOVERY_ACROSS_FILESYSTEM": "0"}):
            self.assertEqual(snap.gitrun.repository_at(below), os.name == "nt")


class FewerDirectCalls(unittest.TestCase):
    def test_no_module_gains_a_git_call_that_reads_its_own_exit_code(self):
        found = {}
        for module in sorted(SNAPSHOT.glob("*.py")):
            if module.name == "gitrun.py":
                continue
            count = sum(isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "_run"
                        for node in ast.walk(ast.parse(module.read_text(encoding="utf-8"))))
            if count:
                found[module.name] = count
        self.assertEqual(found, DIRECT_GIT_CALLS, "ask through gitrun.git or gitrun.ask_repository; after removing a call, lower its number here")


class WhatGitReadsButHasNoWorkTreeOrIsNoRepositoryStillBacksUp(Folders):
    """The 0.10.24 review: the first version of the check stopped every backup of these."""

    def runs(self, source: pathlib.Path, *holds: str) -> None:
        vault = self.root / f"{source.name}-v.git"
        done = subprocess.run([sys.executable, str(ROOT / "tools" / "seafile_snapshot.py"), "--source", str(source), "--vault", str(vault),
                               "--no-push", "--default-excludes"], capture_output=True, text=True, timeout=300, stdin=subprocess.DEVNULL)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        stored = subprocess.run(["git", "-C", str(vault), "ls-tree", "-r", "--name-only", "snapshot"], capture_output=True, text=True, check=True).stdout.splitlines()
        self.assertLessEqual(set(holds), set(stored), done.stdout + done.stderr)

    def test_a_bare_repository_and_a_folder_inside_it(self):
        bare = self.root / "bare.git"
        self.git("clone", "-q", "--bare", str(self.source()), str(bare))
        (bare / "hooks").mkdir(exist_ok=True)
        (bare / "hooks" / "mine").write_text("a hook\n", encoding="utf-8")
        self.runs(bare, "HEAD", "config", "hooks/mine")
        self.runs(bare / "hooks", "mine")

    def test_a_pointer_to_a_bare_repository_beside_its_worktrees(self):
        holder = self.root / "holder"
        holder.mkdir()
        self.git("clone", "-q", "--bare", str(self.source()), str(holder / ".bare"))
        (holder / ".git").write_text("gitdir: ./.bare\n", encoding="utf-8")
        (holder / "note.txt").write_text("n\n", encoding="utf-8")
        self.runs(holder, "note.txt")

    def test_a_repository_set_to_bare(self):
        src = self.source()
        self.git("config", "core.bare", "true", cwd=src)
        self.runs(src)

    def test_a_stale_pointer_in_the_source_and_above_it(self):
        stale = self.root / "stale"
        (stale / "inner").mkdir(parents=True)
        (stale / ".git").write_text("gitdir: /no/such/place\n", encoding="utf-8")
        (stale / "a.txt").write_text("a\n", encoding="utf-8")
        (stale / "inner" / "b.txt").write_text("b\n", encoding="utf-8")
        self.runs(stale, "a.txt", "inner/b.txt")
        self.runs(stale / "inner", "b.txt")

    def test_a_folder_that_only_looks_like_one(self):
        odd = self.root / "odd"
        (odd / "objects").mkdir(parents=True)
        (odd / "HEAD").write_text("not a ref\n", encoding="utf-8")
        (odd / "objects" / "o.txt").write_text("o\n", encoding="utf-8")
        self.runs(odd, "HEAD", "objects/o.txt")


if __name__ == "__main__":
    unittest.main()
