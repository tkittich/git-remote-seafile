"""Housekeeping slice 1 (git_remote_seafile/blob/overlay_hk.py): read, verdict, report.  It writes only ``gc/runs/``; run with ``unittest``, not pytest."""

from __future__ import annotations

import pathlib
import random
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_blob_store import StoreCase  # noqa: E402

from git_remote_seafile.blob import format_v1 as fmt  # noqa: E402
from git_remote_seafile.blob import overlay as ov  # noqa: E402
from git_remote_seafile.blob import overlay_hk as hk  # noqa: E402
from git_remote_seafile.blob import overlay_put as op  # noqa: E402


class _WithAStore(StoreCase):
    def setUp(self) -> None:
        super().setUp()
        self.store.check_root(create=True)
        self.store.lock()                                    # a store the overlay may free from
        self.stub.faults["listing_ids"] = 1
        self.stub.faults["replace_copies"] = 1
        self.stub.clock = 1000
        self.now = lambda: float(self.stub.clock or 0)
        self.writer = op.OverlayWriter(self.store, "m1", ttl=100, now=self.now)
        self.hk = hk.Housekeeper(self.store, "m1", local_now=self.now)
        self.src = self.work / "a.txt"
        self.src.write_bytes(b"alpha")
        self.spec = op.FileSpec("docs/a.txt", self.src, 1)

    def files(self) -> "set[str]":
        return set(self.stub.files.get(self.rid, {}))

    def delete(self, path: str, wait: int = 100, nonce: str = "d" * 16) -> None:
        seq = self.writer.read_store().next_seq()
        self.writer.write_record("delete", {"v": 1, "kind": "delete", "nonce": nonce, "seq": seq, "wait": wait, "machine": "person", "path": path, "layer": None})


class TheReport(_WithAStore):
    def test_before_the_wait_nothing_is_a_candidate_and_after_it_the_object_is_with_its_bytes_and_dates(self):
        r = self.writer.put([self.spec])
        digest = r.objects[0]
        self.delete("docs/a.txt")
        self.stub.clock = 1050
        before = self.hk.report()
        self.assertTrue(before.decided, before.refused)
        self.assertEqual(before.due, [])
        self.assertEqual(len(before.dates), 1)
        undo_until = before.dates[0]["undo_until"]
        self.assertEqual(before.dates[0]["bytes_may_go"], undo_until + 2 * ov.DRIFT)      # the undo date is a drift before the record's free-after
        self.stub.clock = undo_until + 2 * ov.DRIFT + 5
        after = self.hk.report()
        self.assertTrue(after.decided, after.refused)
        self.assertEqual(after.due, [digest])
        self.assertEqual(after.bytes_due, 5)
        self.assertEqual(after.disagreement, [])

    def test_the_run_is_judged_at_its_run_files_listed_time_not_this_machines_clock(self):
        """Round 19 (Gemini): every test's local clock *was* the stub's, so a housekeeper with a clock of its own survived all of them."""
        r = self.writer.put([self.spec])
        digest = r.objects[0]
        self.delete("docs/a.txt")
        hk_ahead = hk.Housekeeper(self.store, "m1", local_now=lambda: self.now() + 5000)       # inside the clock sanity bound, past the object's date
        self.stub.clock = 1000 + 100 + ov.DRIFT - 200
        report = hk_ahead.report()
        self.assertTrue(report.decided, report.refused)
        self.assertNotIn(digest, report.due, "the run was judged by this machine's clock")

    def test_it_writes_only_under_gc_runs_and_renames_and_deletes_nothing(self):
        self.writer.put([self.spec])
        self.delete("docs/a.txt")
        self.stub.clock = 1000 + 100 + ov.DRIFT + 10
        before = self.files()
        report = self.hk.report()
        self.assertTrue(report.decided)
        new = self.files() - before
        self.assertEqual(len(new), 2)
        self.assertTrue(all("/gc/runs/" in f for f in new), new)
        self.assertTrue(before <= self.files(), "nothing was deleted or renamed")
        self.assertEqual([p for p in report.wrote if not p.startswith("gc/runs/")], [])

    def test_a_dead_puts_objects_are_counted_as_reclaimed_from_puts_that_never_finished(self):
        self.stub.faults["upload_lost_answer"] = None
        hold = self.stub.pause("UPLOAD", "/layers/")
        import threading
        t = threading.Thread(target=lambda: self.writer.put([self.spec]))
        t.start()
        self.assertTrue(hold.reached.wait(10))
        self.stub.clock = 1000 + 100 + ov.DRIFT + 50          # the put died: its pending file expired long ago and nothing counts its object
        self.stub.pending_note = True
        hold.release()
        t.join(30)
        # a second, dead put: pending file written and never followed by a layer
        self.stub.files.setdefault(self.store.repo_id, {})[f"{self.store.root}/blobs/cc/{'c' * 64}"] = b"seeded"   # a dead put's object is in the store: one the store does not list is not due (round 21, GLM F7)
        dead = op.OverlayWriter(self.store, "m2", ttl=100, now=self.now)
        w, _ = dead.write_pending(99, ["c" * 64], 100)
        self.stub.clock = w.listed + 100 + ov.DRIFT + 5
        report = self.hk.report()
        self.assertTrue(report.decided, report.refused)
        self.assertIn("c" * 64, report.due)
        self.assertIn("c" * 64, report.dead_puts)


class TheRefusals(_WithAStore):
    def test_a_refusal_before_the_run_file_leaves_no_run_file(self):
        self.writer.put([self.spec])
        name = f"{self.store.root}/layers/0/0000000001-{'b' * 64}"
        self.stub.files[self.rid][name] = b"junk"
        before = self.files()
        report = self.hk.report()
        self.assertIn("layers/", report.refused)
        self.assertEqual(self.files(), before)
        self.assertEqual(report.run, "")

    def test_housekeeping_off_refuses_without_a_run_file(self):
        self.writer.put([self.spec])
        self.writer.write_record("setting", {"v": 1, "kind": "setting", "seq": 1, "nonce": "1" * 16, "name": "housekeeping", "value": "off", "machine": "m1"})
        before = self.files()
        report = self.hk.report()
        self.assertIn("off", report.refused)
        self.assertEqual(self.files(), before)

    def test_a_copied_store_refuses_before_any_run_file_and_needs_no_cache_to_notice(self):
        self.writer.put([self.spec])
        for key in [k for k in self.stub.files[self.rid] if "/layers/" in k]:
            self.stub.birth[(self.rid, key)] = 9_000_000               # the whole store was re-uploaded: every layer lists after its expires
        self.stub.clock = 9_000_100
        before = self.files()
        report = self.hk.report()
        self.assertIn("listed after their expires", report.refused)
        self.assertEqual(self.files(), before)

    def test_a_server_clock_that_stepped_back_refuses_after_the_run_file_and_still_writes_the_done_file(self):
        self.writer.put([self.spec])
        self.stub.clock = 500                                          # the run file will be listed before the newest file
        report = self.hk.report()
        self.assertIn("stepped back", report.refused)
        self.assertTrue(any(p.endswith(".json") for p in report.wrote))
        self.assertTrue(any(p.endswith(".done") for p in report.wrote))

    def test_the_history_guard_passes_for_full_history_and_refuses_for_too_short_or_unknown(self):
        self.assertTrue(hk.history_allows(-1, 7 * 86400)[0])
        self.assertTrue(hk.history_allows(30, 7 * 86400)[0])
        self.assertFalse(hk.history_allows(10, 7 * 86400)[0])
        self.assertFalse(hk.history_allows(0, 7 * 86400)[0])
        self.assertFalse(hk.history_allows(None, 7 * 86400)[0])


class TheTwoRoutesAgree(unittest.TestCase):
    """The deliberately dumb second route against the fast one, on random stores (round 15's gate, shipped).  **What the pair proves**: it is one rulebook written twice (the same
    ``any``, ``max``, ``+ drift``, ``(seq, id)`` order), so it catches a mistake in the fast route's machinery (the path index, ``prefixes``, ``hiding``, ``gone_layers``) and can
    never catch a wrong rule; the model is the rule's proof (round 18, GLM G3 and DeepSeek).  The family makes layer deletes and late layers, which 7 of 15 one-point mutations of
    the fast route needed to be killed.  (A delete record whose path is ``""`` would hide everything in the fast route and nothing in the slow one; ``encode`` refuses it.)"""

    def _store(self, layer_listed, layer_expires, record_listed, wait=5, by_layer=False):
        tree = {"": {"mtime_ns": 0, "entries": [["x", "f", 1, 0, 0, "a" * 64]]}}
        lobj = {"v": 1, "kind": "layer", "seq": 1, "parents": [], "expires": layer_expires, "machine": "m", "complete": [], "links": {"skipped": [], "followed": []}, "tree": tree}
        lp, ld, lrid = fmt.encode("layer", lobj)
        dobj = {"v": 1, "kind": "delete", "nonce": "1" * 16, "seq": 2, "wait": wait, "machine": "m", "path": None if by_layer else "x", "layer": lrid if by_layer else None}
        dp, dd, _ = fmt.encode("delete", dobj)
        return ov.load([(lp, layer_listed, ld), (dp, record_listed, dd)])

    def test_a_layer_listed_after_the_record_that_deletes_it_counts_from_the_layer(self):
        """K13's line: the deleted-layer branch frees from ``max(record, layer) + wait + drift``, not from the record alone."""
        st = self._store(layer_listed=100, layer_expires=10**6, record_listed=20, by_layer=True)
        self.assertNotIn("a" * 64, st.keep_set(104, drift=0)[1])        # 20 + 5 = 25 would say yes; 100 + 5 = 105 says not yet at 104
        self.assertIn("a" * 64, st.keep_set(105, drift=0)[1])
        self.assertEqual(st.keep_set(105, drift=0), st.keep_set_slow(105, drift=0))

    def test_a_late_layer_shows_nothing_and_still_keeps_what_it_names(self):
        st = self._store(layer_listed=50, layer_expires=10, record_listed=20)
        self.assertEqual(st.valid_layers(), [])
        self.assertIn("a" * 64, st.keep_set(1000, drift=0)[0])          # a copy or a sync gives a good layer a new time: it must never free its files
        self.assertEqual(st.keep_set(1000, drift=0), st.keep_set_slow(1000, drift=0))

    def test_on_random_stores_the_candidates_are_the_same(self):
        rnd = random.Random(2)
        paths = ["a", "d/x", "d/y", "d/e/z", "t"]
        for trial in range(300):
            files = []
            seq = 1
            for _ in range(rnd.randrange(1, 4)):
                chosen = sorted(rnd.sample(paths, rnd.randrange(1, 4)))
                chosen = [p for p in chosen if not any(q != p and (q.startswith(p + "/") or p.startswith(q + "/")) for q in chosen)]
                if not chosen:
                    continue
                tree: dict = {"": {"mtime_ns": 0, "entries": []}}
                for p in chosen:
                    parts = p.split("/")
                    for k in range(len(parts) - 1):
                        tree.setdefault("/".join(parts[:k + 1]), {"mtime_ns": 0, "entries": []})
                    parent = "/".join(parts[:-1])
                    tree[parent]["entries"].append([parts[-1], "f", 1, 0, 0, f"{rnd.randrange(1, 6):064x}"])
                for folder in list(tree):
                    if folder:
                        up = folder.rpartition("/")[0]
                        if not any(e[0] == folder.rpartition("/")[2] for e in tree[up]["entries"]):
                            tree[up]["entries"].append([folder.rpartition("/")[2], "d"])
                for node in tree.values():
                    node["entries"].sort(key=lambda e: e[0].encode())
                expires = 10**6 if rnd.random() < 0.8 else rnd.randrange(1, 20)          # a late layer: listed after its expires (round 18, GLM G3)
                obj = {"v": 1, "kind": "layer", "seq": seq, "parents": [], "expires": expires, "machine": "m", "complete": [], "links": {"skipped": [], "followed": []}, "tree": tree}
                files.append(("layer", obj, rnd.randrange(1, 50)))
                seq += 1
            for j in range(rnd.randrange(0, 3)):
                p = rnd.choice(paths + ["d"])
                files.append(("delete", {"v": 1, "kind": "delete", "nonce": f"{trial:04x}{j:012x}", "seq": seq, "wait": rnd.randrange(1, 30), "machine": "m", "path": p, "layer": None},
                              rnd.randrange(1, 80)))
                seq += 1
            if not files:
                continue
            enc = []
            for kind, obj, t in files:
                path, data, rid = fmt.encode(kind, obj)
                enc.append((kind, rid, path, data, t))
            layer_ids = [rid for kind, rid, *_ in enc if kind == "layer"]
            for j in range(rnd.randrange(0, 2)):                       # a layer delete, older or newer than its layer (the deleted-layer branch: K13's line)
                if layer_ids:
                    obj = {"v": 1, "kind": "delete", "nonce": f"{trial:04x}{j + 8:012x}", "seq": seq + 100 + j, "wait": rnd.randrange(1, 30), "machine": "m", "path": None,
                           "layer": rnd.choice(layer_ids)}
                    lp, ld, lrid = fmt.encode("delete", obj)
                    enc.append(("delete", lrid, lp, ld, rnd.randrange(1, 80)))
            for k, (kind, rid, *_rest) in enumerate(list(enc)):
                if kind == "delete" and rnd.random() < 0.4:
                    obj = {"v": 1, "kind": "undo", "nonce": f"{trial:04x}{k:012x}", "seq": 500 + k, "cancels": rid, "paths": rnd.choice(["all", ["d"], ["d/x"]]), "expires": 90,
                           "machine": "m"}
                    up, ud, _ = fmt.encode("undo", obj)
                    enc.append(("undo", "", up, ud, rnd.randrange(40, 100)))
            if rnd.random() < 0.5:
                pobj = {"v": 1, "kind": "pending", "nonce": f"{trial:016x}", "seq": 900, "ttl": rnd.randrange(1, 40), "for": "put", "machine": "m", "objects": [f"{rnd.randrange(1, 6):064x}"]}
                pp, pd, _ = fmt.encode("pending", pobj)
                enc.append(("pending", "", pp, pd, rnd.randrange(1, 60)))
            st = ov.load([(path, t, data) for _, _, path, data, t in enc])
            for now in (10, 40, 90, 200):
                for drift in (0, 5):
                    self.assertEqual(st.keep_set(now, drift=drift), st.keep_set_slow(now, drift=drift), f"trial {trial} now {now} drift {drift}")


if __name__ == "__main__":
    unittest.main()
