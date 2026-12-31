"""Housekeeping slice 3b (git_remote_seafile/blob/overlay_gc.py ``_delete_expired_pending`` and the housekeeper's ``_remove_closed``; DESIGN_REVIEW_TRIAGE_R18.md D38): the two files of a finished run go once
a later run adopted its last tombstone (round 26, ONE: no grace), and the pending files of puts that ended a grace ago are deleted.  Run with ``unittest``, not pytest."""

from __future__ import annotations

import json
import pathlib
import sys
import unittest
import unittest.mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from _limits import limited  # noqa: E402
from test_overlay_gc3a import _Auto  # noqa: E402

from git_remote_seafile.blob import overlay_gc as gc  # noqa: E402
from git_remote_seafile.blob import overlay_hk as hk  # noqa: E402
from git_remote_seafile.blob import overlay_put as op  # noqa: E402
from git_remote_seafile.blob import runs  # noqa: E402
from git_remote_seafile.client import SeafileAPIError  # noqa: E402


class TheRunFiles(_Auto):
    def run_files(self, run: str) -> "list[str]":
        prefix = f"{self.store.root}/gc/runs/"
        return sorted(k[len(prefix):] for k in self.stub.files[self.rid] if k.startswith(prefix + run))

    def test_a_finished_run_whose_tombstones_are_all_deleted_loses_its_two_files(self):
        h, first = self.first_run()
        self.assertEqual(self.run_files(first.run), [f"{first.run}.done", f"{first.run}.json"])
        second = self.hk.free()
        self.assertEqual(second.deleted, [f"{h}.gc-{second.run}00"])
        self.assertEqual(second.removed_runs, [first.run])
        self.assertEqual(self.run_files(first.run), [])

    def test_the_own_run_keeps_its_files_and_the_adopted_run_loses_them(self):
        h, first = self.first_run()
        second = self.hk.free()
        self.assertEqual(second.removed_runs, [first.run])
        self.assertEqual(len(self.run_files(second.run)), 2)

    def test_a_run_whose_tombstone_a_reading_names_is_adopted_and_the_object_comes_back(self):
        h, first = self.first_run()
        self.writer.write_pending(99, [h], 100)                         # a reading names the object and only the tombstone holds it: the rescue brings it back
        second = self.hk.free()
        self.assertEqual((second.deleted, second.rescued), ([], [h]))
        self.assertEqual(self.names_in(h), [h])
        self.assertEqual(self.run_files(first.run), [], "its tombstone is under this run's suffix no more: nothing of it is left to adopt")

    def test_a_duplicate_does_not_pin_its_runs_files(self):
        """Opus F-D (round 23): a duplicate tombstone beside a present object kept its run's files for ever; slice 3c deletes it, so the run's files go too."""
        h, first = self.first_run()
        self.after_a_grace()
        again = self.work / "again.txt"
        again.write_bytes(b"alpha")
        self.writer.put([op.FileSpec("docs/again.txt", again, 1)])
        second = self.hk.free()
        self.assertEqual(second.removed_runs, [first.run])
        self.assertEqual(self.run_files(first.run), [])

    def test_a_pass_stopped_by_the_limit_leaves_the_rest_for_the_next_run(self):
        for i in range(3):
            self.put_and_delete(f"g{i}.txt", f"data {i}".encode())
        self.due_time()
        first = self.leave()
        real = gc.BATCH_BYTES
        gc.BATCH_BYTES = 6
        try:
            second = self.hk.free()
            self.assertEqual(len(second.deleted), 1)
            self.assertEqual(len(second.adopted), 3, "all three were adopted; the byte limit stopped the delete")
            third = self.hk.free()                                     # the next runs adopt what is left and delete it
            fourth = self.hk.free()
        finally:
            gc.BATCH_BYTES = real
        self.assertEqual(len(second.deleted) + len(third.deleted) + len(fourth.deleted), 3)
        self.assertEqual(self.run_files(first.run), [])
        self.assertEqual([n for n in self.stub.files[self.rid] if ".gc-" in n.rsplit("/", 1)[-1] and "/blobs/" in n], [])

    def test_a_failed_delete_leaves_the_files(self):
        h, first = self.first_run()
        real = self.hk.client.batch_delete_files
        from git_remote_seafile.client import SeafileAPIError

        def failing(repo, parent, names, *a, **k):
            raise SeafileAPIError("down")

        self.hk.client.batch_delete_files = failing                       # type: ignore[method-assign]
        second = self.hk.free()
        self.assertEqual(second.deleted, [])
        self.assertEqual(self.tombstones_of(h), [f"{h}.gc-{second.run}00"], "adopted by this run, whose done body lists it: the next run finds it")
        self.hk.client.batch_delete_files = real                          # type: ignore[method-assign]
        third = self.hk.free()
        self.assertEqual(third.deleted, [f"{h}.gc-{third.run}00"])
        self.assertEqual(self.tombstones_of(h), [])

    def test_the_two_files_go_the_run_file_first(self):
        h, first = self.first_run()
        order = []
        real = self.hk.client.delete_file_checked

        def watching(repo, path, *a, **k):
            order.append(path.rsplit("/", 1)[1])
            return real(repo, path, *a, **k)

        self.hk.client.delete_file_checked = watching                     # type: ignore[method-assign]
        self.hk.free()
        mine = [n for n in order if n.startswith(first.run)]
        self.assertEqual(mine, [f"{first.run}.json", f"{first.run}.done"], "a run file alone looks dead; a done file alone does not")


class ARefusedDeleteInFree(_Auto):
    def test_it_is_counted_and_said(self):
        h, first = self.first_run()
        with unittest.mock.patch.object(self.hk.client, "delete_file_checked", side_effect=SeafileAPIError("HTTP 403")):
            report = self.hk.free()
        self.assertEqual(report.removed_runs, [])
        self.assertGreaterEqual(report.refused_deletes, 1, report.notes)
        self.assertIn("a closed run's files were not removed", "\n".join(report.notes))


class TheExpiredPendingFiles(_Auto):
    def pending_names(self) -> "list[str]":
        prefix = f"{self.store.root}/pending/"
        return sorted(k[len(prefix):] for k in self.stub.files[self.rid] if k.startswith(prefix))

    def dead_put(self) -> None:
        self.writer.write_pending(99, ["c" * 64], 100)                    # a put that never finished: ttl 100 from the listed time

    def test_a_pending_file_past_expiry_drift_and_grace_is_deleted_by_name(self):
        self.dead_put()
        self.assertEqual(len(self.pending_names()), 1)
        self.stub.clock += 100 + hk.ov.DRIFT + hk.GRACE + 10
        report = self.hk.free()
        self.assertTrue(report.decided, report.refused)
        self.assertEqual(len(report.pending_deleted), 1)
        self.assertEqual(self.pending_names(), [])

    def test_a_pending_file_stays_while_one_of_its_objects_is_due(self):
        """The rule itself: over whole runs the renames and the time budget hide it."""
        self.dead_put()
        self.stub.clock += 100 + hk.ov.DRIFT + hk.GRACE + 10
        for due, left in (({"c" * 64}, 1), ({"d" * 64}, 0)):
            gc._delete_expired_pending(self.hk, self.writer.read_store(), gc.Outcome(), int(self.stub.clock), due, set(), lambda: False)
            self.assertEqual(len(self.pending_names()), left, due)

    def test_a_pending_file_stays_while_an_object_it_names_is_still_waiting_to_be_quarantined(self):
        """Round 24 (Opus): a dead put of more objects than the runs of one grace can quarantine; deleting its pending file first left the rest named by nothing and never freed."""
        import hashlib
        from git_remote_seafile.blob import overlay as ov
        keep = self.work / "keep.txt"
        keep.write_bytes(b"visible")
        self.writer.put([op.FileSpec("keep.txt", keep, 1)])
        shas = []
        for i in range(45):
            data = f"dead put object {i}".encode()
            sha = hashlib.sha256(data).hexdigest()
            path = f"{self.store.root}/blobs/{sha[:2]}/{sha}"
            self.stub.files[self.rid][path] = data
            self.stub.birth[(self.rid, path)] = self.stub.clock or 1000
            shas.append(sha)
        self.writer.write_pending(50, shas, 100)
        self.stub.clock += 100 + ov.DRIFT + 10
        for k in range(8):
            self.hk.free()
            self.stub.clock += hk.GRACE + 100 if k in (0, 2) else 60
        left = [x for x in shas if any(k.endswith("/" + x) for k in self.stub.files[self.rid])]
        self.assertEqual(left, [], "every object of the dead put was quarantined and then freed")
        self.stub.clock += hk.GRACE + 100
        self.hk.free()
        self.stub.clock += 60
        self.hk.free()
        self.assertEqual(self.pending_names(), [], "the pending file goes once nothing it names is waiting")

    def test_before_the_grace_it_stays_and_an_unexpired_one_is_never_touched(self):
        self.dead_put()
        self.stub.clock += 100 + hk.ov.DRIFT + 10                         # expired, the grace not yet over
        self.assertEqual(self.hk.free().pending_deleted, [])
        self.assertEqual(len(self.pending_names()), 1)

    def test_an_undo_pending_file_is_left(self):
        self.writer.write_pending(98, ["d" * 64], 100, kind="undo")
        self.stub.clock += 100 + hk.ov.DRIFT + hk.GRACE + 10
        self.assertEqual(self.hk.free().pending_deleted, [])
        self.assertEqual(len(self.pending_names()), 1)

    @limited(20)
    def test_at_most_twenty_a_run(self):
        for i in range(25):
            self.writer.write_pending(100 + i, [f"{i:064x}"], 100)
        self.stub.clock += 100 + hk.ov.DRIFT + hk.GRACE + 10
        self.assertEqual(len(self.hk.free().pending_deleted), 20)
        self.assertEqual(len(self.pending_names()), 5)


class TheRound23Fixes(_Auto):
    """Opus, round 23 (F-A, F-B): a leaked tombstone is one no run's files or done body lists any more."""

    def test_a_lost_adoption_rename_does_not_close_the_dead_run(self):
        h = self.put_and_delete()
        self.due_time()
        dead = "d" * 16
        root = self.store.root
        self.stub.files[self.rid][f"{root}/gc/runs/{dead}.json"] = b'{"run":"dddddddddddddddd","due":[],"mode":"auto"}'
        self.stub.files[self.rid][self.blob(h) + f".gc-{dead}"] = self.stub.files[self.rid].pop(self.blob(h))
        self.stub.birth[(self.rid, f"{root}/gc/runs/{dead}.json")] = 1000
        self.stub.birth[(self.rid, self.blob(h) + f".gc-{dead}")] = 1000
        self.after_a_grace()
        self.stub.faults["rename_lost"] = f".gc-{dead}"                  # the adoption rename is answered and moves nothing, once
        r = self.hk.free()
        self.assertEqual(self.names_in(h), [f"{h}.gc-{dead}"], "setup: the rename did not land")
        self.assertIn(dead, runs.runs(self.store), "the dead run's files stay while its tombstone is under its suffix")
        self.after_a_grace()
        r2 = self.hk.free()                                           # a later run adopts it again
        self.assertEqual(r2.adopted, [h], (r.notes, r2.notes))
        self.assertNotIn(dead, runs.runs(self.store))

    def test_a_folder_listing_that_disagrees_with_its_parent_is_not_whole(self):
        h = self.put_and_delete()
        self.due_time()
        before = self.stub.snapshot()                                   # the fan-out folder as it was before the tombstone existed
        first = self.leave()
        self.assertEqual(first.tombstoned, [h])
        folder = f"{self.store.root}/blobs/{h[:2]}"
        window = {"on": False}
        self.stub.lagging_replica(before, lambda p, actor: window["on"] and p == folder)
        real = gc._inventory_whole

        def wrapped(*a, **k):                                           # the lag sits on the adoption's inventory of this one folder
            window["on"] = True
            try:
                return real(*a, **k)
            finally:
                window["on"] = False

        gc._inventory_whole = wrapped
        try:
            second = self.hk.free()
        finally:
            gc._inventory_whole = real
            self.stub.lag.clear()
        self.assertNotIn(first.run, second.removed_runs)
        self.assertIn(first.run, runs.runs(self.store))

    def test_a_run_that_only_closed_a_dead_run_holds_nothing(self):
        """Gemini 1.3.5 (2): such a run's two files were never removed."""
        name = "e" * 16
        self.stub.files[self.rid][f"{self.store.root}/gc/runs/{name}.done"] = b'{"adopted": ["dddddddddddddddd"], "tombstones": {}}'
        self.assertTrue(self.hk._left_nothing(name))
        self.stub.files[self.rid][f"{self.store.root}/gc/runs/{name}.done"] = b'{"adopted": [], "tombstones": {"8e": ["' + b"a" * 64 + b'"]}}'
        self.assertFalse(self.hk._left_nothing(name))

    def test_a_run_file_name_with_spaces_or_brackets_is_not_a_run(self):
        """Gemini 1.3.2: ``a (1) (2).json`` was read as the run ``a (1)``."""
        self.assertIsNone(runs._RUN_FILE.match("a (1) (2).json"))
        m = runs._RUN_FILE.match("0123456789abcdef (1).done")
        self.assertEqual((m.group("run"), m.group("kind")), ("0123456789abcdef", "done"))

    def test_the_delete_pass_stops_at_the_time_budget(self):
        h, first = self.first_run()
        real, clock, late = gc._delete_own, self.hk.local_now, [0.0]
        self.hk.local_now = lambda: clock() + late[0]

        def entered(*args):                                              # the time is over when the delete loop starts, and not before: the renames were made
            late[0] = gc.BUDGET + 1
            return real(*args)

        with unittest.mock.patch.object(gc, "_delete_own", entered):
            second = self.hk.free()
        self.assertTrue(late[0], "the delete pass was not reached")
        self.assertEqual(second.adopted, [h])
        self.assertEqual(second.deleted, [])
        done = json.loads(self.stub.files[self.rid][f"{self.store.root}/gc/runs/{second.run}.done"])
        self.assertEqual(done["tombstones"], {h[:2]: [h]}, "the next run is told of it")
        self.assertEqual(self.names_in(h), [f"{h}.gc-{second.run}00"], "the bytes are there still, for the next run")
        late[0] = 0.0
        self.assertEqual(len(self.hk.free().deleted), 1)


class TheHeldReadChecksAgain(_Auto):
    """Round 23 (Gemini 1.3.3): what a record that lands between the housekeeper's first read and its root changes is checked again."""

    def other(self):
        return op.OverlayWriter(self.store, "m2", ttl=100, now=lambda: float(self.stub.clock or 0))

    def inject_when_the_run_file_is_written(self, act) -> None:
        real = self.hk.writer.write_named
        done = {"n": 0}

        def wrapped(folder, name, data):
            if name.endswith(".json") and not done["n"]:
                done["n"] = 1
                self.stub.clock += 5
                act()
            return real(folder, name, data)

        self.hk.writer.write_named = wrapped                              # type: ignore[method-assign]

    def test_the_wait_of_a_whole_layers_delete_counts_until_it_is_undone(self):
        self.stub.faults["keep_days"] = 15
        first = self.work / "l.txt"
        first.write_bytes(b"a layer")
        layer = self.writer.put([op.FileSpec("l.txt", first, 1)]).layer
        self.put_and_delete()
        o = self.other()
        gone = o.write_record("delete", {"v": 1, "kind": "delete", "nonce": "8" * 16, "seq": o.read_store().next_seq(), "wait": 30 * 86400, "machine": "m2", "path": None, "layer": layer.id})
        self.due_time()
        self.assertTrue(self.hk.free().blocked)
        o.write_record("undo", {"v": 1, "kind": "undo", "nonce": "9" * 16, "seq": o.read_store().next_seq(), "machine": "m2", "cancels": gone.id, "paths": "all", "expires": int(self.stub.clock) + 90 * 86400})
        self.assertFalse(self.hk.free().blocked, "a delete taken back still asks for its wait")

    def test_a_longer_wait_that_lands_after_the_first_read_blocks_the_free(self):
        self.stub.faults["keep_days"] = 15
        self.put_and_delete()
        self.due_time()

        def long_wait():
            o = self.other()
            seq = o.read_store().next_seq()
            o.write_record("delete", {"v": 1, "kind": "delete", "nonce": "8" * 16, "seq": seq, "wait": 30 * 86400, "machine": "m2", "path": "docs/other", "layer": None})

        self.inject_when_the_run_file_is_written(long_wait)
        report = self.hk.free()
        self.assertTrue(report.blocked, report.notes)

    def test_a_folder_inside_a_shard_is_counted_as_an_invalid_file_by_the_held_read(self):
        self.put_and_delete()
        st1 = self.writer.read_store()
        self.stub.dirs.setdefault(self.rid, set()).add(f"{self.store.root}/layers/0/bogusdir")
        self.stub.touch(self.rid, f"{self.store.root}/layers/0/bogusdir")
        root = self.writer.unproved_root()
        missed = self.writer.stale_reads(st1, root, all_shards=True)
        self.assertIn("layers/0/bogusdir", missed)
        held = self.writer._with_missing(st1)
        self.assertEqual(held.invalid.get("layers"), 1, held.invalid)

    def test_a_proved_read_has_every_record_and_a_lagging_folder_is_not_fresh(self):
        """Round 23, B3: ``read_proved`` reads through the root; a folder served from before a change is a ``NotFresh``, never a store with a record missing."""
        from git_remote_seafile.blob import freshness
        self.put_and_delete()
        self.writer.write_record("setting", {"v": 1, "kind": "setting", "seq": 1, "nonce": "6" * 16, "name": "wait", "value": 7200, "machine": "m1"})
        st = self.writer.read_store()
        root = self.writer.unproved_root()
        proved = self.writer.read_proved(root)
        self.assertEqual(sorted(x.id for x in proved.layers), sorted(x.id for x in st.layers))
        self.assertEqual(sorted(x.id for x in proved.deletes), sorted(x.id for x in st.deletes))
        self.assertEqual(proved.setting("wait").obj["value"], 7200)
        before = self.stub.snapshot()
        self.put_and_delete("b.txt", b"beta")
        folder = f"{self.store.root}/layers/0"
        self.stub.lagging_replica(before, lambda path, actor: path == folder)
        try:
            with self.assertRaises(freshness.NotFresh):
                self.writer.read_proved(self.writer.unproved_root())
        finally:
            self.stub.lag.clear()


if __name__ == "__main__":
    unittest.main()
