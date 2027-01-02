"""``doctor`` on a repository in format 2."""

from __future__ import annotations

import pathlib
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import format1  # noqa: E402
from e2e_harness import SeafileStub, commit_file, init_repo, make_helper_env, run_git, run_helper  # noqa: E402

from git_remote_seafile import doctor2, fence2, lists2, repolog, upgrade2  # noqa: E402
from git_remote_seafile.client import SeafileClient  # noqa: E402

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
REPO = "/doc"
URL = f"seafile://testlib{REPO}"


class Doctor2Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.stub = SeafileStub().start()
        cls._tmp = tempfile.TemporaryDirectory(prefix="grs-doctor2-")
        cls.work = pathlib.Path(cls._tmp.name)
        cls.env = make_helper_env(cls.work / "bin", cls.stub.base_url, REPO_ROOT)

    @classmethod
    def tearDownClass(cls):
        cls.stub.stop()
        cls._tmp.cleanup()

    def setUp(self):
        self.stub.reset()
        self.client = SeafileClient(server_url=self.stub.base_url, token="e2e-token")
        self.rid = self.client.get_repo_id("testlib")
        self.files = self.stub.files.setdefault(self.rid, {})
        src = init_repo(self.work / f"src-{self.id().rsplit('.', 1)[-1]}", self.env)
        commit_file(src, "a.txt", "one\n", "first", self.env)
        run_git(["remote", "add", "origin", URL], src, self.env)
        format1.push(self.client, self.rid, REPO, src, self.env, ["refs/heads/main"])
        upgrade2.upgrade(self.client, self.rid, REPO, say=lambda text: None)
        self.src = src

    def doctor(self, check=True):
        return run_helper(["doctor", URL], self.work, self.env, check=check)

    def test_a_healthy_repository_in_format_2_passes_and_says_what_the_log_holds(self):
        done = self.doctor()
        self.assertIn("the log is at entry 0", done.stdout)
        self.assertRegex(done.stdout, r"the log takes [1-9][\d,]* bytes in 1 file")
        self.assertIn("every packfile the log names is there at its size", done.stdout)
        self.assertIn("nothing an older version wrote is waiting", done.stdout)
        self.assertNotIn("[FAIL]", done.stdout)
        self.assertNotIn("conflict copy", done.stdout, "the fence's marker is not reported")

    def test_an_entry_that_must_get_its_name_back_is_named(self):
        head = repolog.read_head(self.client, self.rid, REPO)
        self.files[repolog.entry_path(REPO, 1) + ".stray-0a1b2c3d"] = repolog.encode(1, head.digest, head.state, "n")
        self.stub.listing_cache.clear()
        self.assertIn("rename it back to 0000000001", self.doctor().stdout)

    def test_it_names_the_versions_and_machines_that_wrote_lately(self):
        import socket
        from git_remote_seafile import __version__
        self.assertIn(f"written lately by: {__version__} on {socket.gethostname()}", self.doctor().stdout)

    def test_doctor_prints_redacted_environment_header(self):
        import platform
        from git_remote_seafile import __version__
        done = self.doctor()
        env_lines = [line for line in done.stdout.splitlines() if line.startswith("Environment:")]
        self.assertEqual(len(env_lines), 1, done.stdout)
        header = env_lines[0]
        self.assertIn(f"git-remote-seafile {__version__}", header)
        self.assertIn(f"Python {platform.python_version()}", header)
        self.assertIn("Git ", header)
        self.assertNotIn(self.stub.base_url, header)
        self.assertNotIn("e2e-token", header)
        self.assertNotIn("@", header)

    def test_a_missing_pack_is_a_failure_and_names_repair(self):
        pack = repolog.read_head(self.client, self.rid, REPO).state.packs[0].name
        del self.files[f"{REPO}/objects/pack2/{pack}"]
        done = self.doctor(check=False)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("missing or the wrong size", done.stdout)
        self.assertIn("restore a deleted one from the library's trash", done.stdout)

    def _without_the_packs(self, folder):
        self.stub.explicit_dirs = True
        self.addCleanup(setattr, self.stub, "explicit_dirs", False)
        for path in [p for p in self.files if p.startswith(f"{REPO}/{folder}/")]:
            del self.files[path]
        self.stub.listing_cache.clear()

    def test_no_command_makes_a_deleted_folder_again(self):
        """The library's trash does not list a deleted folder once one of that name is there again (CE and Pro): ``doctor``, a push and ``gc`` made it, and the way back was gone."""
        self._without_the_packs("objects")
        said = self.doctor(check=False)
        self.assertNotEqual(said.returncode, 0)
        commit_file(self.src, "b.txt", "two\n", "second", self.env)
        pushed = run_git(["push", "origin", "HEAD:refs/heads/main"], self.src, self.env, check=False)
        self.assertNotEqual(pushed.returncode, 0)
        self.assertIn("so nothing is pushed. Restore it in the library's web interface, from the trash if it was deleted", pushed.stderr)
        run_helper(["gc", URL], self.work, self.env, check=False)
        self.assertEqual([p for p in self.files if p.startswith(f"{REPO}/objects/")], [], said.stdout + pushed.stderr)
        self.assertEqual(repolog.read_head(self.client, self.rid, REPO).seq, 0)

    def test_an_upgrade_that_takes_in_an_old_write_does_not_either(self):
        """It wrote the placeholder, then stopped on the missing packfile (review of the drill's fixes, 2026-12-28).  The way it names is walked to the end."""
        tip = run_git(["rev-parse", "HEAD"], self.src, self.env).stdout.strip()
        self.files[f"{REPO}/refs/heads/late"] = tip.encode() + b"\n"
        self._without_the_packs("objects")
        before = set(self.files)
        said = run_helper(["upgrade", URL, "--yes"], self.work, self.env, check=False)
        self.assertNotEqual(said.returncode, 0)
        self.assertIn("so the upgrade was not started. Restore it in the library's web interface", said.stderr)
        self.assertEqual(set(self.files), before)
        run_helper(["repair", URL], self.src, self.env)
        run_helper(["upgrade", URL, "--yes"], self.work, self.env)
        self.assertIn("refs/heads/late-from-old-client", repolog.read_head(self.client, self.rid, REPO).state.refs)

    def test_a_repair_that_makes_the_folder_again_puts_the_placeholder_in(self):
        """Without it an old version that reads finds no packfile and takes the repository for an empty one."""
        self._without_the_packs("objects")
        done = run_helper(["repair", URL], self.src, self.env)
        self.assertTrue([p for p in self.files if p.startswith(f"{REPO}/objects/pack/{fence2.PLACEHOLDER_STEM}")], done.stdout)
        self.assertIn("the library's history may still hold them", done.stdout)          # not the trash: the folder is there again

    def test_an_sfblob_store_takes_no_git_repository(self):
        from git_remote_seafile.blob.store import MARKER
        self.files["/blobs/" + MARKER] = b"{}"
        url = "seafile://testlib/blobs"
        done = run_helper(["doctor", url], self.work, self.env, check=False)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("is an sfblob store", done.stdout)
        run_git(["remote", "add", "store", url], self.src, self.env)
        pushed = run_git(["push", "store", "main"], self.src, self.env, check=False)
        self.assertNotEqual(pushed.returncode, 0)
        self.assertIn("takes no git repository", pushed.stderr)
        self.assertEqual([p for p in self.files if p.startswith("/blobs/") and not p.endswith(MARKER)], [])

    def test_a_write_by_an_older_version_is_a_failure_and_names_upgrade(self):
        self.files[f"{REPO}/refs/heads/late"] = b"a" * 40 + b"\n"
        done = self.doctor(check=False)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("older version wrote into this repository", done.stdout)

    def test_an_unreadable_retired_list_is_a_failure(self):
        item = repolog.read_head(self.client, self.rid, REPO).state.retired[0]
        del self.files[f"{REPO}/lists2/{item.name}"]
        done = self.doctor(check=False)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("cannot be read and hash-checked", done.stdout)

    def test_a_list_that_does_not_download_is_not_called_damaged(self):
        """W491: every failure to read a list was "damaged: run repair"."""
        item = repolog.read_head(self.client, self.rid, REPO).state.retired[0]
        self.stub.faults["raw_404_on"] = item.name
        done = self.doctor(check=False)
        self.assertNotEqual(done.returncode, 0, "not checked is not healthy")
        self.assertIn("could not be checked", done.stdout)
        self.assertIn("it is not known whether they are damaged", done.stdout)
        self.assertNotIn("stops snapshots: run 'git-remote-seafile repair", done.stdout)
        self.assertIn("move that file to another folder in the web interface (do not delete it), then run 'git-remote-seafile repair", done.stdout, "a file that never arrives needs a way out")
        self.assertNotIn("all readable", done.stdout)

    def test_a_list_of_a_later_version_does_not_say_to_run_doctor_again(self):
        with patch.object(lists2, "read_body", side_effect=repolog.NewerFormat("upgrade git-remote-seafile to use this repository")):
            said = " ".join(text for _level, text in doctor2.check(self.client, self.rid, REPO) or ())
        self.assertIn("upgrade git-remote-seafile", said)
        self.assertNotIn("again", said)

    def test_a_missing_marker_is_not_a_conflict_copy_report(self):
        self.assertIn(f"{REPO}/refs/heads/{fence2.MARKER_NAME}", self.files)

    def test_broken_ref_control_chars_are_escaped_and_damaged_retired_since_fails(self):
        from dataclasses import replace
        head = repolog.read_head(self.client, self.rid, REPO)
        retired_seq = head.state.retired[0].since
        self.files[repolog.entry_path(REPO, retired_seq)] = b"{corrupt"
        bad_state = repolog.replace_state(head.state, broken=("refs/heads/bad\x1b[31m",))
        fake_head = replace(head, state=bad_state)
        with patch.object(repolog, "head_or_signs", return_value=(fake_head, None, [])), \
                patch.object(repolog, "settled", return_value=(fake_head, set())):
            findings = doctor2.check(self.client, self.rid, REPO) or []
        text = "\n".join(msg for _lvl, msg in findings)
        self.assertNotIn("\x1b", text)
        self.assertIn("\\x1b", text)
        self.assertTrue(any(lvl == "FAIL" and f"log entry {retired_seq}" in msg for lvl, msg in findings), findings)

    def test_doctor_env_header_timeout_and_leftovers_control_chars(self):
        import contextlib
        import io
        import subprocess
        from git_remote_seafile import cli
        from git_remote_seafile.report import CommandReport

        out = io.StringIO()
        report = CommandReport()
        with contextlib.redirect_stdout(out), \
                patch.object(cli.subprocess, "run", side_effect=subprocess.TimeoutExpired(["git", "--version"], 5)):
            cli._doctor_env_header(report)
        self.assertIn("Git unknown", out.getvalue())

        with patch.object(doctor2, "leftover_folders", return_value={f"{REPO}/bad\x1b[31m": True}), \
                patch.object(doctor2, "files_left_in", return_value={}):
            findings = doctor2._leftovers(self.client, self.rid, REPO)
        joined = "\n".join(msg for _lvl, msg in findings)
        self.assertNotIn("\x1b", joined)
        self.assertIn("\\x1b", joined)


if __name__ == "__main__":
    unittest.main()
