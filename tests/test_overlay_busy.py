"""Housekeeping beside other writers (specs HOUSEKEEPING_PROOF.md; round 34, Opus 2 and Gemini D2: it was refused for as long as anyone wrote)."""
from __future__ import annotations

import os
import pathlib
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_overlay_hk import _WithAStore  # noqa: E402

from git_remote_seafile.blob import freshness  # noqa: E402
from git_remote_seafile.blob import overlay as ov  # noqa: E402
from git_remote_seafile.blob import overlay_hk as hk  # noqa: E402
from git_remote_seafile.blob import overlay_put as op  # noqa: E402


class _Busy(_WithAStore):
    FILES = 30

    def setUp(self) -> None:
        super().setUp()
        specs = []
        for i in range(self.FILES):
            src = self.work / f"f{i}.bin"
            src.write_bytes(f"object number {i}".encode() * 7)
            specs.append(op.FileSpec(f"docs/f{i}.bin", src, 1))
        self.assertTrue(self.writer.put(specs).stored)
        self.writer.write_record("setting", {"v": 1, "kind": "setting", "seq": 1, "nonce": "b" * 16, "name": "housekeeping", "value": "auto", "machine": "m1"})
        self.delete("docs")
        self.stub.clock += 100 + ov.DRIFT + 10
        self.root = self.store.root.rstrip("/")

    def objects(self) -> "set[str]":
        return {k for k in self.files() if f"{self.root}/blobs/" in k and len(k.rsplit("/", 1)[1]) == 64}

    def run_with(self, before_listing) -> "hk.Report":
        """A housekeeping run in which *before_listing(path)* runs before each folder listing the run asks for: the other machine's moment."""
        real = self.store.client.list_dir_listing

        def listing(repo_id, path, *a, **k):
            before_listing(path.rstrip("/"))
            return real(repo_id, path, *a, **k)

        with mock.patch.object(self.store.client, "list_dir_listing", side_effect=listing):
            return hk.Housekeeper(self.store, "m1", local_now=self.now, writer=op.OverlayWriter(self.store, "m1", now=self.now)).report()


class AWriterInOtherFolders(_Busy):
    def test_objects_arriving_elsewhere_do_not_stop_the_run(self):
        """Before each fan-out listing another machine adds an object to a *different* folder: every single-root proof fails; folder by folder none does."""
        folders = sorted({k.rsplit("/", 2)[1] for k in self.objects()})
        self.assertGreater(len(folders), 10)
        client = self.store.client
        n = [0]

        def other_writes(path: str) -> None:
            parent, _, name = path.rpartition("/")
            if parent == f"{self.root}/blobs" and n[0] < 200:
                n[0] += 1
                other = folders[(folders.index(name) + 5) % len(folders)] if name in folders else folders[0]
                client.upload_file(self.rid, f"{self.root}/blobs/{other}", f"foreign-{os.urandom(4).hex()}", b"x", replace=False)

        rep = self.run_with(other_writes)
        self.assertEqual(rep.refused, "")
        self.assertEqual(len(rep.deleted), self.FILES, rep.notes)
        self.assertEqual(self.objects(), set())


class AWriterOfRecords(_Busy):
    def test_a_record_written_while_the_records_are_read_again_is_read_not_fatal(self):
        """After the renames, a record lands between two listings of the re-read: the run takes another root and reads the records again."""
        done = [0]

        def other_writes(path: str) -> None:
            renamed = any(".gc-" in k for k in self.files())
            if renamed and path == f"{self.root}/settings" and done[0] < 1:
                done[0] += 1
                self.writer.write_record("setting", {"v": 1, "kind": "setting", "seq": 2, "nonce": "c" * 16, "name": "a-later-name", "value": 1, "machine": "m2"})

        rep = self.run_with(other_writes)
        self.assertEqual(done[0], 1)
        self.assertEqual(len(rep.deleted), self.FILES, (rep.refused, rep.notes))


class ALaggingReplicaAfterTheRenames(_Busy):
    def test_a_replica_from_before_the_renames_cannot_say_what_may_be_deleted(self):
        before = self.objects()
        snapshot = self.stub.snapshot()
        lag = [False]

        def stale_records(path: str) -> None:
            if not lag[0] and any(".gc-" in k for k in self.files()):
                lag[0] = True
                self.stub.lagging_replica(snapshot, lambda p, actor: True)

        rep = self.run_with(stale_records)
        self.stub.lag.clear()
        self.assertEqual(rep.deleted, [], rep.notes)
        self.assertEqual({k.split(".gc-")[0] for k in self.files() if f"{self.root}/blobs/" in k}, before)


class TheWitnessFilesGoWithTheirRun(_Busy):
    FILES = 3

    def test_a_finished_run_leaves_no_witness_behind_once_pruned(self):
        first = hk.Housekeeper(self.store, "m1", local_now=self.now).report()
        self.assertTrue(first.deleted, first.refused)
        witness = f"settle-{first.run}-"
        self.assertTrue(any(witness in k for k in self.files()))
        for _ in range(3):
            self.stub.clock += 8 * 86400
            hk.Housekeeper(self.store, "m1", local_now=self.now).report()
        self.assertEqual([k for k in self.files() if witness in k or f"/gc/runs/{first.run}." in k], [])


class ARunTooShortForTheStore(_Busy):
    FILES = 3

    def test_it_does_not_promise_that_a_later_run_goes_on(self):
        """Round 34, sift 2: when the reads use the whole budget every run ends the same way; the note must say so."""
        with mock.patch.object(hk.overlay_gc, "BUDGET", -1):
            rep = hk.Housekeeper(self.store, "m1", local_now=self.now).report()
        self.assertEqual(rep.deleted, [])
        self.assertTrue(any("reading this store takes longer than a run is allowed" in n for n in rep.notes), rep.notes)


class ANewRootThatCannotBeProvedOnce(_Busy):
    FILES = 3

    def test_it_is_a_try_that_proved_nothing_not_the_end(self):
        """The retry's own new root is a proof too: one failure of it escaped the loop at once."""
        writer = op.OverlayWriter(self.store, "m1", now=self.now)
        digests = sorted(k.rsplit("/", 1)[1] for k in self.objects())
        real = writer.proved_presence
        calls = {"presence": 0, "root": 0}

        def moved_once(*a, **k):
            calls["presence"] += 1
            if calls["presence"] == 1:
                raise freshness.NotFresh("another writer")
            return real(*a, **k)

        def stale_once():
            calls["root"] += 1
            if calls["root"] == 1:
                raise freshness.NotFresh("a hiccup")
            return writer.fresh_root()

        with mock.patch.object(writer, "proved_presence", moved_once):
            sizes = writer.presence_folder_by_folder(digests, writer.fresh_root(), stale_once, gave_up="gave up")
        self.assertEqual(sorted(sizes), digests)
        self.assertEqual(calls["root"], 2)

class ARunWhoseObjectsAnotherRunTook(_Busy):
    FILES = 3

    def test_it_is_not_told_that_the_store_is_too_large_for_a_run(self):
        """The Docker race probe, 2026-12-03: a ``put``'s own housekeeping freed the objects first, and the run said it had spent its time before its first rename."""
        client = self.store.client
        real = client.rename_entry_result

        def taken(repo_id, path, new_name):
            self.stub.files[self.rid].pop(path, None)                    # another run's delete got there first
            return real(repo_id, path, new_name)

        with mock.patch.object(client, "rename_entry_result", side_effect=taken):
            rep = hk.Housekeeper(self.store, "m1", local_now=self.now).report()
        self.assertTrue(rep.dropped, rep.notes)
        self.assertFalse(any("longer than a run is allowed" in n for n in rep.notes), rep.notes)


class AStoreThatMovesSeveralTimesInARow(_Busy):
    FILES = 3

    def test_the_proof_waits_it_out(self):
        """Docker, Pro: ``blobs/`` changed between the root and its listing three times running, and three puts gave up."""
        writer = op.OverlayWriter(self.store, "m1", now=self.now)
        digests = sorted(k.rsplit("/", 1)[1] for k in self.objects())
        real = writer.proved_presence
        calls = [0]

        def moving(*a, **k):
            calls[0] += 1
            if calls[0] <= 5:
                raise freshness.NotFresh("blobs/ moved")
            return real(*a, **k)

        with mock.patch.object(writer, "proved_presence", moving), mock.patch.object(op.time, "sleep") as slept:
            sizes = writer.presence_folder_by_folder(digests, writer.fresh_root(), writer.fresh_root, gave_up="gave up")
        self.assertEqual(sorted(sizes), digests)
        self.assertEqual(slept.call_count, 5)

        calls[0] = -100                                       # for ever: it still ends, and says why
        with mock.patch.object(writer, "proved_presence", side_effect=freshness.NotFresh("for ever")), mock.patch.object(op.time, "sleep"):
            with self.assertRaises(freshness.NotFresh) as caught:
                writer.presence_folder_by_folder(digests, writer.fresh_root(), writer.fresh_root, gave_up="gave up")
        self.assertIn("gave up", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
