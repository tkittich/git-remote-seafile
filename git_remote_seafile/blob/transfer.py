"""Many small files of one folder in one transfer: the zip read.

``Zip.fetch(repo, folder, wanted)`` returns the bytes of the files it could get through zip tasks (``GET .../zip-task/``, a poll, ``GET /seafhttp/zip/<token>``; PROTOCOL F30, F32).  It
never decides what a missing file means: a name it did not return is for the caller to read singly (that read answers "gone" for good).  The failure table, one row per way the server
refuses (DESIGN_BATCHED_TRANSFER section 11 C):

* a task is bounded by names (``MAX_NAMES``), by the encoded query-line bytes (``MAX_URL``; 414 halves it for the session) and by the expected archive bytes (``MAX_ZIP``);
* a missing name fails the **whole** task (500; 404 when all are missing): the batch is split in two and each half tried again, down to pairs; a single name is never zipped (the server reads
  it as a folder, F32) and is left to the caller;
* 429 never splits (it would double the rate): the session stops zipping and the caller's single reads wait it out; so does a Pro 403 and any answer this table does not know;
* a failed task (any reason: ``max_download_dir_size``, a localised message) halves ``MAX_ZIP`` once and splits; a token that is gone is tried once more, then split;
* the zip is streamed to a temporary file, members are read with a hard cap of the expected size + 1 and are **never extracted**; a member counts only under the exact name or
  ``<folder basename>/<name>``, once, at the size the listing gave; anything else is left to the single read.
"""

from __future__ import annotations

import lzma
import os
import struct
import tempfile
import threading
import time
import zipfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable
from urllib.parse import quote

from ..git_util import delete_scratch, scratch_name

if TYPE_CHECKING:
    from ..client import SeafileClient

MAX_NAMES = 80                       # the server accepts about 108 names a request (F32); 414 came at 120
MAX_URL = 4096                       # encoded query-line bytes of one task: nginx's default line limit is 8,192
MIN_URL = 512
MAX_ZIP = 64 * 1024 * 1024           # expected archive bytes of one task: the server's default ``max_download_dir_size`` is 100 MB
MIN_ZIP = 1024 * 1024
POLL_STEPS = (0.05, 0.1, 0.2, 0.5, 1.0)
POLL_TIMEOUT = 120.0
GONE_WAITS = (0.2, 0.5, 1.0, 2.0)    # between downloads when the server has no progress to give


def switched_off(name: str) -> bool:
    """Whether the environment switch *name* is set; ``0``, ``false`` and ``no`` mean it is not."""
    return os.environ.get(name, "").strip().lower() not in ("", "0", "false", "no", "off")


ENABLED = not switched_off("SFBLOB_NO_ZIP")         # ``SFBLOB_NO_ZIP=1`` turns every zip read off: records, ``get`` and the read-back of staging
DEAD_END = 3                         # this many tasks in a row that end with nothing to read stop zipping for the session (a proxy page, a wrong file host)
MIN_BATCH = 2                        # a single name is read as a folder (F32)


@dataclass
class ZipStats:
    tasks: int = 0
    splits: int = 0
    files: int = 0
    refused: str = ""                # why zipping stopped for the session ("" while it goes on)
    events: "list[str]" = field(default_factory=list)


class Zip:
    """Session state for zip reads: the adaptive ceilings and whether zipping is still on."""

    def __init__(self, client: SeafileClient, *, max_names: int = MAX_NAMES, max_url: int = MAX_URL, max_zip: int = MAX_ZIP, sleep: Any = time.sleep) -> None:
        self.client = client
        self.max_names, self.max_url, self.max_zip = max_names, max_url, max_zip
        self.stats = ZipStats()
        self._sleep = sleep
        self._dead = 0
        self._lock = threading.Lock()                # ``Store.prefetch_zip`` reads several folders at once through one session state

    @property
    def usable(self) -> bool:
        return ENABLED and not self.stats.refused

    # ---- planning ------------------------------------------------------------------------------------------------------------------------------
    def plan(self, wanted: "list[tuple[str, int]]") -> "list[list[tuple[str, int]]]":
        """Groups of ``(name, size)`` for one folder: at most ``max_names``, at most ``max_url`` encoded bytes and at most ``max_zip`` expected bytes each.  A name that alone is too long, and a
        file that alone is over ``max_zip``, is left out (the caller reads it singly); a group of one is left out too."""
        groups: "list[list[tuple[str, int]]]" = []
        cur: "list[tuple[str, int]]" = []
        url = size = 0
        for name, sz in wanted:
            cost = len("&dirents=") + len(quote(name, safe=""))
            if cost > self.max_url or sz > self.max_zip:
                continue
            if cur and (len(cur) >= self.max_names or url + cost > self.max_url or size + sz > self.max_zip):
                groups.append(cur)
                cur, url, size = [], 0, 0
            cur.append((name, sz))
            url += cost
            size += sz
        if cur:
            groups.append(cur)
        return [g for g in groups if len(g) >= MIN_BATCH]

    # ---- the read ------------------------------------------------------------------------------------------------------------------------------
    def fetch(self, repo_id: str, folder: str, wanted: "Iterable[tuple[str, int]]") -> "dict[str, bytes]":
        """The bytes of the files of *folder* that zip tasks returned, by name.  Never raises for a refusal: it stops zipping and returns what it has."""
        out: "dict[str, bytes]" = {}
        if not self.usable:
            return out
        unique = list(dict(wanted).items())                       # one task entry a name, first position kept
        pending = self.plan(unique)
        while pending and self.usable:
            group = pending.pop(0)
            if len(group) < MIN_BATCH:
                continue
            result = self._one(repo_id, folder, group)
            if isinstance(result, dict):
                out.update(result)
                with self._lock:
                    self.stats.files += len(result)
            elif result == "split":
                with self._lock:
                    self.stats.splits += 1
                mid = len(group) // 2
                pending[0:0] = [g for g in (group[:mid], group[mid:]) if len(g) >= MIN_BATCH]
            elif result == "replan":
                pending[0:0] = self.plan(group)
        return out

    def _one(self, repo_id: str, folder: str, group: "list[tuple[str, int]]") -> "dict[str, bytes] | str":
        """One task.  A dict (the members that matched; may be fewer than asked), ``"split"``, ``"replan"`` or ``"stop"`` (zipping is off for the session)."""
        names = [n for n, _ in group]
        with self._lock:
            self.stats.tasks += 1
        kind, detail = self.client.zip_task(repo_id, folder, names)
        if kind in ("missing", "failed"):
            return "split"
        if kind == "long":
            with self._lock:
                self.max_url = max(MIN_URL, self.max_url // 2)
                self.max_names = max(MIN_BATCH, min(self.max_names, len(group) // 2))          # a server that counts names, not bytes, is found the same way
            self.stats.events.append(f"414: task line limit now {self.max_url} bytes, {self.max_names} names")
            return "replan" if self.plan(group) != [group] else "split"          # a replan that changes nothing would ask for ever
        if kind != "ok":
            return self._stop(kind, detail)                      # 429 (never splits), 403, anything unknown
        token = detail
        answer = self._wait(token)
        if answer == "big":
            return self._shrink(group)
        if answer == "stalled":
            return self._stop("stalled", "a zip task never finished")       # splitting would wait the whole timeout again for every part
        if answer == "gone":
            # A server may answer "progress not found" for every task and still serve the finished archive (seen on one deployment behind a reverse proxy): the download says what there is.
            return self._download(token, folder, group, repo_id, waits=GONE_WAITS)
        if answer != "done":
            return self._stop("error", f"the zip progress answered {answer}")
        return self._download(token, folder, group, repo_id)

    def _dead_end(self, why: str) -> str:
        with self._lock:
            self._dead += 1
            dead = self._dead
        return self._stop("error", why) if dead >= DEAD_END else "split"

    def _stop(self, kind: str, detail: str) -> str:
        self.stats.refused = f"{kind}: {detail}"
        return "stop"

    def _shrink(self, group: "list[tuple[str, int]]") -> str:
        """A failed task (any reason) is taken as too big: the ceiling goes to half of what was asked (an admin's ``max_download_dir_size`` is learnt, not assumed), then the group splits."""
        asked = sum(size for _, size in group)
        with self._lock:
            self.max_zip = max(MIN_ZIP, min(self.max_zip, asked) // 2)
        self.stats.events.append(f"task failed: archive limit now {self.max_zip}")
        if asked <= MIN_ZIP:                           # too small to be too big: something else is wrong, and a few of these stop zipping
            return self._dead_end("zip tasks keep failing")
        return "split"

    def _wait(self, token: str) -> str:
        """``"done"``, ``"big"`` (the task failed), ``"gone"`` (the token is unknown), ``"stalled"`` (timeout) or an error word."""
        deadline = time.monotonic() + POLL_TIMEOUT
        step = 0
        while True:
            status = self.client.zip_progress(token)
            if status.get("gone"):
                return "gone"
            if status.get("error"):
                return f"HTTP {status['error']}"
            if status.get("failed"):
                return "big"
            total = status.get("total")
            if isinstance(total, int) and not isinstance(total, bool):
                if total > 0 and status.get("zipped") == total:
                    return "done"
                if total == 0 and status.get("zipped") == 0:
                    return "gone"                      # nothing to wait on: the download says what there is
            if time.monotonic() > deadline:
                return "stalled"
            self._sleep(POLL_STEPS[min(step, len(POLL_STEPS) - 1)])
            step += 1

    def _download(self, token: str, folder: str, group: "list[tuple[str, int]]", repo_id: str, waits: "tuple[float, ...]" = ()) -> "dict[str, bytes] | str":
        expected = sum(s for _, s in group)
        # the archive's own headers on top of the members: two per file, each with the name (and the folder's name before it), extra fields and descriptors (round 30, Gemini: 64 bytes a file
        # made every task of 48 records "too big", and 84% of the zip tasks of the first probes were retries)
        leaf = folder.rstrip("/").rpartition("/")[2]
        cap = expected + expected // 100 + sum(200 + 2 * len(f"{leaf}/{n}".encode("utf-8")) for n, _ in group) + 65536
        fd, tmp = tempfile.mkstemp(prefix=scratch_name("grs-zip-"), suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as fh:
                state = self.client.zip_download(token, fh, cap, (repo_id, "/" + folder.strip("/") + "/" + group[0][0]))
                for pause in waits:                                   # no progress to wait on: an archive still being made is asked for again
                    if state not in ("gone", "error"):          # a 500 is a failed task and a 429 is not to be asked again
                        break
                    self._sleep(pause)
                    fh.seek(0)
                    fh.truncate()
                    state = self.client.zip_download(token, fh, cap, None)
            if state == "gone":
                return self._dead_end("the zip download is gone")
            if state == "big":
                return "split"
            if state == "failed":
                return self._shrink(group)
            if state == "throttled":
                return self._stop("throttled", "the zip download was refused with 429")
            if state != "ok":
                return self._stop("error", "the zip download failed")
            members = self._members(tmp, folder, group)
            if members == "split":
                return self._dead_end("the download is not a readable zip")
            with self._lock:
                self._dead = 0
            return members
        finally:
            delete_scratch(Path(tmp))

    @staticmethod
    def _members(path: str, folder: str, group: "list[tuple[str, int]]") -> "dict[str, bytes] | str":
        """The wanted members of the archive at *path*, read under a cap, matched strictly.  An archive that is not a zip splits the group."""
        base = "/" + folder.strip("/")
        leaf = base.rstrip("/").rpartition("/")[2] or "root"
        sizes = dict(group)
        found: "dict[str, bytes]" = {}
        dups: "set[str]" = set()
        try:
            with zipfile.ZipFile(path) as zf:
                for info in zf.infolist():
                    name = info.filename
                    if name.startswith(leaf + "/"):
                        name = name[len(leaf) + 1:]
                    if name not in sizes or info.is_dir():
                        continue                                  # an extra member, a path with ``..`` or more depth: never matched
                    if name in found or name in dups:
                        dups.add(name)
                        found.pop(name, None)
                        continue
                    if info.file_size != sizes[name]:
                        dups.add(name)                           # not the size the listing gave: left to the single read
                        continue
                    with zf.open(info) as member:
                        data = member.read(sizes[name] + 1)
                    if len(data) == sizes[name]:
                        found[name] = data
                    else:
                        dups.add(name)
        except (zipfile.BadZipFile, zlib.error, lzma.LZMAError, struct.error, RuntimeError, NotImplementedError, EOFError, ValueError, OSError):
            return "split"
        return found
