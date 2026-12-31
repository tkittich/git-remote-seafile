"""A request budget per command, on a small store on the stub: a change that makes a command ask the server more is seen here.  A count above its budget fails; one well below it fails
too, so that the gain is kept (lower the number)."""
from __future__ import annotations

import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_overlay_cli import ADDRESS, _Cli  # noqa: E402

#: requests of each command, run in this order on one store (20 small files in one folder).  An unchanged put
#: looks for every object before it says "already there" (it was 20 requests when it only read the names), through a
#: root that shows a record written for it (W785: 37 before).
#: A folder that is not there costs a listing of its parent as well: one "not found" is not believed (status and a store that never freed anything: 2).
BUDGET = {"put (new)": 151, "put (unchanged)": 44, "ls": 10, "status": 20, "get (cold)": 52, "delete": 43, "undo": 60}          # undo writes its record twice (W338), and lists each object folder of what came back before it says "back" (W481: 20 files, 20 folders; at most 256)
SLACK = 0.10


class RequestBudget(_Cli):
    def test_each_command_stays_within_its_budget(self):
        self.ok("init", ADDRESS)
        for i in range(20):
            self.write(f"d/f{i:02}.txt", f"file {i}".encode() * 20)
        got: "dict[str, int]" = {}

        def count(label: str, *argv: str) -> None:
            mark = len(self.stub.log)
            self.ok(*argv)
            got[label] = len(self.stub.log) - mark

        count("put (new)", "put", "d")
        count("put (unchanged)", "put", "d")
        count("ls", "ls")
        count("status", "status")
        self.store.cache.clear()
        count("get (cold)", "get", "d", "-o", str(self.work / "out"))
        count("delete", "delete", "d", "--yes")
        count("undo", "undo", "d")
        over = {k: (v, BUDGET[k]) for k, v in got.items() if not BUDGET[k] * (1 - SLACK) <= v <= BUDGET[k] * (1 + SLACK)}
        self.assertEqual(over, {}, f"(requests, budget); all counts: {got}")


if __name__ == "__main__":
    unittest.main()
