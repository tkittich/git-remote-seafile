"""A directory listing with the folder's own id: what a freshness proof is made of (PROTOCOL.md section 9 and 10).

A listing is the entries *and* the ``oid`` response header Seafile sends with it, which names the folder the entries belong to.  The two
travel together so that no code can take an id from one response and contents from another (PLAN_0.12 C-r8: the ``Listing`` value type).
A parent's entry for a folder carries that folder's id; a listing whose ``oid`` is not the id its parent's entry gave is not the folder the
parent named: a cache answered it from before a change (measured, section 10, M6).
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Callable, Container, Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Generic, TypeVar, Union

from .client_base import ListedButUnreadableError, SeafileAPIError, WrongSizeError

if TYPE_CHECKING:
    from .client import SeafileClient
    from .client_dirs import _DirectoryMixin

T = TypeVar("T")


@dataclass(frozen=True)
class Present(Generic[T]):
    value: T


@dataclass(frozen=True)
class Absent:
    pass


@dataclass(frozen=True)
class Unknown:
    reason: str
    error: "BaseException | None" = None


Answer = Union[Present[T], Absent, Unknown]


def probe_folder(client: "_DirectoryMixin", repo_id: str, folder: str, *, fresh: bool = True) -> Answer[list[dict[str, Any]]]:
    """3-valued folder read: ``Present(entries)``, ``Absent()`` only when its parent does not list it, or ``Unknown(reason)``."""
    try:
        entries = folder_entries(client, repo_id, folder, fresh=fresh)
    except (SeafileAPIError, ListedButUnreadableError) as exc:
        return Unknown(str(exc), error=exc)
    if entries is None:
        return Absent()
    return Present(entries)


def probe_file(client: "SeafileClient", repo_id: str, path: str, *, max_bytes: "int | None" = None) -> Answer[bytes]:
    """3-valued file read: ``Present(bytes)``, ``Absent()`` only when its folder does not list it, or ``Unknown(reason)``."""
    try:
        data = file_of(client, repo_id, path, max_bytes=max_bytes)
    except (SeafileAPIError, ListedButUnreadableError) as exc:
        return Unknown(str(exc), error=exc)
    if data is None:
        return Absent()
    return Present(data)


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
    return folder_entries(client, repo_id, folder, fresh=fresh) or []


def folder_entries(client: "_DirectoryMixin", repo_id: str, folder: str, *, fresh: bool = True) -> "list[dict[str, Any]] | None":
    """As :func:`entries_of`, for a caller to whom "there is no such folder" is not "it is empty": ``None`` **only** when its parent does not list it."""
    path = "/" + folder.strip("/")
    listed = client.list_dir_checked(repo_id, path, fresh=fresh)
    if listed is None and path != "/":
        parent, _, name = path.rpartition("/")
        if not any(e.get("name") == name for e in entries_of(client, repo_id, parent or "/")):
            return None
        listed = client.list_dir_checked(repo_id, path, fresh=True)
    if listed is None:          # the library's own root is always there
        raise ListedButUnreadableError(f"{path} is listed and could not be read: run the command again")
    return [e for e in listed if isinstance(e, dict)]


def agreed_entries(client: "_DirectoryMixin", repo_id: str, folder: str, first: "list[dict[str, Any]] | None" = None) -> "list[dict[str, Any]]":
    """:func:`entries_of`, given only when another listing agrees.  For what is recorded for good from what a folder does *not* show: one short answer made `upgrade` and `repair` record
    large files that are there as lost, or name them nowhere (W791).  *first* is an answer the caller has already.

    A name that was seen once and is not in the next answer, or a folder that says it is empty, is asked for until three answers in a row are the same.  One that only grows is taken: another
    machine writes there, and nothing is missed."""
    entries = entries_of(client, repo_id, folder) if first is None else first
    names = seen = {str(e.get("name")) for e in entries}
    same = 1
    for _ in range(8):
        entries, before = entries_of(client, repo_id, folder), names
        names = {str(e.get("name")) for e in entries}
        same = same + 1 if names == before else 1
        if names >= seen and names and names >= before or same >= 3:
            return entries
        seen = seen | names
    raise ListedButUnreadableError(f"{folder} is listed differently each time it is asked for: another machine is writing there, or the server gives old answers. Run the command again")


def listed_size(entry: "dict[str, Any]") -> int:
    """The size a listing gives for a file.  A listing that gives none says nothing about the file: it is an error, never a size of 0 and never "the file is gone"."""
    size = entry.get("size")
    if not isinstance(size, int) or isinstance(size, bool) or size < 0:
        raise ListedButUnreadableError(f"the server listed {entry.get('name')!r} without a size, so it cannot be told whether it is whole: run the command again; "
                                       "if it keeps happening the server or a proxy in front of it is dropping fields")
    return size


def file_sizes(entries: "Iterable[dict[str, Any]]", wanted: "Container[str] | None" = None) -> "dict[str, int]":
    """``{name: size}`` of the files in a listing, folders left out: the one place that reads it, so that a missing size means the same everywhere (:func:`listed_size`).
    With *wanted* only those names are looked at: an odd file nobody asked about stops nothing."""
    files = [(str(e.get("name")), e) for e in entries if e.get("type") != "dir"]
    return {name: listed_size(e) for name, e in files if wanted is None or name in wanted}


def same_file(a: "dict[str, Any] | None", b: "dict[str, Any] | None") -> bool:
    """Whether two entries are files of one content: the same size and the server's own id of the bytes, which a copy inside the library keeps.  An entry without an id proves nothing."""
    return bool(a and b and a.get("type") != "dir" and b.get("type") != "dir" and a.get("id") and a.get("id") == b.get("id") and listed_size(a) == listed_size(b))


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
    **twice** (a "not found", a proxy's empty answer).  A file listed with no bytes is ``b""``: that one is damaged, and asking again changes nothing."""
    data = client.get_file_bytes(repo_id, path, max_bytes=max_bytes)
    if data:
        return data
    parent, _, name = ("/" + path.strip("/")).rpartition("/")
    entry = next((e for e in entries_of(client, repo_id, parent or "/") if e.get("name") == name and e.get("type") != "dir"), None)
    if entry is None:
        return None
    empty = entry.get("size") == 0
    if data is None or not empty:
        data = client.get_file_bytes(repo_id, path, max_bytes=max_bytes)          # its folder lists it: one answer that gave nothing is asked for once more, as ``entries_of`` does for a folder
    if data or (data is not None and empty):
        return data
    raise ListedButUnreadableError(f"{path} is listed but could not be read: run the command again")


#: A person makes a folder of this name to say that the deleted ones beside it will not come back.  Their empty parent does not say it: somebody may just have deleted all there was in it.
GONE_FOR_GOOD = "gone-for-good"


def if_gone_for_good(parent: str) -> str:
    """The way on when the trash no longer has them, for the end of a refusal.  One thing to do, however many folders are gone: each was to be made by hand, and named by a run of its own (W635)."""
    return f"if there is nothing left to restore, make an empty folder named {GONE_FOR_GOOD} in {parent}"


def make_again(client: "SeafileClient", repo_id: str, parent: str, names: "set[str]", files: int) -> str:
    """What the folder :data:`GONE_FOR_GOOD` in *parent* asks for: the folders *names* are there again, and it is taken away, so that the next folder somebody deletes is noticed.
    Returns what to tell the person; *files* is how many stored files are given up with it."""
    client.mkdir_many(repo_id, parent, sorted(names))
    gone = False if entries_of(client, repo_id, f"{parent}/{GONE_FOR_GOOD}") else client.delete_empty_folder(repo_id, f"{parent}/{GONE_FOR_GOOD}")
    if gone is None:          # one that stayed would agree to a later deletion (W635)
        raise SeafileAPIError(f"{parent}/{GONE_FOR_GOOD} was there and is not listed now, so whether it is gone is not known: run the command again")
    if not gone:
        raise SeafileAPIError(f"{parent}/{GONE_FOR_GOOD} is not empty: move what is in it elsewhere, then run the command again")
    said = f"as the folder {parent}/{GONE_FOR_GOOD} asked, {len(names)} deleted folder(s) were made again and {files} file(s) that were in them are given up" if files else "nothing was missing"
    return f"Note: {said}. That folder is taken away again"


class CountingHash:
    """A sha256 that also counts the bytes it was given: what a streamed read is judged by."""

    def __init__(self) -> None:
        self._digest = hashlib.sha256()
        self.size = 0

    def update(self, block: bytes) -> None:
        self._digest.update(block)
        self.size += len(block)

    def hexdigest(self) -> str:
        return self._digest.hexdigest()


def hash_of(client: "SeafileClient", repo_id: str, path: str, *, listed: "int | None" = None) -> "str | None":
    """The sha256 of the file at *path*, hashed as it arrives and written nowhere: :func:`file_of` for a file of any size.  ``None`` **only** when its folder does not list it.

    What came is the file only at the size its folder lists; anything else (a "not found" for a listed file, a cut body, a proxy's page) is asked for once more and is then
    :class:`ListedButUnreadableError`.  A large file was called damaged, or lost, on one such answer (W632).  *listed* is the size a caller has just seen in the folder: the first look saves
    a listing."""
    folder, _, name = ("/" + path.strip("/")).rpartition("/")
    why: "WrongSizeError | None" = None
    for attempt in range(2):
        size = listed if attempt == 0 else None
        if size is None:
            entry = next((e for e in entries_of(client, repo_id, folder or "/") if e.get("name") == name and e.get("type") != "dir"), None)
            if entry is None:
                return None
            size = listed_size(entry)
        seen = CountingHash()
        try:
            if client.download_file_to(repo_id, path, os.devnull, max_bytes=size, hasher=seen) and seen.size == size:
                return seen.hexdigest()
        except WrongSizeError as exc:
            why = exc
    raise ListedButUnreadableError(f"{path} is listed and could not be read whole{f' ({why})' if why else ''}: run the command again") from why


def holds_the_object(client: "SeafileClient", repo_id: str, path: str, sha: str, *, listed: "int | None" = None) -> "bool | None":
    """Whether the file at *path* holds the bytes *sha* names; ``None`` only when its folder does not list it.

    "It does not" is said only when a second download gives the same other bytes, as in :func:`judged`: one garbled answer of the right size called the last whole copy damaged, and a cleanup
    deleted it (W752).  Two that differ say nothing of the file: :class:`ListedButUnreadableError`."""
    found = hash_of(client, repo_id, path, listed=listed)
    if found is None or found == sha:
        return None if found is None else True
    again = hash_of(client, repo_id, path)
    if again is None or again == sha:
        return None if again is None else True
    if again != found:
        raise ListedButUnreadableError(f"two downloads of {path} differ and neither is whole: run the command again")
    return False


def judged(client: "SeafileClient", repo_id: str, path: str, judge: "Callable[[bytes], T]", bad: "type[Exception] | tuple[type[Exception], ...]", *, max_bytes: "int | None") -> "T | None":
    """What *judge* makes of the file at *path*; ``None`` only when its folder does not list it.  For a file whose bytes lead to advice (delete it, run repair) or are passed over when bad.

    *judge* raises one of *bad* for bytes that are not what the file should hold.  That is let through only when a second download agrees, at the size the folder lists.  One garbled answer (a
    proxy's sign-in page, a cut body) says nothing about the file: it is :class:`ListedButUnreadableError` when the second does not settle it (W492, W495)."""
    data = file_of(client, repo_id, path, max_bytes=max_bytes)
    if data is None:
        return None
    try:
        return judge(data)
    except bad:
        again = file_of(client, repo_id, path, max_bytes=max_bytes)
        if again is None:
            return None
        if again != data:
            try:
                return judge(again)
            except bad as exc:
                raise ListedButUnreadableError(f"two downloads of {path} differ and neither is whole: run the command again") from exc
        folder, _, name = path.rpartition("/")
        size = next((e.get("size") for e in entries_of(client, repo_id, folder or "/") if e.get("name") == name), None)
        if size is None:
            raise ListedButUnreadableError(f"{path} was deleted or moved while it was read: run the command again") from None
        if size != len(data):
            raise ListedButUnreadableError(f"{path} is listed at {size} bytes and the download gave {len(data)}: run the command again") from None
        raise
