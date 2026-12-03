"""Step 0 of specs HOUSEKEEPING_COST.md and the cache measurements: requests by kind, on the stub, of one freeing run, of a cold ``ls``, and of a ``put`` that changes one file.

    python tools/bench_hk_run.py [N]          # N small files (default 2000), put in layers of 100

Stub requests are not seconds; the table prints what each count would take at a few latencies if the requests ran one after another (an upper bound: some run in parallel)."""
import collections
import os
import pathlib
import sys

_HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parent))
sys.path.insert(0, str(_HERE.parent / "tests"))

import unittest  # noqa: E402

from test_overlay_cli import ADDRESS, _Cli  # noqa: E402

N = int(sys.argv[1]) if len(sys.argv) > 1 and sys.argv[1].isdigit() else 2000


def kind(method: str, path: str) -> str:
    if "operation=rename" in path or (method == "POST" and "/file/" in path):
        return "rename/file post"
    if "batch" in path or method == "DELETE":
        return "delete"
    if "/dir/" in path:
        return "listing blobs" if "blobs" in path else "listing other" if method == "GET" else "folder write"
    if "upload" in path:
        return "upload"
    return "download/other"


class Bench(_Cli):
    def test_it(self):
        self.ok("init", ADDRESS)
        for start in range(0, N, 100):
            for i in range(start, min(N, start + 100)):
                self.write(f"d/{start}/f{i}.bin", f"file {i} ".encode() * 8)
            self.ok("put", f"d/{start}")

        def measure(label: str, *argv: str) -> None:
            mark = len(self.stub.log)
            out = self.ok(*argv)
            got = collections.Counter(kind(str(m), str(p)) for m, p in self.stub.log[mark:])
            total = sum(got.values())
            print(f"\n{label}: {total} requests {dict(got)}")
            print("   one after another: " + ", ".join(f"{ms} ms -> {total * ms / 1000:.0f} s" for ms in (5, 20, 75, 200)))
            print("   " + out.strip().replace("\n", " | ")[:300])

        self.write("d/0/f0.bin", b"changed")
        measure("put, one file changed", "put", "d/0/f0.bin")
        self.store.cache.clear()
        for p in (self.work / "meta").glob("*") if (self.work / "meta").is_dir() else []:
            os.unlink(p)
        measure("ls (record cache as the machine has it)", "ls")
        self.ok("config", "wait", "2h")
        self.ok("delete", "d", "--yes")
        self.ok("config", "housekeeping", "auto")
        self.stub.clock += 2 * 86400
        measure("one freeing run", "free")


if __name__ == "__main__":
    suite = unittest.TestSuite([Bench("test_it")])
    raise SystemExit(0 if unittest.TextTestRunner(verbosity=0).run(suite).wasSuccessful() else 1)
