"""Failures of the helper that said nothing, or said "ok" (found by the silent-failure scan, 2026-12-14; fixed in 0.10.24).

The real client against the in-process stub: a hand-made fake that accepted an upload and held nothing had tests expecting ``ok``.
"""

from __future__ import annotations

import contextlib
import io
import os
import pathlib
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from e2e_harness import SeafileStub  # noqa: E402

from git_remote_seafile import repair  # noqa: E402
from git_remote_seafile.client import SeafileAPIError, SeafileClient  # noqa: E402
from git_remote_seafile.helper import RemoteHelper  # noqa: E402


class Stubbed(unittest.TestCase):
    def setUp(self) -> None:
        stub = SeafileStub().start()
        self.addCleanup(stub.stop)
        self.stub = stub
        login = patch.dict(os.environ, {"SEAFILE_SERVER": stub.base_url, "SEAFILE_TOKEN": "t"})          # never this machine's own login
        login.start()
        self.addCleanup(login.stop)
        self.client = SeafileClient(server_url=stub.base_url, token="t")
        self.addCleanup(self.client.close)
        self.rid = self.client.get_repo_id("testlib")

    def helper(self) -> RemoteHelper:
        h = RemoteHelper("origin", "seafile://testlib/r")
        h.client, h.repo_id, h.repo_path = self.client, self.rid, "/r"
        return h

    def said(self, call) -> str:
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            call()
        return err.getvalue()


class AnEmptyFolderThatStaysIsSaid(Stubbed):
    def test_a_refused_delete_names_the_folder(self):
        self.client.mkdir_p(self.rid, "/r/refs/heads/feature")
        h = self.helper()
        with patch.object(self.client, "delete_entry", return_value=False):
            text = self.said(lambda: h._drop_empty_folders(["/r/refs/heads/feature"], None))
        self.assertIn("the empty folder /r/refs/heads/feature could not be removed", text)


class AFolderThatCannotBeListedAfterAWrite(Stubbed):
    def test_it_is_said_and_is_not_a_yes(self):
        h = self.helper()
        with patch("git_remote_seafile.helper.is_listed_file", side_effect=OSError("down")):
            text = self.said(lambda: self.assertFalse(h._listed_a_file_for_sure("refs/heads/main")))
        self.assertIn("Warning: the folder of refs/heads/main could not be listed", text)


class AMergeThatDidNothingSaysWhy(Stubbed):
    def test_the_reason_is_printed(self):
        h = self.helper()
        from git_remote_seafile.config import RemoteConfig
        with patch("git_remote_seafile.gc.tail_merge", return_value={"status": "error", "message": "a pack could not be read"}):
            text = self.said(lambda: h._run_auto_tail_merge(20, RemoteConfig.load()))
        self.assertIn("Auto tail-merge did not merge: a pack could not be read", text)


class ARefThatHoldsNoCommitIsNotHealthy(Stubbed):
    def test_repair_names_it_and_does_not_say_clean(self):
        self.client.upload_file(self.rid, "/r/refs/heads", "bad", b"not a commit\n", replace=False)
        with contextlib.redirect_stderr(io.StringIO()):
            result = repair.repair_remote(self.client, self.rid, "/r", dry_run=True, verbose=False)
        self.assertEqual(result["status"], "partial")
        self.assertIn("does not hold a commit id", result["unrepaired"][0][1])

    def test_repair_bounds_and_quotes_a_long_or_multiline_ref_body(self):
        hostile = b"bad\nline " + b"x" * 120
        self.client.upload_file(self.rid, "/r/refs/heads", "bad", hostile, replace=False)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            repair.repair_remote(self.client, self.rid, "/r", dry_run=True, verbose=False)
        self.assertIn("ignoring invalid SHA 'bad\\nline ", err.getvalue())
        self.assertNotIn("x" * 100, err.getvalue())


class AVanishedHeadsFolderWithTagsFailsBeforeWritingStdout(Stubbed):
    def test_cmd_list_writes_nothing_to_stdout_when_heads_vanished(self):
        self.client.upload_file(self.rid, "/r/refs/tags", "v1", b"a" * 40, replace=False)
        h = self.helper()
        h.remote_name = "origin"
        h.raw_url = "seafile://testlib/r"
        out = io.StringIO()
        with patch("git_remote_seafile.helper.read_advertised_refs", return_value=["refs/heads/main"]), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaisesRegex(SeafileAPIError, "lists no branch"):
                h.cmd_list(for_push=False)
        self.assertEqual(out.getvalue(), "")


class ADeletedRefThatCannotBeReadIsNotTakenForGone(Stubbed):
    def test_a_listed_ref_the_server_will_not_serve_is_said_to_be_unverified(self):
        self.client.upload_file(self.rid, "/r/refs/heads", "main", b"a" * 40, replace=False)
        h = self.helper()
        with patch.object(self.client, "get_file_text", return_value=None):
            text = self.said(lambda: h._still_there("/r/refs/heads/main", "a" * 40))
        self.assertIn("the deletion is unverified", text)


if __name__ == "__main__":
    unittest.main()
