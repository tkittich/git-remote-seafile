"""One garbled answer is not the file: every reader whose "bad" leads to advice, or passes a file over, asks a second time (W492, W495)."""

from __future__ import annotations

import hashlib
import json
import pathlib
import sys
import unittest
from typing import Any
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from e2e_harness import SeafileStub  # noqa: E402

from git_remote_seafile import fence2, lists2, upgrade2  # noqa: E402
from git_remote_seafile.blob import store as store_mod  # noqa: E402
from git_remote_seafile.client import SeafileAPIError, SeafileClient  # noqa: E402

REPO = "/r"
PAGE = b"<html>please sign in</html>"
OID = "a" * 40
LIST = b"the bytes of a list"


def _marker(client: SeafileClient, rid: str) -> Any:
    store = store_mod.Store(client, rid, REPO)
    store._read_marker()
    return store.marker["id"]


def _list(client: SeafileClient, rid: str) -> Any:
    with patch.object(lists2, "_body_of", lambda name, data: data):          # what is inside is another test's subject
        return lists2.read_body(client, rid, REPO, "retired-1", hashlib.sha256(LIST).hexdigest())


#: name -> (path below the repository, the good bytes, the reader, what it answers for them, what it says of a file that really holds the page)
READERS: "dict[str, tuple[str, bytes, Any, Any, str]]" = {
    "the store's marker": (store_mod.MARKER, json.dumps({"format": store_mod.FORMAT, "id": "x"}).encode(), _marker, "x", "restore an earlier version"),
    "a list file": (f"{lists2.FOLDER}/retired-1", LIST, _list, LIST, "is not the one the log records"),
    "a ref file": ("refs/heads/main", OID.encode(), lambda c, r: upgrade2._refs_of(upgrade2._tree(c, r, f"{REPO}/refs")), {"refs/heads/main": OID}, "fix or remove it"),
    "an old lock": (fence2.LOCK_FILE, b'{"holding": false, "timestamp": 1}', lambda c, r: fence2.old_locks(c, r, REPO), fence2.OldLocks(), "delete that file"),
}


class OneGarbledAnswerIsNotTheFile(unittest.TestCase):
    def setUp(self) -> None:
        self.stub = SeafileStub().start()
        self.addCleanup(self.stub.stop)
        self.client = SeafileClient(server_url=self.stub.base_url, token="e2e-token")
        self.rid = self.client.get_repo_id("testlib")
        self.files = self.stub.files.setdefault(self.rid, {})

    def each(self, check: Any) -> None:
        for name, (path, good, read, answer, bad) in READERS.items():
            with self.subTest(name):
                self.files.clear()
                self.stub.listing_cache.clear()
                self.files[f"{REPO}/{path}"] = good
                check(path, read, answer, bad)

    def answers(self, path: str, *given: bytes) -> Any:
        """The client, whose first downloads of *path* give *given*."""
        real, left = self.client.get_file_bytes, list(given)

        def get(repo_id: str, asked: str, *a: Any, **k: Any) -> Any:
            return left.pop(0) if left and asked == f"{REPO}/{path}" else real(repo_id, asked, *a, **k)

        return patch.object(self.client, "get_file_bytes", get)

    @staticmethod
    def said(read: Any, client: SeafileClient, rid: str) -> str:
        """What the reader raises, or the problem it answers."""
        try:
            return str(getattr(read(client, rid), "problem", None))
        except (SeafileAPIError, store_mod.StoreError, upgrade2.UpgradeError) as exc:
            return str(exc)

    def test_a_second_download_that_is_whole_decides(self):
        def check(path, read, answer, _bad):
            with self.answers(path, PAGE):
                self.assertEqual(read(self.client, self.rid), answer)
        self.each(check)

    def test_two_garbled_answers_say_run_again_and_give_no_advice(self):
        def check(path, read, _answer, bad):
            for given in ((PAGE, PAGE), (PAGE, PAGE + b" ")):          # the same page twice is not the file: the folder lists another size
                with self.answers(path, *given):
                    said = self.said(read, self.client, self.rid)
                self.assertRegex(said, "run (it|the command) again")
                self.assertNotIn(bad, said)
        self.each(check)

    def test_a_file_that_really_is_bad_is_still_said_to_be(self):
        def check(path, read, _answer, bad):
            self.files[f"{REPO}/{path}"] = PAGE
            self.assertIn(bad, self.said(read, self.client, self.rid))
        self.each(check)


if __name__ == "__main__":
    unittest.main()
