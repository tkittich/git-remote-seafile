"""What one housekeeper run costs in requests on a store of N objects (the architect's brief, weak spot 2): the stub counts every request.  ``python tools/bench_hk_cost.py [N] [FILES_PER_PUT]``.

A run with nothing due reads ``layers/``, ``pending/``, ``deletes/``, ``settings/`` through a proved root and lists the fan-out folders it needs; this prints the requests of that run, of a run
with one object due, and of the same run after the put log grew, so the growth with N is visible.  Stub requests are not seconds: multiply by the latency of your server."""
import os
import pathlib
import sys

_HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parent))
sys.path.insert(0, str(_HERE.parent / "tests"))

from test_overlay_gc3a import _Auto  # noqa: E402

from git_remote_seafile.blob import overlay_put as op  # noqa: E402

N = int(sys.argv[1]) if len(sys.argv) > 1 and sys.argv[1].isdigit() else 2000
PER = int(sys.argv[2]) if len(sys.argv) > 2 and sys.argv[2].isdigit() else 250


class Cost(_Auto):
    def test_cost(self):
        made = 0
        puts = 0
        while made < N:
            specs = []
            for i in range(min(PER, N - made)):
                p = self.work / f"f{made + i}.bin"
                p.write_bytes(os.urandom(24) + str(made + i).encode())
                specs.append(op.FileSpec(f"data/f{made + i}.bin", p, 1))
            r = self.writer.put(specs)
            self.assertTrue(r.stored, r.why)
            made += len(specs)
            puts += 1
        hits = lambda: len(self.stub.log)                                   # noqa: E731  (every request: method and path)
        self.stub.clock += 100
        before = hits()
        rep = self.hk.report()
        print(f"N={N} objects in {puts} layers: a run with nothing due: {hits() - before} requests (decided={rep.decided}, due={len(rep.due)})")
        self.stub.clock += 100
        before = hits()
        rep = self.hk.report()
        print(f"   the next run, still nothing due: {hits() - before} requests")
        for i in range(20):                                                 # twenty deletes, past their wait: a batch is due
            self.delete(f"data/f{i}.bin", nonce=f"{i:016d}")
        self.stub.clock += 100 + 2 * 3600                                    # past the delete's wait and the drift
        before = hits()
        rep = self.hk.report()
        print(f"   a run with {len(rep.due)} due, {len(rep.tombstoned)} renamed aside and {len(rep.deleted)} deleted in the same run: {hits() - before} requests")
        self.stub.clock += 100
        before = hits()
        rep = self.hk.report()
        print(f"   the run after it, nothing due again: {hits() - before} requests")


if __name__ == "__main__":
    import unittest
    unittest.main(argv=[sys.argv[0], "Cost.test_cost"])
