"""The overlay store's format v1: every file kind, serialised and parsed (BLOB_FORMAT_V1.md; the freeze, repaired after round 16).

Stdlib only (and ``later``, which is).  ``encode`` and ``decode`` for the five kinds a person's put, delete, undo and config write (``layer``, ``pending``, ``delete``, ``undo``,
``setting``), the file names, and the rule for a ` (1)` copy.  Nothing here talks to a server.

Serialisation: the record is a JSON object, **canonical** (keys sorted, separators ``,`` and ``:``, ``ensure_ascii`` so the bytes are ASCII, no ``NaN``, no
trailing newline).  ``id`` = SHA-256 (lowercase hex) of those bytes.  A ``layer``, a ``pending`` file and an ``undo`` record are stored as **one gzip member with
``mtime`` 0** (``gzip -dc`` reads it); a ``delete`` record and a ``setting`` as the canonical bytes themselves.  The id never covers the compression.

**Identity.**  ``pending``, ``undo``, ``delete`` and ``setting`` carry a per-write ``nonce``: a renewal, a re-pend, a second put on one machine and a re-used ``seq`` are separate
records, while a retried upload of the *same* write (same bytes) is one record whose listed time is the earliest of its copies (PROTOCOL F28).
"""

from __future__ import annotations

from typing import Any, Callable, Iterable, Iterator, NoReturn

import gzip
import hashlib
import json
import re
import unicodedata
import zlib

from .. import later

V = 1
GZ = ("layer", "pending", "undo")
#: Who wrote a pending file.  ``name``: an upgrade, over objects that were in the store before it: such a file only ever keeps, because a run that stops makes none of them garbage (W707).
PENDING_FOR = ("put", "undo", "name")
MAX_COMPRESSED = 16 * 1024 * 1024         # a writer refuses to write more (about 320,000 files in a layer)
MAX_DECOMPRESSED = 128 * 1024 * 1024      # a writer refuses to write, and a reader to inflate, more than this (a bomb guard)
MAX_SEQ = 9_999_999_999
MAX_TTL = 30 * 86400                      # a pending file's lease, seconds
MAX_WAIT = 3650 * 86400                   # a delete record's wait, seconds
HEX = re.compile(r"^[0-9a-f]{64}$")
NONCE = re.compile(r"^[0-9a-f]{16}$")
MACHINE = re.compile(r"^[A-Za-z0-9._-]{1,32}$")
SETTING_NAME = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
KNOWN_NEEDS: set = {"lost-layer"}        # feature names this version understands (``needs`` in a record); one without them reads the record as a later version's
OUR_FOLDERS = ("layers", "pending", "deletes", "settings")
#: The order a reader lists them in (draft section 4 rule 5): ``pending/`` first, so a put that finishes between two listings is seen as a pending file or as a layer,
#: never as neither.  ``OUR_FOLDERS`` is the layout list and is not an order of reading.
READ_ORDER = ("pending", "layers", "deletes", "settings")


class FormatError(ValueError):
    """A file that is not a valid v1 record.  A reader ignores it, counts it, and says so; it never raises anything else."""


class TooNew(FormatError):
    """A record of a later format (``v`` above 1, or an unknown ``needs``): the store is read-only for this version and frees nothing."""


def _no_constant(name: str) -> "NoReturn":
    raise FormatError(f"{name} is not JSON")


def canon(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("ascii")


def record_id(obj: Any) -> str:
    return hashlib.sha256(canon(obj)).hexdigest()


#: Every integer in a record fits a signed 64-bit one: file times are nanoseconds, and a reader in another language must be able to hold them.
MAX_INT = 2 ** 63 - 1


def _is_int(x: Any, signed: bool = False) -> bool:
    return type(x) is int and (-MAX_INT - 1 if signed else 0) <= x <= MAX_INT


def _bounded(x: Any, hi: int, lo: int = 0) -> bool:
    return _is_int(x) and lo <= x <= hi


def _check_name(n: Any) -> None:
    if not isinstance(n, str) or n in ("", ".", "..") or "/" in n or "\\" in n:
        raise FormatError(f"bad name {n!r}")
    for c in n:
        o = ord(c)
        if o < 32 or o == 127 or 0xD800 <= o <= 0xDFFF:
            raise FormatError(f"bad character in a name {n!r}")


def _check_path(p: Any, allow_empty: bool = False) -> None:
    if p == "" and allow_empty:
        return
    if not isinstance(p, str) or not p:
        raise FormatError(f"bad path {p!r}")
    for part in p.split("/"):
        _check_name(part)


def _sorted_distinct(xs: Any, check: "Callable[[Any], None]", what: str) -> None:
    """A list of strings sorted by UTF-8 bytes and distinct, each passing ``check``."""
    if not isinstance(xs, list):
        raise FormatError(f"{what}: a list is required")
    for x in xs:
        check(x)
    keys = [x.encode("utf-8") for x in xs]
    if keys != sorted(set(keys)):
        raise FormatError(f"{what}: sorted by UTF-8 bytes and distinct")


def _check_hex(x: Any) -> None:
    if not (isinstance(x, str) and HEX.fullmatch(x)):
        raise FormatError("a sha256 hex string is required")


def _common(o: Any, kind: str) -> None:
    if not isinstance(o, dict):
        raise FormatError("not an object")
    if not _is_int(o.get("v")) or o["v"] < 1:
        raise FormatError("v")
    if o["v"] > V:
        raise TooNew(f"v {o['v']}")
    needs = o.get("needs", [])
    if not isinstance(needs, list) or any(not isinstance(n, str) for n in needs):
        raise FormatError("needs is not a list of names")
    if [n for n in needs if n not in KNOWN_NEEDS]:
        raise TooNew(f"needs {needs}")
    if o.get("kind") != kind:
        raise FormatError(f"kind {o.get('kind')!r}, expected {kind!r}")
    if not (isinstance(o.get("machine"), str) and MACHINE.fullmatch(o["machine"])):
        raise FormatError("machine label")
    if not _bounded(o.get("seq"), MAX_SEQ):
        raise FormatError("seq")
    if kind in ("pending", "undo", "delete", "setting") and not (isinstance(o.get("nonce"), str) and NONCE.fullmatch(o["nonce"])):
        raise FormatError("nonce")


def validate(o: Any, kind: str) -> None:
    """Raise FormatError (or TooNew) when ``o`` is not a valid v1 record of ``kind``.  Unknown optional fields are ignored.  Never raises anything else."""
    try:
        _validate(o, kind)
    except (FormatError, TooNew):
        raise
    except Exception as exc:                                        # a hostile shape must be a refusal, never a crash
        raise FormatError(f"malformed: {type(exc).__name__}") from None


def _validate(o: Any, kind: str) -> None:
    _common(o, kind)
    if kind == "layer":
        if not _is_int(o.get("expires")):
            raise FormatError("layer.expires")
        _sorted_distinct(o.get("parents"), _check_hex, "parents")
        if "supersedes" in o:
            _sorted_distinct(o["supersedes"], _check_hex, "supersedes")
        comp, tree = o.get("complete"), o.get("tree")
        _sorted_distinct(comp, _check_path, "complete")
        if not isinstance(tree, dict) or not tree:
            raise FormatError("tree")
        files = set()
        for folder, node in tree.items():
            _check_path(folder, allow_empty=True)
            if not isinstance(node, dict) or not _is_int(node.get("mtime_ns"), signed=True) or not isinstance(node.get("entries"), list):
                raise FormatError(f"tree[{folder!r}]")
            names = []
            for e in node["entries"]:
                if not isinstance(e, list) or len(e) < 2:
                    raise FormatError("entry")
                _check_name(e[0])
                names.append(e[0].encode("utf-8"))
                child = f"{folder}/{e[0]}" if folder else e[0]
                if e[1] == "f":
                    if len(e) != 6 or not _is_int(e[2]) or not _is_int(e[3], signed=True) or type(e[4]) is not int or e[4] not in (0, 1):
                        raise FormatError(f"file entry {e[0]!r}")
                    _check_hex(e[5])
                    files.add(child)
                elif e[1] == "d":
                    if len(e) != 2:
                        raise FormatError(f"folder entry {e[0]!r}")
                    if child not in tree:
                        raise FormatError(f"folder entry {child!r} has no tree")
                else:
                    raise FormatError(f"entry kind {e[1]!r}")
            if names != sorted(set(names)):
                raise FormatError(f"tree[{folder!r}]: entries sorted by name (UTF-8 bytes) and distinct")
        for folder in tree:                                          # the view is always a tree: no folder under a file of the same layer
            cur = folder                                             # (its ancestors, not every file: round 21, D97; 12 s for 100,000 files in 1,000 folders before)
            while cur:
                if cur in files:
                    raise FormatError(f"tree {folder!r} lies at or under a file entry of the same layer")
                cur = cur.rpartition("/")[0]
        for c in comp:
            if c not in tree:
                raise FormatError(f"complete folder {c!r} has no tree")
        links = o.get("links")
        if not isinstance(links, dict):
            raise FormatError("links")
        for k in ("skipped", "followed"):
            _sorted_distinct(links.get(k), _check_path, f"links.{k}")
    elif kind == "pending":
        if not _bounded(o.get("ttl"), MAX_TTL, 1) or o.get("for") not in PENDING_FOR:
            raise FormatError("pending fields")
        _sorted_distinct(o.get("objects"), _check_hex, "objects")
    elif kind == "delete":
        if not _bounded(o.get("wait"), MAX_WAIT):
            raise FormatError("delete.wait")
        if "path" not in o or "layer" not in o:
            raise FormatError("a delete record has both keys, path and layer, one of them null")
        path, layer = o.get("path"), o.get("layer")
        if (path is None) == (layer is None):
            raise FormatError("a delete record names a path or a layer, not both and not neither")
        if path is not None:
            _check_path(path)
        else:
            _check_hex(layer)
    elif kind == "undo":
        if "expires" in o and not _is_int(o["expires"]):          # a writer's word that no reader uses: optional, so a later writer may leave it out
            raise FormatError("undo.expires")
        _check_hex(o.get("cancels"))
        paths = o.get("paths")
        if paths != "all":
            if paths == []:
                raise FormatError("an undo that restores nothing")
            _sorted_distinct(paths, _check_path, "paths")
    elif kind == "setting":
        if not (isinstance(o.get("name"), str) and SETTING_NAME.fullmatch(o["name"])) or type(o.get("value")) not in (str, int, bool):
            raise FormatError("setting fields")
        if type(o["value"]) is str and not all(" " <= c <= "~" and c not in '"\\' for c in o["value"]):
            raise FormatError("a setting word is printable ASCII without a quote or a backslash")   # so that no reader's way of escaping can matter
        if type(o["value"]) is int and not _is_int(o["value"]):
            raise FormatError("setting value")
        if o["name"] == "wait" and not _bounded(o["value"], MAX_WAIT):          # ``false`` was read as a wait of 0, a string crashed ``config``
            raise FormatError("setting wait is a number of seconds")
        if o["name"] == "housekeeping" and type(o["value"]) is not str:
            raise FormatError("setting housekeeping is a word")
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
        return f"settings/{rid}"
    raise FormatError(kind)


_SHARD = r"([1-9][0-9]*|0)"
_NAME = {
    "layer": re.compile(rf"^layers/{_SHARD}/([0-9]{{10}})-([0-9a-f]{{64}})$"),
    "pending": re.compile(r"^pending/([0-9]{10})-([0-9a-f]{64})$"),
    "delete": re.compile(rf"^deletes/{_SHARD}/([0-9]{{10}})-([0-9a-f]{{64}})$"),
    "undo": re.compile(rf"^deletes/{_SHARD}/([0-9]{{10}})-([0-9a-f]{{64}})\.undo$"),
    "setting": re.compile(r"^settings/([0-9a-f]{64})$"),
}
_COPY = re.compile(r"^(?P<stem>.*?)(?: \((?P<n>[1-9][0-9]*)\))(?P<ext>\.[^./ ]*)?$")


def is_ours(path: str) -> bool:
    """Is the path under one of the folders this format owns?  A file there that ``parse_path`` does not know is *counted*, never skipped."""
    return path.split("/", 1)[0] in OUR_FOLDERS and "/" in path


def _strip_copy(path: str) -> "tuple[str, int | None]":
    """``(path without a server-made `` (n)``, n)``; ``(path, None)`` when it has none or the stripped name is not one of ours."""
    if any(p.fullmatch(path) for p in _NAME.values()):
        return path, None
    m = _COPY.fullmatch(path)
    if m:
        stem = m.group("stem") + (m.group("ext") or "")
        if any(p.fullmatch(stem) for p in _NAME.values()):
            return stem, int(m.group("n"))
    return path, None


def parse_path(path: str) -> "tuple[str, int | None, str, int | None] | None":
    """``(kind, seq or None, id, copy)`` of a file's path, or None for a path that is not one of ours.  ``copy`` is the ``(n)`` of a server-made `` (n)`` name
    (the server inserts it before the extension: ``x.undo`` becomes ``x (1).undo``), else None."""
    path, copy = _strip_copy(path)
    for kind, pat in _NAME.items():
        g = pat.fullmatch(path)
        if not g:
            continue
        if kind == "setting":
            return kind, None, g.group(1), copy
        if kind == "pending":
            seq, rid = int(g.group(1)), g.group(2)
        else:
            seq, rid = int(g.group(2)), g.group(3)
            if int(g.group(1)) != seq // 1000:
                return None
        return (kind, seq, rid, copy) if seq <= MAX_SEQ else None
    return None


# ---- encode, decode ---------------------------------------------------------------------------------------------------------------------------------

def _names_of(kind: str, o: dict) -> "Iterator[str]":
    """Every name and path a record spells (for the NFC rule of a writer)."""
    if kind == "layer":
        for folder, node in o["tree"].items():
            yield folder
            for e in node["entries"]:
                yield e[0]
        yield from o["complete"]
        yield from o["links"]["skipped"]
        yield from o["links"]["followed"]
    elif kind == "delete" and o.get("path") is not None:
        yield o["path"]
    elif kind == "undo" and o.get("paths") != "all":
        yield from o["paths"]


def encode(kind: str, o: dict) -> "tuple[str, bytes, str]":
    """``(path, file bytes, id)`` of a record.  Raises FormatError (and nothing else) when the record is not valid, is not in NFC, or is too large for one file.

    A writer writes names in NFC (a byte rule: it decides which bytes hash to which id); ``encode`` **refuses** a name that is not, it does not normalise (the id would
    cover a name the caller never built).  A reader compares exactly and does not check."""
    validate(o, kind)
    for n in _names_of(kind, o):
        if unicodedata.normalize("NFC", n) != n:
            raise FormatError(f"a name is written in NFC: {n!r} is not")
    try:
        body = canon(o)
    except (TypeError, ValueError):
        raise FormatError("a field cannot be written as JSON") from None
    if len(body) > MAX_DECOMPRESSED:
        raise FormatError("too large for one file: put the folders separately")
    rid = hashlib.sha256(body).hexdigest()
    data = gzip.compress(body, compresslevel=6, mtime=0) if kind in GZ else body
    if len(data) > MAX_COMPRESSED:
        raise FormatError("too large for one file: put the folders separately")
    return path_of(kind, o, rid), data, rid


def inflate(data: bytes) -> bytes:
    """The bytes of **one** gzip member, within the size limit."""
    d = zlib.decompressobj(31)
    try:
        out = d.decompress(data, MAX_DECOMPRESSED + 1)
    except zlib.error:
        raise FormatError("not a gzip stream") from None
    if len(out) > MAX_DECOMPRESSED or d.unconsumed_tail or not d.eof or d.unused_data:
        raise FormatError("not exactly one complete gzip member within the size limit")
    return out


def _refuse_later(obj: Any) -> None:
    """``TooNew`` for a record that says it is of a later format, **before anything of v1's spelling is asked of it**."""
    if not isinstance(obj, dict):
        return
    v, needs = obj.get("v"), obj.get("needs")
    if type(v) is int and v > V:
        raise TooNew(f"v {v}")
    if isinstance(needs, list) and [n for n in needs if isinstance(n, str) and n not in KNOWN_NEEDS]:
        raise TooNew(f"needs {needs}")


def decode(path: str, data: bytes) -> "tuple[str, dict, str]":
    """``(kind, record, id)`` of a stored file, checked: the path is one of ours, the content hashes to the id in the path, the record is valid, and the
    name's ``seq`` agrees with the record.  A `` (1)`` copy of the same content is the same record.  Raises FormatError (or TooNew), nothing else."""
    parsed = parse_path(path)
    if parsed is None:
        raise FormatError(f"not a path of this format: {path!r}")
    kind, seq, rid, _ = parsed
    if other := later.compression(data):          # first, as a later format: ``status --repair`` deletes what is merely invalid
        raise TooNew(f"compressed with {other}")
    try:
        body = inflate(data) if kind in GZ else data
        if len(body) > MAX_DECOMPRESSED:
            raise FormatError("too large")
        obj = json.loads(body.decode("utf-8"), parse_constant=_no_constant)
        _refuse_later(obj)                                                    # first: a later format may spell its bytes another way, and ``status --repair`` deletes what is merely invalid
        if canon(obj) != body:
            raise FormatError("not in canonical form")
        if hashlib.sha256(body).hexdigest() != rid:
            raise FormatError("the content does not hash to the id in the name")
        validate(obj, kind)
        if kind != "setting" and obj["seq"] != seq:
            raise FormatError("seq in the name and in the record differ")
    except FormatError:
        raise
    except Exception as exc:                                          # bad JSON, not ASCII, a hostile shape: all one answer
        raise FormatError(f"unreadable: {type(exc).__name__}") from None
    return kind, obj, rid


def one_record(copies: "Iterable[tuple[str, int, bytes]]") -> "tuple[str, dict[str, Any], str, int] | None":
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
