"""The one place that asks again when a listing could not be proved (R1, specs R1_DESIGN.md).

``freshness`` says what a proof is (the id chain and the witness); this module says how often a failed one is tried again.  A caller writes one *attempt*: take a root that shows its
witness, read under it, return what was read, or let ``NotFresh`` out.  Which witness, which root and what giving up means stay with the caller: those are why the callers differ.
No other module loops on ``NotFresh`` (``tests/test_proof_boundary.py``).
"""

from __future__ import annotations

import time
from typing import Callable, TypeVar

from .freshness import NotFresh

T = TypeVar("T")

ROOT_TRIES = 3          # how often a decision's root is taken again when another actor changed a folder under it (D55)
#: Per-folder proofs beside steady writers: ``blobs/`` must be listed with no write between the root and it, which a busy store denies several times in a row (Docker, Pro, 2026-12-03:
#: three puts gave up beside a housekeeper's renames).  Tries in a row that proved nothing, and the pause before each, growing (about 4 seconds in all).
STALL_TRIES = 8
STALL_PAUSE = 0.15


def again(attempt: "Callable[[], T]", tries: int = ROOT_TRIES, between: "Callable[[], None]" = lambda: None) -> T:
    """*attempt* until it does not raise ``NotFresh``, at most *tries* times; the last ``NotFresh`` comes out.  *between* runs before each further try, outside it: what it raises comes out."""
    for left in range(tries - 1, -1, -1):
        try:
            return attempt()
        except NotFresh:
            if not left:
                raise
        between()
    raise AssertionError("tries must be at least 1")


def while_progressing(attempt: "Callable[[], T]", progress: "Callable[[], int]", gave_up: "Callable[[NotFresh], Exception]") -> T:
    """*attempt* for as long as it gets somewhere: it keeps what it proved, and *progress* counts that.  After ``STALL_TRIES`` attempts in a row that added nothing, ``gave_up(last)`` is raised."""
    stalled = 0
    while True:
        held = progress()
        try:
            return attempt()
        except NotFresh as exc:
            stalled = 0 if progress() > held else stalled + 1
            if stalled >= STALL_TRIES:
                raise gave_up(exc) from None
            time.sleep(STALL_PAUSE * stalled)          # let the writer finish its commit
