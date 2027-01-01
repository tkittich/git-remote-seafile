"""A clone's high-water mark belongs to every helper process using that Git directory."""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from e2e_harness import commit_file, init_repo, run_git, run_helper  # noqa: E402
from test_gc2 import DAY, REPO, URL, Gc2Case  # noqa: E402
from git_remote_seafile import gc2, lists2, remote2, repolog  # noqa: E402


# Stop inside the local read-modify-write operation. A second writer should wait
# for the first writer to publish, even if it is updating a different key.
_PAUSE = """
from pathlib import Path
import sys
from git_remote_seafile import remote2, repolog
read = remote2._read_seen
def paused(path):
    data = read(path)
    print("ready", flush=True)
    if not sys.stdin.readline():
        sys.exit(0)
    return data
remote2._read_seen = paused
remote2.remember_seen(Path(sys.argv[1]), "id", "/one", repolog.Head(1, "a"*64, repolog.State(), 1))
"""


class ConcurrentMemory(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.head = repolog.Head(2, "b" * 64, repolog.State(), 2)

    def paused(self):
        proc = subprocess.Popen([sys.executable, "-c", _PAUSE, str(self.folder)], cwd=Path(__file__).resolve().parents[1],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.addCleanup(proc.stdout.close)
        self.addCleanup(proc.stdin.close)
        self.addCleanup(proc.wait, timeout=10)
        self.addCleanup(proc.kill)
        self.assertEqual(proc.stdout.readline().strip(), "ready")
        return proc

    def overlap(self, key):
        proc = self.paused()

        def release():
            proc.stdin.write("go\n")
            proc.stdin.flush()

        timer = threading.Timer(0.5, release)
        timer.start()
        try:
            remote2.remember_seen(self.folder, "id", key, self.head)
        finally:
            timer.join()
        self.assertEqual(proc.wait(timeout=10), 0)
        self.assertEqual(remote2.load_seen(self.folder, "id", key), (2, self.head.digest))

    def test_an_older_process_cannot_regress_the_seen_head(self):
        self.overlap("/one/")

    def test_other_keys_survive_concurrent_writers(self):
        self.overlap("/two")
        self.assertEqual(remote2.load_seen(self.folder, "id", "/one"), (1, "a" * 64))

    def test_an_older_listing_cannot_escape_after_a_newer_push(self):
        import io
        helper = SimpleNamespace(repo_id="id", repo_path="/one")
        remote2.remember_seen(self.folder, "id", "/one", self.head)
        for seq, digest in ((1, "a" * 64), (2, "c" * 64)):
            with self.subTest(seq=seq), patch.object(remote2, "_clone_dir", return_value=self.folder), \
                    patch.object(sys, "stdout", io.StringIO()) as sent:
                with self.assertRaises(repolog.LogRolledBack):
                    remote2.list_refs(helper, replace(self.head, seq=seq, top=seq, digest=digest))
                self.assertEqual(sent.getvalue(), "")
                self.assertEqual(remote2.load_seen(self.folder, "id", "/one"), (2, self.head.digest))

    def test_a_busy_lock_refuses_without_changing_memory(self):
        from git_remote_seafile.blob import cache
        args = self.folder, "id", "/one"
        remote2.remember_seen(*args, self.head)
        old = remote2.load_seen(*args)
        with patch.object(cache, "_try_lock", side_effect=PermissionError("busy")), patch.object(remote2.time, "monotonic", side_effect=[0, 100]):
            with self.assertRaisesRegex(repolog.LogError, "could not lock"):
                remote2.remember_seen(*args, replace(self.head, seq=3))
        self.assertEqual(remote2.load_seen(*args), old)

    def test_killed_writer_does_not_leave_a_lease(self):
        proc = self.paused()
        proc.kill()
        proc.wait(timeout=10)
        remote2.remember_seen(self.folder, "id", "/one", self.head)
        self.assertEqual(remote2.load_seen(self.folder, "id", "/one"), (2, self.head.digest))

    def test_a_same_number_replacement_cannot_be_remembered_implicitly(self):
        args = self.folder, "id", "/one"
        remote2.remember_seen(*args, self.head)
        with self.assertRaisesRegex(repolog.LogRolledBack, "different"):
            remote2.remember_seen(*args, replace(self.head, digest="c" * 64))
        self.assertEqual(remote2.load_seen(*args), (2, self.head.digest))

    def test_a_malformed_value_cannot_be_assumed_absent(self):
        path = self.folder / remote2._SEEN_FILE
        for value in (None, [True, "b" * 64], [1, "short"], [1, "z" * 64], [-1, "b" * 64]):
            with self.subTest(value=value):
                before = json.dumps({"id:/one": value}).encode("ascii")
                path.write_bytes(before)
                with self.assertRaises(repolog.LogError):
                    remote2.remember_seen(self.folder, "id", "/one", self.head)
                self.assertEqual(path.read_bytes(), before)

    def test_never_discard_a_later_observation_while_accepting_no_log(self):
        args = self.folder, "id", "/one"
        remote2.remember_seen(*args, self.head)
        newer = replace(self.head, seq=3, top=3, digest="c" * 64)

        def concurrent(*unused):
            remote2.remember_seen(*args, newer)
            return None

        helper = SimpleNamespace(client=None, repo_id="id", repo_path="/one")
        with patch.object(remote2, "_clone_dir", return_value=self.folder), patch.object(repolog, "read_head", concurrent):
            with self.assertRaisesRegex(repolog.LogError, "changed"):
                remote2.accept_rollback(helper)
        self.assertEqual(remote2.load_seen(*args), (3, newer.digest))

    def test_acceptance_cannot_clear_the_previous_value_on_an_interrupted_write(self):
        args = self.folder, "id", "/one"
        remote2.remember_seen(*args, self.head)
        old = replace(self.head, seq=1, top=1, digest="a" * 64)
        helper = SimpleNamespace(client=None, repo_id="id", repo_path="/one")
        real = remote2.os.replace

        def interrupt(src, dst):
            if "id:/one" in json.loads(Path(src).read_text()):
                raise OSError("interrupted")
            return real(src, dst)

        with patch.object(remote2, "_clone_dir", return_value=self.folder), patch.object(repolog, "read_head", return_value=old), \
                patch.object(remote2.os, "replace", interrupt), self.assertRaises((OSError, repolog.LogError)):
            remote2.accept_rollback(helper)
        self.assertEqual(remote2.load_seen(*args), (2, self.head.digest))


class SharedRepositoryMemory(unittest.TestCase):
    """A2 (review 23): a group-shared repository shares ``seafile-log-seen.json`` and never advises deleting it on ``PermissionError``."""

    def test_shared_group_permissions_and_unreadable_advice(self):
        if os.name == "nt":
            self.skipTest("POSIX group permissions")
        with tempfile.TemporaryDirectory() as tmp:
            git_dir = Path(tmp) / "shared.git"
            git_dir.mkdir()
            os.chmod(git_dir, 0o2775)
            head = repolog.Head(2, "b" * 64, repolog.State(), 2)
            remote2.remember_seen(git_dir, "id", "/one", head)
            seen = git_dir / remote2._SEEN_FILE
            lock = git_dir / (remote2._SEEN_FILE + ".lock")
            self.assertEqual(stat.S_IMODE(seen.stat().st_mode) & 0o060, 0o060)
            self.assertEqual(stat.S_IMODE(lock.stat().st_mode) & 0o060, 0o060)
            os.chmod(seen, 0o000)
            try:
                with self.assertRaises(repolog.LogError) as caught:
                    remote2.load_seen(git_dir, "id", "/one")
            finally:
                os.chmod(seen, 0o600)
            said = str(caught.exception)
            self.assertIn("permissions", said)
            self.assertNotIn("Delete the file", said)

    def test_unwritable_git_dir_raises_log_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            git_dir = Path(tmp) / "ro.git"
            git_dir.mkdir()
            head = repolog.Head(2, "b" * 64, repolog.State(), 2)
            with patch.object(Path, "open", side_effect=PermissionError(13, "Permission denied")):
                with self.assertRaises(repolog.LogError) as caught:
                    remote2.remember_seen(git_dir, "id", "/one", head)
            self.assertIn("check write permissions", str(caught.exception))


class LinkedWorktreeRecords(unittest.TestCase):
    """W306, W318: only release candidates wrote a record per worktree; the refusal must say what to do with one."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.old = self.folder / "worktrees" / "linked" / "seafile-log-seen.json"
        self.old.parent.mkdir(parents=True)
        self.old.write_text(json.dumps({"id:/one": [5, "a" * 64]}), encoding="utf-8")

    def test_the_refusal_names_the_file_and_renaming_it_clears_it(self):
        with self.assertRaises(repolog.LogError) as caught:
            remote2.load_seen(self.folder, "id", "/one")
        said = str(caught.exception)
        for part in (str(self.old), "entry 5", "rename that file", "ls-remote", "fetch --no-prune"):
            self.assertIn(part, said)
        self.old.rename(self.old.with_name("seafile-log-seen.kept"))
        self.assertIsNone(remote2.load_seen(self.folder, "id", "/one"))

    def test_a_plain_file_among_the_worktrees_is_not_a_record(self):
        """Finder leaves ``.DS_Store``; on Linux and macOS reading below it is not "file not found"."""
        self.old.unlink()
        (self.folder / "worktrees" / ".DS_Store").write_bytes(b"x")
        self.assertIsNone(remote2.load_seen(self.folder, "id", "/one"))


class FetchInALinkedWorktree(Gc2Case):
    def test_the_pack_goes_where_git_reads_it(self):
        clone = init_repo(self.work / f"wt-{self.tag}", self.env)
        commit_file(clone, "own", "x\n", "own", self.env)
        run_git(["remote", "add", "origin", URL], clone, self.env)
        linked = self.work / f"linked-{self.tag}"
        run_git(["worktree", "add", str(linked), "--detach"], clone, self.env)
        done = run_git(["fetch", "origin"], linked, self.env, check=False)
        self.assertEqual(done.returncode, 0, done.stderr)
        run_git(["cat-file", "-e", "refs/remotes/origin/main^{commit}"], clone, self.env)


class Acceptance(Gc2Case):

    def start(self):
        args = self.client, self.rid, REPO
        folder = self.src / ".git"
        helper = SimpleNamespace(client=self.client, repo_id=self.rid, repo_path=REPO)
        head = self.head()
        remote2.remember_seen(folder, self.rid, REPO, replace(head, seq=head.seq + 10, digest="f" * 64))
        return args, folder, helper

    def test_every_eligible_kind_waits_a_month_and_damage_is_held(self):
        args = self.client, self.rid, REPO
        gc2.merge_small(*args, gc2.Report(), threshold=1, freeze_bytes=10**12)
        new = [repolog.Retired(*lists2.write_list(*args, kind, 2, []), kind, 2) for kind in ("deleting", "damaged")]
        repolog.commit(*args, lambda s: replace(s, retired=s.retired + tuple(new)), started_from=None)
        args, folder, helper = self.start()
        before = self.head()
        self.assertEqual({r.kind for r in before.state.retired}, set(repolog.RETIRED_KINDS))
        with patch.object(remote2, "_clone_dir", return_value=folder):
            text = remote2.accept_rollback(helper)
        self.assertIn("starts again", text)
        now = self.head()
        instant = self.entry_time(now.seq)
        for days in (1, 2, 29):
            report = gc2.Report()
            gc2.forget(*args, report, now=instant + days * DAY)
            self.assertEqual((report.forgotten, report.deleted), (0, 0))
        self.assertEqual([r.kind for r in now.state.retired], ["removed", "removed", "removed", "damaged"])
        report = gc2.Report()
        gc2.forget(*args, report, now=instant + 31 * DAY)
        self.assertEqual(report.forgotten, 3)
        self.assertEqual(self.head().state.retired, (before.state.retired[-1],))
        self.assertEqual(remote2.load_seen(folder, self.rid, REPO), (now.seq, now.digest))

    def test_a_failed_restart_does_not_accept_the_rollback(self):
        args, folder, helper = self.start()
        seen = remote2.load_seen(folder, self.rid, REPO)
        self.stub.faults["fail_write_n"] = self.stub.write_calls + 1
        with patch.object(remote2, "_clone_dir", return_value=folder), self.assertRaisesRegex(repolog.LogError, "could not be restarted"):
            remote2.accept_rollback(helper)
        self.assertEqual(remote2.load_seen(folder, self.rid, REPO), seen)

    def test_gc_and_set_head_refuse_a_log_that_was_put_back(self):
        """W348: they wrote on a restored log this clone had seen further, and gc deleted by its old dates."""
        self.start()
        before = dict(self.files)
        for command in (["gc", URL], ["set-head", URL, "main"], ["repair", URL]):
            done = run_helper(command, self.src, self.env, check=False)
            self.assertNotEqual(done.returncode, 0, (command, done.stdout, done.stderr))
            self.assertIn("--accept-rollback", done.stdout + done.stderr, command)
        self.assertEqual(self.files, before)

    def test_cannot_restart_a_newer_entry(self):
        args, folder, helper = self.start()
        seen = remote2.load_seen(folder, self.rid, REPO)
        commit = repolog.commit

        def newer(*a, **kw):
            commit(*args, lambda s: s, started_from=None)
            return commit(*a, **kw)

        with patch.object(repolog, "commit", newer), patch.object(remote2, "_clone_dir", return_value=folder):
            with self.assertRaisesRegex(repolog.LogError, "changed"):
                remote2.accept_rollback(helper)
        self.assertEqual(self.head().seq, 1)
        self.assertEqual(remote2.load_seen(folder, self.rid, REPO), seen)

    def test_an_ambiguous_tail_cannot_be_accepted(self):
        args, folder, helper = self.start()
        seen = remote2.load_seen(folder, self.rid, REPO)
        # With no retired lists there is no restart to refuse on the acceptance path's behalf.
        self.files[repolog.entry_path(REPO, 0)] = repolog.encode(0, "", repolog.State(), "a" * 32)
        self.files[repolog.entry_path(REPO, 1)] = b"torn"
        with patch.object(remote2, "_clone_dir", return_value=folder), self.assertRaisesRegex(repolog.LogDamaged, "unreadable final log"):
            remote2.accept_rollback(helper)
        self.assertEqual(self.head().seq, 0)
        self.assertEqual(remote2.load_seen(folder, self.rid, REPO), seen)

    def test_a_concurrent_local_update_during_restart_is_not_erased(self):
        args, folder, helper = self.start()
        commit = repolog.commit

        def overlap(*a, **kw):
            won = commit(*a, **kw)
            remote2.remember_seen(folder, self.rid, REPO, replace(won, seq=20, digest="e" * 64))
            return won

        with patch.object(repolog, "commit", overlap), patch.object(remote2, "_clone_dir", return_value=folder):
            with self.assertRaisesRegex(repolog.PartlyDone, "changed"):
                remote2.accept_rollback(helper)
        self.assertEqual(remote2.load_seen(folder, self.rid, REPO), (20, "e" * 64))

    def test_a_new_local_update_before_the_restart_stops_the_server_write(self):
        args, folder, helper = self.start()
        head = self.head()
        read = repolog.read_head

        def overlap(*a, **kw):
            result = read(*a, **kw)
            remote2.remember_seen(folder, self.rid, REPO, replace(head, seq=20, digest="e" * 64))
            return result

        with patch.object(repolog, "read_head", overlap), patch.object(remote2, "_clone_dir", return_value=folder):
            with self.assertRaisesRegex(repolog.LogError, "changed"):
                remote2.accept_rollback(helper)
        self.assertEqual(self.head(), head)
