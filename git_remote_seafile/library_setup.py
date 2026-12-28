"""library_setup.py - the one-time library chores ``doctor`` can do for you.

A push needs a library that exists and, to keep the server's disk from filling
with every pack a ``gc`` removes, a short history.  Both used to be web-UI steps
the README asked the user to remember; ``doctor`` now checks the second and can
do either on request (``--create-library``, ``--set-history``).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from .client import SeafileAPIError

if TYPE_CHECKING:
    from .client import SeafileClient

#: What a new library is given, and what the README recommends: long enough to
#: undo a mistaken gc, short enough that removed packs do not accumulate.
RECOMMENDED_HISTORY_DAYS = 30

#: Libraries are created by name; a UUID is an existing library's address.
_HEX = set("0123456789abcdef-")


def looks_like_library_id(name: str) -> bool:
    return len(name) == 36 and set(name.lower()) <= _HEX and name.count("-") == 4


def create_library(client: SeafileClient, name: str) -> tuple[str, bool]:
    """Create *name* with the recommended history; return ``(repo_id, history_was_set)``."""
    rid = client.create_library(name)
    try:
        client.set_history_limit(rid, RECOMMENDED_HISTORY_DAYS)
    except SeafileAPIError:          # the library is made; the caller says the history was not set
        return rid, False
    return rid, True


#: below this many days of history an upgrade warns: a problem found a week later could no longer be taken back
UPGRADE_HISTORY_COMFORT_DAYS = 7


def way_back(days: "int | None") -> "tuple[str, str]":
    """``(refusal, warning)`` for a change that cannot be undone by the tool: the library's history is the way back, so no history (or a setting that cannot be read: "cannot tell" is
    not "kept") refuses, and a short one warns.  Either may be ``""``."""
    how = ("as the library's owner, set it in the web interface (the library's History Setting: keep 30 days) or run "
           f"`git-remote-seafile doctor <url> --set-history {RECOMMENDED_HISTORY_DAYS}`")
    if not isinstance(days, int) or isinstance(days, bool):
        return ("how much history the library keeps could not be read (only its owner can read it), so it cannot be told that there would be a way back; "
                "if you are the owner run it again, otherwise ask the library's owner"), ""
    if days == 0:
        return f"the library keeps no history, so there would be no way back: {how}", ""
    if 0 < days < UPGRADE_HISTORY_COMFORT_DAYS:
        return "", f"the library keeps only {days} day(s) of history: a problem found later than that cannot be taken back; {how}"
    return "", ""


def history_finding(days: int | None) -> tuple[str, str]:
    """``(level, text)`` for a library's history setting; level is ``ok``, ``warn`` or ``skip`` (it could not be read)."""
    if not isinstance(days, int) or isinstance(days, bool):
        return "skip", "how long the library keeps its history could not be read (only the library's owner can read it; if you are the owner, run it again)"
    if days < 0:
        return "warn", (
            "the library keeps its full history, so every pack that gc "
            "removes stays on the server's disk; "
            f"run doctor with --set-history {RECOMMENDED_HISTORY_DAYS} (or Library settings -> "
            "History Setting in the web UI)"
        )
    if days == 0:
        return "warn", (
            "the library keeps no history, so a mistaken gc or delete cannot be undone from the "
            f"server; run doctor with --set-history {RECOMMENDED_HISTORY_DAYS} (or Library "
            "settings -> History Setting in the web UI)"
        )
    return "ok", f"the library keeps {days} days of history"
