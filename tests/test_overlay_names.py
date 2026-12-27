"""Round 36 (Opus): a quarantine name is never used twice, so a rename that lands late cannot recreate a name its run is about to delete; the sweep adopts only runs that a listing newer than
what it saw does not know; a cut download is a failed read, not an unreadable record."""
from __future__ import annotations

import os
import pathlib
import sys
import threading
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_overlay_cli import ADDRESS, _Cli  # noqa: E402
from test_overlay_gc3a import _Auto  # noqa: E402

from git_remote_seafile.blob import cache as cache_mod  # noqa: E402
from git_remote_seafile.blob import metacache, overlay_gc  # noqa: E402
from git_remote_seafile.blob import overlay_hk as hk  # noqa: E402
from git_remote_seafile.blob import overlay_put as op  # noqa: E402
from git_remote_seafile.blob import store as store_mod  # noqa: E402
from git_remote_seafile.client import SeafileClient, SeafileConnectionError  # noqa: E402


class ALateSendAndALiveRunsTombstone(_Auto):
    def machine(self, label: str) -> "tuple[store_mod.Store, op.OverlayWriter]":
        st = store_mod.Store(SeafileClient(server_url=self.stub.base_url, token="t"), self.rid, self.store.root, cache_mod.Cache(self.work / f"cache-{label}"))
        return st, op.OverlayWriter(st, label, ttl=100, now=self.now)

    def needed_and_gone(self) -> "set[str]":
        st = op.OverlayWriter(self.store, "m9", now=self.now).read_store()
        keep, _ = st.keep_set(int(self.stub.clock))
        root = self.store.root.rstrip("/")
        names = {k.rsplit("/", 1)[1] for k in self.stub.files[self.rid] if f"{root}/blobs/" in k}
        return {h for h in keep if h not in names and not any(n.startswith(f"{h}.gc-") or n.startswith(f"{h} (") for n in names)}

    def test_it(self):
        x = self.put_and_delete("a.txt", b"alpha")
        self.due_time()
        b_store, b_writer = self.machine("mB")
        c_store, c_writer = self.machine("mC")
        B = hk.Housekeeper(b_store, "mB", local_now=self.now, writer=b_writer)
        C = hk.Housekeeper(c_store, "mC", local_now=self.now, writer=c_writer)

        held: "list[tuple]" = []
        real_c_rename = c_store.client.rename_entry_result

        def c_rename(repo_id, path, new_name):
            if path.endswith(f"/{x}") and ".gc-" in new_name and not held:
                held.append((repo_id, path, new_name))           # the first send: its answer is lost and it has not landed yet
                raise SeafileConnectionError("ReadTimeout during POST (the server is still working on it)")
            return real_c_rename(repo_id, path, new_name)

        at_delete, go = threading.Event(), threading.Event()
        real_delete_own = overlay_gc._delete_own

        def delete_own(hk_, report, out, state, left, keep, over_budget):
            if hk_ is C:
                at_delete.set()
                go.wait(60)
            return real_delete_own(hk_, report, out, state, left, keep, over_budget)

        c_result: list = []

        def run_c():
            c_result.append(C.free())

        t = threading.Thread(target=run_c)
        real_earlier = overlay_gc._earlier

        def earlier(hk_, run, batch):
            if hk_ is B and not t.is_alive() and not c_result:
                t.start()                                        # C starts after B's decision
                self.assertTrue(at_delete.wait(60), "C did not reach its delete")
            return real_earlier(hk_, run, batch)

        with mock.patch.object(c_store.client, "rename_entry_result", side_effect=c_rename), \
             mock.patch.object(overlay_gc, "_delete_own", delete_own), \
             mock.patch.object(overlay_gc, "_earlier", earlier):
            B.free()
            p_store, p_writer = self.machine("mP")
            src = self.work / "b.txt"
            src.write_bytes(b"alpha")
            self.assertTrue(p_writer.put([op.FileSpec("docs/b.txt", src, 1)]).stored)
            real_c_rename(*held[0])                          # C's first send lands only now
            go.set()
            t.join(60)
        self.assertTrue(c_result)
        self.assertEqual(self.needed_and_gone(), set(), "the put's layer names X and X is neither listed nor quarantined")


class RepairOfACutRead(_Cli):
    def test_a_cut_read_of_a_valid_layer_does_not_make_repair_delete_it(self):
        self.ok("init", ADDRESS)
        self.write("a.txt", b"precious")
        self.ok("put", "a.txt")
        layers = [k for k in self.stub.files[self.rid] if "/layers/" in k]
        self.assertEqual(len(layers), 1)
        layer = layers[0]
        real = SeafileClient.get_file_bytes

        def cut(self_, repo_id, path, max_bytes=None):
            data = real(self_, repo_id, path, max_bytes=max_bytes)
            if data is not None and "/layers/" in path:
                return data[: len(data) // 2]                    # one cut transfer
            return data

        with mock.patch.object(SeafileClient, "get_file_bytes", cut), mock.patch.object(metacache.MetaCache, "body", lambda *a, **k: None):
            code, out, err = self.sf("status", "--repair", "--yes")
        self.assertNotEqual(code, 0, out)
        self.assertIn("the transfer was cut", out + err)
        self.assertIn(layer, self.stub.files[self.rid], "a valid layer was deleted on the evidence of one cut read")
        self.assertIn("a.txt", self.ok("ls"))


class TheSweepAndALiveRun(_Auto):
    def test_a_run_that_starts_after_the_decision_is_no_orphan_to_the_sweep(self):
        self.put_and_delete("a.txt", b"alpha")
        hb = self.put_and_delete("b.txt", b"bravo")
        self.due_time()
        live = os.urandom(8).hex()
        real = overlay_gc._earlier
        root = self.store.root.rstrip("/")

        def earlier(hk_, run, batch):
            if not hasattr(earlier, "done"):
                earlier.done = True
                self.stub.clock += 1
                hk_.writer.write_named("gc/runs", f"{live}.json", b'{"due": [], "mode": "auto", "run": "%s"}' % live.encode())   # a second housekeeper starts now
                self.store.client.rename_entry_result(self.rid, f"{root}/blobs/{hb[:2]}/{hb}", f"{hb}.gc-{live}")               # ... and makes its first tombstone
            return real(hk_, run, batch)

        with mock.patch.object(overlay_gc, "_earlier", earlier):
            r = self.hk.free()
        self.assertTrue(hasattr(earlier, "done"), "the second housekeeper never started")
        self.assertFalse(r.refused)
        self.assertIn(f"{root}/blobs/{hb[:2]}/{hb}.gc-{live}", self.stub.files[self.rid])
        self.assertNotIn(f"{hb}.gc-{live}", r.orphans_adopted, "a live run's tombstone was adopted as an orphan")


class RepairReadsAgain(_Cli):
    def test_a_file_that_reads_now_is_left_alone(self):
        from git_remote_seafile.blob import cli_status
        self.ok("init", ADDRESS)
        self.write("a.txt", b"precious")
        self.ok("put", "a.txt")
        layer = next(k for k in self.stub.files[self.rid] if "/layers/" in k)
        rel = layer[len(self.store.root) + 1:]
        found = {"path": rel, "size": len(self.stub.files[self.rid][layer])}
        self.assertEqual(cli_status._still_unreadable(self.writer, found), "it reads now")
        deleted: "list[str]" = []
        with mock.patch.object(self.writer.client, "delete_file_checked", lambda *a: deleted.append(a)):
            n = cli_status._repair(self.machine, cli_status.Printer(False, __import__("io").StringIO(), __import__("io").StringIO()), {"invalid": [{**found, "ours": True}], "_writer": self.writer, "_store": self.store}, True)
        self.assertEqual((n, deleted), (0, []))


if __name__ == "__main__":
    unittest.main()
