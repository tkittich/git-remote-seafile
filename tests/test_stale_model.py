"""The stale-listing pending model (tools/stale_model.py; BLOB_FOR_A_PERSON.md draft 11, section 4 rules 2 and 5; GLM-5.4, round 15).

What these tests pin (the rows of GLM's table, at TMAX 2):

* with both listing proofs (the witness on the housekeeper's re-read, and on the put's presence listing of ``blobs/<xx>/``) every environment is
  SAFE, the grace can be 0, and the final is not vacuous;
* without the proof of the put's presence listing (draft 10 as written) the design **loses** once one listing can be older than the grace: so the
  witness covers ``blobs/<xx>/`` (draft 11);
* without the proof of the re-read it loses at grace <= lag;
* the claim "the grace has no safety role" holds only in a proved world;
* every ``cache`` behaviour is also a ``window`` behaviour (a SAFE ``window`` row covers its ``cache`` row).
"""

from __future__ import annotations

import importlib.util
import pathlib
import sys
import unittest

_PATH = pathlib.Path(__file__).resolve().parent.parent / "tools" / "stale_model.py"
_SPEC = importlib.util.spec_from_file_location("stale_model", _PATH)
assert _SPEC is not None and _SPEC.loader is not None
sm = importlib.util.module_from_spec(_SPEC)
sys.modules["stale_model"] = sm
_SPEC.loader.exec_module(sm)


def row(prefix):
    """The ROWS entry whose name starts with ``prefix``: (name, flags, grace, lag, mode)."""
    hits = [r for r in sm.ROWS if r[0].startswith(prefix + " ")]
    assert len(hits) == 1, prefix
    return hits[0]


def run(prefix, tmax=2, cap=1_500_000):
    name, flags, grace, lag, mode = row(prefix)
    old = sm.TMAX
    sm.TMAX = tmax
    try:
        st = {}
        n, found = sm.search(flags, lag=lag, grace=grace, stats=st, cap=cap, mode=mode)
        return n, found, st
    finally:
        sm.TMAX = old


class TheFinalWithBothProofs(unittest.TestCase):
    def test_every_environment_is_safe_and_not_vacuous(self):
        for r in ("A0", "A1", "A2", "A3", "A4"):
            with self.subTest(r):
                n, found, st = run(r)
                self.assertEqual(found, {}, found)
                self.assertGreater(st["gone"], 0, "vacuous: h is never gone")

    def test_the_grace_can_be_zero_with_both_proofs(self):
        n, found, st = run("F1")
        self.assertEqual(found, {})
        self.assertGreater(st["gone"], 0)


class TheInventoryIsNotInTheChain(unittest.TestCase):
    """Round 21 (D108, GLM): slice 2's re-read is atomic over the record folders and the batch's folders, and the **inventory of the tombstones** is outside it.  The model's housekeeper
    lists ``blobs/<xx>/`` (the tombstones it saw) with a **plain** listing in every row, a lagging one included: the worst that does is UNAVAILABLE (a rescue that comes a run later,
    ``get`` and ``verify`` rescue meanwhile), never LOSS."""

    def test_a_plain_inventory_costs_availability_never_bytes(self):
        for r in ("A0", "A1", "A2", "A3", "A4"):
            with self.subTest(r):
                name, flags, grace, lag, mode = row(r)
                old = sm.TMAX
                sm.TMAX = 2
                try:
                    _, found = sm.search(flags, lag=lag, grace=grace, want=("LOSS", "UNAVAILABLE"), mode=mode)
                finally:
                    sm.TMAX = old
                self.assertNotIn("LOSS", found)
                self.assertIn("UNAVAILABLE", found, "the row is not vacuous: a plain inventory can leave a tombstone unrescued for a while")


class WithoutTheProofs(unittest.TestCase):
    def test_draft_10_as_written_loses_when_a_listing_is_older_than_the_grace(self):
        # B3: the witness did not cover blobs/<xx>/; window, lag 3 > grace 2: LOSS in 17 steps (GLM E1)
        n, found, _ = run("B3")
        self.assertIn("LOSS", found)

    def test_without_the_witness_on_the_reread_it_loses_at_grace_not_above_lag(self):
        for r in ("C4", "C9"):
            with self.subTest(r):
                n, found, _ = run(r)
                self.assertIn("LOSS", found)

    def test_a_safe_window_row_covers_its_cache_row(self):
        # every `cache` behaviour is also a `window` behaviour: A3 (window, any older state) SAFE implies A5 (cache, any older state) SAFE
        self.assertEqual(run("A3")[1], {})
        self.assertEqual(run("A5")[1], {})


if __name__ == "__main__":
    unittest.main()
