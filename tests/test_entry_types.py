"""The reader of an entry holds every field to the type ``FORMAT_2_BYTES.md`` gives it (round 12, P1-8; class Q).

A reader shipped now cannot be tightened later, so it is strict for what this version could have written, and lenient only for what a later writer asks for."""

from __future__ import annotations

import hashlib
import json
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from git_remote_seafile import repolog  # noqa: E402


def entry(seq_: int = 1, **change: object) -> bytes:
    state = repolog.State(refs={}, head="refs/heads/main", object_format="sha1", packs=(), indexes=())
    body = json.loads(repolog.encode(seq_, "", state, "n" * 32).split(b"\n")[0])
    body.update(change)
    line = json.dumps(body, sort_keys=True, separators=(",", ":")).encode("ascii")
    return line + b"\n" + hashlib.sha256(line).hexdigest().encode("ascii") + b"\n"


class EveryFieldHasItsType(unittest.TestCase):
    def test_a_well_formed_entry_reads(self):
        repolog._decode(entry(1), 1)

    def test_what_is_not_the_type_is_damage(self):
        for change in ({"seq": True}, {"refs": [["refs/heads/main", "a" * 40]]}, {"nonce": 5}, {"taken_in": "abc"}, {"packs": {}}, {"lost": "ab"}, {"broken": "ab"}):
            with self.subTest(change=change), self.assertRaises(repolog.LogDamaged):
                repolog._decode(entry(1, **change), 1)

    def test_a_later_writers_shape_is_still_not_damage(self):
        repolog._decode(entry(1, write=repolog.WRITE_SUPPORTED + 1, taken_in="abc"), 1)


class AFolderAtTheNextEntrysName(unittest.TestCase):
    """Round 12, P1-2 (class A): a folder where the next entry goes was answered by "may or may not have been made, run it again", for ever, with one more numbered copy per try."""

    @classmethod
    def setUpClass(cls):
        from e2e_harness import SeafileStub
        cls.stub = SeafileStub().start()

    @classmethod
    def tearDownClass(cls):
        cls.stub.stop()

    def test_the_cause_is_said_and_the_advice_is_not_to_run_it_again(self):
        from git_remote_seafile.client import SeafileClient
        self.stub.reset()
        client = SeafileClient(server_url=self.stub.base_url, token="e2e-token")
        rid = client.get_repo_id("testlib")
        files = self.stub.files.setdefault(rid, {})
        for i in range(3):
            repolog.commit(client, rid, "/f", lambda s, i=i: repolog.State(refs={"refs/heads/main": f"{i + 1:040x}"}) if s is None else repolog.replace_state(s, refs={"refs/heads/main": f"{i + 1:040x}"}), started_from=None)
        self.stub.dirs.setdefault(rid, set()).add("/f/log/0/0000000003")
        files["/f/log/0/0000000003/x"] = b"a person's file"
        for _attempt in range(2):
            with self.assertRaises(repolog.LogDamaged) as caught:
                repolog.commit(client, rid, "/f", lambda s: repolog.replace_state(s, refs={"refs/heads/main": "e" * 40}), started_from=None)
            self.assertIn("is a folder", str(caught.exception))


class ALaterListInAnotherSpelling(unittest.TestCase):
    def test_it_is_newer_not_damaged(self):
        from git_remote_seafile import lists2

        class Served:
            def __init__(self, data):
                self.data = data

            def get_file_bytes(self, *args, **kwargs):
                return self.data

        for data in (b'{ "format": 3, "names": [] }', b'{"names":[],"format":3}\n'):
            with self.subTest(data=data), self.assertRaises(repolog.NewerFormat):
                lists2.read_body(Served(data), "rid", "/r", "index-0-00000000", hashlib.sha256(data).hexdigest())
        data = b'{ "format": 2, "names": [] }'
        with self.assertRaises(lists2.DamagedList):
            lists2.read_body(Served(data), "rid", "/r", "index-0-00000000", hashlib.sha256(data).hexdigest())


class AnEntryTheServerRefused(unittest.TestCase):
    """Round 12, P1-5 (class AC): "no" is an answer; it was reported as "may or may not have been made, run it again" and repeated for ever."""

    @classmethod
    def setUpClass(cls):
        from e2e_harness import SeafileStub
        cls.stub = SeafileStub().start()

    @classmethod
    def tearDownClass(cls):
        cls.stub.stop()

    def test_a_refusal_is_said_as_a_refusal(self):
        from unittest.mock import patch
        from git_remote_seafile.client import SeafileAPIError, SeafileClient
        self.stub.reset()
        client = SeafileClient(server_url=self.stub.base_url, token="e2e-token")
        rid = client.get_repo_id("testlib")
        refusal = SeafileAPIError("Failed to upload: HTTP 403 read-only")
        refusal.http_status = 403
        with patch.object(client, "upload_file", side_effect=refusal), self.assertRaises(SeafileAPIError) as caught:
            repolog.commit(client, rid, "/r", lambda s: repolog.State(refs={}, head="refs/heads/main", object_format="sha1", packs=(), indexes=()), started_from=None)
        self.assertNotIsInstance(caught.exception, repolog.OutcomeUnknown)
        self.assertIn("nothing was written", str(caught.exception))

    def test_a_dropped_connection_is_still_unknown(self):
        from unittest.mock import patch
        from git_remote_seafile.client import SeafileAPIError, SeafileClient
        self.stub.reset()
        client = SeafileClient(server_url=self.stub.base_url, token="e2e-token")
        rid = client.get_repo_id("testlib")
        with patch.object(client, "upload_file", side_effect=SeafileAPIError("connection reset")), self.assertRaises(repolog.OutcomeUnknown):
            repolog.commit(client, rid, "/r", lambda s: repolog.State(refs={}, head="refs/heads/main", object_format="sha1", packs=(), indexes=()), started_from=None)


if __name__ == "__main__":
    unittest.main()
