"""Round 20 changes of the writer (decisions D77, D79; DESIGN_REVIEW_TRIAGE_R20.md): the put reads each record once, a vanished file is not a corrupt one.
Run with ``unittest``, not pytest (the stub's subprocess handles)."""

from __future__ import annotations

import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_overlay_put_r19 import _Base  # noqa: E402

from git_remote_seafile.blob import overlay_put as op  # noqa: E402


class TheReadsOfAPut(_Base):
    def delete_records(self, n: int) -> None:
        w = self.writer(machine="m2")
        for i in range(n):
            w.write_record("delete", {"v": 1, "kind": "delete", "nonce": f"{i:016x}", "seq": i + 1, "wait": 600, "machine": "person", "path": f"gone/{i}", "layer": None})

    def counted_put(self, n_deletes: int) -> int:
        self.delete_records(n_deletes)
        w = self.writer()
        calls = {"n": 0}
        real = w.client.get_file_bytes

        def counting(*a, **k):
            calls["n"] += 1
            return real(*a, **k)

        w.client.get_file_bytes = counting                              # type: ignore[method-assign]
        r = w.put([self.file("a.txt", b"alpha")])
        self.assertTrue(r.stored, r.why)
        return calls["n"]

    def test_the_after_read_does_not_read_every_record_again(self):
        """Opus, Gemini, DeepSeek: a put read every record twice, so its cost grew twice as fast as the store (4,104 requests at 1,000 delete records)."""
        few, many = self.counted_put(3), self.counted_put(23)
        self.assertLessEqual(many - few, 20 + 6, f"{few} file reads with 3 delete records, {many} with 23: about one read per record, not two")

    def test_the_stale_check_reuses_the_witness_listing_of_pending(self):
        w = self.writer()
        w.put([self.file("a.txt", b"alpha")])
        root = self.store.root
        self.stub.log.clear()
        w.put([self.file("b.txt", b"beta")])
        listed = [p for m, p in self.stub.log if m == "GET" and f"p={root}/pending" in p and "/dir/" in p and "/file/" not in p]
        self.assertLessEqual(len(listed), 5, listed)             # 6 before D77: the stale check listed pending/ again through the same root


class AVanishedFile(_Base):
    def test_a_file_deleted_between_the_listing_and_the_read_is_not_an_invalid_record(self):
        """DeepSeek: a pending file its put deleted a moment ago read back as ``b""`` and made ``verdict`` refuse the run for 'a file that is not a valid record'."""
        w = self.writer()
        other = self.writer(machine="m2")
        pending, _ = other.write_pending(1, [], 100)
        real = w.client.get_file_bytes

        def vanishing(repo, path, *a, **k):
            if pending.path.rpartition("/")[2] in path:
                return None                                           # the 404 of a file that was deleted after it was listed
            return real(repo, path, *a, **k)

        w.client.get_file_bytes = vanishing                            # type: ignore[method-assign]
        st = w.read_store()
        self.assertEqual(st.invalid_total(), 0, st.invalid)
        self.assertEqual(st.verdict(None)[0], "free")


if __name__ == "__main__":
    unittest.main()
