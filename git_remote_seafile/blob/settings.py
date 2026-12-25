"""The store's settings in one place: the constants every module used to define for itself, and the one function that says why a
``config NAME VALUE`` must refuse.

Three modules knew settings and none owned them (``setting_refusal`` in the writer, ``GRACE`` and ``DEFAULT_WAIT`` in the housekeeper, a third rule in ``Store.verdict``); a value
judged in two places is how D43 happened.  A reader imports from here.  **``pending-expiry`` is not a setting any more:** the lease of a pending file is ``LEASE``; a
``pending-expiry`` record an older version wrote is ignored, and ``config`` refuses to write one.  **Nor is ``housekeeping``**: only ``sfblob free`` frees, and a stored one decides
nothing (``format_v1`` still checks it is a word: an unreadable setting stops freeing).
"""

from __future__ import annotations

from typing import Any

DAY = 86400
DRIFT = 3600                          # the allowance for a server clock that steps (``overlay.DRIFT`` is this)
LEASE = 24 * 3600                     # a pending file's ``ttl``: fixed, never renewed
# Round 26 (Opus, ONE): ``GRACE`` was one number with seven jobs, and the tombstone age was the only one that went (a run deletes what it adopts at once; the server's trash is the
# week).  Each remaining job has its own name; all are still a week, and none is a tombstone age.
TRASH_FLOOR = 7 * DAY                 # the history guard needs ``wait + TRASH_FLOOR``: the library's history is the week D12 promises (the deleted tombstone sits in its trash)
RESTORE_QUIET = 7 * DAY               # nothing is freed for this long after the library was restored to an older state (``last_revert``)
SWEEP_EVERY = 7 * DAY                 # the orphan sweep lists every folder this often
PENDING_MARGIN = 7 * DAY              # an expired pending file is removed only this long after expiry + drift
PRUNE_AFTER = 7 * DAY                 # the files of a run that left nothing are removed this long after its done file
TTL_CAP = 7 * DAY                     # no put's pending lease is longer
GRACE = 7 * DAY                       # the old shared name: kept for tests and readers of older notes; no code uses it as a tombstone age
MAX_WAIT = 3650 * DAY                 # the format's bound on a delete record's ``wait`` (``format_v1.MAX_WAIT``: a larger one is not a record)
DEFAULT_WAIT = 7 * DAY                # ``wait`` when the store has none (draft section 3)


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def refusal(name: str, value: Any) -> str:
    """Why ``config NAME VALUE`` must refuse, or ``""``."""
    if name == "pending-expiry":
        return "pending-expiry is not a setting any more: a put's lease is fixed at 24 hours"
    if name == "housekeeping":
        return "the housekeeping setting is gone: no command frees space by itself"
    if name == "wait" and not _is_int(value):
        return "wait is a length of time (try: sfblob config wait 7d)"
    if name == "wait" and value < 2 * DRIFT:
        return "wait must be at least 2 hours: an undo window is the wait less an hour, and a shorter wait leaves no time (try: sfblob config wait 7d)"
    if name == "wait" and _is_int(value) and value > MAX_WAIT:
        return f"wait must be at most {MAX_WAIT // DAY} days (try: sfblob config wait 30d)"
    return ""
