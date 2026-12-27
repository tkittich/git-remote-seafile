"""A freeing run up to its delete (git_remote_seafile/blob/overlay_gc.py): tombstone, re-read, rescue; the server refuses every delete, so each tombstone stays to be looked at (BLOB_FOR_A_PERSON.md draft 11 section 4 (6); DESIGN_REVIEW_TRIAGE_R21.md D108).
Run with ``unittest``, not pytest."""

from __future__ import annotations

import json
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from _limits import limited  # noqa: E402
from test_overlay_hk import _WithAStore  # noqa: E402

from git_remote_seafile.blob import freshness  # noqa: E402
from git_remote_seafile.blob import overlay as ov  # noqa: E402
from git_remote_seafile.blob import overlay_gc as gc  # noqa: E402
from git_remote_seafile.blob import overlay_put as op  # noqa: E402
from git_remote_seafile.blob import recover, runs  # noqa: E402
from git_remote_seafile.client import SeafileAPIError  # noqa: E402


class _Slice2(_WithAStore):
    def setUp(self) -> None:
        super().setUp()
        self.refuse_deletes()

    def refuse_deletes(self) -> None:
        """The server refuses the delete of a run's tombstones: the run ends normally and its done body lists them, as after a spent time budget."""
        def refused(*_a: object, **_k: object) -> None:
            raise SeafileAPIError("HTTP 403")
        self.hk.client.batch_delete_files = refused                     # type: ignore[method-assign]

    def allow_deletes(self) -> None:
        self.hk.client.__dict__.pop("batch_delete_files", None)

    def put_and_delete(self, name: str = "a.txt", data: bytes = b"alpha") -> str:
        p = self.work / name
        p.write_bytes(data)
        r = self.writer.put([op.FileSpec(f"docs/{name}", p, 1)])
        self.assertTrue(r.stored, r.why)
        self.delete(f"docs/{name}", nonce=f"{abs(hash(name)) % 10 ** 15:016d}")
        return r.objects[0]

    def due_time(self) -> None:
        self.stub.clock = max(self.stub.clock or 0, 1000 + 100 + ov.DRIFT + 10)

    def blob(self, h: str) -> str:
        return f"{self.store.root}/blobs/{h[:2]}/{h}"

    def names_in(self, h: str) -> "list[str]":
        prefix = f"{self.store.root}/blobs/{h[:2]}/"
        return sorted(k[len(prefix):] for k in self.stub.files[self.rid] if k.startswith(prefix + h))        # two objects may share a fan-out folder

    def tombstones_of(self, h: str) -> "list[str]":
        return [n for n in self.names_in(h) if recover.TOMBSTONE.match(n)]


class ARefusedDelete(_Slice2):
    def test_is_said_and_free_is_not_done(self):
        h = self.put_and_delete()
        self.due_time()
        report = self.hk.free()
        self.assertEqual((report.deleted, report.refused_deletes, report.unfinished), ([], 1, {h}))
        self.assertIn("a delete was refused and its files stay for the next run: HTTP 403", report.notes)

    def test_a_delete_that_was_accepted_and_did_nothing_is_not_done_either(self):
        self.allow_deletes()
        h = self.put_and_delete()
        self.due_time()
        self.stub.faults["delete_keeps_copy"] = ".gc-"
        report = self.hk.free()
        self.assertEqual((report.deleted, report.unfinished, len(self.tombstones_of(h))), ([], {h}, 1))


class TheOneRun(_Slice2):
    def test_a_due_object_is_renamed_to_a_tombstone_and_nothing_is_deleted(self):
        h = self.put_and_delete()
        self.due_time()
        before = self.files()
        report = self.hk.free()
        self.assertTrue(report.decided, report.refused)
        self.assertEqual(report.tombstoned, [h])
        self.assertEqual(self.names_in(h), [f"{h}.gc-{report.run}00"])
        self.assertEqual(len(self.files() - before), 5, "the run file, the done file, the two witnesses (after the sends, after the tombstones were seen) and the tombstone are the only new names")
        self.assertEqual(before - self.files(), {self.blob(h)}, "the object's own name is the only one gone: renamed, not deleted")
        self.assertEqual(self.stub.files[self.rid][self.blob(h) + f".gc-{report.run}00"], b"alpha")

    def test_the_done_files_body_lists_the_tombstones_by_folder(self):
        h = self.put_and_delete()
        self.due_time()
        report = self.hk.free()
        body = json.loads(self.stub.files[self.rid][f"{self.store.root}/gc/runs/{report.run}.done"])
        self.assertEqual(body, {"tombstones": {h[:2]: [h]}, "adopted": [], "swept": True, "more": True})

    def test_a_run_with_nothing_due_renames_nothing_and_says_so_in_its_body(self):
        self.writer.put([self.spec])
        report = self.hk.free()
        self.assertTrue(report.decided, report.refused)
        self.assertEqual((report.tombstoned, report.rescued), ([], []))
        body = json.loads(self.stub.files[self.rid][f"{self.store.root}/gc/runs/{report.run}.done"])
        self.assertEqual(body, {"tombstones": {}, "adopted": [], "swept": True})


class TheRenameFaults(_Slice2):
    def test_a_rename_that_did_not_land_is_sent_again(self):
        h = self.put_and_delete()
        self.due_time()
        self.stub.faults["rename_lost"] = h[:8]                         # answered, moved nothing, once
        report = self.hk.free()
        self.assertEqual(report.tombstoned, [h])
        self.assertEqual(self.names_in(h), [f"{h}.gc-{report.run}01"], "the second send has a name of its own")

    def test_a_rename_whose_answer_was_lost_is_found_by_the_listing(self):
        h = self.put_and_delete()
        self.due_time()
        self.stub.faults["rename_answer_lost"] = h[:8]                  # moved, and the answer is a 500
        report = self.hk.free()
        self.assertEqual(report.tombstoned, [h])
        self.assertEqual(self.names_in(h), [f"{h}.gc-{report.run}00"])

    def test_a_rename_that_lands_numbered_is_a_tombstone_too(self):
        h = self.put_and_delete()
        self.due_time()
        self.stub.faults["rename_lands_copy"] = h[:8]                   # a competitor took the name: it lands as ``<sha> (1).gc-<run>``
        report = self.hk.free()
        self.assertEqual(report.tombstoned, [h])
        self.assertEqual(self.names_in(h), [f"{h} (1).gc-{report.run}00"])

    def test_an_object_listed_neither_way_is_dropped_with_a_note(self):
        h = self.put_and_delete()
        self.put_and_delete("b.txt", b"beta")
        self.due_time()
        real = self.hk.client.rename_entry_result

        def vanishing(repo, old, new, *a, **k):                         # between the decision and the rename the object is freed by someone else
            if h in old:
                self.stub.files[self.rid].pop(self.blob(h), None)
            return real(repo, old, new, *a, **k)

        self.hk.client.rename_entry_result = vanishing                  # type: ignore[method-assign]
        report = self.hk.free()
        self.assertNotIn(h, report.tombstoned)
        self.assertEqual(len(report.tombstoned), 1)
        self.assertTrue(any("neither" in n for n in report.notes), report.notes)


class TheRescue(_Slice2):
    def test_a_pending_file_written_after_the_tombstone_brings_the_object_back(self):
        """A put that dedups against the object writes its pending file, and then checks presence: if the tombstone was made between, the re-read (pending/ first) names the object."""
        h = self.put_and_delete()
        self.due_time()
        other = op.OverlayWriter(self.store, "m2", ttl=100, now=self.now)
        real = self.hk.client.rename_entry_result

        def rename_then_a_put_names_it(repo, old, new, *a, **k):
            out = real(repo, old, new, *a, **k)
            if h in old and ".gc-" in new:
                other.write_pending(7, [h], 100)
            return out

        self.hk.client.rename_entry_result = rename_then_a_put_names_it  # type: ignore[method-assign]
        report = self.hk.free()
        self.assertTrue(report.decided, report.refused)
        self.assertEqual(report.tombstoned, [h])
        self.assertEqual(report.rescued, [h])
        self.assertEqual(self.names_in(h), [h], "it is back under its own name and no tombstone is left")
        body = json.loads(self.stub.files[self.rid][f"{self.store.root}/gc/runs/{report.run}.done"])
        self.assertEqual(body, {"tombstones": {h[:2]: []}, "adopted": [], "swept": True}, "the batch's folder stays in the body, empty: a rename that lands late is found next time")

    def test_a_reading_that_cannot_be_trusted_sends_every_tombstone_of_this_run_back(self):
        h = self.put_and_delete()
        self.due_time()
        real = self.hk.client.rename_entry_result

        def rename_then_junk(repo, old, new, *a, **k):
            out = real(repo, old, new, *a, **k)
            if h in old and ".gc-" in new:
                self.stub.files[self.rid][f"{self.store.root}/layers/0/not-a-record"] = b"junk"        # a file under layers/ that is not a valid record: nothing is freed
            return out

        self.hk.client.rename_entry_result = rename_then_junk           # type: ignore[method-assign]
        report = self.hk.free()
        self.assertEqual(report.rescued, [h])
        self.assertEqual(self.names_in(h), [h])
        self.assertTrue(any("go back" in n for n in report.notes), report.notes)

    def test_an_earlier_runs_tombstone_that_a_reading_names_is_renamed_back_whichever_suffix_it_has(self):
        h = self.put_and_delete()
        self.due_time()
        first = self.hk.free()
        self.assertEqual(first.tombstoned, [h])
        undo = {"v": 1, "kind": "undo", "nonce": "8" * 16, "seq": self.writer.read_store().next_seq(), "cancels": self.writer.read_store().deletes[0].id, "paths": "all",
                "expires": 10 ** 9, "machine": "m1"}
        self.writer.write_record("undo", undo)                          # the delete is cancelled: the layer names the object again
        self.stub.clock += 10
        second = self.hk.free()
        self.assertTrue(second.decided, second.refused)
        self.assertEqual(second.rescued, [h])
        self.assertEqual(self.names_in(h), [h])


class TheLimits(_Slice2):
    @limited(20)
    def test_a_run_quarantines_at_most_twenty_objects(self):
        hashes = [self.put_and_delete(f"f{i}.txt", f"data {i}".encode()) for i in range(25)]
        self.due_time()
        report = self.hk.free()
        self.assertTrue(report.decided, report.refused)
        self.assertEqual(len(report.tombstoned), 20)
        left = [h for h in hashes if h not in report.tombstoned]
        self.assertEqual(len(left), 5)
        for h in left:
            self.assertEqual(self.names_in(h), [h], "the rest wait for the next run")
        self.stub.clock += 10
        second = self.hk.free()
        self.assertEqual(sorted(second.tombstoned), sorted(left))


class TheAdoption(_Slice2):
    def dead_run_with_a_tombstone(self, listed: int = 1000) -> "tuple[str, str]":
        h = self.put_and_delete()
        self.due_time()
        dead = "d" * 16
        self.stub.files[self.rid][f"{self.store.root}/gc/runs/{dead}.json"] = b'{"run":"dddddddddddddddd","due":[],"mode":"auto"}'
        self.stub.files[self.rid][self.blob(h) + f".gc-{dead}"] = self.stub.files[self.rid].pop(self.blob(h))        # a run that died after its first rename
        self.stub.birth[(self.rid, f"{self.store.root}/gc/runs/{dead}.json")] = listed
        self.stub.birth[(self.rid, self.blob(h) + f".gc-{dead}")] = listed
        return h, dead

    def test_a_run_inside_its_budget_is_not_adopted(self):
        h, dead = self.dead_run_with_a_tombstone(listed=1000 + 100 + ov.DRIFT + 10)       # its run file was listed a minute before this run's
        self.stub.clock += 60
        report = self.hk.free()
        self.assertEqual(report.adopted, [])
        self.assertEqual(self.tombstones_of(h), [f"{h}.gc-{dead}"])

    def test_a_provably_dead_run_is_adopted_and_its_tombstone_takes_this_runs_suffix(self):
        h, dead = self.dead_run_with_a_tombstone()
        self.stub.clock += gc.BUDGET + ov.DRIFT + 10
        report = self.hk.free()
        self.assertTrue(report.decided, report.refused)
        self.assertEqual(report.adopted, [h])
        self.assertEqual(self.tombstones_of(h), [f"{h}.gc-{report.run}00"])
        self.assertNotIn(dead, runs.runs(self.store), "round 22: adopted to its last tombstone, the dead run is closed and its files are removed after this run's done file")


class TheDeadRun(_Slice2):
    def test_a_re_read_that_cannot_be_proved_gives_the_tombstones_back_and_ends_normally(self):
        """Round 22 (D123, GLM): renaming back only un-quarantines, so a run that cannot prove its re-read renames its own tombstones back and writes its done file."""
        h = self.put_and_delete()
        self.due_time()

        def never(*a, **k):
            raise freshness.NotFresh("the listing of /store/pending is not the folder /store named")

        real = gc._read_through
        gc._read_through = never                                        # type: ignore[assignment]
        try:
            report = self.hk.free()
        finally:
            gc._read_through = real                                     # type: ignore[assignment]
        self.assertFalse(report.dead)
        self.assertTrue(any(p.endswith(".done") for p in report.wrote), "the run ends normally")
        self.assertEqual(self.names_in(h), [h], "its tombstone is back under its own name")
        self.assertTrue(any("renamed its tombstones back (1 of 1 found)" in n for n in report.notes), report.notes)
        self.assertEqual(report.unfinished, {h}, "`free` is not done: the object is due again")
        self.assertEqual(report.tombstoned, [])

    def test_a_network_error_after_the_first_rename_is_still_a_dead_run(self):
        h = self.put_and_delete()
        self.due_time()

        def boom(*a, **k):
            raise SeafileAPIError("connection reset")

        real = gc._read_through
        gc._read_through = boom                                         # type: ignore[assignment]
        try:
            report = self.hk.free()
        finally:
            gc._read_through = real                                     # type: ignore[assignment]
        self.assertTrue(report.dead)
        self.assertFalse(any(p.endswith(".done") for p in report.wrote))
        self.assertEqual(len(self.tombstones_of(h)), 1)


class AnObjectThatCannotBeRenamedBackIsCountedByItsHash(_Slice2):
    def test_the_report_holds_the_hash_of_the_object_left_set_aside(self):
        h = self.put_and_delete()
        self.due_time()
        other = op.OverlayWriter(self.store, "m2", ttl=100, now=self.now)
        real = self.hk.client.rename_entry_result

        def named_again_and_stuck(repo, old, new, *a, **k):
            if ".gc-" in old.rpartition("/")[2]:
                raise SeafileAPIError("502 on the rename back")
            out = real(repo, old, new, *a, **k)
            if h in old and ".gc-" in new:
                other.write_pending(7, [h], 100)
            return out

        self.hk.client.rename_entry_result = named_again_and_stuck      # type: ignore[method-assign]
        report = self.hk.free()
        self.assertEqual(report.unrescued, [h], report.notes)
        self.assertTrue([n for n in report.notes if n.startswith("1 object(s) a reading names could not be brought back this run")], report.notes)


class OneFolderThatCannotBeToldDoesNotEndTheInventory(_Slice2):
    def test_the_inventory_is_marked_not_whole(self):
        h = self.put_and_delete()
        real = self.hk.client.list_dir_listing
        folder = f"{self.store.root}/blobs/{h[:2]}"
        self.hk.client.list_dir_listing = lambda repo, path, **k: None if path == folder else real(repo, path, **k)      # type: ignore[method-assign]
        found, whole = gc._inventory_whole(self.hk, None)
        self.assertFalse(whole)
        self.assertNotIn(h[:2], found)


if __name__ == "__main__":
    unittest.main()
