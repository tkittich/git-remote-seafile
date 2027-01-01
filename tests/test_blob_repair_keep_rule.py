"""``sfblob status --repair`` never deletes a record a later version may have written (round 12, part 4, M6; class Y).

0.12.0's ``--repair`` is what meets the next version's records once it ships, so its keep rule is pinned: a well-formed record with a ``kind`` that is not this version's is left alone, whatever
its shape; only what no writer of any version makes is deleted."""

from __future__ import annotations

import json
import pathlib
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from git_remote_seafile.blob import cli_status  # noqa: E402


class _Client:
    def __init__(self, data: bytes) -> None:
        self.data = data

    def get_file_bytes(self, repo: str, path: str, max_bytes: int = 0) -> bytes:
        return self.data


class _Writer:
    repo = "r"

    def __init__(self, data: bytes) -> None:
        self.client = _Client(data)

    def _folder(self, path: str) -> str:
        return f"/store/{path}"


def judged(body: "bytes | dict") -> str:
    import hashlib
    data = body if isinstance(body, bytes) else json.dumps(body).encode()
    sha = hashlib.sha256(data).hexdigest()
    return cli_status._still_unreadable(_Writer(data), {"path": f"settings/{sha}", "size": len(data)})


class TheKeepRule(unittest.TestCase):
    def test_a_well_formed_record_of_a_later_meaning_is_never_deleted(self):
        for body in ({"kind": "setting", "v": 2}, {"kind": "setting", "v": 1, "needs": ["x"]}, {"kind": "futurekind"}, {"kind": "setting", "v": 99, "extra": [1, 2]}):
            with self.subTest(body=body):
                self.assertNotEqual(judged(body), "", "a later version may have written it: left alone")

    def test_what_no_writer_makes_is_still_deletable(self):
        for body in (b"not json at all", b'{"half', json.dumps([1, 2]).encode(), json.dumps({"v": 1}).encode()):
            with self.subTest(body=body):
                self.assertEqual(judged(body), "")

    def test_a_file_that_is_gone_or_came_short_is_left_alone(self):
        from git_remote_seafile.listing import Absent, Present
        for data, size, why in ((None, 5, "it is gone"), (b"hal", 5, "it downloads as 3 bytes where 5 are listed"), (b"halfs", 5, "")):
            answer = Absent() if data is None else Present(data)
            with self.subTest(why=why), patch.object(cli_status, "probe_file", return_value=answer):
                self.assertEqual(cli_status._still_unreadable(_Writer(b""), {"path": f"settings/{'a' * 64}", "size": size}), why)


if __name__ == "__main__":
    unittest.main()
