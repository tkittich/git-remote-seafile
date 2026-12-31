"""One store on one Seafile library: ``put``, ``get``, ``cat``, ``exists``, ``stat`` (STORE.md D1-D5, D8).

Objects live at ``<root>/blobs/<sha[:2]>/<sha>``.  An upload goes through the verified-upload primitive
(RESUME.md D1): a random temporary name, a reader that hashes the bytes as they are sent, the listed size checked, a
rename onto the hash name only if the digest is the name.  A download is hashed, and a mismatch fails and leaves
nothing in the cache (R3).  The store root owns itself with a marker written before any blob (D2).
"""

from __future__ import annotations

import ctypes
import errno
import hashlib
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO

from ..git_util import delete_scratch
from ..listing import CountingHash, entries_of, folder_is_there_in_parent, holds_the_object, judged, Listing
from ..client_base import STORE_MARKER
from ..client import UPLOAD_RESTARTS, HashingReader, SeafileAPIError, TransferAborted, UploadCorruptedError, UploadSourceChangedError, _server_reads, status_of
from . import cache as cache_mod
from . import refs

if TYPE_CHECKING:
    from ..client import SeafileClient

PREFETCH_SMALL = 1 << 20                          # an object over this is fetched by itself: zip is for many small files
PREFETCH_MIN = 2                                  # a zip task costs 4 requests with its listing, two objects one by one cost 6 (600 files over 256 folders are 2 or 3 a folder: at 4 `get` gained nothing)

MARKER = STORE_MARKER
#: What to do about a damaged marker.  Not to delete it: every command then refuses the folder, and ``put`` makes no new store in one that holds files.
MARKER_BACK = ("Do not delete it: in the library's web interface open the history of that file (or the library's history) and restore an earlier version, then run the command again. "
               "If the folder never held a store, use another folder")
MARKER_MAX_BYTES = 64 * 1024          # a marker is a few dozen bytes; a planted large file is not read whole
#: Feature names this version understands, by list.  Empty in format 1; a later version adds names here.
#: The marker feature of a store the overlay may free from: 0.11 reads it and cannot write to it (its ``require_writable``).  A 0.11 object is referenced from outside the store
#: (a record file in git), so nothing in the store can show it is unneeded: **without this nothing is renamed or deleted**.
LOCK = "overlay"
#: The marker's ``compat`` name written with ``LOCK`` by an upgrade: what 0.11 stored before it is not all named yet.  Taken out when the last naming pass ends (W684).
NAMES_OWED = "names-owed"
KNOWN_FEATURES: "dict[str, tuple[str, ...]]" = {"incompat": (), "ro_compat": (LOCK,), "compat": (NAMES_OWED,)}
FORMAT = 1
#: How long, **inside one folder run** (``Store.presence_cached``), a listing of a fan-out folder answers "is the object
#: there?" for an upload.  The proofs that follow an upload (the listing after it, the rename's own listing) are always
#: fresh; this only spares the check before it, so a re-run or a resumed run over thousands of objects costs one listing
#: per folder, not one per file.  A single-file ``put`` never uses it (a damaged object must be seen at once, R5), and
#: neither does the pinned form (it lists after its pin is readable, STORE.md D6).
PRESENCE_TTL_SECONDS = 30.0
#: Names that say a folder is a vault or a helper remote, never a store root (D2).
_GIT_ENTRIES = frozenset({"payload", "refs", "HEAD", "objects"})
_PART = ".part-"
_LOCKS: "dict[str, threading.Lock]" = {}
_LOCKS_GUARD = threading.Lock()


def _hash_lock(hex_digest: str) -> threading.Lock:
    """One lock per object in this process; a lock across processes is RESUME.md D4 (not built)."""
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(hex_digest, threading.Lock())


class StoreError(Exception):
    """A store problem a person can act on (the message says what and what to do)."""

    #: what the server answered, when that is what failed: a caller decides by it, never by the words
    http_status: "int | None" = None


class SourceChanged(StoreError):
    """The bytes of a file are not those its hash was made of: it changed during the put, or before it in a way that leaves size and time (W818)."""

    def __init__(self, name: str, source: "Path | None") -> None:
        super().__init__(f"{name} changed while it was being put, or before it without a new time (a program that writes through a memory map does that); nothing was stored, run again")
        self.source = source


class NotInStore(StoreError):
    """No object of that name is in the store (as opposed to one that could not be read)."""


class StoreTransportError(StoreError):
    """The server or the network failed (a dropped connection, a timeout): the command may be run again.  ``sfblob`` exits 3
    for it, and 1 for a fact about the store (an object that is not there, a marker it will not use)."""


def lost_connection(exc: "BaseException | None") -> bool:
    """Was *exc*, or what it was raised from or while handling, the network? (R2: **one** judge of exit 3, so a handler that turns an error into its own message cannot lose it.)"""
    from ..client import SeafileConnectionError
    seen: "set[int]" = set()
    while exc is not None and id(exc) not in seen:
        if isinstance(exc, (SeafileConnectionError, StoreTransportError)):
            return True
        seen.add(id(exc))
        exc = exc.__cause__ or exc.__context__
    return False


def _failure(what: str, exc: Exception) -> StoreError:
    from ..client import SeafileConnectionError
    failure = (StoreTransportError if isinstance(exc, SeafileConnectionError) else StoreError)(what)
    failure.http_status = status_of(exc)
    return failure


class DestinationExists(StoreError):
    """``get`` found the destination taken (before the copy, or when the placing found it taken): never overwritten."""


class NotWritten(StoreError):
    """A write on this machine failed (a full disk, no rights): asking the server again cannot help, and there may be a part of the file under its name (W777)."""


def _blocks_of(source: Path) -> "Iterator[bytes]":
    """What is in the copy at *source*.  A fault here is one of the copy, which can be fetched again, and none of the place it goes to (:class:`NotWritten`)."""
    try:
        with open(source, "rb") as src:
            yield from iter(lambda: src.read(1 << 20), b"")
    except OSError as exc:
        raise StoreError(f"cannot read the copy that was downloaded: {exc}") from None


class ReadBackMismatch(StoreError):
    """The bytes that were read are not the object's, as opposed to a read, or a write on this machine, that failed: the only proof that an object is damaged."""


@dataclass(frozen=True)
class Put:
    ref: refs.Ref
    size: int
    uploaded: bool          # False: the object was already there at the right size (R5)


def _sha256_and_size(path: Path) -> "tuple[str, int]":
    digest = hashlib.sha256()
    size = 0
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
            size += len(block)
    return digest.hexdigest(), size


def _windows() -> bool:
    return os.name == "nt"


def _rename_new(temp: Path, target: Path) -> "bool | None":
    """POSIX: rename *temp* to *target* unless that name is taken.  ``True`` done, ``False`` taken, ``None`` the system or the volume cannot.

    ``os.rename`` replaces on POSIX; these two calls refuse instead.  Linux offers the first on FAT and exFAT, which have no hard links.
    """
    libc = ctypes.CDLL(None, use_errno=True)
    here, there = os.fsencode(temp), os.fsencode(target)
    if sys.platform == "darwin":
        call = getattr(libc, "renamex_np", None)
        args: "tuple[object, ...]" = (here, there, ctypes.c_uint(4))                  # RENAME_EXCL
    else:
        call = getattr(libc, "renameat2", None)
        args = (-100, here, -100, there, ctypes.c_uint(1))                            # AT_FDCWD, RENAME_NOREPLACE
    if call is None:
        return None
    if call(*args) == 0:
        return True
    code = ctypes.get_errno()
    if code == errno.EEXIST:
        return False
    if code in (errno.EINVAL, errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EPERM, errno.EACCES):          # EPERM: a sandbox refusing the call; EACCES: a folder where names may be made and not taken away, where a link works
        return None
    raise OSError(code, os.strerror(code), str(target))


def place_new(temp: Path, target: Path, *, atomic_only: bool = False) -> bool:
    """Give *temp* the name *target* unless something already has it; one act, so nothing is replaced in a window.

    Windows: a rename, which refuses a taken name.  Elsewhere the no-replace rename of the system does; where the system or the volume has none, a hard link, whose second
    name is then deleted (a name that cannot be deleted stayed beside the person's file: W627).  A volume with neither: ``atomic_only`` refuses (an interrupted restore must not leave a
    partial destination under its final name), otherwise the name is claimed with ``O_EXCL`` and the bytes are copied into it.
    """
    if _windows():
        try:
            os.rename(temp, target)
        except FileExistsError:
            return False
        return True
    renamed = _rename_new(temp, target)
    if renamed is not None:
        return renamed
    try:
        os.link(temp, target)
    except FileExistsError:
        return False
    except OSError as link_error:
        if atomic_only:
            raise OSError(link_error.errno, "this volume cannot put a file in place without risking one already there; "
                          "restore to another folder and copy it over") from link_error
        try:
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o644)
        except FileExistsError:
            return False
        try:
            with os.fdopen(fd, "wb") as dst, open(temp, "rb") as src:
                shutil.copyfileobj(src, dst, 1 << 20)
                dst.flush()
                os.fsync(dst.fileno())
        except OSError as exc:
            # Once the handle closes the name may already belong to someone else.
            raise OSError(exc.errno, f"copy failed ({exc}). Check {target} for a partial copy") from exc
        try:
            shutil.copystat(temp, target)
        except OSError:
            pass          # such a volume may keep neither times nor modes
    try:
        temp.unlink()
    except OSError:
        pass          # the file is in place (W316); the caller deletes the scratch name again and names one that stays
    return True


class Store:
    #: Where the objects are, under the root.
    OBJECTS = "blobs"

    def __init__(
        self, client: SeafileClient, repo_id: str, root: str, cache: "cache_mod.Cache | None" = None,
        *, verify_by_download: bool = False, factory: "Callable[[], Store] | None" = None,
    ) -> None:
        self.client = client
        self.repo_id = repo_id
        self.root = "/" + root.strip("/") if root.strip("/") else ""
        self.cache = cache if cache is not None else cache_mod.Cache()
        #: Over plain http a stored object is proved only by reading it back (D8), never by the hash the upload computed.
        self.verify_by_download = verify_by_download
        self._factory = factory
        self._marker_checked = False
        self._read_only_because: "list[str]" = []          # ``ro_compat`` features of the marker this version lacks
        self.overlay_writer = False                        # set by the overlay commands and writer: only they put into a locked store
        self.typed_store = ""                              # the ``--store`` the person typed, for the commands a warning advises (``names.with_store``)
        self.made_here = False                             # this object wrote the marker: the store did not exist before
        self.marker: "dict[str, Any]" = {}          # the marker as last read (``status`` shows it)
        #: fan-out folder -> (when it was listed, {object name: size}); shared with the clones a folder run makes
        self._presence: "dict[str, tuple[float, dict[str, int]]]" = {}
        self._presence_ttl = 0.0          # 0: every check asks the server
        self._configure_client(client)
        self._lock = threading.Lock()

    def _configure_client(self, client: SeafileClient) -> None:
        try:
            client.reuse_upload_links = True          # one upload link per folder, not one per object
        except AttributeError:
            pass
        try:
            client.layout_root = self.root          # a racing mkdir_p knows the store's own folders (STORE.md D2)
            client.store_layout = True
        except AttributeError:
            pass

    # -- layout -----------------------------------------------------------------------------------------------

    def blob_dir(self, hex_digest: str) -> str:
        return f"{self.root}/{self.OBJECTS}/{hex_digest[:2]}"

    def blob_path(self, ref: refs.Ref) -> str:
        return f"{self.blob_dir(ref.hex)}/{ref.hex}"

    def clone(self) -> "Store":
        """A store for another thread (a client is not shared across threads)."""
        if self._factory is None:
            return self
        other = self._factory()
        other._marker_checked = self._marker_checked
        other._read_only_because = self._read_only_because
        other.marker = self.marker
        other.overlay_writer = self.overlay_writer
        other._presence = self._presence
        other._presence_ttl = self._presence_ttl
        return other

    @contextmanager
    def presence_cached(self) -> "Iterator[None]":
        """For one folder run: an upload's pre-check may use a listing up to ``PRESENCE_TTL_SECONDS`` old."""
        self._presence.clear()
        self._presence_ttl = PRESENCE_TTL_SECONDS
        try:
            yield
        finally:
            self._presence_ttl = 0.0
            self._presence.clear()

    def _list(self, path: str, *, fresh: bool = False) -> "list[dict[str, Any]]":
        try:
            entries = self.client.list_dir(self.repo_id, path or "/", **({"fresh": True} if fresh else {}))
        except SeafileAPIError as exc:
            raise _failure(f"could not list {path or '/'} in the library: {exc}", exc) from None
        return [e for e in entries if isinstance(e, dict)] if isinstance(entries, list) else []

    def _list_listed(self, path: str, *, fresh: bool = False) -> "list[dict[str, Any]]":
        """``_list`` for a folder **its parent listed**: that it is not there now is not "it is empty" (a removed folder, a lagging replica, a permission)."""
        entries = self._list_or_none(path, fresh=fresh)
        if entries is None:
            from .freshness import NotFresh
            raise NotFresh(f"{path} was listed a moment ago and is gone; nothing is decided from it (run it again)")
        return entries

    def list_folder(self, path: str, *, fresh: bool = True) -> "Listing | None":
        """The listing of a folder of the store (``None`` when it is not there): the public name of ``_listing`` for modules outside this one."""
        return self._listing(path, fresh=fresh)

    def _listing(self, path: str, *, fresh: bool = True) -> "Listing | None":
        """The typed listing (entries and the folder's own ``oid``), or ``None`` for a folder that does not exist."""
        try:
            listing = self.client.list_dir_listing(self.repo_id, path or "/", fresh=fresh)
        except SeafileAPIError as exc:
            raise _failure(f"could not list {path or '/'} in the library: {exc}", exc) from None
        if listing is None:
            self.require_gone(path)
        return listing

    def lacking(self, wanted: "dict[str, int | None]", spelling: str = "read") -> "set[str]":
        """Of these objects (hash -> size, or None for any size) those whose bytes are **not** in the store, each folder listed now.  The one place for "are the bytes there" before something is
        called there, back or gone.  A folder is gone only when a parent does not list it either; one that cannot be listed raises: that is not an answer.

        *spelling* is which names count.  ``"read"``: what ``get`` can read, the object's own name or, without it, a tombstone it renames back.  ``"plain"``: its own name only, all a put accepts.
        ``"any"``: whatever begins with the hash, a numbered copy or an unfinished upload too; only for "it may still be there, so keep what names it", never for "it is there"."""
        from .recover import TOMBSTONE

        def counts(name: str, digest: str, names: "set[str]") -> bool:
            if spelling == "any":
                return name.startswith(digest)
            if name == digest or spelling == "plain":
                return name == digest
            mark = TOMBSTONE.match(name)
            return mark is not None and mark.group(1) == digest and digest not in names

        def look(folder: str) -> "list[tuple[str, Any]]":
            return [(str(e.get("name", "")), e.get("size")) for e in entries_of(self.client, self.repo_id, folder) if spelling == "any" or e.get("type") != "dir"]

        folders = sorted({self.blob_dir(digest) for digest in wanted})
        listed = dict(zip(folders, _server_reads(folders, look), strict=True))
        out: "set[str]" = set()
        for digest, size in sorted(wanted.items()):
            folder = self.blob_dir(digest)
            names = {name for name, _size in listed[folder]}
            copies = [n_size for name, n_size in listed[folder] if counts(name, digest, names)]
            if not copies or (size is not None and size not in copies):
                out.add(digest)
        return out

    def require_gone(self, path: str) -> None:
        """A listing answered "not found": go on only when the parent does not list the folder either."""
        try:
            there = folder_is_there_in_parent(self.client, self.repo_id, path)
        except SeafileAPIError as exc:
            raise _failure(f"could not list {path or '/'} in the library: {exc}", exc) from None
        if there:
            from .freshness import NotFresh
            raise NotFresh(f"the folder {path} was listed a moment ago and is gone; nothing is decided from it (run it again)")

    def _list_or_none(self, path: str, *, fresh: bool = False) -> "list[dict[str, Any]] | None":
        """As ``_list``, but ``None`` for a folder that does not exist (not an empty one)."""
        try:
            entries = self.client.list_dir_checked(self.repo_id, path or "/", **({"fresh": True} if fresh else {}))
        except SeafileAPIError as exc:
            raise _failure(f"could not list {path or '/'} in the library: {exc}", exc) from None
        if entries is None:
            self.require_gone(path)
            return None
        return [e for e in entries if isinstance(e, dict)] if isinstance(entries, list) else []

    # -- the marker (D2) --------------------------------------------------------------------------------------

    def check_root(self, *, create: bool, known: bool = False) -> None:
        """A root is used only when it carries a store's marker; ``put`` may adopt an empty or missing folder."""
        if self._marker_checked:
            return
        with self._lock:
            if self._marker_checked:
                return
            entries, names = self._root_listing()
            if MARKER in names:
                self._read_marker()
                self._marker_checked = True
                return
            self._refuse_a_store_without_its_marker(names)
            if known:
                self._refuse_a_second_store()
            if not create:
                raise StoreError(
                    f"{self.root or '/'} is not a blob store (no {MARKER}); put something in it first with `put`, or, if it held one, restore its folder from the library's trash")
            self._refuse_unfit_root(entries, names)
            self._write_marker()
            self.made_here = True
            self._marker_checked = True

    def _refuse_a_store_without_its_marker(self, names: "set[str]") -> None:
        """``put`` said "never adopted, use an empty folder" of a store whose marker somebody had deleted, as the advice for a damaged one was."""
        if self.OBJECTS in names and names & {"layers", "pins"}:
            raise StoreError(f"{self.root or '/'} is not a blob store now (no {MARKER}), and it holds a store's files: the marker was deleted or renamed. In the library's web interface restore "
                             f"{MARKER} from the library's trash or history, then run the command again")

    def _refuse_a_second_store(self) -> None:
        """``put`` of a machine that has seen a store here: a second, nearly empty one must not appear in place of one renamed or removed (W383)."""
        raise StoreError(f"{self.root or '/'} holds no store now (no {MARKER}), and this machine has seen a store here: if it was renamed or moved, use its new "
                         "address with `sfblob init`; if it was deleted, restore its folder from the library's trash; to start a new store here on purpose, run `sfblob init --remove --store NAME`, then `sfblob init` with this address")

    def ask_the_marker(self) -> None:
        """Refuses a store whose marker this version cannot read or must not use.  A folder with no marker is left to the command: ``put`` may make a store of it."""
        if not self._marker_checked and MARKER in self._root_listing()[1]:
            self._read_marker()
            self._marker_checked = True

    def _root_listing(self) -> "tuple[list[dict[str, Any]], set[str]]":
        """The root folder's entries and their names, for the one question of whether a store is there."""
        entries = self._list(self.root)
        return entries, {str(e.get("name", "")) for e in entries}

    def would_make(self, *, known: bool = False) -> bool:
        """A dry run (``init``, ``put``): would ``check_root(create=True)`` make a new store here (True) or find one (False)?  Refuses what it would refuse; writes nothing."""
        entries, names = self._root_listing()
        if MARKER in names:
            return False
        self._refuse_a_store_without_its_marker(names)
        if known:
            self._refuse_a_second_store()
        self._refuse_unfit_root(entries, names)
        return True

    def _refuse_unfit_root(self, entries: "list[dict[str, Any]]", names: "set[str]") -> None:
        """Every reason (STORE.md D2) a folder with no marker may not become a store; changes nothing.

        ``check_root`` calls it before writing the marker.
        """
        holds_git = sorted(names & _GIT_ENTRIES)
        if holds_git:
            raise StoreError(
                f"{self.root or '/'} looks like a vault or a git remote (it holds {', '.join(holds_git)}); "
                "choose another folder")
        if entries:
            raise StoreError(
                f"{self.root or '/'} is not empty and is not a blob store: it is never adopted. Use an empty "
                "or new folder")
        self._refuse_vault_neighbours()
        parent = self.root.rpartition("/")[0]
        while True:          # up to and including the library root, which is the empty path
            above = {str(e.get("name", "")) for e in self._list(parent or "/")}
            if above & _GIT_ENTRIES:
                raise StoreError(f"{parent or '/'} looks like a vault or a git remote; a store is not created under it")
            if MARKER in above:
                raise StoreError(f"{parent or '/'} is a blob store; a store is not created inside another one")
            if not parent:
                break
            parent = parent.rpartition("/")[0]

    def _refuse_vault_neighbours(self) -> None:
        """D2: not ``<vault>/payload`` (the folder payload mode owns), and not under ``<x>-view`` beside a vault ``<x>``
        (a payload view replaces it, and the store with it)."""
        parts = [p for p in self.root.split("/") if p]
        if parts and parts[-1] == "payload":
            raise StoreError(f"{self.root} is named payload, the folder a payload-mode remote owns; choose another folder")
        for depth, part in enumerate(parts):
            if part.endswith("-view") and len(part) > len("-view"):
                sibling = "/" + "/".join(parts[:depth] + [part[: -len("-view")]])
                names = {str(e.get("name", "")) for e in self._list(sibling)}
                if names & _GIT_ENTRIES:
                    raise StoreError(f"{self.root} is under {'/' + '/'.join(parts[:depth + 1])}, the view folder of the "
                                     f"vault {sibling}; a payload view replaces it. Choose another folder")

    @property
    def locked(self) -> bool:
        """Does the marker keep 0.11 writers out (``LOCK``)?"""
        if not self._marker_checked:
            self.check_root(create=False)
        return LOCK in self.marker.get("ro_compat", [])

    def locked_now(self) -> bool:
        """``locked``, from the marker as it is on the server this moment: another machine may have upgraded the store since it was opened."""
        self._read_marker()
        return LOCK in self.marker.get("ro_compat", [])

    @property
    def names_owed(self) -> bool:
        """Did an upgrade lock this store and not finish naming what 0.11 had stored?  Then nothing is freed, and the next ``upgrade`` names it: the lock alone said "upgraded" and an
        object nothing named was freed (W684)."""
        return self.locked and NAMES_OWED in self.marker.get("compat", [])

    def names_owed_now(self) -> bool:
        """``names_owed``, from the marker as it is this moment: `status --repair` on another machine writes the note before it deletes the record that told (W739)."""
        self._read_marker()
        return self.names_owed

    def lock(self, *, names_owed: bool = False) -> None:
        """Put ``LOCK`` into the marker, and prove it by reading the marker back.  *names_owed*: an upgrade's, which still has to name what 0.11 stored before it."""
        if self.locked:
            return
        self.require_writable()
        marker = dict(self.marker, ro_compat=sorted([*self.marker.get("ro_compat", []), LOCK]))
        if names_owed:
            marker["compat"] = sorted({*self.marker.get("compat", []), NAMES_OWED})
        self._replace_marker(marker, "lock the store against 0.11 writers")
        if LOCK not in self.marker.get("ro_compat", []):
            raise StoreError(f"{self.root}/{MARKER} does not show the lock written a moment ago: run the command again")

    @property
    def was_of_0_11(self) -> bool:
        """Did an upgrade lock this store?  The marker keeps its ``compat`` list, empty once all is named; a store that this version made has none."""
        return "compat" in self.marker

    def owe_names(self) -> None:
        """Say again that an upgrade has names to give: what told which ones is about to go (W729).  Nothing is freed until the next ``upgrade`` has named everything."""
        self._read_marker()
        if self.locked and not self.names_owed:
            self._replace_marker(dict(self.marker, compat=sorted({*self.marker.get("compat", []), NAMES_OWED})), "note in the store that names are owed")
            if not self.names_owed:
                raise StoreError(f"{self.root}/{MARKER} does not show the note written a moment ago: run the command again")

    def all_named(self) -> None:
        """The last naming pass ended: take ``NAMES_OWED`` out of the marker as it is now."""
        self._read_marker()
        if self.names_owed:
            self._replace_marker(dict(self.marker, compat=[name for name in self.marker["compat"] if name != NAMES_OWED]), "note in the store that its upgrade ended")
        if self.names_owed:
            raise StoreError(f"{self.root}/{MARKER} still says that an upgrade is not finished: run the command again")

    def _replace_marker(self, marker: "dict[str, Any]", what: str) -> None:
        """Write *marker* (*what* it does) and read back what is there.  A refused write that landed all the same is no failure."""
        try:
            self.client.upload_file(self.repo_id, self.root or "/", MARKER, json.dumps(marker).encode("utf-8"), replace=True)
            refused: "SeafileAPIError | None" = None
        except SeafileAPIError as exc:          # it may have landed all the same: the marker says
            refused = exc
        self._read_marker()
        if refused is not None and self.marker != marker:
            raise _failure(f"could not {what}: {refused}", refused) from None

    def require_writable(self, *, removes_old: bool = False) -> None:
        """Refuse a write to a store whose marker asks for features this version lacks (``ro_compat``).  A locked store takes no new object or pin from the 0.11 commands of this
        version either (*removes_old*: ``unpin``, the way out, is allowed)."""
        if not self._marker_checked:
            self.check_root(create=False)          # the marker's feature lists are read before anything is written (R8 Gemini P5)
        if self._read_only_because:
            raise StoreError(f"{self.root}/{MARKER} needs features this version does not have "
                             f"({', '.join(self._read_only_because)}): it may read this store but not write to it; use a newer sfblob")
        if not (self.overlay_writer or removes_old) and LOCK in self.marker.get("ro_compat", []):
            raise StoreError(f"{self.root} is used by the new sfblob commands: the 0.11 commands may read it but not add to it (use `sfblob put`)")

    def _write_marker(self) -> None:
        body = json.dumps({"format": FORMAT, "id": uuid.uuid4().hex}).encode("utf-8")
        try:
            self.client.upload_file(self.repo_id, self.root or "/", MARKER, body, replace=False)
        except SeafileAPIError as exc:
            raise _failure(f"could not make the store in {self.root or '/'}: {exc}", exc) from None
        # Two first puts race: the loser's bytes land as a ``(N)`` copy and the name holds the winner's marker, so
        # the proof is "a valid marker is there", never "my bytes are".  A marker stored
        # one byte long is a CR, which is JSON whitespace and reads fine; anything that does not parse fails here.
        self._read_marker()

    def _marker_of(self, raw: bytes) -> "dict[str, Any]":
        try:
            data = json.loads(raw.decode("utf-8")) if raw else {}
        except (ValueError, AttributeError, UnicodeDecodeError):
            raise StoreError(f"{self.root}/{MARKER} cannot be read as a store marker. {MARKER_BACK}") from None
        found = data.get("format") if isinstance(data, dict) else None
        if isinstance(found, int) and found > FORMAT:
            raise StoreError(f"{self.root}/{MARKER} is a marker of another format, {found}, written by a newer version; this version reads format {FORMAT}: upgrade git-remote-seafile")
        if found != FORMAT:
            raise StoreError(f"{self.root}/{MARKER} is damaged, or a marker of another format; this version reads format {FORMAT}. {MARKER_BACK}")
        return data

    def _read_marker(self) -> None:
        try:          # judged on two equal downloads: one garbled answer must not end in the advice to remove the marker (W495)
            data = judged(self.client, self.repo_id, f"{self.root}/{MARKER}", self._marker_of, StoreError, max_bytes=MARKER_MAX_BYTES)
        except SeafileAPIError as exc:          # not read: nothing is known about what is in it, so no advice to remove it
            raise _failure(f"{self.root}/{MARKER} could not be read: {exc}; run it again", exc) from None
        if data is None:
            raise StoreError(f"{self.root}/{MARKER} was listed and is gone; run it again")
        # Feature lists (as ext4's): a later version that must stop older ones can say so without a new format number,
        # which would stop them *reading* as well.  Absent means empty; an unknown ``compat`` name is ignored.
        self.marker = data
        for key in ("incompat", "ro_compat", "compat"):
            value = data.get(key, [])
            if not isinstance(value, list) or not all(isinstance(name, str) for name in value):
                # A feature value this version cannot read as a list of names must not read as "no features": that is how a
                # later version's lever against older writers would fail open.
                raise StoreError(f"{self.root}/{MARKER} has a {key!r} this version cannot read (not a list of names); "
                                 "use a newer sfblob")
        unknown = {key: [n for n in data.get(key, []) if n not in KNOWN_FEATURES.get(key, ())]
                   for key in ("incompat", "ro_compat")}
        if unknown.get("incompat"):
            raise StoreError(f"{self.root}/{MARKER} needs features this version does not have ({', '.join(unknown['incompat'])}); "
                             "use a newer sfblob")
        self._read_only_because = unknown.get("ro_compat") or []

    # -- references -------------------------------------------------------------------------------------------

    def resolve(self, ref: refs.Ref) -> refs.Ref:
        """The full reference a short one names, from one listing of its fan-out folder."""
        if ref.is_full:
            return ref
        self.check_root(create=False)          # an unmarked folder says so, not "no object starts with"
        names = [str(e.get("name", "")) for e in self._list(f"{self.root}/{self.OBJECTS}/{refs.fanout(ref)}")
                 if e.get("type") != "dir"]      # a folder named like an object is not one
        if not any(n.startswith(ref.hex) and len(n) == 64 for n in names):
            names = [n[:64] for n in names]          # only a copy that was set aside (``<sha>.gc-<run>``): the object can be brought back, so it is named (W579)
        try:
            return refs.resolve(ref, names)
        except refs.RefError as exc:
            raise StoreError(str(exc)) from None

    def stat(self, ref: refs.Ref) -> "int | None":
        """The size of the stored object, or ``None`` when it is not there (a folder under the name is not an object)."""
        self.check_root(create=False)          # a full reference skips ``resolve``'s check: the marker is read here
        full = self.resolve(ref)
        for entry in self._list(self.blob_dir(full.hex)):
            if entry.get("name") == full.hex and entry.get("type") != "dir":
                size = entry.get("size")
                return size if isinstance(size, int) and not isinstance(size, bool) else None
        return None

    def exists(self, ref: refs.Ref) -> bool:
        return self.stat(ref) is not None

    def objects(self) -> "list[tuple[refs.Ref, int]]":
        """Every object in the store with its size: one listing of ``blobs/``, then one per fan-out folder that exists."""
        self.check_root(create=False)
        found: "list[tuple[refs.Ref, int]]" = []
        for fan in sorted(str(e.get("name", "")) for e in self._list(f"{self.root}/{self.OBJECTS}") if e.get("type") == "dir"):
            if len(fan) != 2:
                continue
            for entry in self._list_listed(f"{self.root}/{self.OBJECTS}/{fan}"):
                name, size = str(entry.get("name", "")), entry.get("size")
                if (entry.get("type") != "dir" and len(name) == 64 and name.startswith(fan)
                        and isinstance(size, int) and not isinstance(size, bool)):
                    try:
                        found.append((refs.full(f"sha256:{name}"), size))
                    except refs.RefError:
                        continue          # a name that is not an object (a conflict copy, a user's file): not listed
        return found

    # -- put ------------------------------------------------------------------------------------------------------

    def put(self, path: Path, progress: "Callable[[int, int], None] | None" = None, pin: "str | None" = None,
            presence: "dict[str, int] | None" = None) -> Put:
        """Hash, upload if absent, and prove it: the object is listed at its size under its hash name.

        With *pin* the pin is written (and read back) **before** the object is listed: a pinner lists after its pin is
        readable, which is what a later ``gc`` relies on (STORE.md D6).  With *presence* (object name -> listed size of the object's fan-out folder, **proved fresh by
        the caller**: the overlay put's witness chain) the presence check uses it and asks nothing: the 30-second in-process listing is never trusted there.
        """
        if pin:
            from . import pins
            pins.check_name(pin)          # a bad name is refused before anything is written, the marker included
        self.check_root(create=True)
        self.require_writable()
        try:
            hex_digest, size = _sha256_and_size(path)
        except OSError as exc:
            raise StoreError(f"cannot read {path}: {exc}") from None
        ref = refs.full(f"sha256:{hex_digest}")
        if pin:
            pins.write(self, pin, [ref])
        have = presence.get(ref.hex) if presence is not None else self._listed_size(ref, fresh=bool(pin))
        if have == size:
            return Put(ref, size, uploaded=False)
        directory = self.blob_dir(ref.hex)
        from ..snapshot import payload_upload      # the one commit rule payload and LFS share (RESUME.md D1)
        temp = ""
        try:
            repaired = self._repair(path, directory, ref, size) if have is not None else None
            if repaired is not None:
                return Put(ref, size, uploaded=repaired)
            temp, reader = self._upload_temporary(path, size, ref, directory, progress)
            vouched = (_sha256_and_size(path)[0] == ref.hex) if reader.rewound else (
                reader.complete and reader.hexdigest() == ref.hex)
            if not vouched:
                self._drop(directory, temp)
                raise StoreError(f"{path} changed while it was being uploaded; nothing was stored, run again")
            if self.verify_by_download:
                self._prove_temporary(directory, temp, ref, size)
            if not payload_upload._commit_object(self.client, self.repo_id, directory, temp, ref.hex, size):
                self._drop(directory, temp)
                # A file of another size under the name stays: another writer may be repairing it right
                # now, and a delete decided from an earlier listing would take the good copy.  The next
                # put overwrites it.
                raise StoreError(f"the server would not give the object its name ({ref}); run again")
        except SeafileAPIError as exc:
            self._drop(directory, temp)
            raise _failure(f"upload of {path} failed: {exc}", exc) from None
        if self._listed_size(ref, fresh=True) != size:
            raise StoreError(f"the server lists {ref} at another size than {size} after the upload; run again")
        return Put(ref, size, uploaded=True)

    def _prove_temporary(self, directory: str, temp: str, ref: refs.Ref, size: int) -> None:
        """Over http, read the upload back **before** it gets the hash name: bytes that did not arrive whole are never
        under a name that promises them, so nothing under that name ever has to be deleted (D8)."""
        try:
            self._prove_by_reading(
                ref, size, f"{directory}/{temp}", what=f"the upload of {ref}", then="nothing was stored, run again")
        except BaseException:
            self._drop(directory, temp)
            raise

    def _repair(self, path: Path, directory: str, ref: refs.Ref, size: int) -> "bool | None":
        """The name holds something of another size: overwrite it in one operation with bytes proven to hash to it,
        never delete and rename (the rule of the released line, from 0.10.18).  True when this call uploaded it, False
        when another writer had repaired it, None when nothing is there any more, so the object is published the
        ordinary way."""
        from ..snapshot import common, payload_repair
        try:
            outcome = payload_repair.repair_object(
                self.client, self.repo_id, directory, path.parent, path.name, ref.hex, size, None)
        except common.SnapshotError as exc:
            raise StoreError(f"the damaged object {ref} was not repaired: {exc}") from None
        if outcome == "changed":
            raise StoreError(f"{path} changed while it was being read; nothing was replaced, run again")
        if outcome.startswith("failed:"):
            raise StoreError(f"the damaged object {ref} was not repaired: {outcome[len('failed:'):]}")
        if outcome not in ("stored", "present"):
            return None
        self._presence.pop(directory, None)
        if self.verify_by_download:
            # An overwrite goes straight onto the name, so this proof comes after.  Wrong bytes there are reported, not
            # deleted: another writer may be overwriting them with good ones.
            where = self.blob_path(ref)
            self._prove_by_reading(
                ref, size, where, what=str(ref),
                then=f"the file was left as it is, and a later put will count it as present. Check it with "
                     f"`sfblob get {ref} -o FILE`; if that fails too, delete {where} in the library by hand "
                     "and run again")
        return outcome == "stored"

    def _upload_temporary(self, path: Path, size: int, ref: refs.Ref, directory: str,
                          progress: "Callable[[int, int], None] | None") -> "tuple[str, HashingReader]":
        """Upload *path* under a fresh temporary name; start again under another when the server stored a chunk wrongly.

        The server can store a chunk of a chunked upload one byte too long (its multipart parser, measured on CE 13.0);
        the client notices at once, and the object cannot be repaired in place, so it is uploaded again.
        """
        for restart in range(UPLOAD_RESTARTS + 1):
            temp = f"{ref.hex}{_PART}{os.urandom(4).hex()}"
            try:
                with open(path, "rb") as source:
                    reader = HashingReader(source, size)
                    try:
                        self.client.upload_file(self.repo_id, directory, temp, reader, replace=True, progress_callback=progress)
                    except UploadSourceChangedError:
                        self._drop(directory, temp)
                        raise StoreError(f"{path} changed while it was being uploaded; nothing was stored, run again") from None
                return temp, reader
            except UploadCorruptedError as exc:
                self._drop(directory, temp)
                if restart == UPLOAD_RESTARTS:
                    raise StoreError(f"the server stored {path} wrongly {restart + 1} times in a row ({exc})") from None
            except (SeafileAPIError, TransferAborted):
                self._drop(directory, temp)
                raise
        raise AssertionError("unreachable")

    def _listed_size(self, ref: refs.Ref, *, fresh: bool = False) -> "int | None":
        """The listed size of an object, or ``None``.  ``fresh=False`` may answer from a listing up to
        ``PRESENCE_TTL_SECONDS`` old; ``fresh=True`` always asks the server (and refreshes the shared listing)."""
        folder = self.blob_dir(ref.hex)
        held = self._presence.get(folder)
        if not fresh and held is not None and time.monotonic() - held[0] < self._presence_ttl:
            return held[1].get(ref.hex)
        sizes: "dict[str, int]" = {}
        for entry in self._list(folder, fresh=fresh):
            name, size = entry.get("name"), entry.get("size")
            if entry.get("type") != "dir" and isinstance(name, str) and isinstance(size, int) and not isinstance(size, bool):
                sizes[name] = size
        self._presence[folder] = (time.monotonic(), sizes)
        return sizes.get(ref.hex)

    def _drop(self, directory: str, temp: str) -> None:
        try:
            if any(e.get("name") == temp for e in self._list(directory)):
                self.client.remove_leftover(self.repo_id, f"{directory}/{temp}")
        except Exception:
            pass          # a leftover temporary is harmless: payload's collector and the grace period remove it

    def _prove_by_reading(self, ref: refs.Ref, size: int, where: str, *, what: str, then: str) -> None:
        """Over http the bytes are proved only by reading them back (D8).  *where* is read; *what* names it in a
        message and *then* says what happened to it."""
        # Hashed as it arrives and written nowhere (os.devnull): proving a 50 GiB object needs no 50 GiB of scratch
        # space and no second pass over it.
        seen = CountingHash()
        try:
            found = self.client.download_file_to(self.repo_id, where, os.devnull, max_bytes=size, hasher=seen)
        except SeafileAPIError as exc:
            raise _failure(f"could not read {what} back to prove it ({exc}); {then}", exc) from None
        if not found:
            raise StoreError(f"{what} was not there to read back; {then}")
        if seen.size < size:
            # A body that ended early is a read that failed, not proof that the stored bytes are wrong (a connection that
            # closed cleanly, a proxy that cut the response).
            raise StoreError(f"only {seen.size} of {size} bytes of {what} came back to prove it; {then}")
        if seen.size != size or seen.hexdigest() != ref.hex:
            raise ReadBackMismatch(f"{what} did not read back as the bytes that were sent; {then}")

    def prove(self, ref: refs.Ref, *, listed: "int | None" = None) -> None:
        """Download the object and hash it as it arrives, writing nothing (``status --verify --deep``: it must judge the server's bytes, and a large one needs no scratch space).
        :class:`ReadBackMismatch` is the only answer that says it is damaged, :class:`NotInStore` the only one that says it is not there."""
        try:
            found = holds_the_object(self.client, self.repo_id, self.blob_path(ref), ref.hex, listed=listed)
        except SeafileAPIError as exc:
            raise _failure(f"could not read {ref}: {exc}", exc) from None
        if found is None:
            raise NotInStore(f"{ref} is not in the store")
        if not found:
            raise ReadBackMismatch(f"the stored bytes are not {ref}")

    # -- get --------------------------------------------------------------------------------------------------------

    def get(self, ref: refs.Ref, *, keep: bool = True, use_cache: bool = True,
            progress: "Callable[[int, int], None] | None" = None, size: "int | None" = None) -> "tuple[Path, bool]":
        """The cached, verified file for *ref* and whether it came from the cache.

        A hit costs no request.  A miss downloads into the cache's partial folder, hashes, and only then renames
        into the cache (R3, R6).  With ``keep=False`` a fetched object is not admitted (``cat``): the caller deletes
        the returned temporary file.  With ``use_cache=False`` (``verify --deep``, which must judge the server's
        bytes and not a copy that was good once) the cache is not looked at: the object is always downloaded, and
        ``keep`` must be ``False``.

        *size* is for a caller that already knows it from a record (a layer names it): no listing is made to learn it.  The download is cut at it and the bytes are hashed as always; an object
        that is not there answers the same refusal.
        """
        if not use_cache:
            if keep:
                raise ValueError("use_cache=False reads the server's copy only to judge it: keep must be False")
            self.check_root(create=False)
            full = self.resolve(ref)
            size = self.stat(full)
            if size is None:
                raise NotInStore(f"{full} is not in the store")
            return self._fetch(full, size, keep=False, progress=progress), False
        if ref.is_full:
            hit = self.cache.lookup(ref)
            if hit is not None:
                return hit, True
        self.check_root(create=False)
        full = self.resolve(ref)
        hit = self.cache.lookup(full)
        if hit is not None:
            return hit, True
        if size is None or not ref.is_full:
            size = self.stat(full)
        if size is None:
            raise NotInStore(f"{full} is not in the store")
        hit = self.cache.lookup(full, size)
        if hit is not None:
            return hit, True
        if not keep:
            return self._fetch(full, size, keep=False, progress=progress), False
        with _hash_lock(full.hex), self.cache.fetch_lock(full.hex):    # one fetch at a time: threads, then processes
            hit = self.cache.lookup(full, size)
            if hit is not None:
                return hit, True
            return self._fetch(full, size, keep=True, progress=progress), False

    def _fetch(self, full: refs.Ref, size: int, *, keep: bool,
               progress: "Callable[[int, int], None] | None" = None) -> Path:
        """Download, check size and hash, and admit into the cache (or, for ``cat``, hand back the proved temporary)."""
        # One name per object for a kept fetch, so a later run continues what an interrupted one left (RESUME.md D4);
        # the lock makes it one writer.  ``cat`` takes a private name in the system temporary folder, outside the cache,
        # so ``cache --clear`` and ``cache --size`` neither delete nor count it.
        if keep:
            partial_dir = self.cache.partial_dir()
            partial_dir.mkdir(parents=True, exist_ok=True)
            part = partial_dir / f"{full.hex}.part"
        else:
            part = Path(tempfile.gettempdir()) / f"sfblob-cat-{full.hex[:12]}.{uuid.uuid4().hex}.tmp"
        try:
            return self._fetch_into(full, size, part, keep=keep, progress=progress)
        except BaseException:
            if not keep:
                part.unlink(missing_ok=True)          # also on Ctrl-C, which is not an ``Exception``
            raise

    def _fetch_into(self, full: refs.Ref, size: int, part: Path, *, keep: bool,
                    progress: "Callable[[int, int], None] | None") -> Path:
        if keep:
            self.cache.sweep_partials()
            if part.exists() and part.stat().st_size > size:
                part.unlink()          # not a prefix of this object: start again
        else:
            part.unlink(missing_ok=True)
        last = ""
        broke: "Exception | None" = None
        wrong = False          # the last attempt read bytes that are not the object
        for _attempt in range(3):
            broke, wrong = None, True
            try:
                held = part.stat().st_size if part.exists() else 0
                if not self.client.download_file_to(self.repo_id, self.blob_path(full), part, progress_callback=progress,
                                                 max_bytes=size, resume_from=held):
                    part.unlink(missing_ok=True)
                    if self.stat(full) is None:
                        raise NotInStore(f"{full} is not in the store")
                    last, wrong = 'the server lists it and answered "not found" for its bytes', False          # one such answer is not absence (W586)
                    continue
                if part.stat().st_size != size:
                    last = f"size {part.stat().st_size}, the store says {size}"
                    part.unlink(missing_ok=True)
                    continue
                if _sha256_and_size(part)[0] != full.hex:
                    last = "the bytes do not hash to the reference"
                    part.unlink(missing_ok=True)
                    continue
                break
            except StoreError:
                raise
            except Exception as exc:       # a dropped transfer: the next attempt continues the partial
                last, broke, wrong = f"{type(exc).__name__}: {exc}", exc, False
        else:
            if not keep:
                part.unlink(missing_ok=True)
            # A kept partial stays when only the transfer failed, so the next run continues from it (RESUME.md D4);
            # a size or hash mismatch removed it above.
            raise (ReadBackMismatch if wrong else StoreTransportError if lost_connection(broke) else StoreError)(f"could not fetch {full}: {last}")
        if not keep:
            return part
        path = self.cache.admit(full, part)
        self.cache.evict()
        return path

    def prefetch_zip(self, wanted: "Iterable[tuple[str, int]]", *, small: "int | None" = None, minimum: "int | None" = None) -> int:
        """Bring small objects into the cache by zip task: *wanted* is ``(hex, size the stored name says)``.  What is already cached, what is not listed at that size in its fan-out
        folder (one listing per folder) and what is over *small* are left to the single path, which also decides what a missing object means (the rescue).  A member is admitted **only** when it is
        the listed size and hashes to its name, one object at a time under its fetch lock.  Folders with fewer than *minimum* such objects are not zipped.  Returns the number admitted; never raises
        for a refusal."""
        from . import transfer
        small = PREFETCH_SMALL if small is None else small
        minimum = PREFETCH_MIN if minimum is None else minimum
        if self.client is None or not hasattr(self.client, "zip_task"):
            return 0
        by_folder: "dict[str, list[str]]" = {}
        for hex_digest, size in dict(wanted).items():
            if size > small or self.cache.lookup(refs.full(f"sha256:{hex_digest}"), size) is not None:
                continue
            by_folder.setdefault(self.blob_dir(hex_digest), []).append(hex_digest)
        zipper = transfer.Zip(self.client)
        # only folders with something to zip go through the ramp: one that returns at once would read as throughput
        by_folder = {folder: hexes for folder, hexes in by_folder.items() if len(hexes) >= minimum}

        def one_folder(item: "tuple[str, list[str]]") -> int:
            folder, hexes = item
            admitted = 0
            if not zipper.usable:
                return 0
            try:
                listed = {str(e.get("name")): e.get("size") for e in self._list(folder, fresh=True) if e.get("type") != "dir"}
                items = [(h, sz) for h in hexes if isinstance(sz := listed.get(h), int) and sz <= small]
                got = zipper.fetch(self.repo_id, folder, items)
            except (SeafileAPIError, StoreError, OSError):
                return 0
            for hex_digest, data in got.items():
                if hashlib.sha256(data).hexdigest() != hex_digest:
                    continue                                              # not the object: the single path reads and judges it
                ref = refs.full(f"sha256:{hex_digest}")
                partial_dir = self.cache.partial_dir()
                partial_dir.mkdir(parents=True, exist_ok=True)
                part = partial_dir / f"{hex_digest}.zip-{uuid.uuid4().hex[:12]}.part"
                try:
                    part.write_bytes(data)
                    with self.cache.fetch_lock(hex_digest):
                        if self.cache.lookup(ref, len(data)) is None:
                            self.cache.admit(ref, part)
                            admitted += 1
                except OSError:
                    pass
                finally:
                    delete_scratch(part)
            return admitted

        # a few folders at a time, adaptively (reads only; each object is admitted under its own lock; BACKLOG 11m)
        admitted = sum(_server_reads(sorted(by_folder.items()), one_folder))
        if admitted:
            self.cache.evict()
        return admitted

    def get_to(self, ref: refs.Ref, destination: Path,
               progress: "Callable[[int, int], None] | None" = None, size: "int | None" = None,
               finish: "Callable[[Path], None] | None" = None) -> Path:
        """Copy the verified object to *destination*, which must not exist (R4: ``get`` never overwrites).

        *finish* sets what else belongs to the file (its time, its execute bit) before it gets its name: a run that is killed never leaves a file that looks restored without them (W576).

        A copy out of the cache is hashed as it is written: the cache trusts a file whose size and sealed time are unchanged, and a byte flipped in place changes neither (round 12, F3: ``get``
        printed "proved" over wrong bytes).  A damaged cached copy is dropped and fetched again, once."""
        source, cached = self.get(ref, progress=progress, size=size)
        destination = Path(destination)
        if destination.exists() or destination.is_symlink():
            raise DestinationExists(f"{destination} already exists; get does not overwrite")
        wanted = (ref if ref.is_full else self.resolve(ref)).hex
        # Staged under a name of our own beside the destination, then placed in one act that refuses a taken name: a
        # failed copy, a kill or a power cut leaves a stage file (ours, deleted on every path out we control), never half a
        # file under the name the caller asked for.
        for again in (False, True):
            stage = destination.with_name(f".sfblob-part-{os.urandom(8).hex()}")
            digest = hashlib.sha256()
            try:
                with open(stage, "xb") as dst:
                    for block in _blocks_of(source):
                        digest.update(block)
                        dst.write(block)
                    dst.flush()
                    try:
                        os.fsync(dst.fileno())
                    except OSError:
                        pass
                if digest.hexdigest() == wanted:
                    if finish is not None:
                        finish(stage)
                    if not place_new(stage, destination):
                        raise DestinationExists(f"{destination} already exists; get does not overwrite")
                    return destination
            except OSError as exc:
                raise NotWritten(f"cannot write {destination}: {exc}") from None
            finally:
                delete_scratch(stage)
            if again or not cached:
                raise StoreError(f"the copy of sha256:{wanted[:12]} that was read is not the object (its hash differs); nothing was written to {destination}")
            try:
                self.cache.discard_damaged(source)          # the damaged cached copy: fetched again below
            except OSError as exc:
                raise StoreError(f"the cached copy of sha256:{wanted[:12]} is damaged and cannot be removed ({exc}); delete the file or the cache folder that 'sfblob status' shows") from None
            source, cached = self.get(ref, progress=progress, size=size)
        raise AssertionError("unreachable")  # pragma: no cover

    def cat(self, ref: refs.Ref, out: BinaryIO, progress: "Callable[[int, int], None] | None" = None) -> int:
        """Write the verified object to *out*; nothing is written before the whole object has been proved."""
        path, cached = self.get(ref, keep=False, progress=progress)
        try:
            if cached:          # nothing is written before the whole object has been proved, and a cached file is only believed by its size and time (round 12, F3)
                wanted = (ref if ref.is_full else self.resolve(ref)).hex
                digest = hashlib.sha256()
                with open(path, "rb") as handle:
                    for block in iter(lambda: handle.read(1 << 20), b""):
                        digest.update(block)
                if digest.hexdigest() != wanted:
                    try:
                        self.cache.discard_damaged(path)
                    except OSError as exc:
                        raise StoreError(f"the cached copy of sha256:{wanted[:12]} is damaged and cannot be removed ({exc}); delete the file or the cache folder that 'sfblob status' shows") from None
                    path, cached = self.get(ref, keep=False, progress=progress)
            written = 0
            with open(path, "rb") as handle:
                for block in iter(lambda: handle.read(1 << 20), b""):
                    out.write(block)
                    written += len(block)
            return written
        finally:
            if not cached:
                delete_scratch(path)
