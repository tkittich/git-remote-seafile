"""Housekeeping slice 3a (git_remote_seafile/blob/overlay_gc.py (see ``_delete_own`` and the adoption in ``quarantine``); DESIGN_REVIEW_TRIAGE_R22.md D124, Opus Cut 2.1): delete by exact name the tombstones of
finished runs a grace old, behind the audit and the 20-object / 20 MiB limit.  Run with ``unittest``, not pytest."""

from __future__ import annotations

import json
import pathlib
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from _limits import limited  # noqa: E402
from test_overlay_gc import _Slice2  # noqa: E402

from git_remote_seafile.blob import freshness  # noqa: E402
from git_remote_seafile.blob import overlay as ov  # noqa: E402
from git_remote_seafile.blob import overlay_gc as gc  # noqa: E402
from git_remote_seafile.blob import overlay_hk as hk  # noqa: E402
from git_remote_seafile.blob import overlay_put as op  # noqa: E402
from git_remote_seafile.client import SeafileAPIError  # noqa: E402


class _Auto(_Slice2):
    def setUp(self) -> None:
        super().setUp()
        self.allow_deletes()
        self.stub.faults["keep_days"] = -1                              # full history: the guard passes

    def after_a_grace(self) -> None:
        self.stub.clock = (self.stub.clock or 0) + hk.GRACE + 100

    def leave(self) -> "hk.Report":
        """One run whose deletes the server refuses: it finishes and leaves its tombstones."""
        self.refuse_deletes()
        r = self.hk.free()
        self.allow_deletes()
        return r

    def first_run(self, name: str = "a.txt", data: bytes = b"alpha") -> "tuple[str, hk.Report]":
        """A finished run that left its tombstone: the leftovers the next run cleans up."""
        h = self.put_and_delete(name, data)
        self.due_time()
        r = self.leave()
        self.assertEqual(r.tombstoned, [h], (r.refused, r.notes))
        return h, r


class TheDelete(_Auto):
    def test_the_tombstone_of_a_finished_run_is_adopted_and_deleted_by_the_next_run_at_once(self):
        """Round 26, ONE: no grace.  What a finished run left is adopted by the next run (renamed to its own suffix), goes through its re-read, and is deleted by exact name."""
        h, first = self.first_run()
        self.assertEqual(self.tombstones_of(h), [f"{h}.gc-{first.run}00"])
        second = self.hk.free()
        self.assertTrue(second.decided, second.refused)
        self.assertEqual(second.adopted, [h])
        self.assertEqual(second.deleted, [f"{h}.gc-{second.run}00"])
        self.assertEqual(second.freed_bytes, 5)
        self.assertEqual(self.names_in(h), [], "the bytes are gone: no name of the object is left")

    def test_a_run_deletes_the_tombstone_it_made_in_the_same_run(self):
        h = self.put_and_delete()
        self.due_time()
        r = self.hk.free()
        self.assertEqual(r.tombstoned, [h], (r.refused, r.notes))
        self.assertEqual(r.deleted, [f"{h}.gc-{r.run}00"])
        self.assertEqual(self.names_in(h), [], "its tombstone went to the server's trash in the same run")
        done = json.loads(self.stub.files[self.rid][f"{self.store.root}/gc/runs/{r.run}.done"])
        self.assertEqual(done["tombstones"], {h[:2]: []}, "nothing is left for a later run")

    def test_an_object_a_reading_names_is_never_deleted_by_the_run_that_made_its_tombstone(self):
        h = self.put_and_delete()
        self.due_time()
        real = gc._delete_own
        seen: "list[list[str]]" = []

        def spy(hk_, report, out, state, left, keep, over):
            seen.append(list(left))
            return real(hk_, report, out, state, left, keep | {h}, over)               # a reading names it after all

        gc._delete_own = spy
        try:
            r = self.hk.free()
        finally:
            gc._delete_own = real
        self.assertEqual(r.deleted, [])
        self.assertEqual(self.tombstones_of(h), [f"{h}.gc-{r.run}00"])

    def test_a_tombstone_whose_object_a_reading_names_and_is_not_listed_is_renamed_back(self):
        """The audit: a rescue not made yet (a reading names the object and only the tombstone holds it) is never deleted."""
        h, first = self.first_run()
        self.after_a_grace()
        self.writer.write_pending(99, [h], 100)                         # an unexpired pending file names the object: it is in the keep set
        second = self.hk.free()
        self.assertTrue(second.decided, second.refused)
        self.assertEqual(second.deleted, [])
        self.assertEqual(self.names_in(h), [h], "nothing was deleted: the run's own rescue brought the object back under its name")

    def test_a_tombstone_beside_its_object_with_the_same_file_id_is_a_duplicate_and_goes(self):
        """Slice 3c (round 23, B5): the same bytes put again land under the object's own name; the tombstone beside it is deleted and the bytes stay."""
        h, first = self.first_run()
        self.after_a_grace()
        again = self.work / "again.txt"
        again.write_bytes(b"alpha")
        self.writer.put([op.FileSpec("docs/again.txt", again, 1)])      # the object is named by a visible entry and listed under its own name again
        second = self.hk.free()
        self.assertTrue(second.decided, second.refused)
        self.assertEqual(second.deleted, [f"{h}.gc-{second.run}00"], "adopted to this run's suffix, then deleted as a duplicate")
        self.assertEqual(second.duplicates_deleted, [f"{h}.gc-{second.run}00"])
        self.assertEqual(self.names_in(h), [h], "the bytes stay under the object's own name")
        self.assertEqual(self.stub.files[self.rid][self.blob(h)], b"alpha")

    def test_a_duplicate_is_proved_before_the_first_delete_of_the_pass(self):
        """Real server, round 23 drill: deleting one tombstone changes ``blobs/``, so a proof taken after it through the same root failed and the duplicate stayed for a run."""
        ha = self.put_and_delete("a.txt", b"alpha")                     # its folder (8e) sorts first and its tombstone goes first
        hb = self.put_and_delete("b.txt", b"beta")
        self.due_time()
        first = self.leave()
        self.assertEqual(sorted(first.tombstoned), sorted([ha, hb]), (first.refused, first.notes))
        self.after_a_grace()
        again = self.work / "again.txt"
        again.write_bytes(b"beta")
        self.writer.put([op.FileSpec("docs/again.txt", again, 1)])      # beta is named and listed again
        second = self.hk.free()
        self.assertEqual(sorted(second.deleted), sorted([f"{ha}.gc-{second.run}00", f"{hb}.gc-{second.run}00"]), second.notes)
        self.assertEqual(second.duplicates_deleted, [f"{hb}.gc-{second.run}00"])
        self.assertEqual(self.names_in(hb), [hb])

    def test_a_twin_with_another_file_id_is_not_a_duplicate(self):
        h, first = self.first_run()
        self.after_a_grace()
        again = self.work / "again.txt"
        again.write_bytes(b"alpha")
        self.writer.put([op.FileSpec("docs/again.txt", again, 1)])
        self.stub.files[self.rid][self.blob(h)] = b"alphX"             # the listed twin is other bytes (another file id): nothing proves it is the tombstone's copy
        second = self.hk.free()
        self.assertEqual(second.deleted, [])
        self.assertEqual(self.tombstones_of(h), [f"{h}.gc-{second.run}00"], "adopted, and left: nothing proves the listed twin is the tombstone's copy")

    def test_what_a_dead_run_left_is_adopted_and_deleted(self):
        h = self.put_and_delete()
        self.due_time()
        dead = "d" * 16
        self.stub.files[self.rid][f"{self.store.root}/gc/runs/{dead}.json"] = b'{"run":"dddddddddddddddd","due":[],"mode":"auto"}'
        self.stub.files[self.rid][self.blob(h) + f".gc-{dead}"] = self.stub.files[self.rid].pop(self.blob(h))
        self.stub.birth[(self.rid, f"{self.store.root}/gc/runs/{dead}.json")] = 1000
        self.stub.birth[(self.rid, self.blob(h) + f".gc-{dead}")] = 1000
        self.after_a_grace()
        r = self.hk.free()
        self.assertEqual(r.deleted, [f"{h}.gc-{r.run}00"], "no done file: it is adopted to this run's suffix first, then deleted with the run's own after the re-read")
        self.assertEqual(r.adopted, [h])


class WhatAReadingCannotProve(_Auto):
    def beside(self, path: str, data: bytes = b"x") -> str:
        full = f"{self.store.root}/{path}"
        self.stub.files[self.rid][full] = data
        self.stub.birth[(self.rid, full)] = 1000
        self.stub.listing_cache.clear()
        return full

    def test_a_put_that_ends_between_the_listing_and_the_read_makes_the_reading_no_proof(self):
        """Its layer may be newer than the listing: a reading that skipped the missing record would name neither, and the run would delete what the put stored."""
        self.put_and_delete()
        self.beside("pending/listed-and-gone")
        self.beside("layers/0/listed-and-gone")
        real = self.hk.writer._read
        for gone, proof in (("pending/", False), ("layers/", True)):
            with self.subTest(gone), patch.object(self.hk.writer, "_read", lambda path, e, gone=gone: None if path.startswith(gone) else real(path, e)):
                root = self.hk.writer.unproved_root()
                if proof:
                    gc._read_through(self.hk, root)
                else:
                    with self.assertRaisesRegex(freshness.NotFresh, "is gone: the listing is older than the file"):
                        gc._read_through(self.hk, root)

    def test_a_staging_folder_the_server_will_not_delete_is_said_and_counted(self):
        self.put_and_delete()
        out = gc.Outcome()
        with patch.object(gc.batch_put, "is_a_puts_folder", return_value=True), patch.object(self.hk.client, "delete_entry", side_effect=SeafileAPIError("HTTP 403")):
            left = self.beside("staging/0123456789abcdef/0")
            gc._sweep_staging(self.hk, out, lambda: False)
        self.assertIn(left, self.stub.files[self.rid])
        self.assertEqual(out.refused_deletes, 1)
        self.assertIn("a staging folder was not removed: HTTP 403", " ".join(out.notes))


class AStoredHousekeepingSetting(_Auto):
    """An earlier 0.12 candidate stored a mode in the store.  It is still a valid record and decides nothing: a freeing run does the same whatever it says."""

    VALUES = ("off", "report-only", "tombstone", "auto", "on")          # the last was never a mode

    def store_setting(self, value: str, seq: int = 1) -> None:
        self.writer.write_record("setting", {"v": 1, "kind": "setting", "seq": seq, "nonce": f"{seq:016x}", "name": "housekeeping", "value": value, "machine": "m1"})

    def test_a_run_frees_what_is_due_and_nothing_else_whatever_the_store_holds(self):
        kept = self.work / "kept.txt"
        kept.write_bytes(b"still named")
        live = self.writer.put([op.FileSpec("docs/kept.txt", kept, 1)]).objects[0]
        for seq, value in enumerate(self.VALUES, 1):
            with self.subTest(value=value):
                self.store_setting(value, seq)
                h = self.put_and_delete(f"{value}.txt", value.encode())
                early = self.hk.free()
                self.assertEqual((early.refused, early.due, early.deleted), ("", [], []), "inside the wait nothing goes")
                self.assertEqual(self.names_in(h), [h])
                self.stub.clock = (self.stub.clock or 0) + 100 + ov.DRIFT + 10
                r = self.hk.free()
                self.assertEqual((r.refused, r.blocked, r.deleted), ("", False, [f"{h}.gc-{r.run}00"]))
                self.assertEqual(self.names_in(live), [live])

    def test_every_guard_holds_whatever_the_store_holds(self):
        h = self.put_and_delete()
        self.due_time()
        self.stub.faults["keep_days"] = 3
        for seq, value in enumerate(self.VALUES, 1):
            with self.subTest(value=value):
                self.store_setting(value, seq)
                r = self.hk.free()
                self.assertTrue(r.blocked)
                self.assertEqual((r.due, r.tombstoned, r.deleted), ([h], [], []))
                self.assertEqual(self.names_in(h), [h])


class TheLimits(_Auto):
    @limited(20)
    def test_a_run_deletes_at_most_twenty_tombstones(self):
        for i in range(25):
            self.put_and_delete(f"f{i}.txt", f"data {i}".encode())
        self.due_time()
        for _ in range(2):                                              # two runs quarantine the 25
            self.leave()
            self.stub.clock += 60
        self.after_a_grace()
        report = self.hk.free()
        self.assertEqual(len(report.deleted), 20)

    def test_a_run_deletes_at_most_twenty_mib(self):
        for i in range(3):
            self.put_and_delete(f"g{i}.txt", f"data {i}".encode())
        self.due_time()
        self.leave()
        real = gc.BATCH_BYTES
        gc.BATCH_BYTES = 6                                              # each tombstone is 6 bytes ("data 0"): the first, then no more
        try:
            report = self.hk.free()
        finally:
            gc.BATCH_BYTES = real
        self.assertEqual(len(report.deleted), 1)

    def test_with_no_limit_one_run_deletes_every_due_object(self):
        for i in range(45):
            self.put_and_delete(f"f{i}.txt", f"data {i}".encode())
        self.due_time()
        report = self.hk.free()
        self.assertEqual((len(report.tombstoned), len(report.deleted)), (45, 45))

    def test_an_object_over_twenty_mib_is_freed(self):
        h = self.put_and_delete("big.bin", b"x" * (21 * 2 ** 20))
        self.due_time()
        report = self.hk.free()
        self.assertEqual([n.split('.gc-')[0] for n in report.deleted], [h])
        self.assertEqual(self.tombstones_of(h), [])


class TheBudget(_Auto):
    """Round 28 (Opus): with no per-run object limit a run that spent its whole budget on renames could delete nothing, and the next run adopted the same tombstones and did the same, every day."""

    def test_a_delete_of_more_objects_than_one_run_can_rename_is_freed_over_a_few_runs_and_no_run_dies(self):
        from git_remote_seafile.blob import overlay_put as op
        real = gc.BUDGET
        gc.BUDGET = 30                                                  # 30 s: the renames get 10 s of it
        self.addCleanup(setattr, gc, "BUDGET", real)
        specs = []
        for i in range(60):
            p = self.work / f"f{i}.bin"
            p.write_bytes(f"object {i}".encode())
            specs.append(op.FileSpec(f"docs/f{i}.bin", p, 1))
        self.assertTrue(self.writer.put(specs).stored)
        self.delete("docs")
        self.due_time()
        extra = {"t": 0.0}
        self.hk.local_now = lambda: float(self.stub.clock or 0) + extra["t"]
        real_rename = self.hk.client.rename_entry_result

        def slow(*a, **k):
            extra["t"] += 1.0                                           # a rename costs a second of the run's clock: 60 of them are twice the budget
            return real_rename(*a, **k)
        self.hk.client.rename_entry_result = slow
        deleted = 0
        for day in range(10):
            extra["t"] = 0.0
            rep = self.hk.free()
            self.assertFalse(rep.dead, (day, rep.refused))
            deleted += len(rep.deleted)
            self.stub.clock += 86400
            if deleted >= 60:
                break
        self.assertEqual(deleted, 60)
        self.assertEqual([k for k in self.stub.files[self.rid] if ".gc-" in k], [])
        self.assertEqual([k for k in self.stub.files[self.rid] if "/blobs/" in k], [])

    def test_a_long_read_before_the_first_rename_does_not_use_up_the_renames_share(self):
        """Round 28, the 2,000-file probe on CE: the share was measured from the run's start, the read before the renames took all of it, and no object was ever renamed (40 runs, 0 freed)."""
        from git_remote_seafile.blob import overlay_put as op
        real = gc.BUDGET
        gc.BUDGET = 30
        self.addCleanup(setattr, gc, "BUDGET", real)
        specs = []
        for i in range(12):
            p = self.work / f"g{i}.bin"
            p.write_bytes(f"object g{i}".encode())
            specs.append(op.FileSpec(f"docs/g{i}.bin", p, 1))
        self.assertTrue(self.writer.put(specs).stored)
        self.delete("docs")
        self.due_time()
        extra = {"t": 0.0}
        self.hk.local_now = lambda: float(self.stub.clock or 0) + extra["t"]
        real_earlier = gc._earlier

        def slow_earlier(*a, **k):
            extra["t"] += 15.0                                          # the read of what earlier runs left takes longer than the renames' share (10 s), before the first rename
            return real_earlier(*a, **k)
        gc._earlier = slow_earlier
        self.addCleanup(setattr, gc, "_earlier", real_earlier)
        deleted = 0
        for day in range(6):
            extra["t"] = 0.0
            rep = self.hk.free()
            self.assertFalse(rep.dead, (day, rep.refused))
            deleted += len(rep.deleted)
            self.stub.clock += 86400
            if deleted >= 12:
                break
        self.assertEqual(deleted, 12, "renames must start whatever the read before them cost")

    def _many(self, n: int):
        from git_remote_seafile.blob import overlay_put as op
        real = gc.BUDGET
        gc.BUDGET = 30
        self.addCleanup(setattr, gc, "BUDGET", real)
        specs = []
        for i in range(n):
            p = self.work / f"h{i}.bin"
            p.write_bytes(f"object h{i}".encode())
            specs.append(op.FileSpec(f"docs/h{i}.bin", p, 1))
        self.assertTrue(self.writer.put(specs).stored)
        self.delete("docs")
        self.due_time()
        extra = {"t": 0.0}
        self.hk.local_now = lambda: float(self.stub.clock or 0) + extra["t"]
        return extra

    def test_a_run_whose_budget_is_spent_before_its_first_rename_says_so(self):
        """Round 28 (DeepSeek R28-1, A28-2): it wrote a done file and printed nothing, and `status` went on saying `due to free now`."""
        extra = self._many(8)
        real_earlier = gc._earlier

        def slow_earlier(*a, **k):
            extra["t"] += 31.0                                          # the whole budget goes before the first rename
            return real_earlier(*a, **k)
        gc._earlier = slow_earlier
        self.addCleanup(setattr, gc, "_earlier", real_earlier)
        rep = self.hk.free()
        self.assertEqual((rep.tombstoned, rep.deleted), ([], []))
        self.assertTrue(any("nothing was freed: 8 object(s) are due" in n for n in rep.notes), rep.notes)

    def test_a_run_that_spends_its_renames_share_settles_once_and_names_only_the_folders_it_renamed_in(self):
        """Round 28 (Gemini 1.1): three settle passes over the whole batch, and a done body naming every folder of the batch."""
        extra = self._many(40)
        real_rename = self.hk.client.rename_entry_result

        def slow(*a, **k):
            extra["t"] += 1.0                                           # 10 renames fit in the share (30 s / 3)
            return real_rename(*a, **k)
        self.hk.client.rename_entry_result = slow
        calls = {"n": 0}
        real_settle = gc._settle

        def counting(*a, **k):
            calls["n"] += 1
            return real_settle(*a, **k)
        gc._settle = counting
        self.addCleanup(setattr, gc, "_settle", real_settle)
        rep = self.hk.free()
        self.assertLess(len(rep.tombstoned), 40)
        self.assertEqual(calls["n"], 1, "one settle: the second and third rounds sent nothing")
        import json
        body = json.loads(self.stub.files[self.rid][f"{self.store.root}/gc/runs/{rep.run}.done"])
        self.assertLessEqual(len(body["tombstones"]), len(rep.tombstoned), "only folders that were renamed in")

    def test_a_run_that_left_work_says_more_in_its_done_body_and_a_finished_one_does_not(self):
        """Round 28: the next command may run housekeeping again an hour later, not a day later, when the last run left work."""
        import json
        extra = self._many(40)
        real_rename = self.hk.client.rename_entry_result

        def slow(*a, **k):
            extra["t"] += 1.0
            return real_rename(*a, **k)
        self.hk.client.rename_entry_result = slow
        rep = self.hk.free()
        body = json.loads(self.stub.files[self.rid][f"{self.store.root}/gc/runs/{rep.run}.done"])
        self.assertTrue(body.get("more"), body)
        for _ in range(8):                                              # finish the delete
            extra["t"] = 0.0
            self.stub.clock += 86400
            rep = self.hk.free()
            if not rep.due and not rep.tombstoned:
                break
        body = json.loads(self.stub.files[self.rid][f"{self.store.root}/gc/runs/{rep.run}.done"])
        self.assertNotIn("more", body)

    def test_the_tombstones_of_a_folder_go_in_one_request_and_the_listing_decides_what_is_gone(self):
        """Round 28: batch delete (one request per folder, then a fresh listing); a name the server kept stays on the list and the next run frees it."""
        from git_remote_seafile.blob import overlay_put as op
        specs = []
        for i in range(12):
            p = self.work / f"k{i}.bin"
            p.write_bytes(f"object k{i}".encode())
            specs.append(op.FileSpec(f"docs/k{i}.bin", p, 1))
        self.assertTrue(self.writer.put(specs).stored)
        self.delete("docs")
        self.due_time()
        self.stub.batch_deletes = 0
        self.stub.faults["delete_keeps_copy"] = ".gc-"                   # the first tombstone the server is asked to delete is answered 200 and kept
        rep = self.hk.free()
        self.assertEqual(len(rep.tombstoned), 12)
        self.assertEqual(len(rep.deleted), 11, "the listing, not the answer, decides")
        self.assertEqual(len([k for k in self.stub.files[self.rid] if ".gc-" in k and "/blobs/" in k]), 1)
        self.assertLessEqual(self.stub.batch_deletes, 12, "one request per folder, never one per tombstone and a look")
        self.stub.clock += 86400
        rep2 = self.hk.free()
        self.assertEqual(len(rep2.deleted), 1)
        self.assertEqual([k for k in self.stub.files[self.rid] if ".gc-" in k and "/blobs/" in k], [])

    def test_the_rename_pool_and_one_by_one_free_the_same_objects(self):
        from git_remote_seafile.blob import overlay_put as op
        real = gc.RENAME_WORKERS
        self.addCleanup(setattr, gc, "RENAME_WORKERS", real)
        for workers in (1, 4):
            gc.RENAME_WORKERS = workers
            specs = []
            for i in range(20):
                p = self.work / f"w{workers}-{i}.bin"
                p.write_bytes(f"pool {workers} object {i}".encode())
                specs.append(op.FileSpec(f"p{workers}/w{i}.bin", p, 1))
            self.assertTrue(self.writer.put(specs).stored)
            self.delete(f"p{workers}")
        self.due_time()
        rep = self.hk.free()
        self.assertEqual((len(rep.tombstoned), len(rep.deleted)), (40, 40))


class TheGuards(_Auto):
    def test_a_history_that_is_too_short_frees_nothing(self):
        h, first = self.first_run()
        self.after_a_grace()
        self.stub.faults["keep_days"] = 3                               # the library keeps 3 days of history: the wait plus the grace does not fit
        report = self.hk.free()
        self.assertEqual(report.deleted, [])
        self.assertTrue(report.blocked)
        self.assertEqual(len(self.tombstones_of(h)), 1)

    def test_the_two_routes_disagreeing_frees_nothing(self):
        h, first = self.first_run()
        self.after_a_grace()
        real = ov.Store.candidates_in_use
        ov.Store.candidates_in_use = lambda self, cand, now, drift=ov.DRIFT: ["f" * 64]        # type: ignore[method-assign,assignment]
        try:
            report = self.hk.free()
        finally:
            ov.Store.candidates_in_use = real                                # type: ignore[method-assign]
        self.assertEqual(report.deleted, [])
        self.assertTrue(report.disagreement)
        self.assertTrue([n for n in report.notes if "a disagreement in its own bookkeeping (1 object(s), e.g. ffffffffffff)" in n], report.notes)
        self.assertTrue([n for n in report.notes if n.startswith("this run frees nothing: the run's own check")], report.notes)
        self.assertEqual(len(self.tombstones_of(h)), 1)

    def test_a_run_has_a_space_date(self):
        self.put_and_delete()
        self.due_time()
        row = self.hk.free().dates[0]
        self.assertIsNotNone(row["space_back"])


class TheInterleavings(_Auto):
    def test_an_object_put_back_while_it_was_being_deleted_is_not_counted_as_freed(self):
        """Opus review 2026-12-26: "freed 1 object" of one another actor had just renamed back."""
        h, _first = self.first_run()
        self.after_a_grace()
        real = self.hk.client.batch_delete_files

        def rescued_first(repo, parent, names, *a, **k):
            for name in names:
                path = f"{parent}/{name}"
                if ".gc-" in name and path in self.stub.files[self.rid]:
                    self.stub.files[self.rid][self.blob(h)] = self.stub.files[self.rid].pop(path)
            return real(repo, parent, names, *a, **k)

        self.hk.client.batch_delete_files = rescued_first               # type: ignore[method-assign]
        report = self.hk.free()
        self.assertEqual((report.deleted, report.freed_bytes), ([], 0), report.notes)

    def test_a_rescue_that_wins_the_race_makes_the_delete_a_404_and_loses_nothing(self):
        """Opus: ``DELETE X.gc-D`` against a rename back of the same name: whichever lands first wins, and a 404 is harmless (the delete is idempotent by name)."""
        h, first = self.first_run()
        self.after_a_grace()
        real = self.hk.client.batch_delete_files

        def rescued_first(repo, parent, names, *a, **k):
            for name in names:
                path = f"{parent}/{name}"
                if ".gc-" in name and path in self.stub.files[self.rid]:
                    self.stub.files[self.rid][self.blob(h)] = self.stub.files[self.rid].pop(path)      # another actor renamed it back a moment before
            return real(repo, parent, names, *a, **k)

        self.hk.client.batch_delete_files = rescued_first               # type: ignore[method-assign]
        report = self.hk.free()
        self.assertTrue(report.decided, report.refused)
        self.assertEqual(self.names_in(h), [h], "the object is under its own name: the delete found nothing and the bytes are kept")

    def test_a_second_housekeeper_deleting_the_same_tombstone_is_harmless(self):
        h, first = self.first_run()
        self.after_a_grace()
        other = hk.Housekeeper(self.store, "m2", local_now=self.now)
        a, b = self.hk.free(), other.free()
        self.assertEqual(len(a.deleted) + len(b.deleted), 1, (a.deleted, b.deleted))
        self.assertEqual(self.names_in(h), [])


if __name__ == "__main__":
    unittest.main()
