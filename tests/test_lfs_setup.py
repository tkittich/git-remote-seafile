"""test_lfs_setup.py - ``git-remote-seafile lfs-setup`` writes the same four settings every time."""

from __future__ import annotations

import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from git_remote_seafile import cli  # noqa: E402
from git_remote_seafile.report import CommandReport  # noqa: E402
from git_remote_seafile.lfs_setup import broken_lfs_address, run_lfs_setup, stale_lfs_destination  # noqa: E402


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=False)


class _Repo(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        empty = root / "gitconfig"
        empty.write_text("", encoding="utf-8")
        env = patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(empty), "GIT_CONFIG_NOSYSTEM": "1"})
        env.start()
        self.addCleanup(env.stop)
        self.repo = root / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q")
        cwd = os.getcwd()
        os.chdir(self.repo)
        self.addCleanup(os.chdir, cwd)

    def setup_lfs(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with patch("sys.stdout", out), patch("sys.stderr", err):
            rc = run_lfs_setup(list(args))
        return rc, out.getvalue(), err.getvalue()

    def doctor(self):
        report = CommandReport()
        out, err = io.StringIO(), io.StringIO()
        with patch("sys.stdout", out), patch("sys.stderr", err):
            cli._doctor_lfs(report)
            report.finish()
        return out.getvalue() + err.getvalue()

    def cfg(self, key):
        return git(self.repo, "config", "--local", "--get", key).stdout.strip()


class TestLfsSetup(_Repo):
    def test_a_remote_of_an_included_file_is_a_remote(self):
        """W670: ``git remote -v`` shows it, and nothing was said of its large files, which go to Seafile from then on."""
        extra = self.repo.parent / "extra"
        extra.write_text('[remote "github"]\n\turl = https://github.com/x/y.git\n', encoding="utf-8")
        git(self.repo, "config", "include.path", str(extra).replace("\\", "/"))
        git(self.repo, "remote", "add", "origin", "seafile://https://sf.example/lib/x")
        _rc, out, err = self.setup_lfs()
        self.assertIn("github", out + err)

    def _with_included(self, text):
        extra = self.repo.parent / "extra"
        extra.write_text(text, encoding="utf-8")
        git(self.repo, "remote", "add", "origin", "seafile://https://sf.example/lib/x")          # first: with a [remote "origin"] in the included file git says it exists
        git(self.repo, "config", "include.path", str(extra).replace("\\", "/"))
        git(self.repo, "remote", "add", "github", "https://github.com/x/y.git")
        rc, out, err = self.setup_lfs()
        self.assertEqual(rc, 0, err)
        return out

    def test_an_lfs_address_set_in_an_included_file_is_kept_and_named(self):
        """W678: Git LFS reads it there; ours was written over it, and nothing was said."""
        out = self._with_included('[remote "origin"]\n\tlfsurl = https://lfs.example.com/x\n')
        self.assertEqual(git(self.repo, "config", "--get", "remote.origin.lfsurl").stdout.strip(), "https://lfs.example.com/x")
        self.assertIn("remote.origin.lfsurl is https://lfs.example.com/x, so the large files of 'origin' go there and not to Seafile", out)
        self.assertIn("take it out of the file that 'git config --show-origin --get remote.origin.lfsurl' names", out)

    def test_an_agent_selected_in_an_included_file_is_for_every_remote(self):
        out = self._with_included("[lfs]\n\tstandalonetransferagent = seafile\n")
        self.assertIn("is 'seafile' here, which is for every remote", out)
        self.assertIn("take it out of the file that 'git config --show-origin --get lfs.standalonetransferagent' names", out)
        self.assertNotIn("go where they went before", out)

    def test_an_address_for_pushes_only_is_named_too(self):
        git(self.repo, "remote", "add", "origin", "seafile://code/proj")
        git(self.repo, "remote", "add", "github", "https://github.com/x/y.git")
        git(self.repo, "config", "remote.origin.lfspushurl", "https://lfs.example.com/x")
        _rc, out, _err = self.setup_lfs()
        self.assertIn("remote.origin.lfspushurl is https://lfs.example.com/x, so pushed large files of 'origin' go there and not to Seafile", out)
        self.assertIn("'git config --unset remote.origin.lfspushurl'", out)
        self.assertEqual(self.cfg("remote.origin.lfsurl"), "https://seafile.invalid", "downloads are still ours")

    def test_remotes_git_cannot_read_are_not_no_remotes(self):
        """W568: with a URL given, "no other remotes" selected the agent for GitHub too."""
        from git_remote_seafile import cli, lfs_setup
        from git_remote_seafile.report import CommandReport
        git(self.repo, "remote", "add", "origin", "seafile://code/proj")
        self.assertEqual(self.setup_lfs()[0], 0)
        git(self.repo, "config", "--unset", "lfs.standalonetransferagent")
        real = lfs_setup.run_git
        with patch.object(lfs_setup, "run_git", lambda args: (b"", b"fatal: injected", 128) if "--get-regexp" in args else real(args)):
            rc, _out, err = self.setup_lfs("seafile://code/other")
            with patch("sys.stdout", io.StringIO()) as out, patch("sys.stderr", io.StringIO()) as said:
                cli._doctor_lfs(CommandReport())
        self.assertNotEqual(rc, 0)
        self.assertIn("could not read this repository's remotes", err)
        self.assertEqual(self.cfg("lfs.standalonetransferagent"), "")
        self.assertIn("where Git LFS sends large files was not checked", out.getvalue() + said.getvalue())

    def test_the_library_comes_from_the_repositorys_seafile_remote(self):
        git(self.repo, "remote", "add", "origin", "seafile://code/proj")
        rc, out, err = self.setup_lfs()
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.cfg("lfs.customtransfer.seafile.path"), "git-remote-seafile")
        self.assertEqual(self.cfg("lfs.customtransfer.seafile.args"), "lfs-transfer seafile://code/proj")
        self.assertEqual(self.cfg("lfs.customtransfer.seafile.direction"), "both")
        self.assertEqual(self.cfg("lfs.standalonetransferagent"), "seafile")
        self.assertIn("now stores large files in seafile://code/proj", out)

    def test_lfs_installed_but_not_switched_on_is_said(self):
        git(self.repo, "remote", "add", "origin", "seafile://code/proj")
        if git(self.repo, "lfs", "version").returncode != 0:
            self.skipTest("git-lfs is not installed")
        _rc, out, err = self.setup_lfs()
        self.assertIn("installed but not switched on", out + err)
        git(self.repo, "config", "filter.lfs.process", "git-lfs filter-process")
        _rc, out, err = self.setup_lfs()
        self.assertNotIn("installed but not switched on", out + err)

    def test_a_path_set_by_hand_is_kept_and_another_agent_is_named(self):
        git(self.repo, "remote", "add", "origin", "seafile://code/proj")
        git(self.repo, "config", "lfs.customtransfer.seafile.path", "C:/venv/git-remote-seafile.exe")
        git(self.repo, "config", "lfs.standalonetransferagent", "other-agent")
        rc, out, err = self.setup_lfs()
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.cfg("lfs.customtransfer.seafile.path"), "C:/venv/git-remote-seafile.exe")
        self.assertIn("Note: keeping lfs.customtransfer.seafile.path", out)
        self.assertIn("Note: lfs.standalonetransferagent was other-agent", out)

    def test_a_setting_that_git_could_not_read_is_not_written_over(self):
        """W720: any failure of `git config --get` was "not set": a path set by hand was replaced, exit 0."""
        from git_remote_seafile import lfs_setup
        git(self.repo, "remote", "add", "origin", "seafile://code/proj")
        asked = lfs_setup.run_git
        for key in ("path", "direction", "args"):
            git(self.repo, "config", f"lfs.customtransfer.seafile.{key}", "mine")
            before = (self.repo / ".git" / "config").read_bytes()

            def unread(args, *rest, key=key, **kwargs):
                return (b"", b"fatal: unable to read config file", 128) if "--get" in args and args[-1].endswith(f"seafile.{key}") else asked(args, *rest, **kwargs)
            with self.subTest(key=key), patch.object(lfs_setup, "run_git", unread):
                rc, out, err = self.setup_lfs()
                self.assertEqual(rc, 1, out + err)
                self.assertIn(f"git could not read the setting lfs.customtransfer.seafile.{key}", out + err)
                self.assertEqual((self.repo / ".git" / "config").read_bytes(), before)

    def test_a_direction_set_by_hand_is_kept_as_the_path_is(self):
        """Round 8 (W167 row 9): ``lfs-setup`` kept a hand-set path and overwrote a hand-set direction."""
        git(self.repo, "remote", "add", "origin", "seafile://code/proj")
        git(self.repo, "config", "lfs.customtransfer.seafile.direction", "download")
        rc, out, err = self.setup_lfs()
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.cfg("lfs.customtransfer.seafile.direction"), "download")
        self.assertIn("Note: keeping lfs.customtransfer.seafile.direction = download", out)

    def test_a_library_name_with_a_space_reaches_the_agent_whole(self):
        """Triage T24, measured with git-lfs 3.8.1: ``seafile://My Library/proj`` as it is
        reached the agent as ``seafile://My`` and ``Library/proj``."""
        git(self.repo, "remote", "add", "origin", "seafile://My Library/proj")
        rc, out, err = self.setup_lfs()
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.cfg("lfs.customtransfer.seafile.args"),
                         'lfs-transfer seafile://My%20Library/proj')
        self.assertIsNone(stale_lfs_destination(), "the encoded value must read back as the remote")
        rc, out, err = self.setup_lfs()
        self.assertEqual(rc, 0, err)
        self.assertIn("nothing to change", out)

    def test_an_address_the_shell_changes_is_told_and_rewritten(self):
        """W584: git-lfs starts the agent through a shell, which expanded the ``$`` an earlier version wrote as it is."""
        git(self.repo, "remote", "add", "origin", "seafile://code/new$zz")
        rc, _out, err = self.setup_lfs()
        self.assertEqual((rc, "Warning" in err), (0, False), err)
        self.assertIsNone(broken_lfs_address())
        git(self.repo, "config", "lfs.customtransfer.seafile.args", "lfs-transfer seafile://code/new$zz")
        self.assertEqual(broken_lfs_address(), "seafile://code/new$zz")
        self.assertIsNone(stale_lfs_destination())
        rc, out, err = self.setup_lfs()
        self.assertEqual(rc, 0, err)
        self.assertIn("git lfs push --all", out + err)
        self.assertEqual(self.cfg("lfs.customtransfer.seafile.args"), "lfs-transfer seafile://code/new%24zz")
        self.assertIsNone(broken_lfs_address())

    def test_a_url_with_a_double_quote_is_refused(self):
        rc, _out, err = self.setup_lfs('seafile://code/a"b')
        self.assertEqual(rc, 2)
        self.assertIn("contains a double quote", err)
        self.assertEqual(self.cfg("lfs.customtransfer.seafile.args"), "")

    def test_the_transfer_agent_refuses_a_url_git_lfs_split(self):
        from git_remote_seafile.cli import _cmd_lfs_transfer
        err = io.StringIO()
        with patch("sys.stderr", err), patch("sys.stdout", io.StringIO()):
            rc = _cmd_lfs_transfer(["seafile://My", "Library/proj"])
        self.assertNotEqual(rc, 0)
        self.assertIn("more than one URL", err.getvalue())
        self.assertIn("lfs-setup", err.getvalue())

    def test_running_it_again_changes_nothing_and_says_so(self):
        git(self.repo, "remote", "add", "origin", "seafile://code/proj")
        self.setup_lfs()
        rc, out, err = self.setup_lfs()
        self.assertEqual(rc, 0, err)
        self.assertIn("already stores large files", out)

    def test_a_stale_library_is_replaced_and_the_old_one_is_named(self):
        git(self.repo, "remote", "add", "origin", "seafile://old/proj")
        self.setup_lfs()
        git(self.repo, "remote", "set-url", "origin", "seafile://code/proj")
        rc, out, err = self.setup_lfs()
        self.assertEqual(rc, 0, err)
        self.assertIn("Note: the LFS destination was seafile://old/proj; it is now seafile://code/proj", out)
        self.assertEqual(self.cfg("lfs.customtransfer.seafile.args"), "lfs-transfer seafile://code/proj")

    def test_an_explicit_url_wins_over_the_remote(self):
        git(self.repo, "remote", "add", "origin", "seafile://code/proj")
        rc, out, err = self.setup_lfs("seafile://big/assets")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.cfg("lfs.customtransfer.seafile.args"), "lfs-transfer seafile://big/assets")

    def test_beside_another_remote_only_the_seafile_ones_are_given_the_agent(self):
        """Walk-through of 2026-12-25, finding 8: the agent was not selected at all, and the key the guide gave for one server could never match a seafile:// remote."""
        git(self.repo, "remote", "add", "origin", "seafile://code/proj")
        git(self.repo, "remote", "add", "github", "https://github.com/x/y.git")
        rc, out, err = self.setup_lfs()
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.cfg("lfs.standalonetransferagent"), "")
        self.assertEqual(self.cfg("lfs.https://seafile.invalid.standalonetransferagent"), "seafile")
        self.assertEqual(self.cfg("remote.origin.lfsurl"), "https://seafile.invalid")
        self.assertEqual(self.cfg("remote.github.lfsurl"), "")
        self.assertEqual(self.cfg("lfs.customtransfer.seafile.args"), "lfs-transfer seafile://code/proj")
        self.assertIn("This is for the remote(s) origin only: the large files of github (https://github.com/x/y.git) go where they went before", out)
        rc, out, err = self.setup_lfs()
        self.assertIn("nothing to change", out)
        rc, out, err = self.setup_lfs("--all-remotes")
        self.assertEqual(rc, 2, "the option is gone: 0.12 keeps one way, git config")

    def test_with_no_seafile_remote_it_says_that_nothing_goes_to_seafile_yet(self):
        git(self.repo, "remote", "add", "github", "https://github.com/x/y.git")
        rc, out, err = self.setup_lfs("seafile://code/proj")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.cfg("lfs.standalonetransferagent"), "")
        self.assertIn("nothing is sent to Seafile yet", out)
        self.assertIn("git config lfs.standalonetransferagent seafile", out)

    def test_a_selector_set_earlier_beside_another_remote_is_called_out_and_the_advice_keeps_them_apart(self):
        git(self.repo, "remote", "add", "origin", "seafile://code/proj")
        self.setup_lfs()
        git(self.repo, "remote", "add", "github", "https://github.com/x/y.git")
        rc, out, err = self.setup_lfs()
        self.assertIn("is 'seafile' here, which is for every remote", out)
        self.assertIn("'git config --unset lfs.standalonetransferagent'", out)
        git(self.repo, "config", "--unset", "lfs.standalonetransferagent")
        rc, out, err = self.setup_lfs()
        self.assertIn("nothing to change", out)
        self.assertIn("This is for the remote(s) origin only", out)

    def test_an_lfs_address_that_wins_over_the_agent_is_named(self):
        git(self.repo, "remote", "add", "origin", "seafile://code/proj")
        git(self.repo, "remote", "add", "github", "https://github.com/x/y.git")
        git(self.repo, "config", "remote.origin.lfsurl", "https://user:pw@lfs.example.com/x")
        git(self.repo, "config", "--file", ".lfsconfig", "lfs.url", "https://lfs.example.com/all")
        rc, out, err = self.setup_lfs()
        self.assertEqual(self.cfg("remote.origin.lfsurl"), "https://user:pw@lfs.example.com/x", "set by hand: kept")
        self.assertIn("remote.origin.lfsurl is https://lfs.example.com/x, so the large files of 'origin' go there and not to Seafile", out)
        self.assertIn("lfs.url is https://lfs.example.com/all (git's settings or .lfsconfig), and Git LFS uses it for every remote", out)
        git(self.repo, "config", "lfs.standalonetransferagent", "seafile")
        rc, out, err = self.setup_lfs()
        self.assertNotIn("Git LFS uses it for every remote", out, "the agent of every remote wins over an address")

    def test_one_remote_with_two_addresses_has_one_destination(self):
        git(self.repo, "remote", "add", "origin", "seafile://code/proj")
        git(self.repo, "remote", "set-url", "--add", "--push", "origin", "seafile://code/proj")
        git(self.repo, "remote", "set-url", "--add", "--push", "origin", "https://github.com/x/y.git")
        rc, out, err = self.setup_lfs()
        self.assertEqual(self.cfg("lfs.standalonetransferagent"), "seafile")
        self.assertIn("a remote with a seafile:// URL has another address too, origin (https://github.com/x/y.git)", out)

    def test_no_seafile_remote_asks_for_the_url(self):
        rc, out, err = self.setup_lfs()
        self.assertEqual(rc, 1)
        self.assertIn("has no seafile:// remote to take the library from", err)

    def test_two_seafile_remotes_must_be_told_apart(self):
        git(self.repo, "remote", "add", "a", "seafile://code/one")
        git(self.repo, "remote", "add", "b", "seafile://code/two")
        rc, out, err = self.setup_lfs()
        self.assertEqual(rc, 1)
        self.assertIn("has several seafile:// remotes", err)

    def test_a_second_seafile_place_is_named(self):
        """W796: a push to the second remote said 100% and put its large files at the first; a clone of the second lacked them."""
        git(self.repo, "remote", "add", "origin", "seafile://code/one")
        git(self.repo, "remote", "add", "same", "seafile://https://host.example/code/one/")
        git(self.repo, "remote", "add", "backup", "seafile://code/two")
        rc, out, err = self.setup_lfs("seafile://code/one")
        for said in (out + err, self.doctor()):
            self.assertIn("a push to backup (seafile://code/two) puts its large files there too", said)
        git(self.repo, "remote", "remove", "backup")
        rc, out, err = self.setup_lfs("seafile://code/one")
        self.assertNotIn("one Seafile place", out + err + self.doctor())

    def test_the_agent_of_every_remote_is_named_too(self):
        """W810: ``doctor`` said to take the label of a remote moved to another server out, and was silent then; the large files still went to Seafile, by the agent for every remote."""
        git(self.repo, "remote", "add", "origin", "seafile://code/one")
        self.setup_lfs()
        self.assertNotIn("every remote", self.doctor())
        git(self.repo, "remote", "set-url", "origin", "https://github.com/x/y.git")
        for step in ("remote.origin.lfsurl", "lfs.standalonetransferagent"):
            said = self.doctor()
            self.assertIn("lfs.standalonetransferagent is 'seafile', which is for every remote, so the large files of origin go to Seafile too", said)
            self.assertIn("run 'git config --unset lfs.standalonetransferagent'", said)
            git(self.repo, "config", "--unset", step)
        self.assertNotIn("Seafile too", self.doctor())
        git(self.repo, "remote", "set-url", "origin", "seafile://code/one")
        self.setup_lfs()
        self.assertNotIn("Seafile too", self.doctor())
        git(self.repo, "remote", "set-url", "--push", "origin", "https://github.com/x/y.git")
        said = self.doctor()          # W820: "unset it, and lfs-setup again" went round in a circle, for lfs-setup set it again
        self.assertIn("a remote with a seafile:// URL has another address too, origin: its large files go to Seafile only", said)
        self.assertNotIn("--unset lfs.standalonetransferagent", said)

    def test_an_address_a_commit_brings_is_named_by_doctor(self):
        """W811: a ``.lfsconfig`` that came after lfs-setup sent the large files to another host, and only lfs-setup would have said so."""
        git(self.repo, "remote", "add", "origin", "seafile://code/one")
        git(self.repo, "remote", "add", "github", "https://github.com/x/y.git")
        self.setup_lfs()
        self.assertNotIn("other.example", self.doctor())
        (self.repo / ".lfsconfig").write_text("[lfs]\n\turl = https://other.example/lfs\n", encoding="utf-8")
        self.assertIn("lfs.url is https://other.example/lfs (git's settings or .lfsconfig), and Git LFS uses it for every remote", self.doctor())
        git(self.repo, "config", "lfs.https://other.example/lfs.standalonetransferagent", "seafile")          # set by hand: the agent for that address
        self.assertNotIn("other.example", self.doctor())
        git(self.repo, "config", "--unset", "lfs.https://other.example/lfs.standalonetransferagent")
        self.assertIn("other.example", self.doctor())
        for address in ("https://other.example/lfs", "git@other.example:me/repo.git", "C:/other.example"):          # W821: git answers for the first only
            with self.subTest(address):
                git(self.repo, "config", "--file", ".lfsconfig", "lfs.url", address)
                git(self.repo, "config", "lfs.standalonetransferagent", "seafile")
                self.assertNotIn("uses it for every remote", self.doctor())
                git(self.repo, "config", "--unset", "lfs.standalonetransferagent")
                self.assertIn("uses it for every remote", self.doctor())

    def test_an_address_the_agent_would_refuse_is_not_kept(self):
        """W809: ``seafile:///http://me:pass/word@host/lib`` was written into the agent's arguments, password and all, with exit 0."""
        for typed in ("seafile:///http://me:s3c/ret@host.example/lib/x", "seafile:///me:s3c/ret@host.example/lib/x", "seafile:///https://me:s3c?ret@host.example/lib/x"):
            with self.subTest(typed=typed):
                rc, out, err = self.setup_lfs(typed)
                self.assertNotEqual(rc, 0)
                self.assertNotIn("s3c", out + err)
                self.assertNotIn("ret@", out + err)
                self.assertEqual(self.cfg("lfs.customtransfer.seafile.args"), "")

    def test_git_lfs_does_not_ask_ssh_first(self):
        """W797: without an LFS address of its own a seafile:// remote made Git LFS run ``ssh seafile`` before every transfer."""
        git(self.repo, "remote", "add", "origin", "seafile://code/one")
        self.setup_lfs()
        self.assertEqual((self.cfg("remote.origin.lfsurl"), self.cfg("lfs.standalonetransferagent")), ("https://seafile.invalid", "seafile"))
        self.assertNotIn("ssh", self.doctor())
        git(self.repo, "config", "--unset", "remote.origin.lfsurl")          # as an earlier version left it
        self.assertIn("Git LFS tries 'ssh seafile' before it uses this program for origin", self.doctor())
        git(self.repo, "config", "lfs.sshtransfer", "never")
        self.assertNotIn("ssh", self.doctor())

    def test_outside_a_repository_and_bad_arguments_are_refused(self):
        with tempfile.TemporaryDirectory() as bare:
            cwd = os.getcwd()
            os.chdir(bare)
            try:
                with patch.dict(os.environ, {"GIT_CEILING_DIRECTORIES": str(Path(bare).parent)}):
                    rc, out, err = self.setup_lfs()
            finally:
                os.chdir(cwd)
        self.assertEqual(rc, 1)
        self.assertIn("this is not a git repository", err)
        rc, out, err = self.setup_lfs("--bogus")
        self.assertEqual(rc, 2)
        self.assertIn("Usage: git-remote-seafile lfs-setup", err)
        rc, out, err = self.setup_lfs("https://github.com/x/y.git")
        self.assertEqual(rc, 2)
        self.assertIn("is not a seafile:// URL", err)
        rc, out, err = self.setup_lfs("seafile://")
        self.assertEqual(rc, 2)
        self.assertIn("Invalid Seafile URL format", err)

    def test_seafile_colon_colon_remote_beside_github_is_scoped(self):
        git(self.repo, "remote", "add", "origin", "https://github.com/x/y.git")
        git(self.repo, "remote", "add", "sea", "seafile::seafile://code/proj")
        rc, out, err = self.setup_lfs("seafile://code/proj")
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(git(self.repo, "config", "--local", "--get", "remote.sea.lfsurl").stdout.strip(), "https://seafile.invalid")

    def test_a_missing_helper_on_the_path_is_warned_about(self):
        git(self.repo, "remote", "add", "origin", "seafile://code/proj")
        with patch("git_remote_seafile.lfs_setup.shutil.which", return_value=None):
            rc, out, err = self.setup_lfs()
        self.assertIn("is not on your PATH, so Git LFS cannot start", out)

    def test_git_lfs_itself_missing_is_warned_about(self):
        git(self.repo, "remote", "add", "origin", "seafile://code/proj")
        real = __import__("git_remote_seafile.lfs_setup", fromlist=["_git"])._git

        def fake(*args):
            return ("", 1) if args[:1] == ("lfs",) else real(*args)

        with patch("git_remote_seafile.lfs_setup._git", side_effect=fake):
            rc, out, err = self.setup_lfs()
        self.assertIn("Git LFS itself is not installed", out)


class WhatWinsOverTheSettings(_Repo):
    """W762: Git LFS reads what git reads, and only ``.git/config`` was looked at: the large files went to the other place."""

    def setUp(self):
        super().setUp()
        git(self.repo, "remote", "add", "origin", "seafile://testlib/NEW")
        git(self.repo, "config", "extensions.worktreeConfig", "true")

    def test_a_setting_of_another_file_is_not_called_done(self):
        for key, value in (("lfs.customtransfer.seafile.args", "lfs-transfer seafile://testlib/OLD"), ("lfs.customtransfer.seafile.path", "other"), ("lfs.standalonetransferagent", "other")):
            with self.subTest(key=key):
                git(self.repo, "config", "--worktree", key, value)
                for _again in range(2):
                    rc, out, err = self.setup_lfs()
                    self.assertNotEqual(rc, 0)
                    self.assertNotIn("stores large files in", out + err)
                    self.assertIn(f"{key} is still '{value}'", out + err)
                    if not key.endswith("args"):
                        self.assertIn(f"{key} is still '{value}'", self.doctor())
                    self.assertIn("--show-origin", out + err)
                git(self.repo, "config", "--worktree", "--unset", key)
                self.assertEqual(self.setup_lfs()[0], 0)

    def test_a_password_in_the_other_value_is_not_shown(self):
        for args in ("lfs-transfer seafile://https://me:s3cret@h.example/lib/x", 'lfs-transfer "seafile://https://me:s3 cret@h.example/lib/x"', "lfs-transfer seafile://me:s3cret%40lib/x",
                     "lfs-transfer seafile::https://me:s3cret@h.example/lib/x"):
            with self.subTest(args=args):
                git(self.repo, "config", "--worktree", "lfs.customtransfer.seafile.args", args)
                rc, out, err = self.setup_lfs()
                self.assertNotEqual(rc, 0)
                self.assertIn("may hold a password", out + err)
                self.assertNotRegex(out + err + self.doctor(), "s3|cret")
        git(self.repo, "config", "--worktree", "--unset", "lfs.customtransfer.seafile.args")
        git(self.repo, "config", "lfs.customtransfer.seafile.path", "other")
        git(self.repo, "config", "lfs.customtransfer.seafile.args", "run https://me:s3cret@h.example/x")
        self.assertNotRegex("".join(map(str, self.setup_lfs())), "s3|cret")
        git(self.repo, "config", "lfs.customtransfer.seafile.args", "--at https://me:s3cret@h.example/x lfs-transfer seafile://testlib/NEW")
        self.assertNotRegex("".join(map(str, self.setup_lfs())), "s3|cret")

    def test_one_library_of_the_accounts_settings_is_the_persons_choice(self):
        git(self.repo, "config", "--global", "lfs.customtransfer.seafile.args", "lfs-transfer seafile://common/lfs")
        self.assertIsNone(stale_lfs_destination())
        self.assertEqual(self.doctor(), "")
        extra = self.repo.parent / "extra"          # in a file that the account's settings include, too
        Path(os.environ["GIT_CONFIG_GLOBAL"]).replace(extra)
        git(self.repo, "config", "--global", "include.path", extra.as_posix())
        self.assertEqual(git(self.repo, "config", "--get", "lfs.customtransfer.seafile.args").stdout.strip(), "lfs-transfer seafile://common/lfs")
        self.assertEqual(self.doctor(), "")
        hook = self.repo / ".git" / "hooks" / "pre-push"          # the hook is looked at all the same
        hook.parent.mkdir(exist_ok=True)
        hook.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        self.assertIn("does not name Git LFS", self.doctor())

    def test_the_check_reads_what_git_lfs_reads(self):
        self.assertEqual(self.setup_lfs()[0], 0)
        self.assertIsNone(stale_lfs_destination())
        git(self.repo, "config", "--worktree", "lfs.customtransfer.seafile.args", "lfs-transfer seafile://testlib/OLD")
        self.assertEqual(stale_lfs_destination(), ("seafile://testlib/OLD", ["seafile://testlib/NEW"]))
        git(self.repo, "config", "--worktree", "lfs.customtransfer.seafile.args", 'lfs-transfer "seafile://testlib/N$W"')
        self.assertEqual(broken_lfs_address(), "seafile://testlib/N$W")

    def test_a_setting_that_stands_twice_says_what_helps(self):
        for n in "12":
            git(self.repo, "config", "--add", "lfs.customtransfer.seafile.args", f"lfs-transfer seafile://testlib/OLD{n}")
        rc, out, err = self.setup_lfs()
        self.assertNotEqual(rc, 0)
        self.assertIn("--unset-all lfs.customtransfer.seafile.args", out + err)


class TheHookThatUploads(_Repo):
    """W761: with a pre-push hook of another tool a push left the large files in the clone, and nothing said so."""

    def setUp(self):
        super().setUp()
        git(self.repo, "remote", "add", "origin", "seafile://testlib/x")

    def hook(self, where, text, mode=0o755):
        where.mkdir(parents=True, exist_ok=True)
        (where / "pre-push").write_text(text, encoding="utf-8")
        (where / "pre-push").chmod(mode)

    def test_one_that_does_not_call_git_lfs_is_named(self):
        own = self.repo / ".git" / "hooks"
        self.hook(own, "#!/bin/sh\nexit 0\n")
        self.assertEqual(self.doctor(), "")          # Git LFS has nothing to do with this program yet
        for where in (own, self.repo / "tools hooks"):
            with self.subTest(where=where.name):
                if where != own:
                    self.hook(own, "#!/bin/sh\ngit lfs pre-push \"$@\"\n")          # not the one that git runs
                    git(self.repo, "config", "core.hooksPath", "tools hooks")
                    self.hook(where, "#!/bin/sh\nexit 0\n")
                rc, out, err = self.setup_lfs()
                self.assertEqual(rc, 0)
                for said in (out + err, self.doctor()):
                    self.assertIn("a push leaves them in this clone only", said)
                    self.assertIn("git lfs push --all", said)
                    self.assertIn(where.name, said)

    def test_a_comment_calls_nothing(self):
        self.hook(self.repo / ".git" / "hooks", "#!/bin/sh\n# git lfs pre-push was here\nexit 0\n")
        _rc, out, err = self.setup_lfs()
        self.assertIn("does not name Git LFS", out + err)

    def test_none_at_all_is_said_once_files_are_tracked(self):
        self.setup_lfs()
        (self.repo / "sub").mkdir()
        (self.repo / "sub" / ".gitattributes").write_text("*.bin filter=lfs diff=lfs merge=lfs -text\n", encoding="utf-8")
        self.assertEqual(self.doctor(), "")
        git(self.repo, "add", ".")
        rules = (self.repo / "sub" / ".gitattributes").read_text(encoding="utf-8")
        (self.repo / "sub" / ".gitattributes").write_text("# " + rules, encoding="utf-8")
        self.assertEqual(self.doctor(), "")
        (self.repo / "sub" / ".gitattributes").write_text(rules, encoding="utf-8")
        for where in (None, "/dev/null"):
            with self.subTest(hooks=where):
                if where:
                    git(self.repo, "config", "core.hooksPath", where)
                self.assertIn("there is no hook", self.doctor())
                self.assertIn("a push leaves them in this clone only", "".join(map(str, self.setup_lfs())))

    def test_the_one_of_git_lfs_and_none_at_all_are_well(self):
        for text in (None, '#!/bin/sh\n[ $# -gt 0 ] && git lfs pre-push "$@"\n', '#!/bin/sh\ngit lfs pre-push "$@"\n', '#!/bin/sh\nexec git-lfs pre-push "$@"\n'):
            with self.subTest(text=text):
                if text:
                    self.hook(self.repo / ".git" / "hooks", text)
                _rc, out, err = self.setup_lfs()
                self.assertNotIn("pre-push", out + err + self.doctor())

    @unittest.skipIf(os.name == "nt", "Windows has no such bit")
    def test_one_that_git_does_not_run_is_named(self):
        self.hook(self.repo / ".git" / "hooks", '#!/bin/sh\ngit lfs pre-push "$@"\n', 0o644)
        _rc, out, err = self.setup_lfs()
        self.assertIn("is not executable", out + err)


class NoPasswordInTheSettings(_Repo):
    """W705: git-lfs puts what stands there on the agent's command line."""

    def test_an_address_whose_password_has_no_certain_end_is_not_stored(self):
        """Check of W790: such an address was kept as it is, for the parser to refuse, and nothing parses it here."""
        for typed in ("seafile://https:/me:12/s3cret@h.example/lib/x", "seafile://https:/me:12?s3cret%40[::1]:80/lib/x", "seafile://https:me:12/s3cret@h.example/lib/x",
                      "seafile://https:me:s3cret@h.example/lib/x", "seafile://https://me:p@s3cret/s3cret@h.example/lib/x"):
            git(self.repo, "remote", "remove", "origin")
            git(self.repo, "remote", "add", "origin", typed)
            for args in ((), (typed,)):
                with self.subTest(typed=typed, args=args):
                    rc, out, err = self.setup_lfs(*args)
                    self.assertNotIn("s3cret", out + err + self.cfg("lfs.customtransfer.seafile.args"))
                    self.assertTrue(rc or "h.example/lib/x" in self.cfg("lfs.customtransfer.seafile.args"))

    def test_an_address_with_a_password_is_stored_without_it(self):
        for args in ((), ("seafile://https://me:s3cret@cloud.example.com/lib/st",)):
            with self.subTest(args=args):
                git(self.repo, "remote", "add", "origin", "seafile://https://me:s3cret@cloud.example.com/lib/st")
                rc, out, err = self.setup_lfs(*args)
                self.assertEqual(rc, 0, err)
                self.assertEqual(self.cfg("lfs.customtransfer.seafile.args"), "lfs-transfer seafile://https://cloud.example.com/lib/st")
                self.assertNotIn("s3cret", out + err)


class RealGitLfs(unittest.TestCase):
    """What git-lfs itself does with the settings: a push to each remote, and where its large file lands."""

    def test_no_ssh_is_started_for_one_remote(self):
        from e2e_harness import SeafileStub, commit_file, init_repo, make_helper_env, run_git, run_helper
        if subprocess.run(["git", "lfs", "version"], capture_output=True, check=False).returncode != 0:
            self.skipTest("no git-lfs on this machine")
        tmp = tempfile.TemporaryDirectory(prefix="grs-lfs3-", ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        stub = SeafileStub().start()
        self.addCleanup(stub.stop)
        env = make_helper_env(root / "bin", stub.base_url, Path(__file__).resolve().parents[1])
        (root / "ssh.sh").write_text(f'echo "$@" >> "{(root / "asked").as_posix()}"\nexit 255\n', encoding="utf-8", newline="\n")
        env.update(GIT_CONFIG_GLOBAL=str(root / "home" / ".gitconfig"), GIT_CONFIG_NOSYSTEM="1", GIT_SSH_COMMAND=f'sh "{(root / "ssh.sh").as_posix()}"')
        repo = init_repo(root / "repo", env)
        run_git(["lfs", "install", "--local"], repo, env)
        run_git(["remote", "add", "origin", "seafile://testlib/proj"], repo, env)
        run_helper(["lfs-setup"], repo, env)
        run_git(["lfs", "track", "*.bin"], repo, env)
        run_git(["add", ".gitattributes"], repo, env)
        commit_file(repo, "one.bin", "large", "one", env)
        run_git(["push", "origin", "main"], repo, env)
        self.assertTrue(any("/lfs/" in path for files in stub.files.values() for path in files))
        self.assertFalse((root / "asked").exists())
        run_git(["config", "--unset", "remote.origin.lfsurl"], repo, env)
        commit_file(repo, "two.bin", "large too", "two", env)
        run_git(["push", "origin", "main"], repo, env)
        self.assertTrue((root / "asked").exists(), "Git LFS no longer asks ssh by itself: the label is not needed any more")

    def test_git_lfs_shows_why_the_agent_cannot_start(self):
        """W812: with no login, a server away or a wrong library Git LFS said ``EOF`` and nothing else: what a program of its writes to stderr it shows with ``GIT_TRACE=1`` only."""
        from e2e_harness import SeafileStub, commit_file, init_repo, make_helper_env, run_git, run_helper
        if subprocess.run(["git", "lfs", "version"], capture_output=True, check=False).returncode != 0:
            self.skipTest("no git-lfs on this machine")
        tmp = tempfile.TemporaryDirectory(prefix="grs-lfs5-", ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        stub = SeafileStub().start()
        self.addCleanup(stub.stop)
        env = make_helper_env(root / "bin", stub.base_url, Path(__file__).resolve().parents[1])
        env.update(GIT_CONFIG_GLOBAL=str(root / "home" / ".gitconfig"), GIT_CONFIG_NOSYSTEM="1")
        repo = init_repo(root / "repo", env)
        run_git(["lfs", "install", "--local"], repo, env)
        run_git(["remote", "add", "origin", "seafile://nolib/proj"], repo, env)
        run_helper(["lfs-setup"], repo, env)
        run_git(["lfs", "track", "*.bin"], repo, env)
        run_git(["add", ".gitattributes"], repo, env)
        commit_file(repo, "one.bin", "large", "one", env)
        done = run_git(["lfs", "push", "--all", "origin"], repo, env, check=False)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("LFS transfer error: ", done.stdout + done.stderr)
        self.assertIn("nolib", done.stdout + done.stderr)

    def test_a_remote_that_is_another_server_now_gets_its_own_large_files(self):
        """W797, its first form: the label stayed on a remote moved to GitHub, whose large files went to Seafile with exit 0."""
        from e2e_harness import SeafileStub, commit_file, init_repo, make_helper_env, run_git, run_helper
        if subprocess.run(["git", "lfs", "version"], capture_output=True, check=False).returncode != 0:
            self.skipTest("no git-lfs on this machine")
        tmp = tempfile.TemporaryDirectory(prefix="grs-lfs4-", ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        stub = SeafileStub().start()
        self.addCleanup(stub.stop)
        env = make_helper_env(root / "bin", stub.base_url, Path(__file__).resolve().parents[1])
        env.update(GIT_CONFIG_GLOBAL=str(root / "home" / ".gitconfig"), GIT_CONFIG_NOSYSTEM="1")
        run_git(["init", "-q", "--bare", str(root / "other.git")], root, env)
        repo = init_repo(root / "repo", env)
        run_git(["lfs", "install", "--local"], repo, env)
        run_git(["remote", "add", "origin", "seafile://testlib/proj"], repo, env)
        run_helper(["lfs-setup"], repo, env)
        run_git(["remote", "set-url", "origin", (root / "other.git").as_uri()], repo, env)
        run_git(["remote", "add", "sea", "seafile://testlib/proj"], repo, env)
        said = run_helper(["doctor", "seafile://testlib/proj"], repo, env, check=False)
        self.assertIn("origin is no seafile:// remote", said.stdout + said.stderr)
        done = run_helper(["lfs-setup"], repo, env)
        self.assertIn("remote.origin.lfsurl) was taken out", done.stdout + done.stderr)
        run_git(["config", "--unset", "lfs.standalonetransferagent"], repo, env)          # what it advises
        run_git(["lfs", "track", "*.bin"], repo, env)
        run_git(["add", ".gitattributes"], repo, env)
        commit_file(repo, "one.bin", "large", "one", env)
        run_git(["push", "origin", "main"], repo, env)
        self.assertFalse(any("/lfs/" in path for files in stub.files.values() for path in files))
        self.assertTrue(list((root / "other.git" / "lfs").rglob("*")))
        said = run_helper(["doctor", "seafile://testlib/proj"], repo, env, check=False)
        self.assertNotIn("origin is no seafile:// remote", said.stdout + said.stderr)
        # The other spellings of a Seafile remote: git makes seafile:// of them, and the label belongs there.
        run_git(["config", "url.seafile://testlib/.insteadOf", "sf:"], repo, env)
        for name, url in (("short", "sf:proj"), ("double", "seafile::seafile://testlib/proj")):
            run_git(["remote", "add", name, url], repo, env)
            run_git(["config", f"remote.{name}.lfsurl", "https://seafile.invalid"], repo, env)
        said = run_helper(["doctor", "seafile://testlib/proj"], repo, env, check=False)
        self.assertNotIn("is no seafile:// remote", said.stdout + said.stderr)
        run_helper(["lfs-setup", "seafile://testlib/proj"], repo, env)
        for name in ("short", "double"):
            self.assertEqual(run_git(["config", f"remote.{name}.lfsurl"], repo, env).stdout.strip(), "https://seafile.invalid")

    def test_each_remote_gets_its_own_large_files(self):
        from e2e_harness import SeafileStub, commit_file, init_repo, make_helper_env, run_git, run_helper
        if subprocess.run(["git", "lfs", "version"], capture_output=True, check=False).returncode != 0:
            self.skipTest("no git-lfs on this machine")
        tmp = tempfile.TemporaryDirectory(prefix="grs-lfs2-", ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        stub = SeafileStub().start()
        self.addCleanup(stub.stop)
        env = make_helper_env(root / "bin", stub.base_url, Path(__file__).resolve().parents[1])
        env.update(GIT_CONFIG_GLOBAL=str(root / "home" / ".gitconfig"), GIT_CONFIG_NOSYSTEM="1")
        run_git(["lfs", "install", "--skip-repo"], root, env)
        other = root / "other.git"
        run_git(["init", "-q", "--bare", str(other)], root, env)
        repo = init_repo(root / "repo", env)
        run_git(["remote", "add", "origin", "seafile://testlib/proj"], repo, env)
        run_git(["remote", "add", "other", other.as_uri()], repo, env)
        run_helper(["lfs-setup"], repo, env)
        run_git(["lfs", "track", "*.bin"], repo, env)
        run_git(["lfs", "install", "--local"], repo, env)

        def large(name: str) -> str:
            import hashlib
            commit_file(repo, name, f"large {name}", name, env)
            return hashlib.sha256(f"large {name}".encode()).hexdigest()

        def on_seafile(sha: str) -> bool:
            return any(sha in path for files in stub.files.values() for path in files)

        run_git(["add", ".gitattributes"], repo, env)
        first = large("one.bin")
        run_git(["push", "origin", "main"], repo, env)
        self.assertTrue(on_seafile(first))
        self.assertEqual(list(other.rglob(first)), [])
        run_git(["checkout", "-q", "-b", "side"], repo, env)
        second = large("two.bin")
        run_git(["push", "other", "side"], repo, env)
        self.assertFalse(on_seafile(second), "the large files of the other remote stay with it")
        self.assertEqual(len(list(other.rglob(second))), 1)
        run_git(["-c", "filter.lfs.smudge=", "-c", "filter.lfs.process=", "-c", "filter.lfs.required=false", "clone", "seafile://testlib/proj", str(root / "copy")], root, env)
        run_git(["remote", "add", "other", other.as_uri()], root / "copy", env)
        run_helper(["lfs-setup"], root / "copy", env)
        run_git(["lfs", "pull"], root / "copy", env)
        self.assertEqual((root / "copy" / "one.bin").read_text(encoding="utf-8"), "large one.bin")


class TestStaleLfsDestination(_Repo):
    def test_a_remote_that_moved_leaves_lfs_pointing_at_the_old_library(self):
        git(self.repo, "remote", "add", "origin", "seafile://old/proj")
        self.setup_lfs()
        git(self.repo, "remote", "set-url", "origin", "seafile://code/proj")
        self.assertEqual(stale_lfs_destination(), ("seafile://old/proj", ["seafile://code/proj"]))

    def test_it_is_quiet_when_they_agree_or_there_is_nothing_to_compare(self):
        self.assertIsNone(stale_lfs_destination())                     # no agent
        git(self.repo, "remote", "add", "origin", "seafile://code/proj")
        self.assertIsNone(stale_lfs_destination())                     # still no agent
        self.setup_lfs()
        self.assertIsNone(stale_lfs_destination())                     # agree
        git(self.repo, "remote", "remove", "origin")
        self.assertIsNone(stale_lfs_destination())                     # no seafile remote left
        git(self.repo, "remote", "add", "gh", "https://github.com/x/y.git")
        self.assertIsNone(stale_lfs_destination())                     # only another forge

    def test_a_login_in_either_address_makes_no_other_place(self):
        """W711: the settings hold the address without its password, git's configuration as it was typed."""
        git(self.repo, "remote", "add", "origin", "seafile://https://me:s3cret@host.example/lib/proj")
        self.setup_lfs()
        self.assertIsNone(stale_lfs_destination())
        args = git(self.repo, "config", "lfs.customtransfer.seafile.args").stdout.strip()
        self.assertIn("https://host.example/", args)
        git(self.repo, "config", "lfs.customtransfer.seafile.args", args.replace("https://host.example/", "https://me:s3cret@host.example/"))          # as an earlier version wrote it
        git(self.repo, "remote", "set-url", "origin", "seafile://https://host.example/lib/proj")
        self.assertIsNone(stale_lfs_destination())

    def test_a_trailing_slash_is_the_same_place(self):
        git(self.repo, "remote", "add", "origin", "seafile://code/proj/")
        self.setup_lfs()
        git(self.repo, "remote", "set-url", "origin", "seafile://code/proj")
        self.assertIsNone(stale_lfs_destination())

    def test_outside_a_repository_it_says_nothing(self):
        with tempfile.TemporaryDirectory() as bare:
            cwd = os.getcwd()
            os.chdir(bare)
            try:
                with patch.dict(os.environ, {"GIT_CEILING_DIRECTORIES": str(Path(bare).parent)}):
                    self.assertIsNone(stale_lfs_destination())
            finally:
                os.chdir(cwd)


class ReadLfsConfigTests(_Repo):
    """P2.4: one resolver classifies seafile://, seafile::, insteadOf, and mixed remotes identically."""

    def test_classifies_seafile_colon_colon_insteadof_and_mixed_remotes(self):
        from git_remote_seafile.lfs_setup import also_for_another, ours_on_another, read_lfs_config

        git(self.repo, "remote", "add", "gh", "https://github.com/org/repo.git")
        git(self.repo, "remote", "add", "sf", "seafile://code/proj")
        git(self.repo, "remote", "add", "legacy", "seafile::code/legacy")
        git(self.repo, "config", "--local", "url.seafile://code/.insteadOf", "sfalias:")
        git(self.repo, "remote", "add", "aliased", "sfalias:other")
        git(self.repo, "remote", "add", "mixed", "seafile://code/m")
        git(self.repo, "remote", "set-url", "--add", "--push", "mixed", "https://github.com/org/mirror.git")
        git(self.repo, "config", "--local", "lfs.standalonetransferagent", "seafile")

        cfg = read_lfs_config()
        self.assertEqual(cfg.ours, ("aliased", "legacy", "mixed", "sf"))
        self.assertEqual(cfg.others, ("gh",))
        self.assertEqual(cfg.mixed, ("mixed",))
        self.assertEqual(cfg.seafile_urls, ("seafile://code/m", "seafile://code/proj"))
        self.assertEqual(cfg.global_agent, "seafile")
        self.assertEqual(ours_on_another(cfg), ours_on_another())
        self.assertEqual(also_for_another(cfg), also_for_another())

    def test_r15_effective_push_url_wins_over_raw_seafile_remote_url(self):
        from git_remote_seafile.lfs_setup import read_lfs_config, run_lfs_setup, stale_lfs_destination

        git(self.repo, "remote", "add", "origin", "seafile://old/project")
        git(self.repo, "config", "--local", "url.seafile://new/.insteadOf", "seafile://old/")
        cfg = read_lfs_config()
        self.assertEqual(cfg.seafile_urls, ("seafile://new/project",))
        self.assertEqual(run_lfs_setup([]), 0)
        self.assertIsNone(stale_lfs_destination())
        self.assertIn("seafile://new/project", git(self.repo, "config", "--local", "--get", "lfs.customtransfer.seafile.args").stdout)

    def test_doctor_warns_on_head_lfsconfig_and_hand_set_remote_lfspushurl(self):
        git(self.repo, "remote", "add", "origin", "seafile://code/proj")
        git(self.repo, "remote", "add", "gh", "https://github.com/x/y.git")
        self.assertEqual(self.setup_lfs()[0], 0)
        (self.repo / ".lfsconfig").write_text("[lfs]\n\turl = https://other.example/lfs\n", encoding="utf-8", newline="\n")
        git(self.repo, "add", ".lfsconfig")
        git(self.repo, "-c", "user.name=T", "-c", "user.email=t@example.com", "commit", "-q", "-m", "add lfsconfig")
        (self.repo / ".lfsconfig").unlink()
        git(self.repo, "config", "--local", "remote.origin.lfspushurl", "https://push.example/lfs")
        out = self.doctor()
        self.assertIn("lfs.url is https://other.example/lfs", out)
        self.assertIn("remote.origin.lfspushurl is https://push.example/lfs", out)


if __name__ == "__main__":
    unittest.main()
