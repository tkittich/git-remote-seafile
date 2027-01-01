"""The snapshot tool started by a scheduler: a short PATH, no shell, and the recipes of SNAPSHOT_GUIDE.md section 10."""

from __future__ import annotations

import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import unittest.mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_snapshot_payload import _git, _PayloadFixture, snap  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parent.parent
HELPER = "git-remote-seafile"


def _short_path() -> str:
    """git, the shell and the system's own folders, and nothing a person installed: what cron gives."""
    if os.name != "nt":
        return os.pathsep.join(dict.fromkeys([os.path.dirname(shutil.which("git") or "/usr/bin/git"), "/usr/bin", "/bin"]))
    windows = os.environ.get("SystemRoot", r"C:\Windows")
    programs = [os.path.dirname(found) for found in (shutil.which("git"), shutil.which("sh")) if found]          # sh: the tests' helper is a script, not an .exe
    return os.pathsep.join(dict.fromkeys([*programs, os.path.join(windows, "System32"), windows]))


class _Installed(_PayloadFixture):
    """The two programs side by side in a folder that is not on PATH, as uv, pipx and a venv leave them; holds no tests."""

    def setUp(self):
        super().setUp()
        self.scripts = self.case / "a user" / "bin"
        shutil.copytree(self.work / "bin", self.scripts)
        self.tool = self.scripts / "git-seafile-snapshot"
        self.tool.write_text(f"import sys\nsys.path.insert(0, {str(ROOT)!r})\nfrom git_remote_seafile.snapshot.cli import main\nsys.exit(main())\n",
                             encoding="utf-8")
        self.job_env = {**self.env, "PATH": _short_path()}
        if any(snap.gitrun._holds_helper(folder) for folder in self.job_env["PATH"].split(os.pathsep)):
            self.skipTest("git's own folder holds a git-remote-seafile on this machine")

    def job(self, *args: object, tool: "pathlib.Path | None" = None) -> "subprocess.CompletedProcess[str]":
        return subprocess.run([sys.executable, str(tool or self.tool), *map(str, args)], cwd=str(self.src), env=self.job_env,
                              capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180)


class AJobWithAShortPath(_Installed):
    def test_a_snapshot_a_restore_and_the_retention_report_find_the_helper(self):
        snap.ensure_vault(self.vault, "snapshot")
        _git(self.vault, "config", "snapshot.payload", "1000")
        done = self.job("--vault", self.vault, "--remote", self.remote)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        done = self.job("restore", "--remote", self.remote, "--into", self.case / "back")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual((self.case / "back" / "small.txt").read_bytes(), b"small\n")
        for command in (["drill"], ["payload", "gc"], ["payload", "verify"]):
            with self.subTest(command=command):
                done = self.job(*command, "--remote", self.remote)
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def test_the_push_of_the_code_finds_it_too(self):
        subprocess.run(["git", "remote", "add", "origin", "seafile://testlib/code"], cwd=self.src, check=True)
        subprocess.run(["git", "config", "push.default", "current"], cwd=self.src, check=True)
        subprocess.run(["git", "init", "-q", str(self.vault)], check=True)
        subprocess.run(["git", "-C", str(self.vault), "config", "snapshot.coderemote", "origin"], check=True)
        done = self.job("--vault", self.vault, "--remote", self.remote)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertTrue([k for k in self.server_files() if k.startswith("/code/")])

    @unittest.skipIf(os.name == "nt", "a link to the program needs a privilege on Windows")
    def test_a_link_to_the_program_finds_the_helper_beside_the_real_one(self):
        elsewhere = self.case / "links"
        elsewhere.mkdir()
        link = elsewhere / "git-seafile-snapshot"
        link.symlink_to(self.tool)
        done = self.job("--vault", self.vault, "--remote", self.remote, tool=link)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)


class WhereTheHelperIs(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="grs-helper-")
        self.addCleanup(folder.cleanup)
        self.tmp = pathlib.Path(folder.name)
        self.none = self.tmp / "none"
        self.none.mkdir()
        # Only what a test names may answer: this machine's own installation must not.
        for name in ("executable",):
            patcher = unittest.mock.patch.object(sys, name, str(self.none / "python"))
            patcher.start()
            self.addCleanup(patcher.stop)
        for target, value in ((snap.gitrun.sysconfig, "get_path"), (snap.gitrun, "_checkout_scripts")):
            patcher = unittest.mock.patch.object(target, value, return_value=str(self.none))
            patcher.start()
            self.addCleanup(patcher.stop)

    def folder(self, name: str) -> pathlib.Path:
        made = self.tmp / name
        made.mkdir()
        helper = made / (HELPER + (".exe" if os.name == "nt" else ""))
        helper.write_bytes(b"")
        helper.chmod(0o755)
        return made

    def path(self, before: str, program: "str | pathlib.Path") -> str:
        with unittest.mock.patch.object(sys, "argv", [str(program)]):
            return snap.gitrun.path_with_helper(before)

    def test_the_folder_of_the_program_goes_last(self):
        mine = self.folder("mine")
        self.assertEqual(self.path(str(self.none), mine / "sfsnap"), f"{self.none}{os.pathsep}{mine}")

    def test_a_helper_already_on_the_path_is_left_to_win(self):
        mine, theirs = self.folder("mine"), self.folder("theirs")
        before = f"{self.none}{os.pathsep}{theirs}"
        self.assertEqual(self.path(before, mine / "sfsnap"), before)

    def test_the_interpreters_own_folder_serves_python_dash_m(self):
        scripts = self.folder("venv")
        with unittest.mock.patch.object(sys, "executable", str(scripts / "python")):
            self.assertEqual(self.path(str(self.none), self.none / "__main__.py"), f"{self.none}{os.pathsep}{scripts}")

    @unittest.skipIf(os.name == "nt", "a link needs a privilege on Windows")
    def test_a_link_is_followed_to_the_real_program(self):
        mine = self.folder("mine")
        (mine / "sfsnap").write_bytes(b"")
        (self.tmp / "links").mkdir()
        link = self.tmp / "links" / "sfsnap"
        link.symlink_to(mine / "sfsnap")
        self.assertEqual(self.path(str(self.none), link), f"{self.none}{os.pathsep}{os.path.realpath(mine)}")

    def test_nothing_found_changes_nothing(self):
        self.assertEqual(self.path(str(self.none), self.none / "x"), str(self.none))

    @unittest.skipIf(os.name == "nt", "Windows has no execute bit")
    def test_a_file_that_cannot_be_run_is_not_the_helper(self):
        mine = self.folder("mine")
        (mine / HELPER).chmod(0o644)
        self.assertEqual(self.path(str(self.none), mine / "sfsnap"), str(self.none))

    def test_the_environment_is_put_back_after_the_run(self):
        mine = self.folder("mine")
        with unittest.mock.patch.dict(os.environ, {"PATH": str(self.none)}), unittest.mock.patch.object(sys, "argv", [str(mine / "sfsnap")]), \
                unittest.mock.patch.dict(snap.gitrun.STARTED_WITH, {"PATH": str(self.none)}):
            with snap.gitrun.pinned_git_environment():
                self.assertIn(str(mine), os.environ["PATH"].split(os.pathsep))
                self.assertIn(str(mine), snap.gitrun._CALLER_ENVIRONMENT["PATH"].split(os.pathsep))
            self.assertEqual(os.environ["PATH"], str(self.none))


def _guide_block(heading: str, language: str) -> str:
    """The first *language* code block under *heading* of the guide's section 10."""
    text = (ROOT / "SNAPSHOT_GUIDE.md").read_text(encoding="utf-8")
    under = text.split(f"### {heading}\n", 1)[1]
    found = re.search(rf"```{language}\n(.*?)```", under, re.DOTALL)
    assert found is not None
    return found.group(1)


class TheRecipesOfTheGuide(unittest.TestCase):
    """Each recipe is run as its scheduler would run it, for a user whose folder has a space in its name.  Nothing is scheduled."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="grs-recipe-", ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.home = pathlib.Path(folder.name) / "Ann Lee"
        self.project = self.home / "code" / "myproject"
        self.scripts = self.home / ".local" / "bin"
        self.project.mkdir(parents=True)
        self.scripts.mkdir(parents=True)

    @unittest.skipUnless(os.name == "nt", "Task Scheduler and cmd.exe are Windows'")
    def test_the_task_scheduler_recipe_with_a_space_in_the_profile_path(self):
        run = re.search(r"^\$run\s*= '(.*)'$", _guide_block("Windows: Task Scheduler", "powershell"), re.MULTILINE)
        self.assertIsNotNone(run)
        argument = run.group(1).replace(r"C:\code\myproject", str(self.project)).replace("git-seafile-snapshot.exe", "git-seafile-snapshot.cmd")
        (self.scripts / "git-seafile-snapshot.cmd").write_bytes(b"@echo in %CD% with %*\r\n@exit /b 3\r\n")
        # The text of the task as one string: that is how Task Scheduler hands it to cmd.exe.
        done = subprocess.run(f"cmd.exe {argument}", env={**os.environ, "USERPROFILE": str(self.home)}, capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 3, done.stdout + done.stderr)
        log = (self.home / "snapshot-myproject.log").read_text()
        self.assertIn(f"in {self.project} with --exit-warnings", log)

    @unittest.skipIf(os.name == "nt", "cron is not on Windows")
    def test_the_cron_recipe_with_a_space_in_the_home_path(self):
        line = _guide_block("Linux and macOS: cron", "cron").strip().splitlines()[-1]
        command = line.split(None, 5)[5]
        self.assertNotIn("%", command)          # cron turns it into a line end
        tool = self.scripts / "git-seafile-snapshot"
        tool.write_text('#!/bin/sh\necho "in $PWD with $*"\nexit 3\n')
        tool.chmod(0o755)
        done = subprocess.run(["/bin/sh", "-c", command], env={"HOME": str(self.home), "PATH": "/usr/bin:/bin"}, capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 3, done.stdout + done.stderr)
        self.assertIn("myproject with --exit-warnings", (self.home / "snapshot-myproject.log").read_text())


class WhatASnapshotLeavesOut(_PayloadFixture):
    def test_the_projects_own_git_folder_is_not_in_it_and_every_introduction_says_so(self):
        """A new user took the snapshot for a backup of the repository, and nothing said that it holds no commit, branch or stash."""
        self.assertEqual(self.snapshot()[0], 0)
        captured = _git(self.vault, "ls-tree", "-r", "--name-only", "snapshot").splitlines()
        self.assertIn("small.txt", captured)
        self.assertEqual([name for name in captured if name.split("/")[0] == ".git"], [])
        for page, start in (("README.md", "### Whole-tree snapshots"), ("USER_GUIDE.md", "## 15. Whole-Tree"), ("SNAPSHOT_GUIDE.md", "## 2. Capturing"),
                            ("SNAPSHOT.md", "# SNAPSHOT.md"), ("git_remote_seafile/snapshot/cli_args.py", "_DESCRIPTION = (")):
            with self.subTest(page=page):
                text = (ROOT / page).read_text(encoding="utf-8")
                self.assertRegex(text[text.index(start):], r"(?i)own `?\.git\b")


if __name__ == "__main__":
    unittest.main()
