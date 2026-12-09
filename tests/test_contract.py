"""The server contract (``server_contract.py``) against the stub: the stub must keep every promise it makes.

The same class runs against real CE and Pro servers in ``test_realserver.py``.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from e2e_harness import REPO_ID, SeafileStub  # noqa: E402
from server_contract import ServerContract  # noqa: E402

from git_remote_seafile.client import SeafileClient  # noqa: E402


class StubContractTests(ServerContract, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.stub = SeafileStub().start()
        cls.client = SeafileClient(server_url=cls.stub.base_url, token="t")
        cls.rid = REPO_ID

    @classmethod
    def tearDownClass(cls):
        cls.stub.stop()

    def setUp(self):
        self.stub.reset()
        self.folder = "/contract"
        self.client.mkdir_p(self.rid, self.folder)


if __name__ == "__main__":
    unittest.main()
