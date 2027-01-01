"""Tests for the 3-valued Present/Absent/Unknown answers in ``git_remote_seafile.listing``."""

from __future__ import annotations

import pathlib
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from e2e_harness import SeafileStub  # noqa: E402

from git_remote_seafile import listing  # noqa: E402
from git_remote_seafile.client import SeafileAPIError, SeafileClient  # noqa: E402


class ListingAnswerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.stub = SeafileStub()
        self.stub.start()
        self.addCleanup(self.stub.stop)
        self.client = SeafileClient(server_url=self.stub.base_url, token="e2e-token")
        self.rid = self.client.get_repo_id("testlib")
        self.client.mkdir_p(self.rid, "/present-dir")
        self.client.upload_file(self.rid, "/present-dir", "hello.txt", b"hello bytes", replace=False)

    def test_probe_folder_present_absent_unknown(self) -> None:
        found = listing.probe_folder(self.client, self.rid, "/present-dir")
        self.assertIsInstance(found, listing.Present)
        assert isinstance(found, listing.Present)
        self.assertEqual([e["name"] for e in found.value], ["hello.txt"])

        missing = listing.probe_folder(self.client, self.rid, "/no-such-dir")
        self.assertEqual(missing, listing.Absent())

        err = SeafileAPIError("HTTP 500")
        with patch.object(self.client, "list_dir_checked", side_effect=err):
            uncertain = listing.probe_folder(self.client, self.rid, "/present-dir")
        self.assertIsInstance(uncertain, listing.Unknown)
        assert isinstance(uncertain, listing.Unknown)
        self.assertIn("HTTP 500", uncertain.reason)
        self.assertIs(uncertain.error, err)

    def test_probe_file_present_absent_unknown(self) -> None:
        found = listing.probe_file(self.client, self.rid, "/present-dir/hello.txt", max_bytes=1024)
        self.assertEqual(found, listing.Present(b"hello bytes"))

        missing = listing.probe_file(self.client, self.rid, "/present-dir/missing.txt", max_bytes=1024)
        self.assertEqual(missing, listing.Absent())

        err = SeafileAPIError("HTTP 503")
        with patch.object(self.client, "get_file_bytes", side_effect=err):
            uncertain = listing.probe_file(self.client, self.rid, "/present-dir/hello.txt", max_bytes=1024)
        self.assertIsInstance(uncertain, listing.Unknown)
        assert isinstance(uncertain, listing.Unknown)
        self.assertIn("HTTP 503", uncertain.reason)
        self.assertIs(uncertain.error, err)


if __name__ == "__main__":
    unittest.main()
