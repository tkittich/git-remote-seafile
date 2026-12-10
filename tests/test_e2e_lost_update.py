"""A branch written by someone else while a push is on its way is not overwritten.

The push lock cannot promise that: a machine that sleeps in the middle of a push wakes after its
lease was taken over, and its write is still to be sent (reproduced on Seafile Pro 13.0.29, where
the other push had reported success and was gone).  The ref update is therefore conditional on the
server (``update-api?head=``), which does not depend on the lock.
"""

from __future__ import annotations

import pathlib
import re
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from e2e_harness import REPO_ID, commit_file, init_repo, run_git  # noqa: E402
from test_e2e import E2ETestCase  # noqa: E402

from git_remote_seafile.client import RefusedWrite, SeafileAPIError, SeafileClient  # noqa: E402
from git_remote_seafile.config import RemoteConfig  # noqa: E402
from git_remote_seafile.helper import RemoteHelper  # noqa: E402


class TestAWriteMadeAfterTheCheckWins(E2ETestCase):
    def _repo(self, name: str) -> pathlib.Path:
        src = init_repo(self.work / f"src-{name}", self.env)
        commit_file(src, "a.txt", "one\n", "c1", self.env)
        run_git(["remote", "add", "origin", self.url(name)], src, self.env)
        run_git(["push", "origin", "main"], src, self.env)
        commit_file(src, "b.txt", "two\n", "c2", self.env)
        return src

    def _rival_writes_before_ours(self, name: str, value: bytes) -> str:
        """Between the push's last look at the ref and its write, *value* lands."""
        ref = f"/{name}/refs/heads/main"
        self.stub.get_hooks.append((lambda path: "/update-link/" in path,
                                    lambda: self.stub.files[REPO_ID].__setitem__(ref, value)))
        return ref

    def test_the_other_value_stays_and_the_push_is_rejected(self):
        for name, options in (("lost", ()), ("forced", ("--force",))):
            src = self._repo(name)
            rival = b"1" * 40 + b"\n"
            ref = self._rival_writes_before_ours(name, rival)
            proc = run_git(["push", *options, "origin", "main"], src, self.env, check=False)
            self.stub.get_hooks.clear()
            self.assertNotEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("fetch first", proc.stderr)
            self.assertIn("SFConflict", proc.stderr)
            self.assertIn("Note: The server kept the other value", proc.stderr)
            self.assertEqual(self.stub.files[REPO_ID][ref], rival, proc.stderr)

    def test_a_write_that_lands_as_the_head_is_read_is_not_overwritten(self):
        # The order head-then-ref is the guard: read the other way round, this write is lost.
        src = self._repo("order")
        ref, rival, fired = "/order/refs/heads/main", b"1" * 40 + b"\n", []

        def land():
            if not fired:
                fired.append(1)
                self.stub.files[REPO_ID][ref] = rival

        self.stub.get_hooks.append((lambda p: re.match(r"/api2/repos/[^/]+/\?", p) is not None, land))
        proc = run_git(["push", "origin", "main"], src, self.env, check=False)
        self.stub.get_hooks.clear()
        self.assertTrue(fired, "the library's head was never read")
        self.assertEqual(self.stub.files[REPO_ID][ref], rival, proc.stderr)
        self.assertNotEqual(proc.returncode, 0, proc.stderr)

    def test_an_ordinary_update_leaves_no_copy(self):
        src = self._repo("plain")
        run_git(["push", "origin", "main"], src, self.env)
        head = run_git(["rev-parse", "HEAD"], src, self.env).stdout.strip()
        files = self.stub.files[REPO_ID]
        self.assertEqual(files["/plain/refs/heads/main"].decode().strip(), head)
        self.assertEqual([f for f in files if "SFConflict" in f], [])


class TestTheConditionalWrite(E2ETestCase):
    def _client(self):
        return SeafileClient(server_url=self.env["SEAFILE_SERVER"], token="e2e-token")

    def _put(self, client, value: bytes, path: str = "/r/refs/heads/main"):
        client.update_file(REPO_ID, path, value, head=client.head_commit_id(REPO_ID), read_timeout=30)

    def test_a_name_outside_ascii_is_updated(self):
        client, path = self._client(), "/r/refs/heads/br\u00e4nch.1"
        self.stub.files.setdefault(REPO_ID, {})[path] = b"one\n"
        self._put(client, b"two\n", path)
        self.assertEqual(self.stub.files[REPO_ID][path], b"two\n")

    def test_a_refused_request_is_sent_once_more_and_only_for_a_400(self):
        client = self._client()
        self.stub.files.setdefault(REPO_ID, {})["/r/refs/heads/main"] = b"one\n"
        self.stub.faults["upload_400_once"] = 1
        self._put(client, b"two\n")
        self.assertEqual(self.stub.files[REPO_ID]["/r/refs/heads/main"], b"two\n")

    def test_each_failure_says_whether_anything_can_have_been_written(self):
        client = self._client()
        self.stub.files.setdefault(REPO_ID, {})["/r/refs/heads/main"] = b"one\n"
        for fault, status, kind, words in (("upload_link", 500, RefusedWrite, "Failed to get update link"),
                                           ("upload", 403, RefusedWrite, "Failed to update /r/refs"),
                                           ("upload", 500, SeafileAPIError, "Failed to update /r/refs")):
            self.stub.faults[fault] = status
            with self.assertRaises(SeafileAPIError) as caught:
                self._put(client, b"two\n")
            self.stub.faults.clear()
            self.assertIs(type(caught.exception), kind, caught.exception)
            self.assertIn(words, str(caught.exception))
        with self.assertRaisesRegex(RefusedWrite, "HTTP 441"):
            self._put(client, b"two\n", "/r/refs/heads/absent")

    def test_a_library_without_a_readable_head_is_said(self):
        client = self._client()
        for answer, words in ((MagicMock(status_code=500, text="boom"), "Failed to read the library's head commit"),
                              (MagicMock(status_code=200, json=lambda: {}), "names no head commit")):
            with patch.object(client, "_ask_now", return_value=answer), self.assertRaisesRegex(SeafileAPIError, words):
                client.head_commit_id(REPO_ID)


class TestTheAutomaticMergeDoesNotQueueForLong(unittest.TestCase):
    def test_it_waits_no_longer_than_before(self):
        helper = RemoteHelper.__new__(RemoteHelper)
        helper.client, helper.repo_id, helper.repo_path, helper._push_link_mibs = MagicMock(), "r", "/p", None
        session = RemoteConfig(lock_timeout=60, lock_lease=60, lock_settle=1, auto_gc=True, gc_threshold=20)
        with patch("git_remote_seafile.gc.tail_merge") as merge, patch("sys.stderr"):
            helper._run_auto_tail_merge(20, session)
        self.assertEqual(merge.call_args.kwargs["config"].lock_timeout, 15)


if __name__ == "__main__":
    unittest.main()
