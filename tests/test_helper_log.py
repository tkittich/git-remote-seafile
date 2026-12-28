"""Real git reading a repository in format 2 (the log) through the real helper: clone, ls-remote, fetch.

The repository is built here, by hand, the way a writer of format 2 will build it: packs under ``objects/pack2``,
and a log entry that lists them and holds the refs.
"""

from __future__ import annotations

import hashlib
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from e2e_harness import (  # noqa: E402
    SeafileStub,
    commit_file,
    init_repo,
    make_helper_env,
    run_git,
    run_helper,
)

from git_remote_seafile import repolog  # noqa: E402
from git_remote_seafile.client import SeafileClient  # noqa: E402

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
REPO = "/fmt2"


class Format2Case(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.stub = SeafileStub().start()
        cls._tmp = tempfile.TemporaryDirectory(prefix="grs-fmt2-")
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
        self.src = init_repo(self.work / f"src-{self.id().rsplit('.', 1)[-1]}", self.env)
        self.packs: list[repolog.Pack] = []
        self.sent: set[str] = set()

    def url(self) -> str:
        return f"seafile://testlib{REPO}"

    def make_pack(self, revs: list[str]) -> repolog.Pack:
        """Pack what ``revs`` (git rev-list arguments) names, upload it with its index, and return how the log lists it."""
        listing = run_git(["rev-list", "--objects", *revs], self.src, self.env).stdout
        out = self.work / f"pack-{len(self.packs)}-{self.id().rsplit('.', 1)[-1]}"
        out.mkdir()
        done = subprocess.run(["git", "pack-objects", str(out / "p")], cwd=self.src, env=self.env, input=listing,
                              capture_output=True, text=True, check=True)
        pack_sha = done.stdout.strip()
        name = f"pack-{pack_sha}-0-{len(self.packs):04x}"
        data = (out / f"p-{pack_sha}.pack").read_bytes()
        folder = f"{REPO}/objects/pack2"
        self.client.upload_file(self.rid, folder, f"{name}.idx", (out / f"p-{pack_sha}.idx").read_bytes(), replace=False)
        self.client.upload_file(self.rid, folder, f"{name}.pack", data, replace=False)
        pack = repolog.Pack(f"{name}.pack", len(data), hashlib.sha256(data).hexdigest())
        self.packs.append(pack)
        return pack

    def publish(self, *, new_packs=(), refs=None, head="refs/heads/main", drop=()) -> repolog.Head:
        """Write the next log entry: the refs of the source repository now, and the packs so far."""
        if refs is None:
            lines = run_git(["for-each-ref", "--format=%(objectname) %(refname)"], self.src, self.env).stdout.split("\n")
            refs = {ref: sha for sha, ref in (ln.split(" ", 1) for ln in lines if ln)}
        packs = tuple(p for p in (*self.packs,) if p.name not in drop)

        def change(state):
            return repolog.State(refs=refs, head=head, object_format="sha1", packs=packs)

        return repolog.commit(self.client, self.rid, REPO, change, started_from=None)

    def first_repository(self) -> None:
        commit_file(self.src, "README.txt", "hello from the log\n", "first", self.env)
        self.make_pack(["--all"])
        self.publish()

    def clone(self, name: str, check: bool = True) -> pathlib.Path:
        dst = self.work / f"{name}-{self.id().rsplit('.', 1)[-1]}"
        done = run_git(["clone", self.url(), str(dst)], self.work, self.env, check=check)
        self.cloned = done
        return dst


class ReadTests(Format2Case):
    def test_a_clone_of_a_repository_in_format_2_has_its_files_and_history(self):
        self.first_repository()
        dst = self.clone("c")
        self.assertEqual((dst / "README.txt").read_text(encoding="utf-8").replace("\r\n", "\n"), "hello from the log\n")
        self.assertIn("first", run_git(["log", "--oneline"], dst, self.env).stdout)

    def test_ls_remote_lists_the_refs_and_head_the_log_holds(self):
        self.first_repository()
        main = run_git(["rev-parse", "main"], self.src, self.env).stdout.strip()
        out = run_git(["ls-remote", self.url()], self.work, self.env).stdout
        self.assertIn(f"{main}\trefs/heads/main", out)
        self.assertIn(f"{main}\tHEAD", out)

    def test_a_repository_whose_log_holds_no_ref_clones_as_an_empty_one(self):
        repolog.commit(self.client, self.rid, REPO, lambda state: repolog.State(), started_from=None)
        dst = self.clone("empty")          # git's own "empty repository" warning is in the user's language: not asserted (the CI Turkish leg)
        self.assertEqual(run_git(["for-each-ref"], dst, self.env).stdout, "")

    def test_a_later_entry_is_fetched_and_only_the_new_pack_is_downloaded(self):
        self.first_repository()
        dst = self.clone("inc")
        commit_file(self.src, "b.txt", "two\n", "second", self.env)
        old = run_git(["rev-parse", "HEAD~1"], self.src, self.env).stdout.strip()
        self.make_pack([f"^{old}", "HEAD"])
        self.publish()
        done = run_git(["fetch", "origin"], dst, self.env)
        self.assertEqual(done.stderr.count("downloading the packfile pack-"), 1, done.stderr)
        run_git(["merge", "--ff-only", "origin/main"], dst, self.env)
        self.assertTrue((dst / "b.txt").is_file())

    def test_a_branch_the_log_no_longer_holds_is_pruned_by_the_fetch_that_asks_for_it(self):
        self.first_repository()
        run_git(["branch", "side"], self.src, self.env)
        self.publish()
        dst = self.clone("prune")
        self.assertIn("origin/side", run_git(["branch", "-r"], dst, self.env).stdout)
        run_git(["branch", "-D", "side"], self.src, self.env)
        self.publish()
        run_git(["fetch", "--prune", "origin"], dst, self.env)
        self.assertNotIn("origin/side", run_git(["branch", "-r"], dst, self.env).stdout)


class AnAddressWithNoRepository(Format2Case):
    """Walk-through of 2026-12-25, finding 7: a mistyped address cloned as an empty repository without a word.  It cannot be told from a new one, so what is there is said."""

    def reads(self, url: str, words: str) -> None:
        into = self.work / f"into-{self.id().rsplit('.', 1)[-1]}-{len(list(self.work.iterdir()))}"
        plain = init_repo(self.work / f"{into.name}-fetch", self.env)
        for args, cwd in ((["clone", url, str(into)], self.work), (["ls-remote", url], self.work), (["fetch", url], plain)):
            done = run_git(args, cwd, self.env, check=False)
            self.assertEqual(done.returncode, 128 if args[0] == "fetch" else 0, "git's own answers for an empty repository, which a new one is")
            self.assertIn(f"Note: {words}", done.stderr, args)
            self.assertIn("Either nothing has been pushed to this address yet (the first push makes the repository), or the address is mistyped", done.stderr)
            self.assertEqual(done.stdout, "")

    def test_no_folder_an_empty_one_and_one_with_other_files_are_told_apart(self):
        self.stub.explicit_dirs = True          # as a real server: an empty folder is there
        self.reads("seafile://testlib/typo", "there is no folder '/typo' in library 'testlib'")
        self.client.mkdir_p(self.rid, "/empty")
        self.reads("seafile://testlib/empty", "the folder '/empty' in library 'testlib' is empty")
        for name in ("a.txt", "b.txt", "c.txt", "d.txt"):
            self.client.upload_file(self.rid, "/docs", name, b"x", replace=False)
        self.reads("seafile://testlib/docs", "there is no git repository in the folder '/docs' in library 'testlib', which holds a.txt, b.txt, c.txt and 1 more")

    def test_a_folder_that_is_not_found_once_is_not_said_to_be_missing(self):
        """W632: "there is no folder" and "restore it from the trash", of a folder that is there."""
        from unittest.mock import MagicMock, patch
        from git_remote_seafile.helper import RemoteHelper
        self.client.upload_file(self.rid, "/docs2", "a.txt", b"x", replace=False)
        helper = MagicMock(client=self.client, repo_id=self.rid, repo_path="/docs2", library_name="testlib", path_defaulted=False)
        real, left = SeafileClient.list_dir_checked, [1]

        def answer(client, repo_id, path, *a, **k):
            if path == "/docs2" and left[0]:
                left[0] -= 1
                return None
            return real(client, repo_id, path, *a, **k)

        with patch.object(SeafileClient, "list_dir_checked", answer):
            self.assertIn("which holds a.txt", RemoteHelper._what_is_there(helper))

    def test_the_branch_a_clone_checks_out_is_not_lost_with_one_not_found(self):
        import contextlib
        import io
        from unittest.mock import patch
        from _helpers import make_helper
        self.client.upload_file(self.rid, "/old/refs/heads", "main", b"a" * 40, replace=False)
        self.client.upload_file(self.rid, "/old", "HEAD", b"ref: refs/heads/main", replace=False)
        helper = make_helper(client=self.client, repo_id=self.rid, repo_path="/old", library_name="testlib")
        out = io.StringIO()
        with patch.object(SeafileClient, "dir_exists", return_value=False), contextlib.redirect_stdout(out):
            helper._list_old_layout(True)
        self.assertIn("@refs/heads/main HEAD", out.getvalue())

    def test_an_address_that_names_only_the_library_says_which_folder_is_meant(self):
        done = run_git(["ls-remote", "seafile://testlib"], self.work, self.env)
        self.assertIn("there is no folder '/git-repo' in library 'testlib' (the default: seafile://testlib names no folder)", done.stderr)

    def test_a_new_repository_is_cloned_and_pushed_and_then_nothing_is_said(self):
        dst = self.clone("new")
        self.assertIn("mistyped", self.cloned.stderr)
        commit_file(dst, "a.txt", "one\n", "first", self.env)
        pushed = run_git(["push", "origin", "HEAD:refs/heads/main"], dst, self.env)
        self.assertNotIn("mistyped", pushed.stderr)
        again = run_git(["ls-remote", "origin"], dst, self.env)
        self.assertIn("refs/heads/main", again.stdout)
        self.assertNotIn("mistyped", again.stderr)


class RefusalTests(Format2Case):
    def test_a_pack_that_is_not_the_one_the_log_recorded_is_not_installed(self):
        self.first_repository()
        pack_path = f"{REPO}/objects/pack2/{self.packs[0].name}"
        self.files[pack_path] = b"x" * len(self.files[pack_path])          # the same length, other bytes
        done = self.clone("bad", check=False)
        self.assertNotEqual(self.cloned.returncode, 0)
        self.assertIn("does not match the hash", self.cloned.stderr)
        self.assertFalse((done / "README.txt").exists())

    def test_a_pack_the_log_lists_and_the_server_lacks_fails_loudly(self):
        self.first_repository()
        del self.files[f"{REPO}/objects/pack2/{self.packs[0].name}"]
        self.clone("gone", check=False)
        self.assertNotEqual(self.cloned.returncode, 0)
        self.assertIn("was gone when downloaded", self.cloned.stderr + self.cloned.stdout)

    def test_a_missing_log_entry_stops_the_clone_and_names_it(self):
        self.first_repository()
        commit_file(self.src, "b.txt", "two\n", "second", self.env)
        self.publish()
        commit_file(self.src, "c.txt", "three\n", "third", self.env)
        self.publish()
        del self.files[repolog.entry_path(REPO, 1)]
        self.clone("gap", check=False)
        self.assertNotEqual(self.cloned.returncode, 0)
        self.assertIn("log entry 1 is missing", self.cloned.stderr)

    def test_a_log_put_back_to_an_earlier_state_is_refused_by_a_clone_that_saw_the_later_one(self):
        self.first_repository()
        dst = self.clone("rb")
        commit_file(self.src, "b.txt", "two\n", "second", self.env)
        self.make_pack(["--all"])
        self.publish()
        run_git(["fetch", "origin"], dst, self.env)
        del self.files[repolog.entry_path(REPO, 1)]
        done = run_git(["fetch", "origin"], dst, self.env, check=False)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("put back to an earlier state", done.stderr)

    def test_accepting_the_rollback_lets_the_clone_go_on_and_says_what_it_accepted(self):
        self.first_repository()
        dst = self.clone("acc")
        commit_file(self.src, "b.txt", "two\n", "second", self.env)
        self.make_pack(["--all"])
        self.publish()
        run_git(["fetch", "origin"], dst, self.env)
        del self.files[repolog.entry_path(REPO, 1)]
        self.assertNotEqual(run_git(["fetch", "origin"], dst, self.env, check=False).returncode, 0)
        done = run_helper(["doctor", self.url(), "--accept-rollback"], dst, self.env)
        self.assertIn("had seen entry 1", done.stdout)
        self.assertIn("accepts that", done.stdout)
        run_git(["fetch", "origin"], dst, self.env)

    def test_accepting_a_rollback_starts_the_month_of_every_retired_list_again(self):
        """Design 3.6.8 (second review round A5): a restore keeps file times, so a restored list could look old at once."""
        from dataclasses import replace
        self.first_repository()
        dst = self.clone("month")
        client = SeafileClient(server_url=self.stub.base_url, token="e2e-token")
        rid = client.get_repo_id("testlib")
        old = repolog.Retired("removed-0-deadbeef", "0" * 64, "removed", 0)
        going = repolog.Retired("replaced-1-cafebabe", "1" * 64, "deleting", 0)          # a delete that was in flight when the library was restored
        for item in (old, going):          # an entry names only lists the server holds
            client.upload_file(rid, f"{REPO}/lists2", item.name, b"x", replace=False)
        repolog.commit(client, rid, REPO, lambda state: replace(state, retired=state.retired + (old, going)), started_from=None)
        run_git(["fetch", "origin"], dst, self.env)
        done = run_helper(["doctor", self.url(), "--accept-rollback"], dst, self.env)
        head = repolog.read_head(client, rid, REPO)
        self.assertIn("starts again", done.stdout)
        self.assertEqual([r.since for r in head.state.retired], [head.seq, head.seq])
        self.assertEqual([r.kind for r in head.state.retired], ["removed", "removed"], "a list that was being deleted waits its month again")

    def test_a_month_that_could_not_be_restarted_fails_the_command(self):
        """Scan V12: it was a warning with exit 0, and a later ``gc`` deletes what the restored library needs."""
        from dataclasses import replace
        self.first_repository()
        dst = self.clone("partly")
        client = SeafileClient(server_url=self.stub.base_url, token="e2e-token")
        rid = client.get_repo_id("testlib")
        client.upload_file(rid, f"{REPO}/lists2", "removed-0-deadbeef", b"x", replace=False)
        repolog.commit(client, rid, REPO, lambda state: replace(state, retired=state.retired + (repolog.Retired("removed-0-deadbeef", "0" * 64, "removed", 0),)), started_from=None)
        run_git(["fetch", "origin"], dst, self.env)
        self.stub.faults["fail_write_n"] = self.stub.write_calls + 1
        done = run_helper(["doctor", self.url(), "--accept-rollback"], dst, self.env, check=False)
        self.assertNotEqual(done.returncode, 0, done.stdout)
        self.assertIn("month of the retired lists could not be restarted", done.stderr)

    def test_a_repository_git_will_not_read_does_not_switch_the_rollback_check_off(self):
        from unittest.mock import patch

        from git_remote_seafile import remote2
        from git_remote_seafile.git_util import GitError

        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.src)
        with patch.object(remote2, "get_git_dir", side_effect=GitError("dubious ownership")):
            with patch.dict(os.environ, {"GIT_DIR": str(self.src / ".git")}), self.assertRaisesRegex(repolog.LogError, "whether the log went back cannot be checked"):
                remote2._clone_dir()

    def test_a_folder_git_will_not_trust_does_not_stop_a_command_that_is_not_about_it(self):
        """Review of 2026-12-15: ``git ls-remote <url>`` typed inside another account's checkout failed."""
        import io
        from contextlib import redirect_stderr
        from unittest.mock import patch

        from git_remote_seafile import remote2
        from git_remote_seafile.git_util import GitError

        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.src)
        said = io.StringIO()
        without = {k: v for k, v in os.environ.items() if k != "GIT_DIR"}
        with patch.object(remote2, "get_git_dir", side_effect=GitError("dubious ownership")), patch.dict(os.environ, without, clear=True), redirect_stderr(said):
            self.assertIsNone(remote2._clone_dir())
        self.assertIn("git will not read the repository in this folder", said.getvalue())

    def test_accepting_in_a_clone_that_has_seen_nothing_fails_and_says_where_to_run_it(self):
        self.first_repository()
        dst = self.clone("none")
        (dst / ".git" / "seafile-log-seen.json").unlink()
        done = run_helper(["doctor", self.url(), "--accept-rollback"], dst, self.env, check=False)
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertIn("nothing was accepted", done.stderr)
        self.assertIn("in the folder its refusal names", done.stderr)

    def test_the_refusal_names_the_folder_where_accepting_works(self):
        """Walk-through of 2026-12-25, finding 6: "in this clone" was read as the folder typed in; for a snapshot the clone is the vault, a bare repository somewhere else."""
        self.first_repository()
        vault = self.work / f"vault-{self.id().rsplit('.', 1)[-1]}"
        run_git(["clone", "--mirror", self.url(), str(vault)], self.work, self.env)
        commit_file(self.src, "b.txt", "two\n", "second", self.env)
        self.make_pack(["--all"])
        self.publish()
        run_git(["fetch", "origin"], vault, self.env)
        del self.files[repolog.entry_path(REPO, 1)]
        refused = run_git(["--git-dir", str(vault), "fetch", "origin"], self.src, self.env, check=False)          # typed in another repository, as the snapshot tool does
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn(f"in this clone's folder, {vault.resolve()}", refused.stderr)
        elsewhere = run_helper(["doctor", self.url(), "--accept-rollback"], self.src, self.env, check=False)
        self.assertEqual(elsewhere.returncode, 1)
        self.assertIn("so it is not the one that refused it", elsewhere.stderr)
        self.assertIn(str(self.src.resolve()), elsewhere.stderr)
        run_helper(["doctor", self.url(), "--accept-rollback"], vault, self.env)
        run_git(["fetch", "origin"], vault, self.env)

    def test_a_damaged_last_entry_this_clone_had_seen_is_damage_not_a_rollback(self):
        """Walk-through of 2026-12-25, finding 9: it said "put back to an earlier state" and advised --accept-rollback, which then refused."""
        self.first_repository()
        dst = self.clone("tail")
        commit_file(self.src, "b.txt", "two\n", "second", self.env)
        self.make_pack(["--all"])
        self.publish()
        run_git(["fetch", "origin"], dst, self.env)
        whole = self.files[repolog.entry_path(REPO, 1)]
        self.files[repolog.entry_path(REPO, 1)] = whole[:-1]
        for command in (["fetch", "origin"], ["push", "origin", "HEAD:refs/heads/new"]):
            done = run_git(command, dst, self.env, check=False)
            self.assertNotEqual(done.returncode, 0, command)
            self.assertIn("unreadable final log entry 1", done.stderr)
            self.assertIn("open the history of the file log/0/0000000001", done.stderr)
            self.assertIn("has seen entry 1, which is not readable now", done.stderr)
            self.assertNotIn("--accept-rollback", done.stderr)
            self.assertNotIn("serving an older state", done.stderr)
        self.files[repolog.entry_path(REPO, 1)] = whole
        run_git(["fetch", "origin"], dst, self.env)

    def test_a_clone_made_by_another_machine_does_not_stop_this_one(self):
        self.first_repository()
        first = self.clone("m1")
        second = self.clone("m2")
        run_git(["fetch", "origin"], first, self.env)
        run_git(["fetch", "origin"], second, self.env)

    def test_an_entry_in_a_newer_format_says_to_upgrade_and_changes_nothing(self):
        self.first_repository()
        data = self.files[repolog.entry_path(REPO, 0)].replace(b'"format":2', b'"format":3', 1)
        self.files[repolog.entry_path(REPO, 0)] = data          # the checksum no longer holds, so rewrite it too
        body = data.split(b"\n")[0]
        self.files[repolog.entry_path(REPO, 0)] = body + b"\n" + hashlib.sha256(body).hexdigest().encode() + b"\n"
        self.clone("new", check=False)
        self.assertNotEqual(self.cloned.returncode, 0)
        self.assertIn("upgrade git-remote-seafile", self.cloned.stderr)


if __name__ == "__main__":
    unittest.main()
