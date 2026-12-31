"""Round 22 repairs of housekeeping slice 2 and the folder-id read (DESIGN_REVIEW_TRIAGE_R22.md; Opus's probes F1 to F4b, ported).  Each test asserts what the design promises; the
first four were red on a7394fe.  Run with ``unittest``, not pytest."""

from __future__ import annotations

import json
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from _limits import limited  # noqa: E402
from test_overlay_gc import _Slice2  # noqa: E402

from git_remote_seafile.blob import overlay as ov  # noqa: E402
from git_remote_seafile.blob import overlay_hk as gc_mod  # noqa: E402
from git_remote_seafile.blob import overlay_gc as gc  # noqa: E402
from git_remote_seafile.blob import overlay_put as op  # noqa: E402
from git_remote_seafile.blob import runs  # noqa: E402
from git_remote_seafile.client import SeafileAPIError  # noqa: E402


def done_body(case, run):
    raw = case.stub.files[case.rid].get(f"{case.store.root}/gc/runs/{run}.done")
    return None if raw is None else json.loads(raw)


class F1_AFailureAfterTheFirstTombstoneWritesADoneFile(_Slice2):
    """Module text: 'a run that cannot prove its re-read is dead (no .done)'.  report() catches StoreError/SeafileAPIError
    from _quarantine like a refusal *before* any tombstone and writes the done file with an EMPTY body."""

    def test_a_network_error_on_the_settle_root(self):
        h = self.put_and_delete()
        self.due_time()
        real = self.hk.writer.unproved_root
        state = {"renamed": False}
        real_rename = self.hk.client.rename_entry_result

        def rename(repo, old, new, *a, **k):
            out = real_rename(repo, old, new, *a, **k)
            if ".gc-" in new:
                state["renamed"] = True
            return out

        def root():
            if state["renamed"]:
                raise SeafileAPIError("connection reset (one blip after the renames)")
            return real()

        self.hk.client.rename_entry_result = rename          # type: ignore[method-assign]
        self.hk.writer.unproved_root = root                     # type: ignore[method-assign]
        report = self.hk.free()
        self.assertEqual(self.tombstones_of(h), [f"{h}.gc-{report.run}00"], "precondition: the tombstone exists")
        body = done_body(self, report.run)
        self.assertIsNone(body, f"FINDING F1: a run that made a tombstone and never re-read wrote a done file {body!r}; "
                                f"report.dead={report.dead}, refused={report.refused!r}.  It is now neither adoptable (it has a done file) "
                                "nor in any done body (later inventories skip its folder)")


class F2_TheOwnRescueTrustsAnUnprovedListing(_Slice2):
    """The rescue of THIS run's tombstones goes through _inventory and store._listing(fresh=True), neither proved; a lagging
    replica that still shows the object under its own name makes the rescue skip it with no note and no 'unrescued'."""

    def test_a_lagging_fanout_listing_during_the_rescue(self):
        h = self.put_and_delete()
        self.due_time()
        other = op.OverlayWriter(self.store, "m2", ttl=100, now=self.now)
        real_rename = self.hk.client.rename_entry_result
        snap = {}

        def rename(repo, old, new, *a, **k):
            if h in old and ".gc-" in new and not snap:
                snap["s"] = self.stub.snapshot()                    # the replica's state: the object under its own name
            out = real_rename(repo, old, new, *a, **k)
            if h in old and ".gc-" in new:
                other.write_pending(7, [h], 100)                    # a put names it after the tombstone (the classic rescue case)
            return out

        real_read = gc._read_through

        def read_then_lag(hk, root):
            st = real_read(hk, root)                                # the proved re-read sees the pending file ...
            folder = f"{self.store.root}/blobs/{h[:2]}"
            self.stub.lagging_replica(snap["s"], lambda p, a: p == folder)   # ... and the rescue's unproved listing of the folder lags
            return st

        self.hk.client.rename_entry_result = rename           # type: ignore[method-assign]
        gc._read_through = read_then_lag                      # type: ignore[assignment]
        try:
            report = self.hk.free()
        finally:
            gc._read_through = real_read                      # type: ignore[assignment]
            self.stub.lag.clear()
        self.assertTrue(report.decided, report.refused)
        named = [n for n in report.notes if "could not be brought back" in n]
        self.assertTrue(h in report.rescued or named,
                        f"FINDING F2: an object a proved reading names stays a tombstone ({self.tombstones_of(h)}), rescued={report.rescued}, "
                        f"no 'could not be brought back' note: notes={report.notes}; done body={done_body(self, report.run)}")


class F3_ADeadRunIsAdoptedEveryRunForever(_Slice2):
    """A dead run keeps its run file and never gets a done file: every later run lists it as adoptable, so _folders_to_list returns
    None (every fan-out folder) and the adoption inventory lists every folder again: two full inventories per run, for ever."""

    def test_the_cost_of_one_dead_run(self):
        self.allow_deletes()
        self.put_and_delete()
        self.due_time()
        dead = "d" * 16
        self.stub.files[self.rid][f"{self.store.root}/gc/runs/{dead}.json"] = b'{"run":"dddddddddddddddd","due":[],"mode":"auto"}'
        self.stub.birth[(self.rid, f"{self.store.root}/gc/runs/{dead}.json")] = 1000
        for i in range(30):                                        # 30 more fan-out folders with an object each (nothing due in them)
            self.stub.files[self.rid][f"{self.store.root}/blobs/{i:02x}/{i:02x}" + "0" * 62] = b"x"
        self.stub.clock += gc.BUDGET + ov.DRIFT + 10
        counts = []
        for _ in range(3):
            self.stub.log.clear()
            r = self.hk.free()
            self.assertTrue(r.decided, r.refused)
            counts.append(sum(1 for m, p in self.stub.log if m == "GET" and "/dir/" in p and f"p={self.store.root}/blobs" in p))
            self.stub.clock += 3600
        self.assertNotIn(dead, runs.runs(self.store), "the dead run was closed and its files removed by the first run that adopted it")
        self.assertLessEqual(counts[-1], 6, "blobs/ and the one folder an earlier done body names, twice at most; ")
        self.assertLess(counts[-1], 20, f"FINDING F3: listings of blobs/ per run with one dead run and nothing due: {counts} (31 fan-out folders); "
                                        "they never go down: no rule retires a dead run")


class F4_D95_AnEqualTopIdHidesAStaleShard(_Slice2):
    """read_store records each folder's OWN oid; stale_reads skips a top folder whose id equals the root's entry.  When the top
    listing is new and one shard's listing came from a lagging replica, the top id matches and the stale shard is never re-checked."""

    def test_a_layer_missed_through_a_lagging_shard(self):
        a = self.work / "a.txt"
        a.write_bytes(b"alpha")
        first = self.writer.put([op.FileSpec("docs/a.txt", a, 1)])
        self.assertTrue(first.stored)
        snap = self.stub.snapshot()
        b = self.work / "b.txt"
        b.write_bytes(b"beta")
        second = op.OverlayWriter(self.store, "m2", ttl=100, now=self.now).put([op.FileSpec("docs/b.txt", b, 1)])
        self.assertTrue(second.stored)
        shard = second.layer.path.split("/")[1]
        self.assertEqual(first.layer.path.split("/")[1], shard, "precondition: both layers in one shard")
        folder = f"{self.store.root}/layers/{shard}"
        w = op.OverlayWriter(self.store, "m3", ttl=100, now=self.now)
        real = w._listing

        def listing(rel):                                     # the read's listing of the shard alone is served by a lagging replica
            if rel == f"layers/{shard}":
                self.stub.lagging_replica(snap, lambda p, a: p == folder)
                try:
                    return real(rel)
                finally:
                    self.stub.lag.clear()
            return real(rel)

        w._listing = listing                                  # type: ignore[method-assign]
        st = w.read_store()
        seen = {x.id for x in st.valid_layers()}
        self.assertNotIn(second.layer.id, seen, "precondition: the read missed the second layer")
        root = w.unproved_root()
        missed = w.stale_reads(st, root, all_shards=True)
        self.assertTrue(missed, f"FINDING F4: stale_reads found nothing although the read missed {second.layer.path}: "
                                f"ids={ {k: v for k, v in st.folder_ids.items() if k.startswith('layers')} }, root's layers id={root.entry('layers').get('id')}")


class F4b_TheHousekeeperDecidesFromTheSameHole(_Slice2):
    """The same hole in the housekeeper: its read (dirs=False) lists a shard from a lagging replica, _attempt's stale_reads skips layers/
    (equal id), and an object a valid layer names is DUE.  In tombstone mode it is renamed; the proved re-read then rescues it."""

    def test_an_object_a_layer_names_is_due(self):
        h = self.put_and_delete()                              # layer 1 names docs/a.txt; the delete hides it
        snap = self.stub.snapshot()
        c = self.work / "c.txt"
        c.write_bytes(b"alpha")                                # the same bytes under another path: layer 2 names h
        r2 = op.OverlayWriter(self.store, "m2", ttl=100, now=self.now).put([op.FileSpec("docs/c.txt", c, 1)])
        self.assertTrue(r2.stored, r2.why)
        shard = r2.layer.path.split("/")[1]
        folder = f"{self.store.root}/layers/{shard}"
        self.due_time()
        w = self.hk.writer
        real = w._listing
        lagged = {"n": 0}

        def listing(rel):
            if rel == f"layers/{shard}" and lagged["n"] == 0:  # only the first read (step 0) lags; every proved listing is live
                lagged["n"] += 1
                self.stub.lagging_replica(snap, lambda p, a: p == folder)
                try:
                    return real(rel)
                finally:
                    self.stub.lag.clear()
            return real(rel)

        w._listing = listing                                   # type: ignore[method-assign]
        report = self.hk.free()
        self.assertNotIn(h, report.due, "FINDING F4b: an object a valid layer names was decided due (the read missed layer 2 and the proved root did not catch it)")
        self.assertTrue(report.decided, report.refused)                 # round 22, D122: it decides from the read plus what the proved root showed, it does not refuse
        self.assertEqual(report.tombstoned, [], "nothing was renamed")
        self.assertEqual(self.names_in(h), [h])


class TheReReadIsNotAClockCheck(_Slice2):
    """The first run on a real server (a throwaway CE 13.0.29 container): the re-read refused because a put had written a file a second after the run file, and sent every tombstone
    back.  A newer file is not a clock that stepped back; the keep set decides, and only what a reading names goes back."""

    def test_a_put_that_lands_after_the_run_file_does_not_send_every_tombstone_back(self):
        h = self.put_and_delete()
        k = self.put_and_delete("k.txt", b"kappa")                    # a second due object the put does not name
        self.due_time()
        other = op.OverlayWriter(self.store, "m2", ttl=100, now=self.now)
        real = self.hk.client.rename_entry_result

        def rename_then_a_later_put(repo, old, new, *a, **kw):
            out = real(repo, old, new, *a, **kw)
            if h in old and ".gc-" in new:
                self.stub.clock = (self.stub.clock or 0) + 1          # a file listed after the run file
                other.write_pending(7, [h], 100)
            return out

        self.hk.client.rename_entry_result = rename_then_a_later_put  # type: ignore[method-assign]
        report = self.hk.free()
        self.assertTrue(report.decided, report.refused)
        self.assertEqual(report.rescued, [h], "only the object a reading names goes back")
        self.assertFalse(any("re-read refused" in n for n in report.notes), report.notes)
        self.assertEqual(len(self.tombstones_of(k)), 1, "the other tombstone stays")


class TheHeldRead(_Slice2):
    """D122 (round 22, GLM F4): a record that lands between the housekeeper's read and its root no longer refuses the run (45 of 45 refusals beside a writer were stale reads)."""

    def test_a_put_that_lands_after_the_read_is_decided_from_the_held_read(self):
        h = self.put_and_delete()
        self.due_time()
        other = op.OverlayWriter(self.store, "m2", ttl=100, now=self.now)
        real = self.hk.writer.write_named
        landed: dict = {}

        def write_then_a_put_lands(folder, name, data):
            out = real(folder, name, data)
            if name.endswith(".json") and not landed:                   # the run file is written; a put lands before the root that proves the read
                landed["r"] = other.put([self.file_spec("z.txt", b"zeta")])
            return out

        self.hk.writer.write_named = write_then_a_put_lands            # type: ignore[method-assign]
        report = self.hk.free()
        self.assertTrue(landed["r"].stored)
        self.assertTrue(report.decided, report.refused)
        self.assertEqual(report.tombstoned, [h], "the due object is still quarantined: the put did not name it")

    def test_an_object_the_landing_put_names_is_not_decided_due(self):
        h = self.put_and_delete()
        self.due_time()
        other = op.OverlayWriter(self.store, "m2", ttl=100, now=self.now)
        real = self.hk.writer.write_named

        def write_then_a_put_of_the_same_bytes(folder, name, data):
            out = real(folder, name, data)
            if name.endswith(".json"):
                other.put([self.file_spec("again.txt", b"alpha")])        # the same bytes as the deleted file: layer 2 names the object
            return out

        self.hk.writer.write_named = write_then_a_put_of_the_same_bytes  # type: ignore[method-assign]
        report = self.hk.free()
        self.assertTrue(report.decided, report.refused)
        self.assertNotIn(h, report.due, "the held read includes the landed layer, which names the object")
        self.assertEqual(self.names_in(h), [h])

    def file_spec(self, name: str, data: bytes) -> "op.FileSpec":
        p = self.work / name
        p.write_bytes(data)
        return op.FileSpec(f"docs/{name}", p, 1)


class TheRowsAndTheRunFiles(_Slice2):
    """D121 (round 22, GLM F1, F2, F3)."""

    def test_the_undo_date_is_a_drift_before_the_records_free_after(self):
        h = self.put_and_delete()
        self.due_time()
        row = self.hk.free().dates[0]
        self.assertEqual(row["undo_until"], 1000 + 100 - ov.DRIFT, "an undo record counts only if listed a drift before free-after (D102)")
        self.assertIsNotNone(h)

    def test_a_row_that_frees_nothing_prints_no_date(self):
        a = self.work / "a.txt"
        a.write_bytes(b"alpha")
        twin = self.work / "b.txt"
        twin.write_bytes(b"alpha")
        self.writer.put([op.FileSpec("docs/a.txt", a, 1), op.FileSpec("docs/b.txt", twin, 1)])
        self.delete("docs/a.txt")                                       # b.txt still holds the same bytes
        self.due_time()
        row = self.hk.free().dates[0]
        self.assertEqual((row["objects"], row["bytes"]), (0, 0))
        for k in ("bytes_may_go", "last_bytes_may_go", "space_back", "last_space_back"):
            self.assertIsNone(row[k], k)

    def test_a_run_that_left_nothing_is_pruned_a_grace_later(self):
        self.writer.put([self.spec])
        first = self.hk.free()                                        # nothing due: a body of no tombstones
        self.assertEqual(done_body(self, first.run), {"tombstones": {}, "adopted": [], "swept": True})
        self.stub.clock += gc_mod.GRACE + 100
        second = self.hk.free()
        self.assertTrue(second.decided, second.refused)
        self.assertNotIn(first.run, runs.runs(self.store))

    def test_a_run_that_left_a_tombstone_keeps_its_files_until_a_run_adopts_it(self):
        h = self.put_and_delete()
        self.due_time()
        first = self.hk.free()
        self.assertEqual(first.tombstoned, [h])
        self.stub.clock += 7 * 86400 + 100
        self.stub.faults["keep_days"] = 3                               # a blocked run adopts nothing a finished run left
        self.assertTrue(self.hk.free().blocked)
        self.assertIn(first.run, runs.runs(self.store), "its tombstone needs its run file")
        self.stub.faults.pop("keep_days")
        self.assertEqual(self.hk.free().adopted, [h])
        self.assertNotIn(first.run, runs.runs(self.store))


class TheDeadRunsAreClosed(_Slice2):
    """F3: a run that adopted a dead run to its last tombstone names it in its done body, and is not adopted again."""

    def dead_with(self, n: int, listed: int = 1000) -> "tuple[str, list[str]]":
        dead = "d" * 16
        hashes = []
        for i in range(n):
            h = self.put_and_delete(f"f{i}.txt", f"data {i}".encode())
            hashes.append(h)
        self.due_time()
        self.stub.files[self.rid][f"{self.store.root}/gc/runs/{dead}.json"] = b'{"run":"dddddddddddddddd","due":[],"mode":"auto"}'
        self.stub.birth[(self.rid, f"{self.store.root}/gc/runs/{dead}.json")] = listed
        for h in hashes:
            self.stub.files[self.rid][self.blob(h) + f".gc-{dead}"] = self.stub.files[self.rid].pop(self.blob(h))
            self.stub.birth[(self.rid, self.blob(h) + f".gc-{dead}")] = listed
        self.stub.clock += gc.BUDGET + ov.DRIFT + 10
        return dead, hashes

    def test_adopted_to_the_last_tombstone_it_is_named_and_never_adopted_again(self):
        self.allow_deletes()                                            # a refused delete is a leftover of this run, adopted again by the next
        dead, hashes = self.dead_with(2)
        first = self.hk.free()
        self.assertEqual(sorted(first.adopted), sorted(hashes))
        self.assertEqual(done_body(self, first.run)["adopted"], [dead])
        self.stub.clock += 60
        self.stub.log.clear()
        second = self.hk.free()
        self.assertTrue(second.decided, second.refused)
        self.assertEqual(second.adopted, [], "the dead run is closed")
        folders = {p.split(f"p={self.store.root}/blobs/")[1].split("&")[0] for m, p in self.stub.log if m == "GET" and "/dir/" in p and f"p={self.store.root}/blobs/" in p}
        self.assertLessEqual(len(folders), 2, f"only the folders the earlier done body names, not every one: {sorted(folders)}")

    @limited(20)
    def test_a_dead_run_with_more_than_a_batch_is_not_closed_until_the_last_one(self):
        self.allow_deletes()
        dead, hashes = self.dead_with(20 + 3)
        first = self.hk.free()
        self.assertEqual(len(first.adopted), 20)
        self.assertEqual(done_body(self, first.run)["adopted"], [], "three tombstones are left under the dead run's suffix")
        self.stub.clock += 60
        second = self.hk.free()
        self.assertEqual(len(second.adopted), 3)
        self.assertEqual(done_body(self, second.run)["adopted"], [dead])


class TheLimitsAndTheBudget(_Slice2):
    def test_an_object_over_the_byte_limit_is_skipped_not_taken_alone(self):
        h = self.put_and_delete()
        self.due_time()
        real = gc.BATCH_BYTES
        gc.BATCH_BYTES = 3                                            # "alpha" is 5 bytes
        try:
            report = self.hk.free()
        finally:
            gc.BATCH_BYTES = real
        self.assertEqual(report.tombstoned, [])
        self.assertEqual(self.names_in(h), [h])

    def test_a_run_past_its_budget_before_the_rescue_is_dead(self):
        h = self.put_and_delete()
        self.due_time()
        other = op.OverlayWriter(self.store, "m2", ttl=100, now=self.now)
        clock = {"t": 0.0}
        self.hk.local_now = lambda: float(self.stub.clock or 0) + clock["t"]
        real = self.hk.client.rename_entry_result

        def rename_then_late(repo, old, new, *a, **k):
            out = real(repo, old, new, *a, **k)
            if h in old and ".gc-" in new:
                other.write_pending(7, [h], 100)                      # a reading names it: the rescue is due
                clock["t"] = gc.BUDGET + 30                           # and the run has used its time
            return out

        self.hk.client.rename_entry_result = rename_then_late         # type: ignore[method-assign]
        report = self.hk.free()
        self.assertTrue(report.dead, report.refused)
        self.assertFalse(any(p.endswith(".done") for p in report.wrote))
        self.assertEqual(len(self.tombstones_of(h)), 1, "a later run adopts it")

    def test_the_batchs_folder_stays_in_the_done_body_when_a_rename_lands_late(self):
        h = self.put_and_delete()
        self.due_time()
        self.stub.faults["rename_lost"] = h[:8]
        self.stub.faults["rename_lost_twice"] = 1
        report = self.hk.free()
        self.assertIn(h[:2], done_body(self, report.run)["tombstones"])


if __name__ == "__main__":
    unittest.main()
