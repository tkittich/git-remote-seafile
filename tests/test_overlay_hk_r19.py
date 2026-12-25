"""Round 19 repairs of housekeeping slice 1 (decisions D69 to D71; DESIGN_REVIEW_TRIAGE_R19.md): the report's dates are one row per path built from the entries its records hide, the
history guard counts the store's own ``wait``, a run closes on a listing it could not prove.  Run with ``unittest``, not pytest."""

from __future__ import annotations

import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_overlay_hk import _WithAStore  # noqa: E402

from git_remote_seafile.blob import overlay as ov  # noqa: E402
from git_remote_seafile.blob import overlay_put as op  # noqa: E402


class TheDates(_WithAStore):
    def second_file(self, name: str, data: bytes) -> op.FileSpec:
        p = self.work / name
        p.write_bytes(data)
        return op.FileSpec(f"docs/{name}", p, 1)

    def test_the_space_comes_back_not_before_the_bytes_may_go(self):
        """Round 20 (Gemini, GLM): ``bytes_may_go`` is when the object may be *tombstoned*; a rename frees no quota (F10), the delete comes a grace later."""
        from git_remote_seafile.blob import overlay_hk as hk
        self.writer.put([self.spec])
        self.delete("docs/a.txt")
        st = self.writer.read_store()
        row = hk.Housekeeper._dates(st, lambda hashes: {}, 0)[0]
        self.assertEqual(row["space_back"], row["bytes_may_go"])
        self.assertGreaterEqual(row["space_back"], row["undo_until"] + 2 * ov.DRIFT)

    def test_a_run_that_frees_nothing_prints_no_date_for_space_coming_back(self):
        """Round 21 (GLM F4, D85): a run that a guard blocks does not free, so it does not promise when space comes back; the undo date and the date the bytes may go are still true."""
        self.writer.put([self.spec])
        self.delete("docs/a.txt")
        self.stub.faults["keep_days"] = 3                               # the history guard blocks the run
        row = self.hk.free().dates[0]
        self.assertIsNone(row["space_back"])
        self.assertIsNone(row["last_space_back"])
        self.assertIsNotNone(row["bytes_may_go"])

    def test_bytes_under_two_names_are_promised_at_the_later_date_and_counted_once(self):
        """Round 21 (GLM F1): one object under two names, deleted days apart: the first row printed a date four days too early and both rows counted the bytes."""
        twin = self.second_file("b.txt", b"alpha")
        self.writer.put([self.spec, twin])
        self.delete("docs/a.txt", wait=100, nonce="a" * 16)
        self.stub.clock = 1000 + 400
        self.delete("docs/b.txt", wait=100, nonce="b" * 16)
        report = self.hk.free()
        self.assertTrue(report.decided, report.refused)
        rows = {r["path"]: r for r in report.dates}
        later = 1400 + 100 + ov.DRIFT
        self.assertEqual(rows["docs/a.txt"]["bytes_may_go"], later, "the object stays until the second name is freeable too")
        self.assertEqual(rows["docs/b.txt"]["bytes_may_go"], later)
        self.assertEqual(rows["docs/a.txt"]["undo_until"], 1100 - ov.DRIFT)             # the undo date is the record's own
        self.assertEqual(sum(r["bytes"] for r in report.dates), 5, "five bytes, counted once")
        self.assertEqual(sum(r["objects"] for r in report.dates), 1)

    def test_a_record_that_hides_nothing_does_not_give_the_path_its_undo_date(self):
        """DeepSeek DS19-1: the first delete came *before* the put that now owns the path, so it hides nothing; the second one does."""
        self.delete("docs/a.txt", wait=100, nonce="a" * 16)
        self.writer.put([self.spec])
        self.delete("docs/a.txt", wait=500, nonce="b" * 16)
        report = self.hk.free()
        self.assertTrue(report.decided, report.refused)
        self.assertEqual(len(report.dates), 1)
        row = report.dates[0]
        self.assertEqual(row["undo_until"], 1000 + 500 - ov.DRIFT)
        self.assertEqual(row["objects"], 1)
        self.assertEqual(row["bytes"], 5)

    def test_bytes_that_a_visible_name_still_holds_are_not_promised(self):
        """DeepSeek DS19-2: the same bytes under two names; the delete of one frees nothing."""
        twin = self.second_file("b.txt", b"alpha")
        self.writer.put([self.spec, twin])
        self.delete("docs/a.txt")
        self.stub.clock = 1000 + 100 + ov.DRIFT + 10
        report = self.hk.free()
        self.assertEqual(report.due, [])
        self.assertEqual(len(report.dates), 1)
        self.assertEqual((report.dates[0]["objects"], report.dates[0]["bytes"]), (0, 0))

    def test_two_records_hiding_different_layers_of_one_path_both_count(self):
        """Gemini: the second record (newer than both layers) hides the second layer too; the row must carry both objects."""
        self.writer.put([self.spec])
        self.delete("docs/a.txt", wait=100, nonce="a" * 16)
        self.src.write_bytes(b"alpha two")
        self.writer.put([op.FileSpec("docs/a.txt", self.src, 1)])
        self.delete("docs/a.txt", wait=300, nonce="b" * 16)
        report = self.hk.free()
        self.assertEqual(len(report.dates), 1)
        self.assertEqual(report.dates[0]["objects"], 2)
        self.assertEqual(report.dates[0]["undo_until"], 1000 + 100 - ov.DRIFT)
        self.assertEqual(report.dates[0]["last_bytes_may_go"], 1000 + 300 + ov.DRIFT)

    def test_a_path_delete_on_a_layer_a_layer_delete_removed_is_the_layer_deletes_row_alone(self):
        """Gemini: ``keep_set`` gives a gone layer to its layer delete alone; the report must agree."""
        r = self.writer.put([self.spec])
        seq = self.writer.read_store().next_seq()
        self.writer.write_record("delete", {"v": 1, "kind": "delete", "nonce": "e" * 16, "seq": seq, "wait": 100, "machine": "person", "path": None, "layer": r.layer.id})
        self.delete("docs/a.txt", wait=900, nonce="f" * 16)
        report = self.hk.free()
        self.assertEqual([(x["path"], x["layer"]) for x in report.dates], [(None, r.layer.id)])
        self.assertEqual(report.dates[0]["undo_until"], 1000 + 100 - ov.DRIFT)

    def test_a_folder_delete_fully_cancelled_by_a_list_form_undo_prints_no_row(self):
        """Gemini: the undo covers the only file under ``docs``; the record hides nothing and used to leave a ghost row with ``objects: 0``."""
        self.writer.put([self.spec])
        self.delete("docs", wait=100_000)
        st = self.writer.read_store()
        d = st.deletes[0]
        self.writer.write_record("undo", {"v": 1, "kind": "undo", "nonce": "3" * 16, "seq": st.next_seq(), "cancels": d.id, "paths": ["docs/a.txt"], "expires": 10 ** 9, "machine": "m1"})
        report = self.hk.free()
        self.assertEqual(report.dates, [])

    def test_the_presence_of_the_objects_is_proved_once_not_once_per_row(self):
        """DeepSeek DS19-9: 3.7 read requests per delete record."""
        files = [self.second_file(f"f{i}.txt", f"data {i}".encode()) for i in range(6)]
        self.writer.put(files)

        def blob_listings() -> int:
            self.stub.log.clear()
            self.hk.free()
            return sum(1 for m, p in self.stub.log if m == "GET" and "/dir/?p=" in p and "/blobs" in p)

        self.delete("docs/f0.txt", nonce="1" * 16)
        one = blob_listings()
        for i in range(1, 6):
            self.delete(f"docs/f{i}.txt", nonce=f"{i + 1}" * 16)
        six = blob_listings()
        self.assertLessEqual(six, one + 2, (one, six))


class TheHistoryGuard(_WithAStore):
    def test_the_stores_own_wait_counts_when_no_delete_exists(self):
        """Gemini H3 (round 18, never built): ``or [0]`` ignored the wait the next ``delete`` will write."""
        self.writer.put([self.spec])
        self.stub.faults["keep_days"] = 10                              # the default wait (7 days) plus the grace (7 days) needs 14
        report = self.hk.free()
        self.assertTrue(report.decided, report.refused)
        self.assertTrue(any("history" in n for n in report.notes), report.notes)

    def test_a_record_cancelled_for_its_whole_path_does_not_set_the_wait(self):
        self.writer.put([self.spec])
        self.delete("docs/a.txt", wait=ov.DRIFT * 24 * 40)              # 40 days: needs a long history ...
        st = self.writer.read_store()
        d = st.deletes[0]
        self.writer.write_record("undo", {"v": 1, "kind": "undo", "nonce": "3" * 16, "seq": st.next_seq(), "cancels": d.id, "paths": ["docs/a.txt"], "expires": 10 ** 9, "machine": "m1"})
        self.stub.faults["keep_days"] = 20                              # ... but it is cancelled: the default (14 days) is what counts
        report = self.hk.free()
        self.assertFalse(any("history" in n for n in report.notes), report.notes)


if __name__ == "__main__":
    unittest.main()
