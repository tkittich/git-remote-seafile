"""A delete that another machine undid while it was running is left undone: no second record is written over the undo, and it is not reported as deleted (round 34, G-D8)."""
from __future__ import annotations

import pathlib
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_overlay_hk import _WithAStore  # noqa: E402

from git_remote_seafile.blob import overlay_ops  # noqa: E402


class AnUndoMadeWhileTheDeleteRuns(_WithAStore):
    def delete_while_another_machine_undoes(self, *, by_layer: bool):
        stored = self.writer.put([self.spec])
        self.assertTrue(stored.stored)
        self.stub.clock += 10                                   # the layer is listed before the record
        layer = self.writer.read_store().valid_layers()[0].id
        real = overlay_ops.proved_read
        undone = []

        def undo_first(writer, tries=3, witnesses=()):
            if not undone:
                undone.append(True)
                st = writer.read_store()
                with mock.patch.object(overlay_ops, "proved_read", real):
                    overlay_ops.undo(writer, [(st.deletes[0], "all")], machine="m2", now=float(self.stub.clock))
            return real(writer, tries, witnesses)

        with mock.patch.object(overlay_ops, "proved_read", undo_first):
            done = overlay_ops.delete(self.writer, paths=[] if by_layer else ["docs/a.txt"], layers=[layer] if by_layer else [], machine="m1")
        return done[0], self.writer.read_store()

    def check(self, by_layer: bool) -> None:
        d, st = self.delete_while_another_machine_undoes(by_layer=by_layer)
        self.assertEqual(len(st.deletes), 1, "a second delete record was written over the undo")
        self.assertIn("docs/a.txt", st.view_entries())
        self.assertTrue(d.undone)
        self.assertFalse(d.hidden)
        self.assertFalse(d.retried)

    def test_a_layer_delete(self):
        self.check(by_layer=True)

    def test_a_path_delete(self):
        self.check(by_layer=False)


if __name__ == "__main__":
    unittest.main()
