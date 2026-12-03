"""What the housekeeper's re-read must be newer than (round 35, Opus L1 and L2): every tombstone it will delete, however late its rename landed, and every pending file its own listing names."""
from __future__ import annotations

import pathlib
import sys
import threading
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_overlay_hk import _WithAStore  # noqa: E402

from git_remote_seafile.blob import cache as cache_mod  # noqa: E402
from git_remote_seafile.blob import overlay as ov  # noqa: E402
from git_remote_seafile.blob import overlay_gc  # noqa: E402
from git_remote_seafile.blob import overlay_hk as hk  # noqa: E402
from git_remote_seafile.blob import overlay_put as op  # noqa: E402
from git_remote_seafile.blob import store as store_mod  # noqa: E402
from git_remote_seafile.client import SeafileClient, SeafileConnectionError  # noqa: E402


class ARenameThatLandsAfterItsRunLookedAway(_WithAStore):
    def setUp(self) -> None:
        super().setUp()
        r = self.writer.put([self.spec])
        self.assertTrue(r.stored, r.why)
        self.x = r.objects[0]
        self.writer.write_record("setting", {"v": 1, "kind": "setting", "seq": 1, "nonce": "b" * 16, "name": "housekeeping", "value": "auto", "machine": "m1"})
        self.delete("docs/a.txt")
        self.stub.clock += 100 + ov.DRIFT + 10                  # X is due
        self.root = self.store.root.rstrip("/")

    def blobs(self) -> "set[str]":
        return {k.rsplit("/", 1)[1] for k in self.files() if f"{self.root}/blobs/" in k}

    def run_hk(self, *, lag_reread: bool, late: bool = True):
        client = self.store.client
        real_rename = client.rename_entry_result
        held: "list[tuple]" = []
        x = self.x
        snap: "list[dict]" = []
        put_result: list = []

        def rename(repo_id, path, new_name):
            if late and path.endswith(f"/{x}") and new_name.startswith(f"{x}.gc-") and not held:
                held.append((repo_id, path, new_name))
                raise SeafileConnectionError("ReadTimeout during POST (the server is still working on it)")
            return real_rename(repo_id, path, new_name)

        run = hk.Housekeeper(self.store, "m1", local_now=self.now, writer=op.OverlayWriter(self.store, "m1", now=self.now))
        real_named = run.writer.write_named

        def named(folder, name, body):
            w = real_named(folder, name, body)
            if name.startswith("settle-") and held and not snap:
                snap.append(self.stub.snapshot())             # the state a lagging replica will serve: the witness, and nothing after it
                # another machine puts the same bytes under another path: its pending file, its presence check (X is under its own name), its layer
                src = self.work / "b.txt"
                src.write_bytes(b"alpha")
                other = op.OverlayWriter(self.store, "m2", ttl=100, now=self.now)
                put_result.append(other.put([op.FileSpec("docs/b.txt", src, 1)]))
                real_rename(*held[0])                         # ... and only now does the timed-out rename commit
            return w

        real_settle = overlay_gc._settle

        def settle(*a, **k):
            state = real_settle(*a, **k)                      # through live roots: the tombstone is shown
            armed[0] = bool(lag_reread and snap)
            return state

        armed = [False]
        real_root_showing = overlay_gc._root_showing

        def root_showing(hk_, witness):
            if armed[0] and not self.stub.lag:
                self.stub.lagging_replica(snap[0], lambda p, actor: True)   # the re-read's root and folders come from a replica at the settle witness
            return real_root_showing(hk_, witness)

        real_pins = run.pins_held

        def pins(root):
            out = real_pins(root)
            self.stub.lag.clear()                             # only the re-read is served by the old replica
            return out

        with mock.patch.object(client, "rename_entry_result", side_effect=rename), \
             mock.patch.object(run.writer, "write_named", side_effect=named), \
             mock.patch.object(overlay_gc, "_settle", side_effect=settle), \
             mock.patch.object(overlay_gc, "_root_showing", side_effect=root_showing), \
             mock.patch.object(run, "pins_held", side_effect=pins):
            rep = run.report()
        self.stub.lag.clear()
        return rep, put_result

    def needed_and_gone(self) -> "set[str]":
        st = op.OverlayWriter(self.store, "m3", now=self.now).read_store()
        keep, _ = st.keep_set(int(self.stub.clock))
        names = self.blobs()
        return {h for h in keep if h not in names and not any(n.startswith(f"{h}.gc-") for n in names)}

    def test_control_no_lag(self):
        rep, put = self.run_hk(lag_reread=False)
        self.assertTrue(put and put[0].stored)
        self.assertEqual(self.needed_and_gone(), set(), (rep.deleted, rep.notes, rep.refused))

    def test_late_rename_and_a_reread_replica_at_the_witness(self):
        rep, put = self.run_hk(lag_reread=True)
        self.assertTrue(put and put[0].stored)
        self.assertEqual(self.needed_and_gone(), set(), "LOSS: the layer of docs/b.txt names an object that is neither listed nor quarantined")


class APendingFileThatVanishesUnderAStaleListing(_WithAStore):
    def setUp(self) -> None:
        super().setUp()
        r = self.writer.put([self.spec])
        self.assertTrue(r.stored, r.why)
        self.x = r.objects[0]
        self.writer.write_record("setting", {"v": 1, "kind": "setting", "seq": 1, "nonce": "b" * 16, "name": "housekeeping", "value": "auto", "machine": "m1"})
        self.delete("docs/a.txt")
        self.stub.clock += 100 + ov.DRIFT + 10
        self.root = self.store.root.rstrip("/")

    def blobs(self) -> "set[str]":
        return {k.rsplit("/", 1)[1] for k in self.files() if f"{self.root}/blobs/" in k}

    def other_machine(self) -> op.OverlayWriter:
        st = store_mod.Store(SeafileClient(server_url=self.stub.base_url, token="t"), self.rid, self.store.root, cache_mod.Cache(self.work / "cache-m2"))
        return op.OverlayWriter(st, "m2", ttl=100, now=self.now)

    def run_case(self, stale_listings: bool):
        client = self.store.client
        real_rename = client.rename_entry_result
        x = self.x
        other = self.other_machine()
        at_layer, go = threading.Event(), threading.Event()
        real_record = other.write_record
        result: list = []

        def record(kind, obj):
            if kind == "layer" and not at_layer.is_set():
                at_layer.set()                                  # pending written, X seen under its own name: the put is uploading its other objects
                go.wait(30)
            return real_record(kind, obj)

        def the_put():
            src = self.work / "b.txt"
            src.write_bytes(b"alpha")
            with mock.patch.object(other, "write_record", side_effect=record):
                result.append(other.put([op.FileSpec("docs/b.txt", src, 1)]))

        t = threading.Thread(target=the_put)

        def rename(repo_id, path, new_name):
            if path.endswith(f"/{x}") and new_name.startswith(f"{x}.gc-") and not t.is_alive() and not result:
                t.start()
                self.assertTrue(at_layer.wait(30))              # the put is between its look and its layer
            return real_rename(repo_id, path, new_name)

        real_settle = overlay_gc._settle

        def settle(*a, **k):
            state = real_settle(*a, **k)
            armed[0] = True
            return state

        armed = [False]
        real_root_showing = overlay_gc._root_showing

        def root_showing(hk_, witness):
            if armed[0]:
                armed[0] = False
                snap = self.stub.snapshot()                      # a state after every witness written so far (the settle's, and a later one if the code writes it)
                go.set()
                t.join(30)                                       # the put writes its layer and removes its pending file
                if stale_listings:
                    pending_files = f"{self.root}/pending/"
                    self.stub.lagging_replica(snap, lambda p, actor: not p.startswith(pending_files))   # listings from that state; pending bodies from the live server
            return real_root_showing(hk_, witness)

        run = hk.Housekeeper(self.store, "m1", local_now=self.now, writer=op.OverlayWriter(self.store, "m1", now=self.now))
        real_pins = run.pins_held

        def pins(root):
            out = real_pins(root)
            self.stub.lag.clear()
            return out

        with mock.patch.object(client, "rename_entry_result", side_effect=rename), \
             mock.patch.object(overlay_gc, "_settle", side_effect=settle), \
             mock.patch.object(overlay_gc, "_root_showing", side_effect=root_showing), \
             mock.patch.object(run, "pins_held", side_effect=pins):
            rep = run.report()
        self.stub.lag.clear()
        go.set()
        return rep, result

    def needed_and_gone(self) -> "set[str]":
        st = op.OverlayWriter(self.store, "m3", now=self.now).read_store()
        keep, _ = st.keep_set(int(self.stub.clock))
        names = self.blobs()
        return {h for h in keep if h not in names and not any(n.startswith(f"{h}.gc-") for n in names)}

    def test_control_listings_not_stale(self):
        rep, put = self.run_case(False)
        self.assertTrue(put and put[0].stored, put)
        self.assertEqual(self.needed_and_gone(), set(), (rep.deleted, rep.notes))

    def test_stale_listings_live_bodies(self):
        rep, put = self.run_case(True)
        self.assertTrue(put and put[0].stored, put)
        self.assertEqual(self.needed_and_gone(), set(), "LOSS")


class TheRecordFoldersComeFromOneRoot(_WithAStore):
    """A put writes its layer and then removes its pending file: two roots could show neither (tools/proof_model.py)."""

    def test_the_re_read_lists_all_four_through_the_same_root(self):
        self.assertTrue(self.writer.put([self.spec]).stored)
        self.delete("docs/a.txt")
        run = hk.Housekeeper(self.store, "m1", local_now=self.now, writer=op.OverlayWriter(self.store, "m1", now=self.now))
        root = run.writer.fresh_root()
        parents = []
        real = overlay_gc.freshness._child

        def child(store, parent, name, what):
            if name in overlay_gc.fmt.READ_ORDER:
                parents.append(parent)
            return real(store, parent, name, what)

        with mock.patch.object(overlay_gc.freshness, "_child", child):
            overlay_gc._read_through(run, root)
        self.assertGreaterEqual(len(parents), 2)
        self.assertTrue(all(p is root for p in parents))


if __name__ == "__main__":
    unittest.main()
