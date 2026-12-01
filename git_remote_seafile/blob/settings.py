"""The store's settings in one place (round 21, D107, D111; DESIGN_REVIEW_TRIAGE_R21.md): the constants every module used to define for itself, and the one function that says why a
``config NAME VALUE`` must refuse.

Three modules knew settings and none owned them (``setting_refusal`` in the writer, ``GRACE`` and ``DEFAULT_WAIT`` in the housekeeper, a third rule in ``Store.verdict``); a value
judged in two places is how D43 happened.  A reader imports from here.  **``pending-expiry`` is not a setting any more (D111):** the lease of a pending file is ``LEASE``; a
``pending-expiry`` record an older version wrote is ignored, and ``config`` refuses to write one.
"""

from __future__ import annotations

from typing import Any

DAY = 86400
DRIFT = 3600                          # the allowance for a server clock that steps (``overlay.DRIFT`` is this)
LEASE = 24 * 3600                     # a pending file's ``ttl``: fixed, never renewed (round 22: the renewals are cut; a put longer than a day restarts and finds every object it uploaded)
GRACE = 7 * DAY                       # the tombstone grace (draft section 9); the history guard needs ``wait + GRACE``
MAX_WAIT = 3650 * DAY                 # the format's bound on a delete record's ``wait`` (``format_v1.MAX_WAIT``: a larger one is not a record)
DEFAULT_WAIT = 7 * DAY                # ``wait`` when the store has none (draft section 3)
HOUSEKEEPING_MODES = ("off", "report-only", "tombstone", "auto")       # "tombstone" (slice 2): rename due objects to a quarantine name, delete nothing; "auto" (slice 3a): also delete the tombstones of finished runs a grace old


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def refusal(name: str, value: Any) -> str:
    """Why ``config NAME VALUE`` must refuse, or ``""``."""
    if name == "pending-expiry":
        return "pending-expiry is not a setting any more: a put's lease is fixed at 24 hours"
    if name == "wait" and _is_int(value) and value < 2 * DRIFT:
        return "wait must be at least 2 hours: an undo window is the wait less an hour, and a shorter wait leaves no time (try: sfblob config wait 7d)"
    if name == "wait" and _is_int(value) and value > MAX_WAIT:
        return f"wait must be at most {MAX_WAIT // DAY} days (try: sfblob config wait 30d)"
    if name == "housekeeping" and value not in HOUSEKEEPING_MODES:
        return f"housekeeping can be one of {', '.join(HOUSEKEEPING_MODES)} (try: sfblob config housekeeping report-only)"
    return ""
