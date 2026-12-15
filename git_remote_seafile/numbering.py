"""How Seafile numbers a name that is taken (PROTOCOL.md F2, F19, F28): the number goes **before the last dot** of the leaf, ``a.txt`` -> ``a (1).txt``, ``.seafile-store`` -> `` (1).seafile-store``,
``a`` -> ``a (1)``, and again while that name is taken too.  One definition for the client, the writer, the run files and the test stub (round 22, Gemini S1: six implementations, two of them wrong
for a dotfile or a name with no dot)."""

from __future__ import annotations

import re


def numbered(leaf: str, n: int = 1) -> str:
    """The leaf *leaf* becomes when it is taken and the server numbers it *n*."""
    stem, dot, ext = leaf.rpartition(".")
    return f"{stem} ({n}){dot}{ext}" if dot else f"{leaf} ({n})"


def copy_pattern(leaf: str, *, with_original: bool = True) -> "re.Pattern[str]":
    """A pattern for *leaf* and for every number the server may have given it (``with_original`` False: the numbered ones only)."""
    stem, dot, ext = leaf.rpartition(".")
    mark = r" \([1-9][0-9]*\)" if not with_original else r"(?: \([1-9][0-9]*\))?"      # the server counts from 1 (one rule with ``format_v1._COPY``, round 23)
    return re.compile(f"^{re.escape(stem)}{mark}{re.escape(dot + ext)}$" if dot else f"^{re.escape(leaf)}{mark}$")


def original_of(name: str) -> "str | None":
    """The name *name* was numbered from (``a (2).txt`` -> ``a.txt``), or ``None`` when it is not a numbered name."""
    match = re.fullmatch(r"(.*) \([1-9][0-9]*\)((?:\.[^. ]*)?)", name)
    return None if match is None else match.group(1) + match.group(2)


def is_numbered_copy(leaf: str, candidate: str) -> bool:
    """*candidate* is *leaf* numbered by the server (not *leaf* itself)."""
    return copy_pattern(leaf, with_original=False).match(candidate) is not None
