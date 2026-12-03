"""BACKLOG 11c: a done-file body is used and cached only when it has the listed size and reads as a done body."""
from __future__ import annotations

import json
import pathlib
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from git_remote_seafile.blob import overlay_gc  # noqa: E402

BODY = json.dumps({"tombstones": {"ab": []}}).encode()


class DoneBodies(unittest.TestCase):
    def run_body(self, data: "bytes | None", size: int) -> "tuple[object, mock.Mock]":
        cache = mock.Mock(**{"body.return_value": None})
        writer = SimpleNamespace(cache=cache, _folder=lambda p: p)
        hk = SimpleNamespace(writer=writer, repo="r", client=mock.Mock(**{"get_file_bytes.return_value": data}))
        return overlay_gc._body(hk, {"id": "i", "size": size, "name": "x.done"}), cache       # type: ignore[arg-type]

    def test_a_good_body_is_used_and_cached(self):
        info, cache = self.run_body(BODY, len(BODY))
        self.assertEqual(info, {"tombstones": {"ab": []}})
        cache.put_body.assert_called_once()

    def test_another_size_or_nonsense_is_neither(self):
        for data, size in ((BODY, len(BODY) + 1), (b"{}", 2), (b"{", 1), (None, 3)):
            info, cache = self.run_body(data, size)
            self.assertIsNone(info, data)
            cache.put_body.assert_not_called()


if __name__ == "__main__":
    unittest.main()
