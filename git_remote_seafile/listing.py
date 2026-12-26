"""A directory listing with the folder's own id: what a freshness proof is made of (PROTOCOL.md section 9 and 10).

A listing is the entries *and* the ``oid`` response header Seafile sends with it, which names the folder the entries belong to.  The two
travel together so that no code can take an id from one response and contents from another (PLAN_0.12 C-r8: the ``Listing`` value type).
A parent's entry for a folder carries that folder's id; a listing whose ``oid`` is not the id its parent's entry gave is not the folder the
parent named: a cache answered it from before a change (measured, section 10, M6).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .client_base import ListedButUnreadableError

if TYPE_CHECKING:
    from .client import SeafileClient
    from .client_dirs import _DirectoryMixin


@dataclass(frozen=True)
class Listing:
    path: str
    entries: "tuple[dict[str, Any], ...]"
    oid: "str | None" = None          # the ``oid`` header; ``None`` when the server sent none (the proof then fails closed)

    def names(self) -> "list[str]":
        return [str(e.get("name")) for e in self.entries]

    def entry(self, name: str) -> "dict[str, Any] | None":
        return next((e for e in self.entries if e.get("name") == name), None)


def entries_of(client: "_DirectoryMixin", repo_id: str, folder: str, *, fresh: bool = True) -> "list[dict[str, Any]]":
    """The entries of *folder*; empty only when it is empty or its parent does not list it.

    **This is what ``client.list_dir`` answers** (class D).  A single 404 is "cannot tell", not "absent": believing one made a held lock wait 0 seconds, and an older version's waiting branch
    read as "nothing to do".  A folder its parent lists is asked for once more (another machine may have made it between the two answers), and then it is an error that says so, never
    "empty".  *fresh* is for the first question; what follows a "not found" is always asked afresh."""
    path = "/" + folder.strip("/")
    listed = client.list_dir_checked(repo_id, path, fresh=fresh)
    if listed is None and path != "/":
        parent, _, name = path.rpartition("/")
        if not any(e.get("name") == name for e in entries_of(client, repo_id, parent or "/")):
            return []
        listed = client.list_dir_checked(repo_id, path, fresh=True)
    if listed is None:          # the library's own root is always there
        raise ListedButUnreadableError(f"{path} is listed and could not be read: run the command again")
    return [e for e in listed if isinstance(e, dict)]


def folder_is_there(client: "_DirectoryMixin", repo_id: str, path: str) -> bool:
    """Whether the folder *path* exists: one "not found" is checked against its parent's listing."""
    parent, _, name = ("/" + path.strip("/")).rpartition("/")
    if not name or client.list_dir_checked(repo_id, path, fresh=True) is not None:          # asked itself first: a parent may not be readable (Pro folder permissions)
        return True
    return folder_is_there_in_parent(client, repo_id, path)


def folder_is_there_in_parent(client: "_DirectoryMixin", repo_id: str, path: str) -> bool:
    """Whether the folder above *path* lists it: for a caller that already got "not found" for the folder itself."""
    parent, _, name = ("/" + path.strip("/")).rpartition("/")
    return bool(name) and any(e.get("name") == name and e.get("type") == "dir" for e in entries_of(client, repo_id, parent or "/"))


def file_of(client: "SeafileClient", repo_id: str, path: str, *, max_bytes: "int | None") -> "bytes | None":
    """The bytes of the file at *path*; ``None`` **only** when its folder does not list it; :class:`ListedButUnreadableError` when it is listed and its bytes did not arrive
    (one "not found", a proxy's empty answer).  A file listed with no bytes is ``b""``: that one is damaged, and asking again changes nothing."""
    data = client.get_file_bytes(repo_id, path, max_bytes=max_bytes)
    if data:
        return data
    parent, _, name = ("/" + path.strip("/")).rpartition("/")
    entry = next((e for e in entries_of(client, repo_id, parent or "/") if e.get("name") == name and e.get("type") != "dir"), None)
    if entry is None:
        return None
    if data is not None and entry.get("size") == 0:
        return data
    raise ListedButUnreadableError(f"{path} is listed but could not be read: run the command again")
