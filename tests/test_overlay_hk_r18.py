"""Round 18 repairs of housekeeping slice 1 (decisions D46 to D48; DESIGN_REVIEW_TRIAGE_R18.md).  Run with ``unittest``, not pytest."""

from __future__ import annotations

import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_overlay_hk import _WithAStore  # noqa: E402

from git_remote_seafile.blob import format_v1 as fmt  # noqa: E402
from git_remote_seafile.blob import freshness  # noqa: E402
from git_remote_seafile.blob import overlay as ov  # noqa: E402
from git_remote_seafile.blob import overlay_put as op  # noqa: E402


class TheReadOrder(_WithAStore):
    def test_pending_is_listed_before_layers(self):
        self.writer.put([self.spec])
        self.stub.log.clear()
        self.writer.read_store()
        listed = [p.split("p=")[1].split("&")[0].rsplit("/", 1)[-1] for m, p in self.stub.log if m == "GET" and "/dir/?p=" in p]
        tops = [t for t in listed if t in fmt.READ_ORDER]
        self.assertEqual(tops, ["pending", "layers", "deletes", "settings"])        # a literal: comparing with READ_ORDER passed with the order reversed (round 19, Gemini)

    def test_a_folder_inside_a_shard_is_an_invalid_file(self):
        self.writer.put([self.spec])
        self.stub.files[self.rid][f"{self.store.root}/layers/0/stray/x"] = b"x"
        st = self.writer.read_store()
        self.assertGreaterEqual(st.invalid.get("layers", 0), 1)
        self.assertEqual(st.verdict(None)[0], "refuse")


class TheRunFile(_WithAStore):
    def test_the_run_file_records_the_mode(self):
        self.writer.put([self.spec])
        report = self.hk.report()
        body = self.stub.files[self.rid][f"{self.store.root}/{report.wrote[0]}"]
        self.assertIn(b'"mode": "report-only"', body)
        self.assertIn(b'"due": []', body)

    def test_a_run_that_raised_leaves_no_done_file(self):
        self.writer.put([self.spec])

        def boom(*a, **k):
            raise RuntimeError("a bug")

        self.hk.writer.stale_reads = boom                              # type: ignore[method-assign]
        with self.assertRaises(RuntimeError):
            self.hk.report()
        names = [k for k in self.stub.files[self.rid] if "/gc/runs/" in k]
        self.assertEqual([n for n in names if n.endswith(".json")].__len__(), 1)
        self.assertEqual([n for n in names if n.endswith(".done")], [], "a run with no done file died: its tombstones are adopted, not aged from a done time")

    def test_a_listing_that_cannot_be_proved_is_a_refusal_and_the_run_is_closed(self):
        """Round 19 (DeepSeek, Gemini, GLM): another writer between the root and a folder is a refusal with a done file, not a traceback and a dead run."""
        self.writer.put([self.spec])

        def not_fresh(*a, **k):
            raise freshness.NotFresh("the listing of /x/layers is not the folder /x named")

        self.hk.writer.stale_reads = not_fresh                         # type: ignore[method-assign]
        report = self.hk.report()
        self.assertIn("not the folder", report.refused)
        names = [k for k in self.stub.files[self.rid] if "/gc/runs/" in k]
        self.assertEqual(len([n for n in names if n.endswith(".done")]), 1)

    def test_a_fresh_store_is_not_an_overlay_store_and_gets_no_run_file(self):
        before = set(self.stub.files.get(self.rid, {}))
        report = self.hk.report()
        self.assertIn("not an overlay store", report.refused)
        self.assertEqual(set(self.stub.files.get(self.rid, {})), before)

    def test_an_unknown_housekeeping_mode_fails_closed(self):
        self.writer.put([self.spec])
        self.writer.write_record("setting", {"v": 1, "kind": "setting", "seq": 1, "nonce": "2" * 16, "name": "housekeeping", "value": "on", "machine": "m1"})
        before = set(self.stub.files[self.rid])
        report = self.hk.report()
        self.assertIn("does not know", report.refused)
        self.assertEqual(set(self.stub.files[self.rid]), before)

    def test_a_disagreement_between_the_routes_is_printed_and_the_report_goes_on(self):
        self.writer.put([self.spec])
        real = ov.Store.candidates_in_use
        ov.Store.candidates_in_use = lambda self, cand, now, drift=ov.DRIFT: ["e" * 64]        # type: ignore[method-assign]
        try:
            report = self.hk.report()
        finally:
            ov.Store.candidates_in_use = real                              # type: ignore[method-assign]
        self.assertEqual(report.disagreement, ["e" * 64])
        self.assertEqual(report.refused, "")
        self.assertTrue(any(p.endswith(".done") for p in report.wrote))


class TheDates(_WithAStore):
    def test_an_entry_that_landed_after_its_record_has_its_own_date(self):
        digest, size = op.sha256_file(self.src)
        self.writer.store.put(self.src)                                # the object is in the store: a row counts only objects that are listed (round 21, GLM F7)
        self.writer.write_record("delete", {"v": 1, "kind": "delete", "nonce": "d" * 16, "seq": 5, "wait": 100, "machine": "person", "path": "docs/a.txt", "layer": None})   # at 1000
        self.stub.clock = 1200
        tree = op.tree_of([(self.spec, digest, size)], [])             # a put that claimed seq 1 before the delete and lands at 1200: hidden by it
        self.writer.write_record("layer", self.writer.layer_obj(1, [], 10 ** 9, [], tree))
        self.stub.clock = 1250
        report = self.hk.report()
        self.assertTrue(report.decided, report.refused)
        row = report.dates[0]
        self.assertEqual(row["undo_until"], 1100 - ov.DRIFT)
        self.assertEqual(row["bytes_may_go"], 1200 + 100 + ov.DRIFT)    # not 1000 + 100 + drift: a put that lands hidden is not freed the instant it lands
        self.assertEqual(row["objects"], 1)

    def test_a_record_a_list_form_undo_cancelled_is_not_printed(self):
        self.writer.put([self.spec])
        self.delete("docs/a.txt", wait=100_000)
        st = self.writer.read_store()
        d = st.deletes[0]
        seq = st.next_seq()
        self.writer.write_record("undo", {"v": 1, "kind": "undo", "nonce": "3" * 16, "seq": seq, "cancels": d.id, "paths": ["docs/a.txt"], "expires": 10 ** 9, "machine": "m1"})
        report = self.hk.report()
        self.assertEqual(report.dates, [])

    def test_two_records_for_one_path_print_the_earliest_once(self):
        self.writer.put([self.spec])
        self.delete("docs/a.txt", wait=500, nonce="a" * 16)
        self.delete("docs/a.txt", wait=100, nonce="b" * 16)
        report = self.hk.report()
        self.assertEqual([r["path"] for r in report.dates], ["docs/a.txt"])
        self.assertEqual(report.dates[0]["undo_until"], 1000 + 100 - ov.DRIFT)

    def test_an_undos_pending_file_is_not_a_put_that_never_finished(self):
        self.writer.put([self.spec])
        self.stub.files.setdefault(self.store.repo_id, {})[f"{self.store.root}/blobs/cc/{'c' * 64}"] = b"seeded"   # a dead put's object is in the store: one the store does not list is not due (round 21, GLM F7)
        self.writer.write_pending(99, ["c" * 64], 100, kind="undo")
        self.stub.clock = 1000 + 100 + ov.DRIFT + 50
        report = self.hk.report()
        self.assertNotIn("c" * 64, report.dead_puts)
        self.assertIn("c" * 64, report.due)

    def test_a_layer_delete_prints_its_object_count(self):
        r = self.writer.put([self.spec])
        seq = self.writer.read_store().next_seq()
        self.writer.write_record("delete", {"v": 1, "kind": "delete", "nonce": "9" * 16, "seq": seq, "wait": 100, "machine": "person", "path": None, "layer": r.layer.id})
        report = self.hk.report()
        row = report.dates[0]
        self.assertEqual((row["path"], row["layer"], row["objects"]), (None, r.layer.id, 1))
        self.assertEqual(row["bytes"], 5)


_ = op

if __name__ == "__main__":
    unittest.main()
