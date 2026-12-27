"""A branch written by someone else while a push is on its way is not overwritten.

The push lock cannot promise that: a machine that sleeps in the middle of a push wakes after its
lease was taken over, and its write is still to be sent (reproduced on Seafile Pro 13.0.29, where
the other push had reported success and was gone).  The ref update is therefore conditional on the
server (``update-api?head=``), which does not depend on the lock.
"""

from __future__ import annotations

import pathlib
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from e2e_harness import REPO_ID  # noqa: E402
from test_e2e import E2ETestCase  # noqa: E402

from git_remote_seafile.client import RefusedWrite, SeafileAPIError, SeafileClient  # noqa: E402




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
        real = client._xfer
        for status, times in ((400, 2), (403, 1), (500, 1)):
            self.stub.faults["upload"] = status
            with self.subTest(status=status), patch.object(client, "_xfer", wraps=real) as asked, self.assertRaises(SeafileAPIError):
                self._put(client, b"three\n")
            self.stub.faults.clear()
            self.assertEqual(asked.call_count, times, status)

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


if __name__ == "__main__":
    unittest.main()
