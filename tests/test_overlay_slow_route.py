"""The slow route to the candidates stays a second route (no trie) and stops being O(entries x deletes) (round 20, D90; Gemini measured 36 s at 100k entries x 1k deletes)."""

from __future__ import annotations

import unittest

from git_remote_seafile.blob import format_v1 as fmt
from git_remote_seafile.blob import overlay as ov


class _Counting(list):
    passes = 0

    def __iter__(self):
        type(self).passes += 1
        return super().__iter__()


class TheSlowRoute(unittest.TestCase):
    def store(self, files: int, deletes: int) -> ov.Store:
        entries = sorted(([f"f{i}", "f", 1, 0, 0, f"{i % 50 + 1:064x}"] for i in range(files)), key=lambda e: e[0].encode())
        layer = {"v": 1, "kind": "layer", "seq": 1, "parents": [], "expires": 10 ** 6, "machine": "m", "complete": [], "links": {"skipped": [], "followed": []},
                 "tree": {"": {"mtime_ns": 0, "entries": [["d", "d"]]}, "d": {"mtime_ns": 0, "entries": entries}}}
        out = [(*fmt.encode("layer", layer)[:1], 10, fmt.encode("layer", layer)[1])]
        for j in range(deletes):
            path, data, _ = fmt.encode("delete", {"v": 1, "kind": "delete", "nonce": f"{j:016x}", "seq": 2 + j, "wait": 10, "machine": "p", "path": f"d/f{j}", "layer": None})
            out.append((path, 20, data))
        return ov.load(out)

    def test_the_deletes_are_not_scanned_once_per_entry(self):
        st = self.store(200, 50)
        st.deletes = _Counting(st.deletes)
        _Counting.passes = 0
        st.keep_set_slow(10 ** 5)
        self.assertLessEqual(_Counting.passes, 4, "the slow route walked every delete for every entry")

    def test_it_still_agrees_with_the_fast_route(self):
        st = self.store(200, 50)
        self.assertEqual(st.keep_set(10 ** 5), st.keep_set_slow(10 ** 5))
        self.assertEqual(st.keep_set(100), st.keep_set_slow(100))


if __name__ == "__main__":
    unittest.main()
