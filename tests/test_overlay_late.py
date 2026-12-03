"""``status --repair`` and late layers: only old ones that nothing builds on, never in a store where they are the content."""
from __future__ import annotations

import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_overlay_cli import ADDRESS, _Cli  # noqa: E402


class LateLayers(_Cli):
    def setUp(self) -> None:
        super().setUp()
        self.ok("init", ADDRESS)
        self.write("a.txt", b"alpha")
        self.ok("put", "a.txt")

    def late(self, nonce: int) -> str:
        good = self.writer.read_store().valid_layers()[0].obj
        before = {k for k in self.stub.files[self.rid] if "/layers/" in k}
        self.writer.write_record("layer", {**good, "expires": 1, "seq": good["seq"] + nonce, "parents": []})
        return next(iter({k for k in self.stub.files[self.rid] if "/layers/" in k} - before))

    def layers(self) -> "set[str]":
        return {k for k in self.stub.files[self.rid] if "/layers/" in k}

    def test_an_old_late_layer_is_removed_and_a_young_one_is_left(self):
        old = self.late(1)
        self.stub.clock += 8 * 86400
        young = self.late(2)
        self.write("b.txt", b"bravo")
        self.ok("put", "b.txt")
        out = self.ok("status", "--repair", "--yes")
        self.assertIn("deleted", out)
        self.assertNotIn(old, self.layers())
        self.assertIn(young, self.layers())
        self.assertIn("a.txt", self.ok("ls"))

    def test_a_dry_run_removes_nothing(self):
        old = self.late(1)
        self.stub.clock += 8 * 86400
        self.assertIn("would delete", self.ok("status", "--repair", "--dry-run"))
        self.assertIn(old, self.layers())

    def test_where_late_layers_outnumber_valid_ones_none_is_offered(self):
        made = {self.late(1), self.late(2)}
        self.stub.clock += 8 * 86400
        self.sf("status", "--repair", "--yes")
        self.assertLessEqual(made, self.layers())


if __name__ == "__main__":
    unittest.main()
