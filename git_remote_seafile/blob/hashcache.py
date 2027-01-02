"""``put`` does not read a file again when it cannot have changed (BACKLOG 11n).

**The rules are payload's, unchanged:** this module only builds payload's candidates for the files of a put and calls :func:`payload_manifest.build_manifest`, which decides what a cached hash may
vouch for (size, mtime, inode, device, change time, the racy window, coarse and FAT clocks) and hashes the rest, several at a time where the disk rewards it (``hashing.run_hashing``).  On top:

* a file on a **network** file system is always read (payload measures that share's clock with a probe file; ``put`` writes nothing into a source folder);
* a file that changes while it is hashed is read again the plain way and not cached;
* any trouble with the cache or the builder falls back to reading every file.

A wrong hash cannot get an object a wrong name: an upload hashes the bytes it sends and refuses a mismatch.  What a stale entry could do is leave a changed file's **old** content named, which is why
``put --rehash`` reads everything.
"""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from typing import Any, Callable

from .. import winpaths
from ..snapshot import payload_guards, payload_manifest, payload_upload

CACHE_NAME = "put-hashes.json"
ENTRIES_MAX = 500_000                  # past this only the files of the put in hand are kept: it is a cache


def _load(path: Path) -> "dict[str, dict[str, Any]]":
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return {}
    if not isinstance(data, dict):
        return {}
    entries = data.get("entries")
    if data.get("machine") != payload_manifest._machine_id() or not isinstance(entries, dict):
        return {}                                                   # another machine's clock cannot be vouched for
    return entries


def _save(path: Path, entries: "dict[str, dict[str, Any]]", current: "frozenset[str]" = frozenset()) -> None:
    if len(entries) > ENTRIES_MAX:
        entries = {key: entries[key] for key in current if key in entries}          # not saving at all froze the file for good, dead paths and all
        if len(entries) > ENTRIES_MAX:
            return
    tmp = path.with_name(path.name + f".{os.getpid()}.{os.urandom(4).hex()}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps({"machine": payload_manifest._machine_id(), "entries": entries}, separators=(",", ":")), encoding="utf-8")
        if os.name != "nt":
            os.chmod(tmp, 0o600)          # it holds full local paths
        os.replace(tmp, path)
    except OSError:
        try:                                                        # a cache that cannot be written only costs a rehash
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def forget(cache_file: Path, source: Path) -> None:
    """The file *source* is read again next time: its bytes were not the cached ones."""
    cache = _load(cache_file)
    absolute = Path(os.path.abspath(source))
    if cache.pop(absolute.anchor + absolute.relative_to(absolute.anchor).as_posix(), None) is not None:
        _save(cache_file, cache, frozenset(cache))


def _candidate(path: Path) -> "tuple[Any, ...] | None":
    """The same fields payload's walk records for one file, or ``None`` (not a regular file, or gone)."""
    try:
        st = os.lstat(winpaths.extended_path(path))
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    mode = "100755" if st.st_mode & stat.S_IXUSR else "100644"
    return (st.st_size, payload_upload.payload_mtime(st.st_mtime_ns), mode, st.st_ino, st.st_dev, payload_guards.change_time_ns(path, st))


def hasher(cache_file: "Path | None", rehash: bool, plain: "Callable[[Path], tuple[str, int]]") -> "Callable[[list[Path]], dict[str, tuple[str, int]]]":
    """A function from source paths to ``{str(path): (sha256, size)}``; *plain* reads and hashes one file.  **By the text, never by the ``Path``**: on Windows two ``Path``s are equal when
    Python's own lower case makes them so, and ``STRA\u1e9eE`` got the hash of ``stra\u00dfe``, another file beside it (W596)."""

    def hash_all(paths: "list[Path]") -> "dict[str, tuple[str, int]]":
        out: "dict[str, tuple[str, int]]" = {}
        unique = list({str(path): path for path in paths}.values())
        cache = {} if cache_file is None else _load(cache_file)
        groups: "dict[str, dict[str, tuple[Any, ...]]]" = {}
        network: "dict[str, bool]" = {}
        for path in unique:
            absolute = Path(os.path.abspath(path))
            parent = absolute.parent
            if str(parent) not in network:
                network[str(parent)] = payload_manifest._is_network_fs(parent)
            found = None if network[str(parent)] else _candidate(absolute)
            if found is not None and absolute.anchor:
                groups.setdefault(absolute.anchor, {})[absolute.relative_to(absolute.anchor).as_posix()] = found
        current = frozenset(anchor + rel for anchor, candidates in groups.items() for rel in candidates)
        for anchor, candidates in groups.items():
            def keep_so_far(entries: "dict[str, Any]", anchor: str = anchor) -> None:          # a killed first put keeps what it hashed
                if cache_file is not None:
                    _save(cache_file, {**cache, **{anchor + rel: e for rel, e in entries.items()}}, current)

            old = {} if rehash else {rel: cache[anchor + rel] for rel in candidates if anchor + rel in cache}
            try:
                manifest, fresh = payload_manifest.build_manifest(candidates, Path(anchor), old, 0, quiet=True, checkpoint=keep_so_far)
            except Exception:                                       # noqa: BLE001 - whatever stops the builder, every file is read the plain way below
                continue
            for entry in manifest["files"]:
                rel = entry["path"]
                path = Path(anchor) / rel
                now = _candidate(path)
                if now is None or now != candidates[rel]:          # every field of the key
                    cache.pop(anchor + rel, None)                    # changed under us: read again below, and not cached
                    continue
                out[str(path)] = (str(entry["sha256"]), int(entry["size"]))
                cache[anchor + rel] = fresh[rel]
        if cache_file is not None:
            _save(cache_file, cache, current)
        result: "dict[str, tuple[str, int]]" = {}
        for path in unique:
            key = str(Path(os.path.abspath(path)))
            result[str(path)] = out[key] if key in out else plain(path)
        return result

    return hash_all
