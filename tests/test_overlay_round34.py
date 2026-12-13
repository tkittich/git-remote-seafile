"""Round 34: nothing is deleted on missing evidence."""
from __future__ import annotations

import hashlib
import json
import os
import pathlib
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_overlay_hk import _WithAStore  # noqa: E402

from git_remote_seafile.blob import format_v1 as fmt  # noqa: E402
from git_remote_seafile.blob import freshness, pins, refs  # noqa: E402
from git_remote_seafile.blob import overlay as ov  # noqa: E402
from git_remote_seafile.blob import overlay_hk as hk  # noqa: E402
from git_remote_seafile.blob import overlay_put as op  # noqa: E402
from git_remote_seafile.blob import store  # noqa: E402


class AListedRecordThatCannotBeRead(_WithAStore):
    """Round 34, Gemini D1: a listed layer, delete or setting that answered 404 was left out of the read, and the housekeeper deleted what it kept."""

    def setUp(self) -> None:
        super().setUp()
        r = self.writer.put([self.spec])
        self.assertTrue(r.stored, r.why)
        self.writer.write_record("setting", {"v": 1, "kind": "setting", "seq": 1, "nonce": "b" * 16, "name": "housekeeping", "value": "auto", "machine": "m1"})
        self.delete("docs/a.txt")
        self.stub.clock += 100 + ov.DRIFT + 10                 # the object is due: the control run below frees it

    def run_hk(self, missing: str) -> "hk.Report":
        """A run in which every download below the folder *missing* answers not-found, with nothing remembered from before."""
        real = self.store.client.get_file_bytes
        below = f"{self.store.root.rstrip('/')}/{missing}/"

        def gone(repo_id, path, *a, **k):
            return None if path.startswith(below) else real(repo_id, path, *a, **k)

        writer = op.OverlayWriter(self.store, "m2", now=self.now)
        with mock.patch.object(self.store.client, "get_file_bytes", side_effect=gone):
            return hk.Housekeeper(self.store, "m2", local_now=self.now, writer=writer).report()

    def objects(self) -> "set[str]":
        return {k for k in self.files() if "/blobs/" in k}

    def test_the_control_run_frees_the_due_object(self):
        before = self.objects()
        rep = self.run_hk("nothing-here")
        self.assertEqual(len(rep.deleted), 1, rep)
        self.assertNotEqual(self.objects(), before)

    def test_no_permanent_folder_may_be_missing(self):
        before = self.objects()
        for folder in ("layers", "deletes", "settings"):
            with self.subTest(folder=folder):
                rep = self.run_hk(folder)
                self.assertEqual((rep.deleted, rep.tombstoned), ([], []), folder)
                self.assertTrue(rep.refused, folder)
                self.assertEqual(self.objects(), before, folder)

    def test_a_pending_file_may_vanish(self):
        entry = {"name": "x", "id": "0" * 40, "size": 3, "mtime": 1}
        with mock.patch.object(self.store.client, "get_file_bytes", return_value=None):
            self.assertIsNone(self.writer._read("pending/x", entry))
            for rel in ("layers/0/x", "deletes/x", "settings/x"):
                with self.assertRaises(freshness.NotFresh, msg=rel):
                    self.writer._read(rel, entry)


class AStoreThat011MayWriteIsNeverFreedFrom(_WithAStore):
    """Round 34, Opus 1: a 0.11 object is referred to from outside the store."""

    def due_object(self) -> "set[str]":
        self.assertTrue(self.writer.put([self.spec]).stored)
        self.writer.write_record("setting", {"v": 1, "kind": "setting", "seq": 1, "nonce": "b" * 16, "name": "housekeeping", "value": "auto", "machine": "m1"})
        self.delete("docs/a.txt")
        self.stub.clock += 100 + ov.DRIFT + 10
        return {k for k in self.files() if "/blobs/" in k}

    def unlock(self) -> None:
        marker = next(k for k in self.files() if k.endswith("/.seafile-store"))
        data = json.loads(self.stub.files[self.rid][marker])
        del data["ro_compat"]
        self.stub.files[self.rid][marker] = json.dumps(data).encode("utf-8")
        self.store._marker_checked = False
        self.store.check_root(create=False)

    def test_without_the_lock_nothing_is_renamed_or_deleted_and_it_is_said(self):
        before = self.due_object()
        self.unlock()
        rep = hk.Housekeeper(self.store, "m1", local_now=self.now).report()
        self.assertEqual((rep.tombstoned, rep.deleted), ([], []))
        self.assertTrue(rep.blocked)
        self.assertIn("sfblob upgrade", rep.blocked_why)
        self.assertEqual({k for k in self.files() if "/blobs/" in k}, before)

    def test_a_locked_store_refuses_the_0_11_commands_of_this_version_but_lets_a_pin_go(self):
        old = store.Store(self.store.client, self.store.repo_id, self.store.root, self.store.cache)
        old.check_root(create=False)
        self.assertTrue(old.locked)
        with self.assertRaises(store.StoreError):
            old.put(self.src)
        old.require_writable(removes_old=True)

    def test_a_workers_copy_of_the_store_may_write_what_its_owner_may(self):
        self.store.overlay_writer = True
        self.store._factory = lambda: store.Store(self.store.client, self.store.repo_id, self.store.root, self.store.cache)
        self.store.clone().require_writable()


class APinWrittenWhileUnpinRuns(_WithAStore):
    """Round 34, sift 1: ``unpin`` listed the folder empty, a ``pin`` wrote into it, and the folder's delete took the new pin."""

    def test_it_stays(self):
        ref = refs.parse("sha256:" + "ab" * 32)
        pins.write(self.store, "keep", [ref])
        real = self.store.client.delete_entry
        other = f"{self.store.root}/pins/keep"

        def delete_then_pin(repo_id, path, *a, **k):
            done = real(repo_id, path, *a, **k)
            if path.startswith(other + "/"):                    # the last pin file is gone; another machine pins under the same name before anything else is deleted
                self.store.client.upload_file(repo_id, other, "later.refs", ("sha256:" + "cd" * 32 + chr(10)).encode("ascii"), replace=False)
            return done

        with mock.patch.object(self.store.client, "delete_entry", side_effect=delete_then_pin):
            self.assertTrue(pins.remove(self.store, "keep"))
        self.assertEqual(list(pins.read_all(self.store)), ["keep"])


class WhatTheFormatAccepts(unittest.TestCase):
    """Round 34, Gemini D4 and D15, Opus (integer bounds): decided before any 0.12 store exists."""

    SETTING = {"v": 1, "kind": "setting", "seq": 1, "nonce": "1" * 16, "name": "wait", "value": 7200, "machine": "m"}

    def bad(self, **change):
        with self.assertRaises(fmt.FormatError, msg=change):
            fmt.encode("setting", dict(self.SETTING, **change))

    def test_a_setting_is_typed(self):
        fmt.encode("setting", self.SETTING)
        for value in (False, True, "7d", -1, 2 ** 70):
            self.bad(value=value)
        self.bad(name="housekeeping", value=1)
        for word in ('a"b', "a" + chr(92) + "b", "a" + chr(10) + "b", "caf" + chr(233)):
            self.bad(name="a-later-name", value=word)
        fmt.encode("setting", dict(self.SETTING, name="a-later-name", value="x"))

    def test_a_setting_has_a_sequence_number_and_integers_are_bounded(self):
        with self.assertRaises(fmt.FormatError):
            fmt.encode("setting", {k: v for k, v in self.SETTING.items() if k != "seq"})
        self.assertFalse(fmt._is_int(2 ** 63))
        self.assertFalse(fmt._is_int(-(2 ** 63) - 1, signed=True))
        self.assertTrue(fmt._is_int(2 ** 63 - 1))

    def test_a_later_record_is_never_merely_invalid_however_it_is_spelled(self):
        for change in ({"v": 2}, {"needs": ["something-new"]}):
            body = json.dumps(dict(self.SETTING, value="caf\u00e9", **change), indent=2, ensure_ascii=False).encode("utf-8")
            path = "settings/" + hashlib.sha256(body).hexdigest()
            with self.assertRaises(fmt.TooNew, msg=change):
                fmt.decode(path, body)


class TheNewestSetting(_WithAStore):
    def test_the_higher_sequence_wins_whatever_the_listed_second_says(self):
        base = {"v": 1, "kind": "setting", "name": "housekeeping", "machine": "m1"}
        self.writer.write_record("setting", dict(base, seq=5, nonce="5" * 16, value="off"))
        self.stub.clock += 10
        self.writer.write_record("setting", dict(base, seq=4, nonce="4" * 16, value="auto"))
        st = self.writer.read_store()
        self.assertEqual(st.setting("housekeeping").obj["value"], "off")
        self.assertEqual(st.next_seq(), 6)


class TheRunFileIsProved(_WithAStore):
    """No test held this (found by the mutation check, 2026-12-03): a replica from before the run file answers the whole chain consistently; only the run file it lacks shows it.
    A run that frees is stopped a second time (the quarantine asks for the run file too); a report-only run has only this."""

    def test_a_report_only_run_decides_nothing_from_a_replica_from_before_it_started(self):
        self.assertTrue(self.writer.put([self.spec]).stored)
        self.assertTrue(hk.Housekeeper(self.store, "m1", local_now=self.now).report().decided)
        snapshot = self.stub.snapshot()
        run = hk.Housekeeper(self.store, "m2", local_now=self.now)
        rep = self.run_lagging(run, snapshot)
        self.assertFalse(rep.decided, rep)
        self.assertIn("run file", rep.refused)

    def run_lagging(self, run: "hk.Housekeeper", snapshot: "dict") -> "hk.Report":
        real = run.writer.write_named

        def then_lag(folder, name, body):
            written = real(folder, name, body)
            if name.endswith(".json"):
                self.stub.lagging_replica(snapshot, lambda path, actor: True)
            return written

        with mock.patch.object(run.writer, "write_named", side_effect=then_lag):
            rep = run.report()
        self.stub.lag.clear()
        return rep

    def test_a_run_that_reads_a_replica_from_before_it_started_renames_nothing(self):
        self.assertTrue(self.writer.put([self.spec]).stored)
        self.writer.write_record("setting", {"v": 1, "kind": "setting", "seq": 1, "nonce": "b" * 16, "name": "housekeeping", "value": "auto", "machine": "m1"})
        self.delete("docs/a.txt")
        self.stub.clock += 100 + ov.DRIFT + 10
        self.assertTrue(hk.Housekeeper(self.store, "m1", local_now=self.now).report().deleted)      # gc/runs exists, and the control: a due object is freed
        self.src.write_bytes(b"beta")
        self.assertTrue(self.writer.put([self.spec]).stored)
        self.delete("docs/a.txt", nonce="e" * 16)
        self.stub.clock += 100 + ov.DRIFT + 10
        before = {k for k in self.files() if "/blobs/" in k}
        snapshot = self.stub.snapshot()
        run = hk.Housekeeper(self.store, "m2", local_now=self.now)
        rep = self.run_lagging(run, snapshot)
        self.assertEqual((rep.tombstoned, rep.deleted, rep.decided), ([], [], False), rep.refused)
        self.assertIn("run file", rep.refused)
        self.assertEqual({k for k in self.files() if "/blobs/" in k}, before)


class ARunRefusedBecauseTheStoreWasMoving(_WithAStore):
    """Round 34, Opus 2 and Gemini D2: its done file said nothing, so the next try was a day later; on a busy store that was for ever."""

    def test_it_says_there_is_more_so_the_next_try_is_soon(self):
        self.assertTrue(self.writer.put([self.spec]).stored)
        self.writer.write_record("setting", {"v": 1, "kind": "setting", "seq": 1, "nonce": "b" * 16, "name": "housekeeping", "value": "auto", "machine": "m1"})
        run = hk.Housekeeper(self.store, "m1", local_now=self.now)
        with mock.patch.object(run, "_attempt", side_effect=freshness.NotFresh("another machine wrote")):
            rep = run.report()
        self.assertTrue(rep.refused and rep.moved, rep)
        body = json.loads(self.stub.files[self.rid][f"{self.store.root}/gc/runs/{rep.run}.done"])
        self.assertIs(body.get("more"), True)


@unittest.skipIf(os.environ.get("GRS_MUTATED_COPY"), "inside a mutated copy every row would fail this, whatever it removed (round 35)")
class TheMutationRowsStillPointAtCode(unittest.TestCase):
    """The mutation check is run by hand, so a row whose code moved went unnoticed (three, in the split of 2026-12-03)."""

    def test_every_row_matches_exactly_once(self):
        import importlib.util
        root = pathlib.Path(__file__).resolve().parent.parent
        spec = importlib.util.spec_from_file_location("mutations_overlay", root / "tools" / "mutations_overlay.py")
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        stale = [what for what, rel, old, _new in module.M if (root / rel).read_text(encoding="utf-8").count(old) != 1]
        self.assertEqual(stale, [])


class NoRecordIsReadWithoutACap(unittest.TestCase):
    """R1, round 34 Gemini D16: a huge file under ``layers/`` or ``gc/runs/`` must not be read into memory.  Every download in the blob package names its limit."""

    def test_every_download_of_a_whole_file_passes_max_bytes(self):
        import ast
        bare: "list[str]" = []
        for path in sorted((pathlib.Path(__file__).resolve().parent.parent / "git_remote_seafile" / "blob").glob("*.py")):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.Call) and getattr(node.func, "attr", "") in ("get_file_bytes", "get_file_text") and not any(k.arg == "max_bytes" for k in node.keywords):
                    bare.append(f"{path.name}:{node.lineno}")
        self.assertEqual(bare, [])


if __name__ == "__main__":
    unittest.main()
