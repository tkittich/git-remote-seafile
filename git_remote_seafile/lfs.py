"""lfs.py - Git LFS Custom Transfer Agent protocol implementation for Seafile."""

from __future__ import annotations

import contextlib
import json
import hashlib
import os
import re
import sys
import time
import weakref
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypeGuard

from .client import CHUNKED_UPLOAD_MIN_BYTES, UPLOAD_RESTARTS, HashingReader, SeafileAPIError, SeafileClient, UploadCorruptedError
from .git_util import new_scratch, remove_tree
from .listing import entries_of

#: An upload lands under ``<oid>.part-<token>`` and is renamed onto ``<oid>``.
PART_SUFFIX = ".part-"


_OID_RE = re.compile(r"[0-9a-f]{64}")


def _sha256_of(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


class _ProgressThrottle:
    """Forward transport progress to git-lfs without one line per chunk.

    A transfer reports on every 64 KiB chunk -- tens of thousands of JSON lines
    per GiB, each parsed by git-lfs.  An update is passed on when at least one
    percent of the object has moved or 250 ms have passed since the last one;
    ``last_bytes`` is what was actually reported, so the caller's final "the
    rest" event still adds up to the whole object.
    """

    _MIN_INTERVAL = 0.25

    def __init__(self, emit: Callable[[int, int], None]) -> None:
        self._emit = emit
        self.last_bytes = 0
        self._last_time: float | None = None

    def callback(self, transferred: int, total: int) -> None:
        delta = transferred - self.last_bytes
        if delta <= 0:
            return
        now = time.monotonic()
        due = (
            self._last_time is None
            or delta >= max(total // 100, 1)
            or now - self._last_time >= self._MIN_INTERVAL
        )
        if not due:
            return
        self._emit(transferred, delta)
        self.last_bytes = transferred
        self._last_time = now


class LFSTransferAgent:
    """Implements Git LFS Custom Transfer protocol over Seafile Web API."""

    def __init__(
        self,
        client: SeafileClient,
        repo_id: str,
        repo_path: str,
        git_dir: Path | str | None = None,
    ):
        self.client = client
        self.repo_id = repo_id
        self.repo_path = repo_path.rstrip("/")
        self.lfs_dir = f"{self.repo_path}/lfs"
        self._may_write: "str | None" = None
        self._unlisted = ""          # why the last listing of an object's folder failed
        if isinstance(client, SeafileClient):
            client.layout_root = self.repo_path
        tmp_parent: Path | None = None
        if git_dir is not None:
            candidate = Path(git_dir) / "lfs" / "tmp"
            try:
                candidate.mkdir(parents=True, exist_ok=True)
                tmp_parent = candidate
            except Exception:
                tmp_parent = None
        self._temp_dir = new_scratch("git-seaf-lfs-", tmp_parent)
        self.close = weakref.finalize(self, remove_tree, self._temp_dir)          # at the latest when the process ends (not TemporaryDirectory: git_util.scratch_folder)

    def _object_subpath(self, oid: str) -> tuple[str, str]:
        """Convert SHA256 OID into (parent_dir, filename)."""
        parent = f"{self.lfs_dir}/{oid[:2]}/{oid[2:4]}"
        return parent, oid

    def _is_valid_oid(self, oid: Any) -> TypeGuard[str]:
        """Validate OID is a safe hex/alphanumeric string with no path traversal.

        Declared as a ``TypeGuard`` so the ``if not self._is_valid_oid(oid):
        return`` guard at every call site also narrows ``oid`` from the
        ``Any | None`` that a JSON lookup yields to a plain ``str``.  The check
        and the type then say the same thing, and the calls below it -- which
        all want a ``str`` -- need no separate assertion.
        """
        if not isinstance(oid, str) or not re.fullmatch(r"[0-9a-zA-Z_-]{4,64}", oid):
            return False
        return ".." not in oid and "/" not in oid and "\\" not in oid

    def _send_progress(self, oid: str, bytes_so_far: int, bytes_since_last: int) -> None:
        """Emit Git LFS progress event."""
        self._send_json({
            "event": "progress",
            "oid": oid,
            "bytesSoFar": bytes_so_far,
            "bytesSinceLast": bytes_since_last,
        })

    def handle_init(self, msg: dict[str, Any]) -> None:
        """Handle LFS init handshake."""
        # Acknowledge initialization with an empty JSON object
        self._send_json({})

    def _drop_part(self, parent_dir: str, temp: str) -> None:
        """Remove a half-published upload's temporary file; a leftover is harmless, so best effort."""
        try:
            entries = self.client.list_dir(self.repo_id, parent_dir)
            if any(isinstance(e, dict) and e.get("name") == temp for e in entries):
                self.client.remove_leftover(self.repo_id, f"{parent_dir}/{temp}")
        except Exception:
            pass

    def _copy_hashed(self, source: str, target: Path, oid: str) -> "str | None":
        """Copy *source* to *target* while hashing it; ``None`` when the digest is *oid* (the copy is then kept), else why not."""
        digest = hashlib.sha256()
        try:
            with open(source, "rb") as src, open(target, "wb") as out:
                while True:
                    block = src.read(1 << 20)
                    if not block:
                        break
                    digest.update(block)
                    out.write(block)
        except OSError as exc:          # a full disk says nothing about the file, which may be the only good copy (W691)
            with contextlib.suppress(OSError):
                target.unlink(missing_ok=True)
            return f"the local file could not be copied to {target.parent} to check it ({exc.strerror or exc}); push again when it can"
        if digest.hexdigest() != oid:
            target.unlink(missing_ok=True)
            return f"the local file does not hash to {oid}"
        return None

    def _classify(self, parent_dir: str, filename: str, size: int) -> str:
        """What the object's name holds now, from one listing: ``ok`` (a file at *size*), ``dir`` (a folder), ``damaged`` (a file at another size) or ``none``.

        A listing that fails twice says ``unknown``: read as ``none`` it uploaded a second copy of an object already there, and told the person of one just stored
        that nothing was (W393).
        """
        for last in (False, True):
            try:
                entries = self.client.list_dir(self.repo_id, parent_dir)
                break
            except Exception as exc:          # noqa: BLE001 - said by the caller
                if last:
                    self._unlisted = str(exc)
                    return "unknown"
        for entry in entries if isinstance(entries, list) else []:
            if isinstance(entry, dict) and entry.get("name") == filename:
                if entry.get("type") == "dir":
                    return "dir"
                return "ok" if entry.get("size") == size else "damaged"
        return "none"

    def _not_looked(self, oid: str) -> None:
        (self._temp_dir / (oid + ".repair")).unlink(missing_ok=True)
        self._send_json({"event": "complete", "oid": oid,
                         "error": {"code": 500, "message": f"whether the object is already stored could not be checked ({self._unlisted}); nothing was uploaded, push again"}})

    def _newer_repository(self) -> str:
        """Why nothing may be uploaded (a newer version writes this repository, or its log cannot be read), or ``""``; asked once a run."""
        if self._may_write is None:
            from . import doctor2, repolog
            try:
                head = repolog.writer_head(self.client, self.repo_id, self.repo_path)
                self._may_write = (doctor2.taken_here(self.client, self.repo_id, self.repo_path) if head is None else None) or ""          # git-lfs uploads before the push that would be refused
            except repolog.LogError as exc:
                self._may_write = str(exc)
            except Exception as exc:          # noqa: BLE001 - the server or the network: this upload fails and says so, the next one asks again
                return f"whether the repository can be written could not be checked ({exc}); try again"
        return self._may_write

    def handle_upload(self, msg: dict[str, Any]) -> None:
        """Upload a local file to Seafile LFS object store."""
        oid = msg.get("oid")
        if not self._is_valid_oid(oid):
            self._send_json({
                "event": "complete",
                "oid": oid or "",
                "error": {"code": 400, "message": f"Invalid OID: {oid}"},
            })
            return

        local_path = msg.get("path")
        if not local_path or not os.path.isfile(local_path):
            self._send_json({
                "event": "complete",
                "oid": oid,
                "error": {"code": 400, "message": f"Local file not found: {local_path}"},
            })
            return

        refusal = self._newer_repository()
        if refusal:
            self._send_json({"event": "complete", "oid": oid, "error": {"code": 500, "message": refusal}})
            return

        parent_dir, filename = self._object_subpath(oid)
        local_size = os.path.getsize(local_path)
        claimed = msg.get("size")
        if isinstance(claimed, int) and not isinstance(claimed, bool) and claimed != local_size:
            # git-lfs hands over the file it found, which can be a short copy; storing it under
            # the oid would replace a good remote object with it (fable-C3).
            self._send_json({
                "event": "complete",
                "oid": oid,
                "error": {"code": 400, "message": (
                    f"The local object is {local_size} bytes but git-lfs expects {claimed}; "
                    "not uploaded")},
            })
            return

        # Reuse avoids downloading every existing object. A matching size
        # cannot detect equal-length damage. Downloads verify the hash.
        # Preserve independent copies during recovery (USER_GUIDE section 11).
        state = self._classify(parent_dir, filename, local_size)
        if state == "unknown":
            self._not_looked(oid)
            return
        if state == "damaged":
            # Only bytes that hash to the oid may overwrite it (fable-C3: the damaged copy can be
            # the only one); the hash takes a while, so the name is judged again afterwards.
            if local_size >= CHUNKED_UPLOAD_MIN_BYTES:
                # An overwrite sent in chunks was measured to fail about half the time when two run at once
                # (M2), and a failed one leaves a piece under the name: not repaired here, nothing deleted.
                self._send_json({
                    "event": "complete",
                    "oid": oid,
                    "error": {"code": 500, "message": (
                        f"The remote object {oid} is damaged (another size), and an object of 1 GiB or more "
                        "is not repaired in place; delete the damaged file by hand in the library and push again")},
                })
                return
            # The bytes sent are a private copy that was hashed while it was made: the local object can change
            # between a hash and an upload, and only bytes proven to hash to the oid may overwrite the name.
            repair_copy = self._temp_dir / (oid + ".repair")
            if (why := self._copy_hashed(local_path, repair_copy, oid)) is not None:
                self._send_json({
                    "event": "complete",
                    "oid": oid,
                    "error": {"code": 400, "message": (
                        f"The remote object is at another size, and nothing was replaced: {why}")},
                })
                return
            state = self._classify(parent_dir, filename, local_size)

        if state == "unknown":
            self._not_looked(oid)
            return
        if state == "ok":
            (self._temp_dir / (oid + ".repair")).unlink(missing_ok=True)
            self._send_progress(oid, local_size, local_size)
            self._send_json({"event": "complete", "oid": oid})
            return
        if state == "dir":
            self._send_json({
                "event": "complete",
                "oid": oid,
                "error": {"code": 500, "message": (
                    f"A folder holds the name {filename}; nothing was stored, replaced or deleted")},
            })
            return

        temp = None
        repair_copy = self._temp_dir / (oid + ".repair")
        try:
            # Hand the client the *path*, not the bytes.  An LFS object is
            # routinely far larger than RAM, and reading it in first is exactly
            # what LFS exists to avoid; the client streams it from disk.
            throttle = _ProgressThrottle(lambda so_far, delta: self._send_progress(oid, so_far, delta))
            if state == "damaged":
                # One server operation, the same bytes every honest writer sends: the name is never
                # empty, and nothing is deleted or renamed (the old copy stays in library history).
                self.client.upload_file(
                    self.repo_id, parent_dir, filename, repair_copy, replace=True,
                    progress_callback=throttle.callback,
                )
            else:
                # Under a name of its own, then renamed onto the object's name: two machines
                # uploading one object at once each wrote the final name, and the server kept
                # the loser as "<oid> (SFConflict ...)" beside it (ROADMAP Z30, gemini A6).
                # The payload does the same (PAYLOAD.md D5).  A rename onto a name another writer
                # took a moment ago leaves a numbered copy, which is left alone: nothing here
                # deletes a name it did not just create.
                temp = f"{filename}{PART_SUFFIX}{os.urandom(4).hex()}"
                # A real git-lfs oid is the SHA-256 of the object: hash what is sent and refuse to
                # publish bytes that are not the oid (RESUME.md D1 step 2).  Other oids (a test's,
                # a hand-made one) are not checked.
                checked = _OID_RE.fullmatch(oid) is not None
                for restart in range(UPLOAD_RESTARTS + 1):
                    try:
                        with open(local_path, "rb") as source:
                            reader = HashingReader(source, local_size) if checked else None
                            self.client.upload_file(
                                self.repo_id, parent_dir, temp, reader if reader is not None else Path(local_path),
                                replace=True, progress_callback=throttle.callback,
                            )
                        break
                    except UploadCorruptedError:
                        # The server stored a chunk one byte too long: upload again under a new name.
                        self._drop_part(parent_dir, temp)
                        if restart == UPLOAD_RESTARTS:
                            raise
                        temp = f"{filename}{PART_SUFFIX}{os.urandom(4).hex()}"
                if reader is not None:
                    vouched = (_sha256_of(local_path) == oid) if reader.rewound else (
                        reader.complete and reader.hexdigest() == oid)
                    if not vouched:
                        raise RuntimeError("the file changed while it was being uploaded; nothing was stored, push again")
                rename_err: SeafileAPIError | None = None
                try:
                    self.client.rename_entry(self.repo_id, f"{parent_dir}/{temp}", filename)
                except SeafileAPIError as exc:          # the listing below says whether the object is there; the part stays ours to remove
                    rename_err = exc
                    sys.stderr.write(f"Note: {exc}\n")
                else:
                    temp = None                      # the rename took it: no part file of ours is left
            # A 2xx is an acknowledgement, not a proof: a proxy that answers success for a
            # failed upload made git-lfs record the object as pushed, and `git lfs prune`
            # may then remove the only copy.  Every other transfer reads back; so does
            # this one, with the listing the skip above already trusts (review 4f1cdd4,
            # glm-5.3 G6.1, first reported at v0.9.12).
            after = self._classify(parent_dir, filename, local_size)
            repair_copy.unlink(missing_ok=True)
            if temp is not None:
                self._drop_part(parent_dir, temp)      # the rename did not happen: only our own part file is left
            if after == "unknown":
                raise RuntimeError(f"the object was uploaded and could not be confirmed ({self._unlisted}): push again")
            if after != "ok":
                if rename_err is not None:
                    raise RuntimeError(
                        f"the server refused to place {filename} ({rename_err}); "
                        "upload could not be confirmed, push again"
                    )
                raise RuntimeError(
                    f"the server accepted the upload but does not list {filename} as a file of "
                    f"{local_size} bytes; upload could not be confirmed, push again"
                )
            last_bytes = throttle.last_bytes
            final_delta = local_size - last_bytes
            if final_delta > 0:
                self._send_progress(oid, local_size, final_delta)
            elif last_bytes == 0 and local_size == 0:
                self._send_progress(oid, 0, 0)
            self._send_json({"event": "complete", "oid": oid})
        except Exception as ex:
            repair_copy.unlink(missing_ok=True)
            if temp is not None:
                self._drop_part(parent_dir, temp)
            self._send_json({
                "event": "complete",
                "oid": oid,
                "error": {"code": 500, "message": f"Upload failed: {ex}"},
            })

    def handle_download(self, msg: dict[str, Any]) -> None:
        """Download an LFS object from Seafile into a local temp file."""
        oid = msg.get("oid")
        if not self._is_valid_oid(oid):
            self._send_json({
                "event": "complete",
                "oid": oid or "",
                "error": {"code": 400, "message": f"Invalid OID: {oid}"},
            })
            return

        parent_dir, filename = self._object_subpath(oid)
        file_path = f"{parent_dir}/{filename}"

        try:
            temp_dest = self._temp_dir / oid
            # Streamed straight to disk: `get_file_bytes` would hold the whole
            # object in memory before writing it.
            throttle = _ProgressThrottle(lambda so_far, delta: self._send_progress(oid, so_far, delta))

            # git-lfs sends the object's size with the request.  Cutting the
            # stream off at it keeps a server that streams without end (or
            # lies about its length) from filling the disk before the size is
            # compared below.
            expected = msg.get("size")
            cap = (
                expected
                if isinstance(expected, int) and not isinstance(expected, bool) and expected >= 0
                else None
            )
            download_ok = self.client.download_file_to(
                self.repo_id, file_path, temp_dest, progress_callback=throttle.callback,
                max_bytes=cap,
            )
            last_bytes = throttle.last_bytes

            if not download_ok:
                # Only the folder's listing says that an object is not there; "not found" is also what a proxy or a server that is starting answers (W586).
                folder, _, name = file_path.rpartition("/")
                listed = any(e.get("name") == name and e.get("type") != "dir" for e in entries_of(self.client, self.repo_id, folder or "/"))
                message = (f"Object {oid} is on Seafile, but its bytes could not be read: run the command again" if listed
                           else f"Object {oid} not found on Seafile in {self.lfs_dir}: this repository reads the large files of every seafile:// remote there (git-remote-seafile lfs-setup sets the place)")
                self._send_json({"event": "complete", "oid": oid, "error": {"code": 503 if listed else 404, "message": message}})
                return

            size = temp_dest.stat().st_size if temp_dest.is_file() else 0
            # git-lfs sends the expected size with the download request; a
            # mismatch means the stored object is truncated or corrupt.  LFS
            # would catch it on the final hash, but an early, explicit error
            # beats a confusing hash failure later.
            if cap is not None and size != expected:
                self._send_json({
                    "event": "complete",
                    "oid": oid,
                    "error": {
                        "code": 502,
                        "message": (
                            f"Object {oid} downloaded {size} bytes but the "
                            f"request expected {expected}"
                        ),
                    },
                })
                return
            # The size alone cannot see a same-size corrupt object (bit rot, a hand-edited
            # file, a proxy).  git-lfs may only rename what a custom agent hands over, so
            # the content is checked here: a bad object must not be installed under its name.
            if _OID_RE.fullmatch(oid) and _sha256_of(str(temp_dest)) != oid:
                temp_dest.unlink(missing_ok=True)
                self._send_json({
                    "event": "complete",
                    "oid": oid,
                    "error": {
                        "code": 502,
                        "message": f"Object {oid} was downloaded but its content does not hash to {oid}; "
                                   "the copy on the server is damaged",
                    },
                })
                return
            final_delta = size - last_bytes
            if final_delta > 0:
                self._send_progress(oid, size, final_delta)
            elif last_bytes == 0 and size == 0:
                self._send_progress(oid, 0, 0)
            self._send_json({
                "event": "complete",
                "oid": oid,
                "path": str(temp_dest),
            })
        except Exception as ex:
            self._send_json({
                "event": "complete",
                "oid": oid,
                "error": {"code": 500, "message": f"Download failed: {ex}"},
            })

    def _send_json(self, data: dict[str, Any]) -> None:
        line = json.dumps(data) + "\n"
        sys.stdout.write(line)
        sys.stdout.flush()

    def run(self) -> None:
        """Main protocol loop reading JSON messages from git-lfs via stdin."""
        while True:
            line = sys.stdin.readline()
            if not line:
                break
            line = line.strip()
            if not line:
                continue

            try:
                msg = json.loads(line)
            except Exception:
                # A silent skip here would look exactly like a hung transfer if
                # the protocol ever desyncs; name the line so it is diagnosable.
                sys.stderr.write(f"Warning: git-remote-seafile lfs: ignoring malformed JSON line: {line[:200]}\n")
                sys.stderr.flush()
                continue
            if not isinstance(msg, dict):
                # Valid JSON that is not an object ("[1]", "3") has no event to read;
                # `msg.get` raised and the agent died with a traceback (review 4f1cdd4,
                # deepseek-v4.1-flash G6.1).
                sys.stderr.write(f"Warning: git-remote-seafile lfs: ignoring a JSON line that is not an object: {line[:200]}\n")
                sys.stderr.flush()
                continue

            event = msg.get("event")
            if event == "init":
                self.handle_init(msg)
            elif event == "upload":
                self.handle_upload(msg)
            elif event == "download":
                self.handle_download(msg)
            elif event == "terminate":
                break
            else:
                # git-lfs dispatches on the "event" key; a bare {"error": ...}
                # matches no state of its wait loop, which can hang the
                # transfer.  The well-formed complete
                # event with an error payload is what a caller can react to.
                self._send_json({
                    "event": "complete",
                    "oid": msg.get("oid") or "",
                    "error": {"code": 400, "message": f"Unknown event: {event}"},
                })
