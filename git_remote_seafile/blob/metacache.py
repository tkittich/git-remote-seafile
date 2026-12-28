"""The local cache of an overlay store's records and folder listings, **stage 1**.

A put reads every record: 2,074 requests at 1,000 delete records.  Records are write-once, so a body is cacheable forever; a folder listing is cacheable **by its id** (the ``oid``
the parent's entry carries: PROTOCOL I9, F7), because a folder whose id is the same has the same content.  What this module will not do:

* **no ``blobs/`` listing, ever** (a corrupt local row would make a put skip an upload and commit a layer naming nothing: presence is always proved live), and no ``gc/``.  The rule is
  about the folder's place **in the store** (its first segment), never about the library path: a store rooted at ``/blobs`` caches its ``layers/``;
* **no folder listing for a reader that decides to free** (the housekeeper) or for a non-owner on Pro (F24: the same ``oid`` with a shard stripped): the caller passes ``dirs=False``;
* **no ``oid=`` conditional request** (F16): the cache is keyed by the id the *parent* gave, never by an answer to "has it changed";
* **no invalid file**, no listed ``mtime`` (a ` (1)` copy carries its own): bodies are keyed by ``(file id, size)`` (F8: equal ids are equal bytes), admitted only after they decode as a
  valid record, and **served only if their checksum holds** (a flipped byte is evicted and fetched again: round 22, Gemini C2); a listing is stored with its own checksum too.

It is a convenience: a cache that is missing, locked, corrupt or wrong costs requests and never correctness, because every decision that matters is re-proved through the witness root.
**A locked database is skipped, never rebuilt**; a database that is
not one is closed, deleted and made again.  A hit writes nothing (a read must not take a write lock).  ``seen_layers`` is **the ids of the valid layers the cache has seen** (never the files: a
finished put deletes its pending file): the verdict refuses to free, and a put refuses, when one of them is no longer listed (a library reverted).
**That one memory is not a convenience**: whenever it cannot be read, written or kept, ``blind`` says why, and the command says so (a guard that is off in silence reads as a guard that passed).
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from typing import Any

STATES_KEPT = 3                               # of one folder: each put makes a new one, and an old one serves only a folder that went back to it (W645)
MAX_DIRS = 2000                               # listings kept; the oldest written go first
SCHEMA = 2


def _sha(text: "str | bytes") -> str:
    return hashlib.sha256(text.encode("utf-8") if isinstance(text, str) else text).hexdigest()


class CacheUnusable(RuntimeError):
    """What was asked needs the cache, and the cache cannot do it: never answered as done."""


_DAMAGED = "its cache was damaged and has been made again, so what it had seen of this store is gone"


def store_key(server: str, repo_id: str, root: str, marker_id: str, account: str) -> str:
    """The key of one store on one account: another store (or a store recreated at the same path, which has another marker id) never reads these rows."""
    return "\x1f".join((server.rstrip("/"), repo_id, root.rstrip("/"), marker_id or "", account or ""))


class MetaCache:
    def __init__(self, path: str, key: str) -> None:
        """*path* is a file (``":memory:"`` for a test); *key* names the store (``store_key``)."""
        self.path, self.key = path, key
        self.db: "sqlite3.Connection | None" = None
        self.blind = ""                         # why this machine cannot tell that layers it saw are gone; ``""`` while it can
        self._open()

    def __enter__(self) -> "MetaCache":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ---- the database ------------------------------------------------------------------------------------------------------------------------------
    @staticmethod
    def _schema(db: "sqlite3.Connection") -> None:
        db.execute("CREATE TABLE IF NOT EXISTS bodies (store TEXT, sf_id TEXT, size INTEGER, sha TEXT, data BLOB, PRIMARY KEY (store, sf_id, size))")
        db.execute("CREATE TABLE IF NOT EXISTS dirs (store TEXT, path TEXT, oid TEXT, entries TEXT, sha TEXT, written INTEGER, PRIMARY KEY (store, path, oid))")
        db.execute("CREATE TABLE IF NOT EXISTS layers_seen (store TEXT, layer_id TEXT, PRIMARY KEY (store, layer_id))")
        db.execute(f"PRAGMA user_version={SCHEMA}")

    def _connect(self) -> "sqlite3.Connection":
        if self.path != ":memory:":
            parent = os.path.dirname(self.path)
            if parent:
                os.makedirs(parent, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=5.0, isolation_level=None)
        try:
            db.execute("PRAGMA busy_timeout=5000")                      # first: every statement after it waits for a lock instead of failing at once
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version != SCHEMA:
                if version != 0:
                    raise sqlite3.DatabaseError("another schema: rebuilt")
                if self.path != ":memory:":
                    db.execute("PRAGMA journal_mode=WAL")
                    db.execute("PRAGMA synchronous=NORMAL")
                self._schema(db)
        except sqlite3.OperationalError:
            db.close()
            raise                                                       # a lock or a permission: skip the cache, never delete the file
        except sqlite3.DatabaseError:
            db.close()                                                  # a file that is not a database must be closed before it can be deleted (Windows)
            raise
        return db

    def _open(self) -> None:
        try:
            self.db = self._connect()
        except sqlite3.OperationalError as exc:
            self.db = None                                              # locked by another process: this run goes without the cache
            self.blind = f"its cache is locked or cannot be opened ({exc})"
        except sqlite3.DatabaseError:
            self.db = None
            self.blind = _DAMAGED
            self._rebuild()

    def _rebuild(self) -> None:
        """A corrupt or foreign database is closed, deleted and made again; if that fails the cache is off (every call answers "not here")."""
        if self.path == ":memory:":
            return
        self.close()
        try:
            for suffix in ("", "-wal", "-shm"):
                if os.path.exists(self.path + suffix):
                    os.unlink(self.path + suffix)
            self.db = self._connect()
        except (OSError, sqlite3.DatabaseError):
            self.db = None

    def _run(self, sql: str, args: tuple = ()) -> "list[tuple]":
        """One statement.  A lock answers nothing (the caller asks the server); a database that is damaged is rebuilt once and also answers nothing."""
        if self.db is None:
            return []
        try:
            return self.db.execute(sql, args).fetchall()
        except sqlite3.OperationalError:
            return []
        except sqlite3.DatabaseError:
            self.blind = _DAMAGED
            self._rebuild()
            return []

    def close(self) -> None:
        if self.db is not None:
            try:
                self.db.close()
            except sqlite3.Error:
                pass
            self.db = None

    # ---- record bodies ------------------------------------------------------------------------------------------------------------------------------
    def body(self, sf_id: "str | None", size: "int | None") -> "bytes | None":
        if not sf_id or not isinstance(size, int):
            return None
        rows = self._run("SELECT sha, data FROM bodies WHERE store=? AND sf_id=? AND size=?", (self.key, sf_id, size))
        if not rows:
            return None
        data = rows[0][1]
        if isinstance(data, (bytes, bytearray)) and len(data) == size and _sha(bytes(data)) == rows[0][0]:
            return bytes(data)
        self._run("DELETE FROM bodies WHERE store=? AND sf_id=? AND size=?", (self.key, sf_id, size))        # a flipped byte or a short row: evicted, fetched again
        return None

    def put_body(self, sf_id: "str | None", size: "int | None", data: bytes) -> None:
        """Only a body the caller has decoded as a valid record (the caller checks); an id the server did not give, or a length that is not the listed size, is not stored."""
        if sf_id and isinstance(size, int) and len(data) == size:
            self._run("INSERT OR REPLACE INTO bodies VALUES (?,?,?,?,?)", (self.key, sf_id, size, _sha(data), data))

    # ---- folder listings by id -----------------------------------------------------------------------------------------------------------------------
    @staticmethod
    def allowed(rel: str) -> bool:
        """*rel* is the folder's place **in the store** (``layers/0``): never ``blobs/`` (presence is proved live) and never ``gc/``."""
        parts = [p for p in rel.strip("/").split("/") if p]
        return bool(parts) and parts[0] not in ("blobs", "gc", "staging")

    def dir(self, rel: str, oid: "str | None") -> "list[dict[str, Any]] | None":
        if not oid or not self.allowed(rel):
            return None
        rows = self._run("SELECT entries, sha FROM dirs WHERE store=? AND path=? AND oid=?", (self.key, rel, oid))
        if not rows or _sha(rows[0][0]) != rows[0][1]:
            return None
        try:
            entries = json.loads(rows[0][0])
        except ValueError:
            return None
        return entries if isinstance(entries, list) else None

    def put_dir(self, rel: str, oid: "str | None", entries: "list[dict[str, Any]]") -> None:
        """Called only with a listing whose own ``oid`` header equalled the id its parent gave (the chain proved it)."""
        if not oid or not self.allowed(rel):
            return
        text = json.dumps(entries, sort_keys=True, separators=(",", ":"))
        rows = self._run("SELECT COALESCE(MAX(written), 0) + 1 FROM dirs WHERE store=?", (self.key,))
        self._run("INSERT OR REPLACE INTO dirs VALUES (?,?,?,?,?,?)", (self.key, rel, oid, text, _sha(text), int(rows[0][0]) if rows else 1))
        self._run("DELETE FROM dirs WHERE store=? AND written <= (SELECT COALESCE(MAX(written), 0) FROM dirs WHERE store=?) - ?", (self.key, self.key, MAX_DIRS))
        self._run("DELETE FROM dirs WHERE store=? AND path=? AND written NOT IN (SELECT written FROM dirs WHERE store=? AND path=? ORDER BY written DESC LIMIT ?)",
                  (self.key, rel, self.key, rel, STATES_KEPT))

    # ---- what the cache has seen of the layers ---------------------------------------------------------------------------------------------------------
    def _layers(self) -> "set[str] | None":
        """The layer ids remembered for this store, or ``None`` (``blind`` says why) when they cannot be read."""
        if self.db is None:
            self.blind = self.blind or "its cache cannot be opened"
            return None
        try:
            return {str(r[0]) for r in self.db.execute("SELECT layer_id FROM layers_seen WHERE store=?", (self.key,))}
        except sqlite3.Error as exc:
            self.blind = f"what it has seen of this store cannot be read ({exc})"
            return None

    def seen_layers(self) -> "tuple[int, set[str]]":
        ids = self._layers() or set()
        return len(ids), ids

    def stored_here(self) -> bool:
        """Has this machine seen a layer at this place (read or written), under **any** marker id?  Asked when the folder shows no marker, so :attr:`key` has no id (W383)."""
        if self.db is None:
            return False
        try:
            keys = [str(r[0]).split("\x1f") for r in self.db.execute("SELECT DISTINCT store FROM layers_seen")]
        except sqlite3.Error as exc:
            self.blind = f"what it has seen of this store cannot be read ({exc})"
            return False
        mine = self.key.split("\x1f")
        return any(k[:3] == mine[:3] and k[4:] == mine[4:] for k in keys)

    def note_layers(self, valid_ids: "set[str]") -> None:
        """Remember the valid layers seen; the set only grows, and two processes cannot lose each other's ids (one row per layer: a finished put deletes its pending file and a late layer
        is removed: those are not layers)."""
        if not valid_ids:
            return
        have = self._layers()
        if have is None or self.db is None:
            return
        new = [(self.key, i) for i in sorted(valid_ids - have)]
        if not new:
            return
        try:                                                    # one transaction for all of them (a thousand layers were a thousand commits on every command)
            self.db.execute("BEGIN")
            self.db.executemany("INSERT OR IGNORE INTO layers_seen VALUES (?,?)", new)
            self.db.execute("COMMIT")
        except sqlite3.Error as exc:
            self.blind = f"what it sees of this store cannot be written down ({exc})"
            try:
                self.db.execute("ROLLBACK")
            except sqlite3.Error:
                pass

    def forget_layers(self) -> None:
        """After a revert the person accepted: the layers this machine saw are forgotten; the bodies and listings stay (they are content-addressed).  Raises when they are not."""
        if self.db is None:
            raise CacheUnusable(f"this machine could not forget the layers it has seen: {self.blind or 'its cache cannot be opened'}")
        try:
            self.db.execute("DELETE FROM layers_seen WHERE store=?", (self.key,))
        except sqlite3.Error as exc:
            raise CacheUnusable(f"this machine could not forget the layers it has seen ({exc}); close what holds its cache and run this again") from exc

    def forget(self) -> None:
        for table in ("bodies", "dirs", "layers_seen"):
            self._run(f"DELETE FROM {table} WHERE store=?", (self.key,))
