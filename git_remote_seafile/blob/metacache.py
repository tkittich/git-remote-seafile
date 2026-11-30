"""The local cache of an overlay store's records and folder listings, **stage 1** (round 21, D104; DESIGN_REVIEW_TRIAGE_R21.md; Gemini's corrections to round 20's sketch).

A put reads every record: 2,074 requests at 1,000 delete records.  Records are write-once, so a body is cacheable forever; a folder listing is cacheable **by its id** (the ``oid``
the parent's entry carries: PROTOCOL I9, F7), because a folder whose id is the same has the same content.  What this module will not do:

* **no ``blobs/`` listing, ever** (a corrupt local row would make a put skip an upload and commit a layer naming nothing: presence is always proved live), and no ``gc/``;
* **no folder listing for a reader that decides to free** (the housekeeper) or for a non-owner on Pro (F24: the same ``oid`` with a shard stripped): ``dirs=False``;
* **no ``oid=`` conditional request** (F16): the cache is keyed by the id the *parent* gave, never by an answer to "has it changed";
* **no invalid file**, no listed ``mtime`` (a ` (1)` copy carries its own): bodies are keyed by ``(file id, size)`` (F8: equal ids are equal bytes) and admitted only after they decode as a valid
  record; a listing is stored with its own checksum and read back only if the checksum holds.

It is a convenience: a cache that is missing, locked, corrupt or wrong costs requests and never correctness, because every decision that matters is re-proved through the witness root.
A corrupt database is deleted and rebuilt; a locked one is skipped.  ``seen_layers`` is the **count and the ids of the valid layers the cache has seen** (never the files: a finished put deletes its
pending file): the verdict refuses to free when fewer are listed, and a put names a hint when the library was reverted (round 21, Gemini flaw 6).
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from typing import Any

MAX_DIRS = 2000                               # listings kept; the oldest go first
SCHEMA = 1


def _sha(entries_json: str) -> str:
    return hashlib.sha256(entries_json.encode("utf-8")).hexdigest()


class MetaCache:
    def __init__(self, path: str, store_key: str) -> None:
        """*path* is a file (``":memory:"`` for a test); *store_key* names the store: ``(server, repo id, store root, account)``: another store never reads these rows."""
        self.path, self.key = path, store_key
        self.db: "sqlite3.Connection | None" = None
        self._open()

    # ---- the database ------------------------------------------------------------------------------------------------------------------------------
    @staticmethod
    def _schema(db: "sqlite3.Connection") -> None:
        db.execute("CREATE TABLE IF NOT EXISTS bodies (store TEXT, sf_id TEXT, size INTEGER, data BLOB, PRIMARY KEY (store, sf_id, size))")
        db.execute("CREATE TABLE IF NOT EXISTS dirs (store TEXT, path TEXT, oid TEXT, entries TEXT, sha TEXT, used INTEGER, PRIMARY KEY (store, path, oid))")
        db.execute("CREATE TABLE IF NOT EXISTS layers_seen (store TEXT PRIMARY KEY, n INTEGER, ids TEXT)")
        db.execute(f"PRAGMA user_version={SCHEMA}")

    def _connect(self) -> "sqlite3.Connection":
        db = sqlite3.connect(self.path, timeout=5.0, isolation_level=None)
        try:
            if self.path != ":memory:":
                db.execute("PRAGMA journal_mode=WAL")
                db.execute("PRAGMA synchronous=NORMAL")
            db.execute("PRAGMA busy_timeout=5000")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, SCHEMA):
                raise sqlite3.DatabaseError("another schema")
            self._schema(db)
        except sqlite3.DatabaseError:
            db.close()                                                 # a file that is not a database must be closed before it can be deleted (Windows)
            raise
        return db

    def _open(self) -> None:
        try:
            self.db = self._connect()
        except sqlite3.DatabaseError:
            self.db = None
            self._rebuild()

    def _rebuild(self) -> None:
        """A corrupt or foreign database is deleted and made again; if that fails the cache is off (every call answers "not here")."""
        if self.path == ":memory:":
            return
        try:
            for suffix in ("", "-wal", "-shm"):
                if os.path.exists(self.path + suffix):
                    os.unlink(self.path + suffix)
            self.db = self._connect()
        except (OSError, sqlite3.DatabaseError):
            self.db = None

    def _run(self, sql: str, args: tuple = ()) -> "list[tuple]":
        """One statement; a database that fails is rebuilt once and the statement answers nothing (the caller then asks the server)."""
        if self.db is None:
            return []
        try:
            return self.db.execute(sql, args).fetchall()
        except sqlite3.OperationalError:                              # locked: skip, never wait on a cache
            return []
        except sqlite3.DatabaseError:
            self.db = None
            self._rebuild()
            return []

    def close(self) -> None:
        if self.db is not None:
            self.db.close()
            self.db = None

    # ---- record bodies ------------------------------------------------------------------------------------------------------------------------------
    def body(self, sf_id: "str | None", size: "int | None") -> "bytes | None":
        if not sf_id or not isinstance(size, int):
            return None
        rows = self._run("SELECT data FROM bodies WHERE store=? AND sf_id=? AND size=?", (self.key, sf_id, size))
        if rows and isinstance(rows[0][0], (bytes, bytearray)) and len(rows[0][0]) == size:
            return bytes(rows[0][0])
        return None

    def put_body(self, sf_id: "str | None", size: "int | None", data: bytes) -> None:
        """Only a body the caller has decoded as a valid record (the caller checks); an id the server did not give, or a length that is not the listed size, is not stored."""
        if sf_id and isinstance(size, int) and len(data) == size:
            self._run("INSERT OR REPLACE INTO bodies VALUES (?,?,?,?)", (self.key, sf_id, size, data))

    # ---- folder listings by id -----------------------------------------------------------------------------------------------------------------------
    @staticmethod
    def allowed(path: str) -> bool:
        """Never ``blobs/`` (presence is proved live) and never ``gc/``."""
        parts = [p for p in path.strip("/").split("/") if p]
        return not ({"blobs", "gc"} & set(parts))

    def dir(self, path: str, oid: "str | None") -> "list[dict[str, Any]] | None":
        if not oid or not self.allowed(path):
            return None
        rows = self._run("SELECT entries, sha FROM dirs WHERE store=? AND path=? AND oid=?", (self.key, path, oid))
        if not rows or _sha(rows[0][0]) != rows[0][1]:
            return None
        try:
            entries = json.loads(rows[0][0])
        except ValueError:
            return None
        self._run("UPDATE dirs SET used=? WHERE store=? AND path=? AND oid=?", (self._tick(), self.key, path, oid))
        return entries if isinstance(entries, list) else None

    def put_dir(self, path: str, oid: "str | None", entries: "list[dict[str, Any]]") -> None:
        """Called only with a listing whose own ``oid`` header equalled the id its parent gave (the chain proved it)."""
        if not oid or not self.allowed(path):
            return
        text = json.dumps(entries, sort_keys=True, separators=(",", ":"))
        self._run("INSERT OR REPLACE INTO dirs VALUES (?,?,?,?,?,?)", (self.key, path, oid, text, _sha(text), self._tick()))
        self._run("DELETE FROM dirs WHERE store=? AND rowid IN (SELECT rowid FROM dirs WHERE store=? ORDER BY used DESC LIMIT -1 OFFSET ?)", (self.key, self.key, MAX_DIRS))

    def _tick(self) -> int:
        rows = self._run("SELECT COALESCE(MAX(used), 0) + 1 FROM dirs WHERE store=?", (self.key,))
        return int(rows[0][0]) if rows else 1

    # ---- what the cache has seen of the layers ---------------------------------------------------------------------------------------------------------
    def seen_layers(self) -> "tuple[int, set[str]]":
        rows = self._run("SELECT n, ids FROM layers_seen WHERE store=?", (self.key,))
        if not rows:
            return 0, set()
        try:
            return int(rows[0][0]), set(json.loads(rows[0][1]))
        except (ValueError, TypeError):
            return 0, set()

    def note_layers(self, valid_ids: "set[str]") -> None:
        """Remember the valid layers seen; the set only grows (a finished put deletes its pending file, a late layer is removed: those are not layers)."""
        n, ids = self.seen_layers()
        ids |= set(valid_ids)
        self._run("INSERT OR REPLACE INTO layers_seen VALUES (?,?,?)", (self.key, len(ids), json.dumps(sorted(ids))))

    def forget(self) -> None:
        """After a legitimate library revert (``sfblob raw cache --clear``)."""
        for table in ("bodies", "dirs", "layers_seen"):
            self._run(f"DELETE FROM {table} WHERE store=?", (self.key,))
