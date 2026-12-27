"""Round 33 (batch A): 0.11 pins stop freeing; the batch confirm's witness; "already there" beside a put in flight; the throttle patience; two writers.  Run with ``unittest``."""

from __future__ import annotations

import hashlib
import json
import pathlib
import sys
import unittest
from git_remote_seafile.blob.overlay_put import OverlayWriter
import unittest.mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_overlay_cli import ADDRESS, _Cli  # noqa: E402
from test_overlay_migrate import _Old  # noqa: E402
from git_remote_seafile import client as client_mod  # noqa: E402
from git_remote_seafile.blob import batch_put, overlay_gc, overlay_hk, pins, refs  # noqa: E402
from git_remote_seafile.blob import format_v1 as fmt  # noqa: E402


class PinsStopFreeing(_Old):
    def objects(self) -> "list[str]":
        prefix = f"{self.store.root}/blobs/"
        return sorted(k.rsplit("/", 1)[1] for k in self.stub.files.get(self.rid, {}) if k.startswith(prefix) and ".gc-" not in k)

    def auto(self) -> None:
        self.stub.clock += 2
        self.stub.faults["keep_days"] = -1
        self.ok("config", "wait", "2h")

    def test_a_migrated_pin_keeps_its_object_until_it_is_unpinned(self):
        a = self.old_put("a.txt", b"alpha pinned by 0.11")
        pins.write(self.store, "trip", [refs.parse("sha256:" + a)])
        self.ok("upgrade")
        self.auto()
        self.ok("delete", "migrated/trip", "--yes")
        self.stub.clock += 2 * 86400
        said = self.sf("free")
        self.assertIn("0.11 pins (trip)", said[1] + said[2])
        self.assertIn(a, self.objects())
        pins.remove(self.store, "trip")
        self.stub.clock += 2 * 86400
        self.ok("free")
        self.assertNotIn(a, self.objects(), "with no pin left the deleted object is freed")

    def test_the_pins_come_from_the_re_read_root_and_not_from_the_decision_root(self):
        self.store.lock()
        self.write("x.txt", b"same bytes")
        self.ok("put", "x.txt")
        h = self.objects()[0]
        self.auto()
        self.ok("delete", "x.txt", "--yes")
        self.stub.clock += 2 * 86400
        real, calls = overlay_gc._settle_witness, []

        def pin_then_witness(hk, run):
            calls.append(1)
            if len(calls) == 2:                            # after the settle saw the tombstones: only a root newer than this witness is sure to show the pin
                pins.write(self.store, "late", [refs.parse("sha256:" + h)])
            return real(hk, run)

        with unittest.mock.patch.object(overlay_gc, "_settle_witness", pin_then_witness):
            _code, out, err = self.sf("free")
        self.assertIn("0.11 pins are listed (late): this run's tombstones go back", out + err)
        self.assertGreaterEqual(len(calls), 2, "the run must have reached its second witness")
        self.assertIn(h, self.objects())

    def test_a_pin_written_after_the_decision_sends_the_tombstones_back(self):
        self._late_pin(adoption=False)

    def test_adopting_an_old_copy_does_not_mean_the_due_object_moved(self):
        self._late_pin(adoption=True)

    def _late_pin(self, *, adoption: bool):
        self.store.lock()                                   # a store the overlay frees from
        self.write("x.txt", b"same bytes")
        self.ok("put", "x.txt")
        h = self.objects()[0]
        self.auto()
        self.ok("delete", "x.txt", "--yes")
        self.stub.clock += 2 * 86400
        calls: "list[int]" = []
        real = overlay_hk.Housekeeper.pins_held

        def pin_then_look(hk, root):
            calls.append(1)
            if len(calls) == 2:                            # the re-read after the renames: a 0.11 machine pinned the bytes in between
                pins.write(self.store, "late", [refs.parse("sha256:" + h)])
                root = hk.writer.fresh_root()
            return real(hk, root)

        report = overlay_hk.Housekeeper.free
        if adoption:
            path = f"{self.store.root}/blobs/{h[:2]}/{h}"
            old = path + ".gc-1234567890abcdef00"
            self.stub.files[self.rid][old] = self.stub.files[self.rid][path]
            self.stub.touch(self.rid, old)
            self.stub.clock += 10 * 86400  # make an orphan sweep due
            rename = client_mod.SeafileClient.rename_entry_result

            def miss_original(client, repo_id, source, target):
                if source == path:
                    raise client_mod.SeafileAPIError("the original was never moved")
                return rename(client, repo_id, source, target)

            patcher = unittest.mock.patch.object(client_mod.SeafileClient, "rename_entry_result", miss_original)
            patcher.start()
            self.addCleanup(patcher.stop)

        def slow_report(hk):
            result = report(hk)
            self.assertEqual(result.adopted, [h] if adoption else [])
            self.assertEqual(result.rescued, [] if adoption else [h])
            self.stub.clock += 3700     # even when time is up a rename undone in this run freed nothing
            return result

        with unittest.mock.patch.object(overlay_hk.Housekeeper, "pins_held", pin_then_look), \
                unittest.mock.patch.object(overlay_hk.Housekeeper, "free", slow_report):
            code, out, err = self.sf("free", "--max-time", "1h", "--json")
        self.assertGreaterEqual(len(calls), 2, "the run must have reached its re-read")
        self.assertIn(h, self.objects())
        self.assertEqual(code, 1, out + err)
        doc = json.loads(out)
        self.assertIn("made no progress", doc["stopped"])
        self.assertEqual([r["left"] for r in doc["runs"]], [1])


class TheConfirmWitness(_Cli):
    def test_a_lost_move_confirmed_by_a_replica_from_before_the_quarantine(self):
        y_bytes = b"the object a stale confirm could vouch for " * 3
        self.ok("init", ADDRESS)
        for i in range(12):
            self.write(f"tree/f{i}.txt", f"filler {i} ".encode() * 9)
        self.write("other.txt", b"something else")
        self.ok("put", "other.txt")
        y = hashlib.sha256(y_bytes).hexdigest()
        key = f"{self.store.root}/blobs/{y[:2]}/{y}"
        self.stub.files[self.rid][key] = y_bytes
        self.stub.touch(self.rid, key)
        snap = self.stub.snapshot()                                         # a replica that stopped here
        self.stub.files[self.rid][f"{key}.gc-0a1b2c3d"] = self.stub.files[self.rid].pop(key)     # then Y was quarantined
        self.stub.touch(self.rid, key, f"{key}.gc-0a1b2c3d")
        self.write("tree/y.txt", y_bytes)
        real_upload = batch_put.upload
        confirmed: "list[int]" = []

        def upload_lost_then_lag(writer, wanted, pending_id):
            self.stub.faults["batch_move_lost"] = 1                         # every move answers 200 and moves nothing (F9)
            try:
                moved = real_upload(writer, wanted, pending_id)
            finally:
                self.stub.faults.pop("batch_move_lost", None)
            confirmed.extend(1 for d in moved if d == y)
            self.stub.lagging_replica(snap)
            return moved

        real_confirm = OverlayWriter.presence_by_folder

        def caught_up(writer, objects, root=None, listed=None):
            seen = real_confirm(writer, objects, root, listed)
            self.stub.lag.clear()                                       # the replica catches up right after the confirm
            return seen

        with unittest.mock.patch.object(batch_put, "upload", upload_lost_then_lag), unittest.mock.patch.object(OverlayWriter, "presence_by_folder", caught_up):
            code, out, err = self.sf("put", "tree")
        self.stub.lag.clear()
        self.assertTrue(confirmed, "Y must reach the confirm, or this test proves nothing")
        named = any(y in json.dumps(fmt.decode(k.split(self.store.root + "/", 1)[1], v)) for k, v in self.stub.files[self.rid].items() if "/layers/" in k)
        self.assertFalse(code == 0 and named and key not in self.stub.files[self.rid], out + err)


class AlreadyThereInFlight(_Cli):
    def test_a_put_beside_a_pending_put_writes_a_layer(self):
        self.ok("init", ADDRESS)
        self.write("a.txt", b"A")
        self.ok("put", "a.txt")
        self.assertIn("already there", self.ok("put", "a.txt"))
        self.other_machine().write_pending(99, ["0" * 64], 3600)
        self.assertNotIn("already there", self.ok("put", "a.txt"))

    def other_machine(self):
        from git_remote_seafile.blob.overlay_put import OverlayWriter
        return OverlayWriter(self.store, machine="elsewhere")


class ThePatience(unittest.TestCase):
    def test_it_is_off_until_a_blob_command_asks(self):
        c = client_mod.SeafileClient(server_url="http://x.invalid", token="t")
        adapters = [a for s in (c.session, c._file_session) for a in s.adapters.values()]
        self.assertFalse(any(a.patient for a in adapters))
        c.wait_out_throttles()
        self.assertTrue(all(a.patient for a in adapters))


class TwoWriters(_Cli):
    def test_a_put_survives_writes_to_the_folders_it_is_checking(self):
        self.ok("init", ADDRESS)
        bodies = [f"file {i} ".encode() * 40 for i in range(300)]
        for i, body in enumerate(bodies):
            self.write(f"d/f{i:03d}.txt", body)
        folders = sorted({hashlib.sha256(b).hexdigest()[:2] for b in bodies})
        for i in range(600):                                   # the fan-out folders exist already: a store in use
            self.write(f"before/f{i:03d}.txt", f"earlier {i} ".encode() * 40)
        self.ok("put", "before")
        seen = [0]

        def other_writer() -> None:
            seen[0] += 1
            if seen[0] % 5 == 0:
                self.stub.touch(self.rid, f"{self.store.root}/blobs/{folders[(seen[0] // 5) % len(folders)]}/other-{seen[0]}")

        self.stub.get_hooks = [(lambda path: "/dir/" in path and "/blobs/" in path.replace("%2F", "/"), other_writer)]
        try:
            self.ok("put", "d")
        finally:
            self.stub.get_hooks = []
        self.assertGreater(seen[0], 100)


if __name__ == "__main__":
    unittest.main()
