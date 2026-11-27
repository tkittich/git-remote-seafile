"""A directory listing with the folder's own id: what a freshness proof is made of (PROTOCOL.md section 9 and 10).

A listing is the entries *and* the ``oid`` response header Seafile sends with it, which names the folder the entries belong to.  The two
travel together so that no code can take an id from one response and contents from another (PLAN_0.12 C-r8: the ``Listing`` value type).
A parent's entry for a folder carries that folder's id; a listing whose ``oid`` is not the id its parent's entry gave is not the folder the
parent named: a cache answered it from before a change (measured, section 10, M6).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Listing:
    path: str
    entries: "tuple[dict[str, Any], ...]"
    oid: "str | None" = None          # the ``oid`` header; ``None`` when the server sent none (the proof then fails closed)

    def names(self) -> "list[str]":
        return [str(e.get("name")) for e in self.entries]

    def entry(self, name: str) -> "dict[str, Any] | None":
        return next((e for e in self.entries if e.get("name") == name), None)
