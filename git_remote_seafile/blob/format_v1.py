#!/usr/bin/env python3
"""The overlay store's format v1: every file kind, serialised and parsed (BLOB_FORMAT_V1.md, the freeze of draft 11).

Stdlib only.  This is the reference the code will be built from and the tests' golden vectors are made with: ``encode`` and ``decode`` for the five kinds a person's
put, delete, undo and config write (``layer``, ``pending``, ``delete``, ``undo``, ``setting``), the file names, and the rule for a ` (1)` copy.  Nothing here
talks to a server.

Serialisation: the record is a JSON object, **canonical** (keys sorted, separators ``,`` and ``:``, ``ensure_ascii`` so the bytes are ASCII, no trailing newline).
``id`` = SHA-256 (lowercase hex) of those bytes.  A ``layer`` and a ``pending`` file are stored as a **gzip stream with ``mtime`` 0** (``gzip -dc`` reads it); a
``delete``, an ``undo`` and a ``setting`` as the canonical bytes themselves.  The id never covers the compression, so a different level never changes it.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import re
import zlib

V = 1
GZ = ("layer", "pending")
MAX_COMPRESSED = 16 * 1024 * 1024         # a writer refuses to write more (about 320,000 files in a layer)
MAX_DECOMPRESSED = 256 * 1024 * 1024      # a reader refuses to inflate more (a bomb guard)
HEX = re.compile(r"^[0-9a-f]{64}$")
MACHINE = re.compile(r"^[A-Za-z0-9._-]{1,32}$")
SETTING_NAME = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
KNOWN_NEEDS: set = set()                 # feature names this version understands (``needs`` in a record); empty in v1


class FormatError(ValueError):
    """A file that is not a valid v1 record.  A reader ignores it and says so; it never crashes."""


class TooNew(FormatError):
    """A record of a later format (``v`` above 1, or an unknown ``needs``): the store is read-only for this version and frees nothing."""


def canon(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def record_id(obj) -> str:
    return hashlib.sha256(canon(obj)).hexdigest()


def _is_int(x) -> bool:
    return isinstance(x, int) and not isinstance(x, bool) and x >= 0


def _check_name(n) -> None:
    if not isinstance(n, str) or n in ("", ".", "..") or "/" in n or "\\" in n or any(ord(c) < 32 or ord(c) == 127 for c in n):
        raise FormatError(f"bad name {n!r}")


def _check_path(p, allow_empty=False) -> None:
    if p == "" and allow_empty:
        return
    if not isinstance(p, str) or not p:
        raise FormatError(f"bad path {p!r}")
    for part in p.split("/"):
        _check_name(part)


def _check_hex_list(xs, what) -> None:
    if not isinstance(xs, list) or any(not isinstance(x, str) or not HEX.match(x) for x in xs) or xs != sorted(set(xs)):
        raise FormatError(f"{what}: a sorted list of distinct sha256 hex strings is required")


def _common(o, kind) -> None:
    if not isinstance(o, dict):
        raise FormatError("not an object")
    if not _is_int(o.get("v")):
        raise FormatError("no v")
    if o["v"] > V:
        raise TooNew(f"v {o['v']}")
    needs = o.get("needs", [])
    if not isinstance(needs, list):
        raise FormatError("needs is not a list")
    if [n for n in needs if n not in KNOWN_NEEDS]:
        raise TooNew(f"needs {needs}")
    if o.get("kind") != kind:
        raise FormatError(f"kind {o.get('kind')!r}, expected {kind!r}")
    if not _is_int(o.get("seq", 0)):
        raise FormatError("seq")
    if "machine" in o and not (isinstance(o["machine"], str) and MACHINE.match(o["machine"])):
        raise FormatError("machine label")


def validate(o, kind) -> None:
    """Raise FormatError (or TooNew) when ``o`` is not a valid v1 record of ``kind``.  Unknown optional fields are ignored."""
    _common(o, kind)
    if kind == "layer":
        for f in ("seq", "expires", "put_time"):
            if not _is_int(o.get(f)):
                raise FormatError(f"layer.{f}")
        _check_hex_list(o.get("parents"), "parents")
        if not isinstance(o.get("machine"), str):
            raise FormatError("machine")
        comp, tree = o.get("complete"), o.get("tree")
        if not isinstance(comp, list) or comp != sorted(set(comp)) or "" in comp:
            raise FormatError("complete: sorted, distinct, never the top")
        if not isinstance(tree, dict) or not tree:
            raise FormatError("tree")
        referenced = set()
        for folder, node in tree.items():
            _check_path(folder, allow_empty=True)
            if not isinstance(node, dict) or not _is_int(node.get("mtime_ns")) or not isinstance(node.get("entries"), list):
                raise FormatError(f"tree[{folder!r}]")
            names = []
            for e in node["entries"]:
                if not isinstance(e, list) or len(e) < 2:
                    raise FormatError("entry")
                _check_name(e[0])
                names.append(e[0].encode("utf-8"))
                child = f"{folder}/{e[0]}" if folder else e[0]
                if e[1] == "f":
                    if len(e) != 6 or not _is_int(e[2]) or not _is_int(e[3]) or e[4] not in (0, 1) or not (isinstance(e[5], str) and HEX.match(e[5])):
                        raise FormatError(f"file entry {e[0]!r}")
                elif e[1] == "d":
                    if len(e) != 2:
                        raise FormatError(f"folder entry {e[0]!r}")
                    if child not in tree:
                        raise FormatError(f"folder entry {child!r} has no tree")
                    referenced.add(child)
                else:
                    raise FormatError(f"entry kind {e[1]!r}")
            if names != sorted(set(names)):
                raise FormatError(f"tree[{folder!r}]: entries sorted by name (UTF-8 bytes) and distinct")
        for c in comp:
            _check_path(c)
            if c not in tree:
                raise FormatError(f"complete folder {c!r} has no tree")
        links = o.get("links")
        if not isinstance(links, dict) or any(not isinstance(links.get(k), list) for k in ("skipped", "followed")):
            raise FormatError("links")
    elif kind == "pending":
        if not _is_int(o.get("seq")) or not _is_int(o.get("ttl")) or o.get("for") not in ("put", "undo"):
            raise FormatError("pending fields")
        _check_hex_list(o.get("objects"), "objects")
    elif kind == "delete":
        if not _is_int(o.get("seq")) or not _is_int(o.get("wait")):
            raise FormatError("delete fields")
        path, layer = o.get("path"), o.get("layer")
        if (path is None) == (layer is None):
            raise FormatError("a delete record names a path or a layer, not both and not neither")
        if path is not None:
            _check_path(path)
        elif not (isinstance(layer, str) and HEX.match(layer)):
            raise FormatError("layer id")
    elif kind == "undo":
        if not _is_int(o.get("seq")) or not _is_int(o.get("expires")):
            raise FormatError("undo fields")
        if not (isinstance(o.get("cancels"), str) and HEX.match(o["cancels"])):
            raise FormatError("cancels")
        paths = o.get("paths")
        if paths != "all":
            if not isinstance(paths, list) or paths != sorted(set(paths)):
                raise FormatError("paths")
            for p in paths:
                _check_path(p)
    elif kind == "setting":
        if not (isinstance(o.get("name"), str) and SETTING_NAME.match(o["name"])) or not isinstance(o.get("value"), (str, int, bool)):
            raise FormatError("setting fields")
    else:
        raise FormatError(f"unknown kind {kind!r}")


# ---- names ---------------------------------------------------------------------------------------------------------------------------------------------

def path_of(kind: str, o: dict, rid: str) -> str:
    seq = o.get("seq", 0)
    if kind == "layer":
        return f"layers/{seq // 1000}/{seq:010d}-{rid}"
    if kind == "pending":
        return f"pending/{seq:010d}-{rid}"
    if kind == "delete":
        return f"deletes/{seq // 1000}/{seq:010d}-{rid}"
    if kind == "undo":
        return f"deletes/{seq // 1000}/{seq:010d}-{rid}.undo"
    if kind == "setting":
        return f"settings/{o['name']}-{o.get('machine', 'unknown')}-{rid[:12]}"
    raise FormatError(kind)


_NAME = {
    "layer": re.compile(r"^layers/(\d+)/(\d{10})-([0-9a-f]{64})$"),
    "pending": re.compile(r"^pending/(\d{10})-([0-9a-f]{64})$"),
    "delete": re.compile(r"^deletes/(\d+)/(\d{10})-([0-9a-f]{64})$"),
    "undo": re.compile(r"^deletes/(\d+)/(\d{10})-([0-9a-f]{64})\.undo$"),
    "setting": re.compile(r"^settings/([a-z][a-z0-9-]{0,31})-([A-Za-z0-9._-]{1,32})-([0-9a-f]{12})$"),
}
_COPY = re.compile(r"^(?P<stem>.*?)(?: \((?P<n>\d+)\))(?P<ext>\.[^./ ]*)?$")


def parse_path(path: str):
    """``(kind, seq or None, id or id12, copy)`` of a file's path, or None for a path that is not one of ours.  ``copy`` is the ``(n)`` of a server-made
    `` (n)`` name (the server inserts it before the extension: ``x.undo`` becomes ``x (1).undo``), else None."""
    copy = None
    m = _COPY.match(path)
    if m and not any(p.match(path) for p in _NAME.values()):
        stem = m.group("stem") + (m.group("ext") or "")
        if any(p.match(stem) for p in _NAME.values()):
            path, copy = stem, int(m.group("n"))
    for kind, pat in _NAME.items():
        g = pat.match(path)
        if g:
            if kind == "setting":
                return kind, None, g.group(3), copy
            if kind == "pending":
                return kind, int(g.group(1)), g.group(2), copy
            seq, rid = g.group(2), g.group(3)
            if int(g.group(1)) != int(seq) // 1000:
                return None
            return kind, int(seq), rid, copy
    return None


# ---- encode, decode ---------------------------------------------------------------------------------------------------------------------------------

def encode(kind: str, o: dict) -> "tuple[str, bytes, str]":
    """``(path, file bytes, id)`` of a record.  Raises FormatError when the record is not valid, or too large for one file."""
    validate(o, kind)
    body = canon(o)
    rid = hashlib.sha256(body).hexdigest()
    data = gzip.compress(body, compresslevel=9, mtime=0) if kind in GZ else body
    if len(data) > MAX_COMPRESSED:
        raise FormatError("too large for one file: put the folders separately")
    return path_of(kind, o, rid), data, rid


def inflate(data: bytes) -> bytes:
    d = zlib.decompressobj(31)
    out = d.decompress(data, MAX_DECOMPRESSED + 1)
    if len(out) > MAX_DECOMPRESSED or d.unconsumed_tail or not d.eof:
        raise FormatError("not a complete gzip stream within the size limit")
    return out


def decode(path: str, data: bytes) -> "tuple[str, dict, str]":
    """``(kind, record, id)`` of a stored file, checked: the path is one of ours, the content hashes to the id in the path, the record is valid, and the
    name's own fields (``seq``, the setting's name) agree with the record.  A `` (1)`` copy of the same content is the same record."""
    parsed = parse_path(path)
    if parsed is None:
        raise FormatError(f"not a path of this format: {path!r}")
    kind, seq, rid, _ = parsed
    try:
        body = inflate(data) if kind in GZ else data
        if len(body) > MAX_DECOMPRESSED:
            raise FormatError("too large")
        obj = json.loads(body.decode("ascii"))
    except FormatError:
        raise
    except Exception as exc:                                          # bad gzip, bad JSON, not ASCII: all one answer
        raise FormatError(f"unreadable: {type(exc).__name__}") from None
    if canon(obj) != body:
        raise FormatError("not in canonical form")
    real = hashlib.sha256(body).hexdigest()
    if (real[:12] if kind == "setting" else real) != rid:
        raise FormatError("the content does not hash to the id in the name")
    validate(obj, kind)
    if kind != "setting" and obj["seq"] != seq:
        raise FormatError("seq in the name and in the record differ")
    if kind == "setting":
        m = _NAME["setting"].match(_strip_copy(path))
        if m is None or (m.group(1), m.group(2)) != (obj["name"], obj.get("machine", "unknown")):
            raise FormatError("the setting's name or machine differs from the file's name")
    return kind, obj, real


def _strip_copy(path: str) -> str:
    m = _COPY.match(path)
    if m and not any(p.match(path) for p in _NAME.values()):
        return m.group("stem") + (m.group("ext") or "")
    return path


def one_record(copies):
    """The same record under several names: ``copies`` is ``[(path, listed_mtime, data)]``.  Returns ``(kind, record, id, listed_mtime)`` where the time is the
    **earliest** of the copies whose content is valid (the original keeps its first time; a retried upload's copy is later: PROTOCOL F28), or None when no copy is
    valid.  A copy whose content differs from the name's id is ignored."""
    best = None
    for path, mtime, data in copies:
        try:
            kind, obj, rid = decode(path, data)
        except FormatError:
            continue
        if best is None or mtime < best[3]:
            best = (kind, obj, rid, mtime)
    return best


if __name__ == "__main__":
    ex = {"v": 1, "kind": "delete", "seq": 7, "wait": 604800, "machine": "laptop", "path": "data/old", "layer": None}
    print(encode("delete", ex)[0])
