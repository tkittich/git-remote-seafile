"""What the git remote does when the server applies a request late or twice (review r43).  A row marked ``expectedFailure`` is an UNSAFE row of ``test_delete_inventory.py`` not yet fixed:
when it is fixed the mark comes off, and the inventory verdict changes with it."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_harness import REPO_ID, SeafileStub  # noqa: E402

from git_remote_seafile.client import SeafileClient  # noqa: E402


class _Remote(unittest.TestCase):
    def setUp(self) -> None:
        self.stub = SeafileStub().start()
        self.addCleanup(self.stub.stop)
        self.stub.files[REPO_ID] = {}
        self.client = SeafileClient(server_url=self.stub.base_url, token="e2e-token")


class TheStubItself(_Remote):
    def test_a_held_delete_does_nothing_until_it_is_delivered(self):
        self.stub.files[REPO_ID]["/r/x"] = b"1"
        held = self.stub.capture("DELETE", "/r/x", answer=502)
        try:
            self.client.delete_entry(REPO_ID, "/r/x")
        except Exception:
            pass
        self.assertIn("/r/x", self.stub.files[REPO_ID])
        held.deliver()
        self.assertNotIn("/r/x", self.stub.files[REPO_ID])


class ARepeatedDelete(_Remote):
    @unittest.expectedFailure
    def test_a_repeated_ref_delete_leaves_the_branch_pushed_since(self):
        ref = "/r/refs/heads/topic"
        self.stub.files[REPO_ID][ref] = b"a" * 40 + b"\n"
        again = self.stub.capture("DELETE", "refs/heads/topic")
        self.client.delete_entry(REPO_ID, ref)
        self.stub.files[REPO_ID][ref] = b"b" * 40 + b"\n"          # pushed again
        again.deliver()
        self.assertIn(ref, self.stub.files[REPO_ID])


if __name__ == "__main__":
    unittest.main()
