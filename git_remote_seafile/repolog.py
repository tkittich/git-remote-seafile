"""The log of repository format 2: one write-once file per change.

A repository's whole state (branches, tags, HEAD, the list of packs) is the newest entry of
``<repo>/log/<seq // 1000>/<seq, ten digits>``.  An entry is never overwritten and never deleted, so a
writer wins by being first to a number.  The server's reply cannot say who was (measured: with two
writers both are usually told they have the name, and the loser's file is stored beside it as
``<name> (1)``), so a writer reads the plain name back and has won only if the bytes are its own.

The one thing asked of the server: every successful read of a plain name returns the same bytes, now
and later.

Nothing here deletes, overwrites or sends a request twice.  One entry is renamed: the writer's own, when the library was put back to an earlier state just before it landed and it follows
nothing (``_set_aside_own``); left there it would end the log for every reader (W511).
"""

from __future__ import annotations

import hashlib
import inspect
import json
import os
import socket
import re
import sys
import time
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Iterable

from . import __version__, later, numbering
from .client import SeafileAPIError, SeafileClient, status_of
from .git_util import HEX_SHA_RE
from .listing import Absent, entries_of, file_sizes, probe_file, Unknown
from .packs import is_valid_pack_name
from .refs import is_valid_ref_name
from .report import shown

FORMAT = 2
#: What this version can read and write.  An entry says the oldest reader (``read``) and writer (``write``) it allows; a later version that adds a
#: field raises ``write`` (older versions then still read the repository but refuse to write it, which would drop the field) and raises ``read``
#: only when an older reader would misread the repository.  A version that raises neither may add no field.
READ_SUPPORTED = 1
WRITE_SUPPORTED = 1
#: Entries to a folder.  Part of the format: a reader finds an entry from its number.
SHARD_SIZE = 1000
#: A head is a few tens of kilobytes; this only bounds what a planted file can make a reader hold.
MAX_ENTRY_BYTES = 64 * 1024 * 1024
#: Inspect a short unreadable prefix for recovery. It is never proof of an empty repository.
VOID_ONLY_MAX = 3
#: How often :func:`commit` starts again after another writer took the number.
COMMIT_TRIES = 50

ENTRY_NAME = re.compile(r"[0-9]{10}")
#: An entry out of the log: renamed by its own writer, or by a person whom a message told to.
STRAY = re.compile(r"([0-9]{10})\.stray(?:-[0-9a-f]{8})?")
#: A file or folder name a writer made, as one path component: nothing that moves up, down or out of its folder.
_COMPONENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._ ()-]{0,199}")
#: The name of a list file as every writer makes it, ``<kind>-<start>-<8 hex>``: a server-numbered copy (``index-3-0123abcd (1)``) is never one
_LIST_NAME = re.compile(r"[a-z]+-[0-9]+-[0-9a-f]{8}")
SHARD_NAME = re.compile(r"0|[1-9][0-9]*")
_HEX64 = re.compile(r"[0-9a-f]{64}")


#: What a person does about an entry or a folder of the log that was deleted by hand (the web interface, a sync client): the next step the message owes (round 12, P1-9).
_RESTORE = ": restore it from the library's trash (the log is write-once; nothing in it may be deleted), then run the command again"


class LogError(RuntimeError):
    """The log cannot be used as it is.  Nothing is guessed from it."""


class PartlyDone(LogError):
    """What was asked for was done, but not all that goes with it: the message says both, and the command fails."""


class LogDamaged(LogError):
    """An entry is missing, or one does not follow the entry before it."""


class FloorPassed(LogError):
    """An entry would name a file whose upload started below the floor: a sweep may already have deleted it (design 3.6.6)."""


class LogRolledBack(LogError):
    """The log no longer holds a state this clone has seen."""


class NewerFormat(LogError):
    """Written by a newer version, which knows something this one does not."""


class OutcomeUnknown(LogError):
    """The entry was sent and could not be read back: it may be there, or arrive later."""


class _Void(Exception):
    """A file that is whole under its name and is not an entry: a write that was damaged on the way."""


@dataclass(frozen=True)
class Pack:
    name: str
    size: int
    sha256: str
    #: The record's reserved extension (``x``), as canonical JSON text, ``""`` when it has none.  Not acted on; carried forward when the record is, so a later patch release's information survives a
    #: rewrite by this one (see ``EXTENSION``).
    x: str = ""


@dataclass(frozen=True)
class Listed:
    """A list file the head names (a large-file index): its name, used once, and the SHA-256 of its bytes."""

    name: str
    sha256: str
    x: str = ""          # as for ``Pack.x``


#: What a retired list holds: files whose contents are also in a live file (kept a day), data that went out of use (kept a month),
#: or a list found bad (never forgotten).  DESIGN_0.12_REDESIGN.md 3.6 to 3.8.
RETIRED_KINDS = ("replaced", "removed", "damaged", "deleting")


@dataclass(frozen=True)
class Retired:
    """A retired list: the file, its hash, its kind, and the entry that added it (its age is that entry's server time)."""

    name: str
    sha256: str
    kind: str
    since: int
    #: The writer's clock when the entry that added this record was written; ``0`` when not recorded (a record from an earlier 0.12 build).  Read and carried forward, never acted on in 0.12: it
    #: is there so that a later version that prunes the log can age a list without the entry (FORMAT_2_BYTES.md, 4), which then needs no new key and no ``write`` bump.
    at: int = 0
    x: str = ""          # as for ``Pack.x``


@dataclass(frozen=True)
class State:
    """What a repository holds: everything an entry says, apart from its place in the log."""

    refs: dict[str, str] = field(default_factory=dict)
    head: str = "refs/heads/main"
    object_format: str = "sha1"
    packs: tuple[Pack, ...] = ()
    indexes: tuple[Listed, ...] = ()
    retired: tuple[Retired, ...] = ()
    #: Uploads that started below this log number may no longer be named (3.6.6).  Never goes down.
    floor: int = 0
    #: Large-file hashes known to be gone, recorded so that a push can go on (3.4); cleared when uploaded again.
    lost: tuple[str, ...] = ()
    #: Refs whose objects are missing; they stay recorded until repaired, replaced or deleted (3.7).
    broken: tuple[str, ...] = ()
    #: The list file holding the ref values the last large-file cleanup saw, for the consent check of a deleted branch (3.6.4).  Kept out of the entry, which every push writes whole.
    seen: "Listed | None" = None
    #: Old-layout files and folders already taken in by ``upgrade`` (3.5).
    taken_in: tuple[str, ...] = ()
    #: The lowest log number a reader needs: a later version that prunes old log folders sets it (a multiple of ``SHARD_SIZE``); folders below it may be gone.  0.12 never sets it and
    #: reads it, so a 0.12 binary can still read such a repository (the freeze of format 2 is the only cheap moment to allow this).
    log_base: int = 0
    #: The write version this entry demands of a writer (see ``WRITE_SUPPORTED``); a decoded entry says it, a new one never raises it.
    write: int = 1
    #: The writer's own wall clock, whole seconds, when the entry was made (0: an entry without one).  A decoded entry says it; ``encode`` always writes the clock now.
    #: A month or 90 days is over only when the server's times AND this clock say so: one clock that is wrong can only delay a delete (A9 of the second review round).
    at: int = field(default=0, compare=False)
    #: Which version on which machine wrote the entry, for a person: nothing is decided from it.  ``encode`` always writes the writer's own.
    by: str = field(default="", compare=False)
    #: The entry's reserved extension (``x``) as canonical JSON text, ``""`` when it has none: carried into the next entry, never acted on.
    x: str = ""


@dataclass(frozen=True)
class Head:
    """The newest entry that can be read, and the highest number in use (higher if that one is void).  ``seq`` is -1 and the state empty when every entry so far was damaged."""

    seq: int
    digest: str
    state: State
    top: int


def log_dir(repo_path: str) -> str:
    return f"{repo_path.rstrip('/')}/log"


def entry_path(repo_path: str, seq: int) -> str:
    return f"{log_dir(repo_path)}/{seq // SHARD_SIZE}/{seq:010d}"


# -- one entry as bytes ----------------------------------------------------------------------------


def writer_name() -> str:
    """``0.12.0 on laptop``: what an entry says about its writer."""
    return f"{__version__} on {socket.gethostname()}"[:200]


def canonical_json(value: Any) -> str:
    """The one spelling of a JSON value in the formats: sorted keys, no spaces, ASCII only.  What every writer produces and every reader of this version insists on."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def parse_canonical(data: bytes) -> Any:
    """*data* as JSON, only if it is exactly the canonical spelling of what it says: a duplicate key (the last would win), ``0.0`` for ``0``, a space, a raw UTF-8 letter or another encoding of
    the text is somebody's hand and not a writer's, and a second reader that is strict would read a different repository (second-reader review, 2026-12-15).  ``ValueError`` otherwise."""
    def unique(pairs: "list[tuple[str, Any]]") -> "dict[str, Any]":
        keys = [k for k, _v in pairs]
        if len(set(keys)) != len(keys):
            raise ValueError("a key twice")
        return dict(pairs)

    def no_number(text: str) -> "Any":
        raise ValueError(f"a number that is not a whole number ({text})")          # none of the formats holds a fraction, and ``0.0 == 0`` made one a second spelling of the other

    text = data.decode("ascii")
    value = json.loads(text, object_pairs_hook=unique, parse_float=no_number, parse_constant=no_number)
    if canonical_json(value) != text:
        raise ValueError("not in the canonical spelling")
    return value


def _extension(text: str) -> "dict[str, Any]":
    return {EXTENSION: json.loads(text)} if text else {}


def _kept(holder: "dict[str, Any]") -> str:
    """The reserved extension of an object read from an entry, as the canonical text it is carried forward in."""
    return canonical_json(holder[EXTENSION]) if EXTENSION in holder else ""


def encode(seq: int, parent: str, state: State, nonce: str) -> bytes:
    """One line of JSON with sorted keys, then the SHA-256 of that line.  The second line is the entry's id."""
    now = int(time.time())
    if now < 0:          # and never 0 in its place: that says "no clock", and an age is then judged by the server's times alone
        raise LogError("this machine's clock is set before 1970, and every change is stamped with it: set the clock right, then run the command again. Nothing was written")
    body = json.dumps(
        {
            "format": FORMAT, "read": READ_SUPPORTED, "write": WRITE_SUPPORTED, "at": now, "seq": seq, "parent": parent, "nonce": nonce,
            "refs": state.refs, "head": state.head, "object_format": state.object_format,
            "packs": [{"name": p.name, "size": p.size, "sha256": p.sha256, **_extension(p.x)} for p in state.packs],
            "indexes": [{"name": i.name, "sha256": i.sha256, **_extension(i.x)} for i in state.indexes],
            "retired": [{"name": r.name, "sha256": r.sha256, "kind": r.kind, "since": r.since, **({"at": now if r.since == seq else r.at} if r.at or r.since == seq else {}), **_extension(r.x)} for r in state.retired],          # a record this entry adds is stamped with this entry's time
            "floor": state.floor, "lost": list(state.lost), "broken": list(state.broken),
            "seen": {} if state.seen is None else {"name": state.seen.name, "sha256": state.seen.sha256, **_extension(state.seen.x)}, "taken_in": list(state.taken_in),
            **({"log_base": state.log_base} if state.log_base else {}), "by": writer_name(), **_extension(state.x),
        },
        sort_keys=True, separators=(",", ":"), ensure_ascii=True,
    ).encode("ascii")
    return body + b"\n" + hashlib.sha256(body).hexdigest().encode("ascii") + b"\n"


#: The keys a record must have, and the ones it may have.  ``x`` is reserved in every object of the format (an entry, a record, a list file): an object of keys that **no reader acts on** and that every writer **carries forward** with the record or entry it belongs to (a record made new, a pack merged, starts without one), so a later
#: patch release can add information without raising ``write`` (which would lock this version out of writing).  A key a reader must act on is never put in ``x``: that is a new key, and raises ``write``.
EXTENSION = "x"
_PACK_KEYS = {"name", "size", "sha256"}
_LISTED_KEYS = {"name", "sha256"}
_RETIRED_KEYS = {"name", "sha256", "kind", "since"}
_OPTIONAL_KEYS = {"x"}
_RETIRED_OPTIONAL = {"x", "at"}
_FIELDS = {"format", "read", "write", "at", "seq", "parent", "nonce", "refs", "head", "object_format", "packs",
           "indexes", "retired", "floor", "lost", "broken", "seen", "taken_in", "log_base", "by", "x"}


class TooLarge(ValueError):
    """A gzip stream that inflates past the limit."""


def inflate(data: bytes, limit: int) -> bytes:
    """The bytes of a gzip file, never more than *limit* (a bomb is not read); ``ValueError`` for anything that is not one whole gzip member."""
    import zlib
    try:
        inflater = zlib.decompressobj(31)
        out = inflater.decompress(data, limit + 1)
        if len(out) > limit:
            raise TooLarge(f"larger than {limit} bytes once inflated")
        if not inflater.eof or inflater.unused_data:
            raise ValueError("not one whole gzip member")
    except zlib.error as exc:
        raise ValueError(str(exc)) from None
    return out


def _refuse_unknown_keys(seq: int, body: "dict[str, Any]") -> None:
    """A key inside a record is as much a newer shape as one at the top: this version would drop it on its next write (round 8, R5-2c; round 9, F6 for ``seen``)."""
    for items, keys, optional in ((body["packs"], _PACK_KEYS, _OPTIONAL_KEYS), (body["indexes"], _LISTED_KEYS, _OPTIONAL_KEYS), (body["retired"], _RETIRED_KEYS, _RETIRED_OPTIONAL)):
        if any(not keys <= set(item) <= keys | optional for item in items):          # a key inside a record is as much a newer shape as one at the top: this version would drop it on its next write (round 8, R5-2c)
            raise NewerFormat(f"log entry {seq} has a record with fields this version does not know: upgrade git-remote-seafile to use this repository")
    seen = body.get("seen")
    if isinstance(seen, dict) and seen and not {"name", "sha256"} <= set(seen) <= {"name", "sha256"} | _OPTIONAL_KEYS:          # the same rule as for a record (round 9, Opus F6)
        raise NewerFormat(f"log entry {seq} names what the last cleanup saw with fields this version does not know: upgrade git-remote-seafile to use this repository")


def _check_extensions(seq: int, body: "dict[str, Any]", newer: bool) -> None:
    """``x`` is an object wherever it is: in the entry, its packs and indexes; and in the retired records and the seen record, which only writers act on, unless a newer writer made them."""
    holders = [body, *body["packs"], *body["indexes"]]
    if not newer:
        holders += [*body["retired"], *([body["seen"]] if isinstance(body.get("seen"), dict) else [])]
    for holder in holders:
        if isinstance(holder, dict) and EXTENSION in holder and not isinstance(holder[EXTENSION], dict):
            raise LogDamaged(f"log entry {seq} has an extension (x) that is not an object")


def _is_gzip(data: bytes, seq: int) -> bool:
    """``NewerFormat`` for an entry compressed another way: its checksum is inside, so called void it ended in the advice to restore a backup."""
    if other := later.compression(data):
        raise NewerFormat(f"log entry {seq} is compressed with {other}: upgrade git-remote-seafile to use this repository")
    return data[:2] == b"\x1f\x8b"


def _decode(data: bytes, seq: int) -> tuple[str, str, State]:
    """``(id, parent id, state)`` of the bytes stored as entry *seq*.  A later version may store an entry gzip-compressed (a reader of this version inflates it, within ``MAX_ENTRY_BYTES``)."""
    compressed = _is_gzip(data, seq)
    if compressed:
        try:
            data = inflate(data, MAX_ENTRY_BYTES)
        except TooLarge as exc:          # a whole prefix of a gzip entry beyond what this version reads is somebody's newer entry, never a damaged one to pass over
            raise NewerFormat(f"log entry {seq} is {exc}: upgrade git-remote-seafile to use this repository") from exc
        except ValueError:
            raise _Void() from None
    if data.endswith(b"\n\r"):          # the server's upload parser can store one CR too many, and an entry cannot be written again: its own checksum says it is whole (W368)
        data = data[:-1]
    lines = data.split(b"\n")
    if len(lines) != 3 or lines[2] or hashlib.sha256(lines[0]).hexdigest().encode("ascii") != lines[1]:
        raise _Void()
    digest = lines[1].decode("ascii")
    newer = False          # the entry asks writers for more than this version: what it cannot make out is then a newer shape, never damage
    # The checksum holds, so these are the bytes somebody meant to write: anything wrong from here on
    # is an error, never a reason to fall back to an older entry.
    try:
        body = json.loads(lines[0])
        found = body["format"]
        if found != FORMAT:          # first: another format may be spelled any way, and is a newer repository, never a damaged one (round 8, R5-2a)
            raise NewerFormat(f"log entry {seq} is in format {found!r}: upgrade git-remote-seafile to use this repository")
        wrote = body.get("write", 1)
        if isinstance(wrote, int) and not isinstance(wrote, bool) and wrote <= WRITE_SUPPORTED:
            parse_canonical(lines[0])          # an entry this version could have written is written as this version writes it, compressed or not: a reader can be loosened later, never tightened (round 8, Opus F3)
            _refuse_unknown_keys(seq, body)
        if body["seq"] != seq:
            raise LogDamaged(f"log entry {seq} says it is entry {body['seq']!r}")
        at = body.get("at", 0)
        if not isinstance(at, int) or isinstance(at, bool) or at < 0:
            raise LogDamaged(f"log entry {seq} has a time this tool cannot understand ({at!r})")
        read, write = body.get("read", 1), body.get("write", 1)
        if not isinstance(read, int) or not isinstance(write, int) or isinstance(read, bool) or isinstance(write, bool) or read < 1 or write < read:
            raise LogDamaged(f"log entry {seq} has a read or write version this tool cannot understand ({read!r}, {write!r})")
        if read > READ_SUPPORTED:
            raise NewerFormat(f"log entry {seq} needs a newer git-remote-seafile to be read (it asks for version {read}): upgrade it to use this repository")
        newer = write > WRITE_SUPPORTED          # known before anything else is read: a newer writer's shape of a field only writers act on is not damage, and a reader shipped now cannot be patched (round 10, R10-5)
        _check_extensions(seq, body, newer)
        if not newer:
            _check_types(seq, body)
        for item in body["retired"] if write <= WRITE_SUPPORTED else ():          # a newer writer's form of the time is not damage: only writers act on it (round 9, Opus F5)
            if "at" in item and (not isinstance(item["at"], int) or isinstance(item["at"], bool) or item["at"] < 0):
                raise LogDamaged(f"log entry {seq} has a retired record with a time this tool cannot understand ({item['at']!r})")
        extra = set(body) - _FIELDS
        if extra and write <= WRITE_SUPPORTED:
            # A field this version does not know, in an entry that says an older writer may write it: not something any writer produces.
            raise NewerFormat(f"log entry {seq} has fields this version does not know ({shown(', '.join(sorted(extra)))}): "
                              "upgrade git-remote-seafile to use this repository")

        def of_writers(build: Callable[[], Any], default: Any) -> Any:          # a field only writers act on: a newer one's shape of it is left empty, and this version refuses to write
            try:
                return build()
            except (ValueError, KeyError, TypeError, AttributeError):
                if newer:
                    return default
                raise

        state = State(
            refs=dict(body["refs"]), head=body["head"], object_format=body["object_format"],
            packs=tuple(Pack(p["name"], p["size"], p["sha256"], _kept(p)) for p in body["packs"]),
            indexes=tuple(Listed(i["name"], i["sha256"], _kept(i)) for i in body["indexes"]),
            retired=of_writers(lambda: tuple(Retired(r["name"], r["sha256"], r["kind"], r["since"], r.get("at", 0), _kept(r)) for r in body["retired"]), ()),
            floor=of_writers(lambda: body["floor"], 0), lost=of_writers(lambda: tuple(body["lost"]), ()), broken=of_writers(lambda: tuple(body["broken"]), ()),
            seen=of_writers(lambda: _seen_list(body["seen"], newer=newer), None), taken_in=of_writers(lambda: tuple(body["taken_in"]), ()), log_base=body.get("log_base", 0), write=write, at=at,
            by=body["by"][:200] if isinstance(body.get("by"), str) else "", x=_kept(body),
        )
        parent = body["parent"]
        try:
            _check(parent, state, newer=write > WRITE_SUPPORTED)
        except ValueError as exc:
            if write > WRITE_SUPPORTED:      # a value the writer that made this entry knows and this version does not: a newer repository, not a damaged one
                raise NewerFormat(f"log entry {seq} holds a value this version does not know ({exc}) and asks writers for version {write}: upgrade git-remote-seafile to use this repository") from exc
            raise
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError) as exc:
        if newer:
            raise NewerFormat(f"log entry {seq} holds a shape this version does not know ({type(exc).__name__}: {exc}): upgrade git-remote-seafile to use this repository") from exc
        raise LogDamaged(f"log entry {seq} cannot be understood ({type(exc).__name__}: {exc})") from exc
    return digest, parent, state


def _seen_list(value: Any, *, newer: bool) -> "Listed | None":
    if value == {}:
        return None
    if isinstance(value, dict) and {"name", "sha256"} <= set(value) <= {"name", "sha256"} | _OPTIONAL_KEYS:
        return Listed(value["name"], value["sha256"], _kept(value))
    if newer:
        return None                         # a later writer's form of it: only writers use it, and this one refuses before it acts
    raise ValueError("bad seen list")


def _check(parent: str, state: State, *, newer: bool = False) -> None:
    """Raise ``ValueError`` for a value no writer of this format produces.  For an entry a later writer made (*newer*) only what a reader needs is judged; the rest is carried."""
    if parent != "" and not _HEX64.fullmatch(parent):
        raise ValueError("bad parent id")
    if state.object_format not in ("sha1", "sha256"):
        raise ValueError("bad object format")
    if not is_valid_ref_name(state.head):
        raise ValueError("bad HEAD")
    for name, sha in state.refs.items():
        if not is_valid_ref_name(name) or not HEX_SHA_RE.fullmatch(sha):
            raise ValueError(f"bad ref {name!r}")
    for pack in state.packs:
        if not is_valid_pack_name(pack.name) or not _HEX64.fullmatch(pack.sha256):
            raise ValueError(f"bad pack {pack.name!r}")
        if not isinstance(pack.size, int) or isinstance(pack.size, bool) or pack.size < 0:
            raise ValueError(f"bad size of pack {pack.name!r}")
    if not _is_count(state.log_base) or state.log_base % SHARD_SIZE:
        raise ValueError("bad log base")
    if newer:
        return                              # retired kinds, list names, floor, lost, broken, seen and taken-in are for writers, and a writer of this version refuses before it acts (writer_head)
    files: tuple[Listed | Retired, ...] = (*state.indexes, *state.retired, *((state.seen,) if state.seen else ()))
    for listed in files:
        if not _LIST_NAME.fullmatch(listed.name) or not _HEX64.fullmatch(listed.sha256):
            raise ValueError(f"bad list file {listed.name!r}")
    for retired in state.retired:
        if retired.kind not in RETIRED_KINDS:
            raise ValueError(f"the retired list {retired.name!r} is of a kind this version does not know, {str(retired.kind)[:40]!r}: a newer git-remote-seafile may have written it, so upgrade and look again")
        if not _is_count(retired.since):
            raise ValueError(f"bad retired list {retired.name!r}")
    if not _is_count(state.floor):
        raise ValueError("bad floor")
    if not all(isinstance(h, str) and _HEX64.fullmatch(h) for h in state.lost):
        raise ValueError("bad lost hash")
    for name in state.broken:
        if not isinstance(name, str) or not is_valid_ref_name(name):
            raise ValueError(f"bad broken ref {name!r}")
    for name in state.taken_in:
        if not isinstance(name, str) or not _COMPONENT.fullmatch(name):
            raise ValueError(f"bad taken-in name {name!r}")


def _check_types(seq: int, body: "dict[str, Any]") -> None:
    """The type of every field of an entry this version could have written, as ``FORMAT_2_BYTES.md`` spells it: a reader is never tightened after it ships, so it is strict now (round 12, P1-8; class Q).
    ``True`` is not entry 1, a list of pairs is not ``refs``, a string is not a list of names."""
    if type(body["seq"]) is not int:
        raise ValueError(f"a number that is not a whole number ({body['seq']!r})")
    if not isinstance(body["refs"], dict) or not all(isinstance(v, str) for v in body["refs"].values()):
        raise ValueError("refs that are not a name-to-id table")
    for key in ("nonce", "head", "object_format", "parent"):
        if key in body and not isinstance(body[key], str):
            raise ValueError(f"a {key} that is not text")
    # "by" is only a note for people: its shape never decides anything and is read leniently (a record of another shape is ignored, not damage)
    for key in ("packs", "indexes", "retired", "lost", "broken", "taken_in"):
        if key in body and not isinstance(body[key], list):
            raise ValueError(f"{key} that is not a list")


def _is_count(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


# -- reading ---------------------------------------------------------------------------------------


class _Reader:
    """The listings and entries of one look at a log, each fetched once."""

    def __init__(self, client: SeafileClient, repo_id: str, repo_path: str) -> None:
        self.client, self.repo_id, self.repo_path = client, repo_id, repo_path
        self._shards: dict[int, dict[int, int]] = {}

    def shard_numbers(self) -> list[int]:
        found = entries_of(self.client, self.repo_id, log_dir(self.repo_path))
        return sorted(int(e["name"]) for e in found if e.get("type") == "dir" and SHARD_NAME.fullmatch(e["name"]))

    def sizes(self, shard: int) -> dict[int, int]:
        """``{number: listed size}`` of the entries in one folder.  Numbered copies are losers' files."""
        if shard not in self._shards:
            folder = f"{log_dir(self.repo_path)}/{shard}"
            found = entries_of(self.client, self.repo_id, folder)          # a folder of entries that could not be read is not one a writer has just made: the head before it was given as the current one
            self._shards[shard] = {
                int(e["name"]): e.get("size", -1)
                for e in found
                if e.get("type") != "dir" and ENTRY_NAME.fullmatch(e["name"]) and int(e["name"]) // SHARD_SIZE == shard
            }
        return self._shards[shard]

    def entry(self, seq: int) -> tuple[str, str, State]:
        """Read entry *seq*.  ``_Void`` only for a file read whole, at its listed size, that is not an entry."""
        size = self.sizes(seq // SHARD_SIZE).get(seq)
        if size is None:
            raise LogDamaged(f"log entry {seq} is missing from {self.repo_path}{_RESTORE}")
        data = self._download(seq, size)
        try:
            return _decode(data, seq)
        except _Void:
            # One download that came back damaged must not decide it: a writer that passed a good entry over would drop its change, and every later reader would stop.
            again = self._download(seq, size)
            if again == data:
                raise
            try:
                return _decode(again, seq)
            except _Void:
                raise SeafileAPIError(f"two downloads of log entry {seq} differ and neither is a whole entry: run the command again") from None

    def _download(self, seq: int, size: int) -> bytes:
        data = self.client.get_file_bytes(self.repo_id, entry_path(self.repo_path, seq), max_bytes=MAX_ENTRY_BYTES)
        if data is None or len(data) != size:
            got = "nothing" if data is None else f"{len(data)} bytes"
            raise SeafileAPIError(f"log entry {seq} is listed at {size} bytes and the download gave {got} (a library put back to an earlier state at this moment does that too): run the command again")
        return data

    def newest_at_or_below(self, seq: int, lowest: int = 0) -> "tuple[int, str, str, State] | None":
        """The newest entry that is not void, looking down from *seq*, not below *lowest* (folders under a pruned log's base are gone)."""
        while seq >= lowest:
            try:
                return (seq, *self.entry(seq))
            except _Void:
                seq -= 1
        return None


def _way_out(reader: _Reader, top: int, *, follows_another: bool = False) -> str:
    """What a person can do when the newest entry stands alone above a gap (or follows an entry that is not the one before it): a library put back while a command ran leaves that, and then there
    is nothing in the trash to restore.  Said only for one entry: with more above the gap, somebody took an entry out of a good log."""
    if top < 1:
        return ""
    if not follows_another:
        shard = (top - 1) // SHARD_SIZE
        if shard in reader.shard_numbers() and top - 1 in reader.sizes(shard):
            return ""
    path = entry_path(reader.repo_path, top)
    return (f". If the library was put back to an earlier state and there is nothing to restore, entry {top} was written by a command that was still running then: in the library's web interface "
            f"rename {path} to {path.rpartition('/')[2]}.stray (nothing is deleted; that one change is undone, and a clone that saw it asks you to accept the rollback), then run the command again")


def read_head(client: SeafileClient, repo_id: str, repo_path: str) -> "Head | None":
    """The repository's state now.  ``None`` when there is no entry at all (not a format-2 repository).

    Fails closed: a missing number, an entry that does not follow the one before it, or a read that
    does not give what the listing promised stops here, because each of them could otherwise hand
    back an older state as the current one.
    """
    reader = _Reader(client, repo_id, repo_path)
    shards = reader.shard_numbers()
    while shards and not reader.sizes(shards[-1]):
        shards.pop()                        # a writer made the folder and has not written into it yet
    if not shards:
        return None
    newest = shards[-1]
    if shards != list(range(shards[0], newest + 1)):
        gone = min(set(range(shards[0], newest + 1)) - set(shards))
        raise LogDamaged(f"log folder {gone} is missing from {repo_path}{_RESTORE}{_way_out(reader, max(reader.sizes(newest)))}")
    top = max(reader.sizes(newest))
    missing = set(range(newest * SHARD_SIZE, top + 1)) - set(reader.sizes(newest))
    if missing:
        raise LogDamaged(f"log entry {min(missing)} is missing from {repo_path}{_RESTORE}{_way_out(reader, top)}")
    found = reader.newest_at_or_below(top, shards[0] * SHARD_SIZE)
    if found is None:
        if top < VOID_ONLY_MAX:
            # An interrupted first write and damage after publication can look identical.
            return Head(seq=-1, digest="", state=State(), top=top)
        raise LogDamaged(f"no log entry of {repo_path} can be read, and {top + 1} are there")
    seq, digest, parent, state = found
    if shards[0] > state.log_base // SHARD_SIZE:          # folders below the base may be gone (a later version prunes them); none above it may be
        raise LogDamaged(f"log folder {state.log_base // SHARD_SIZE if state.log_base else 0} is missing from {repo_path}{_RESTORE}{_way_out(reader, top)}")
    if state.log_base and seq - 1 < state.log_base:          # the entry before the base was pruned with its folder: what it followed cannot be checked, and the base says so
        return Head(seq=seq, digest=digest, state=state, top=top)
    try:
        below = reader.newest_at_or_below(seq - 1, max(state.log_base, shards[0] * SHARD_SIZE))
    except LogDamaged as exc:
        raise LogDamaged(f"{exc}{_way_out(reader, top)}") from None
    if below is None and state.log_base:          # everything between the base and this entry is void: what it followed was pruned
        return Head(seq=seq, digest=digest, state=state, top=top)
    expected = below[1] if below else ""
    if parent != expected:
        if seq > 0 and (below is None or below[0] != seq - 1):          # it was built on an entry that could be read then: that one is what is wrong, and this one is the true head
            first = 0 if below is None else below[0] + 1
            which = f"log entry {seq - 1} is" if first == seq - 1 else f"one of the log entries {first} to {seq - 1} is"
            raise LogDamaged(f"{which} damaged: entry {seq} was built on it and it cannot be read now. Take the earlier version of that file in {log_dir(repo_path)} back from its history in the "
                             "library's web interface, then run the command again")
        raise LogDamaged(f"log entry {seq} does not follow the entry before it" + (_way_out(reader, top, follows_another=True) if seq == top else ""))
    return Head(seq=seq, digest=digest, state=state, top=top)


def has_entries(client: SeafileClient, repo_id: str, repo_path: str) -> bool:
    """Whether the log holds any entry, whole or damaged: then nobody may be told to undo an upgrade (a finished one looks half done to a command that failed after it).  A listing that fails raises."""
    reader = _Reader(client, repo_id, repo_path)
    return any(reader.sizes(shard) for shard in reader.shard_numbers())


def recent_writers(client: SeafileClient, repo_id: str, repo_path: str, entries: int = 20) -> "list[str]":
    """Who wrote the newest *entries* of the log, newest first, each once."""
    head = read_head(client, repo_id, repo_path)
    found: list[str] = []
    if head is None or head.seq < 0:
        return found
    reader = _Reader(client, repo_id, repo_path)
    for seq in range(head.seq, max(head.state.log_base, head.seq - entries + 1) - 1, -1):
        try:
            by = reader.entry(seq)[2].by
        except _Void:
            continue
        if by and by not in found:
            found.append(by)
    return found


LOG_IS_GONE = ("{path} has no log, and {sign}: a log was here and is gone (the log/ folder deleted or moved in the library's web interface?). "
               "This is not an empty repository, and nothing will be written over it: restore the log/ folder from the library's trash, then run the command again. "
               "If the library was put back to before the first push and there is no log to restore, a push that was running left those files: move its folders objects and lists2 to another "
               "folder in the web interface, then push again from a clone that has the history")

#: the words for an upgrade that stopped before it wrote the log; the failure sweep tells this state from any other failed clone by them
UNFINISHED_UPGRADE = "holds an upgrade to the 0.12 format that started and did not finish"
#: round 12, P5-3: a stopped upgrade and a deleted log look the same from a reader, so both are said (and ``upgrade`` refuses the second)
UNFINISHED_UPGRADE_OR_LOG_GONE = ("{path} " + UNFINISHED_UPGRADE + ", or its log/ folder was deleted after it finished (a folder the upgrade set aside is beside it, and no log). "
                                  "Nothing will be written over it. Run 'git-remote-seafile upgrade <url>' to finish an upgrade that stopped (nothing is lost; it refuses when files of a later writer show that the log existed); "
                                  "otherwise restore the log/ folder from the library's trash, then run the command again")

_STARTED_AT = re.compile(r"-(\d+)-[0-9a-f]{8}(?:\.pack|\.idx)?$")


def signs_of_a_log(client: SeafileClient, repo_id: str, repo_path: str) -> "tuple[str | None, bool]":
    """``(later, aside)`` for a repository with no ``log/`` folder (round 12, P1-3 and P5-1; class D: "no log" read as "a new repository"; class AD).  One answer for every command that
    judges "no log": the helper's ``read_log``, ``upgrade2.describe`` (``upgrade``, ``upgrade --all``, ``gc``, ``repair``, ``set-head``) and ``doctor``.

    ``later``: the proof that a log was here: a pack or list name with a start number above 0 (a writer takes its start from the log's top, so entry 0 existed when it uploaded).  Orphan
    packs, list files and the fence marker all appear before entry 0 is written, so they prove nothing, and the retry of a first push that stopped must go on.
    ``aside``: a folder an upgrade set aside (``refs.pre2-*``) is beside it: a stopped upgrade has no log yet, and an upgraded repository whose log was deleted has none now, and the two
    cannot be told apart by this alone."""
    base = repo_path.rstrip("/")
    names = [str(e.get("name")) for e in entries_of(client, repo_id, base)]
    aside = any(n.startswith("refs.pre2-") for n in names)
    for folder, what in (("objects/pack2", "packfiles"), ("lists2", "list files")):
        if folder.split("/")[0] in names or folder == "objects/pack2":
            for e in entries_of(client, repo_id, f"{base}/{folder}"):
                match = _STARTED_AT.search(str(e.get("name")))
                if match and int(match.group(1)) > 0:
                    return f"{what} are there that a later writer made (entry {match.group(1)} or later existed)", aside
    return None, aside


def still_there(state: "State | None") -> State:
    """The state a change builds on, for a writer that has read a log before: ``commit`` gives ``None`` when there is none now, which is a reason to stop and say so."""
    if state is None:
        raise LogRolledBack("the repository's log was there a moment ago and is not there now (the library was put back to an earlier state, or the folder was moved, while this ran): "
                            "nothing was written; run the command again, which says what it finds")
    return state


def head_or_signs(client: SeafileClient, repo_id: str, repo_path: str) -> "tuple[Head | None, str | None, bool]":
    """``(head, later, aside)``: ``read_head``, and without a log what ``signs_of_a_log`` finds.  Whoever says what "no log" means asks this.

    The log is looked for again once a sign was found: another machine may have made the repository, or finished its upgrade, between the two looks, and "a log was here and is gone" was said
    of a repository that had just been made.  One more look settles it: entry 0 is there before any file that proves a log (``later``), and an upgrade that set a folder aside and has still no
    entry is one that is going on or that stopped, which is what is said of it."""
    head = read_head(client, repo_id, repo_path)
    if head is not None:
        return head, None, False
    later, aside = signs_of_a_log(client, repo_id, repo_path)
    if (later or aside) and (head := read_head(client, repo_id, repo_path)) is not None:
        return head, None, False
    return None, later, aside


def names_in(state: State) -> "set[str]":
    """Every file an entry names, by the last part of its path (packs, indexes, retired lists, the record of the last large-file cleanup)."""
    lists = [*state.indexes, *([state.seen] if state.seen else [])]
    return {p.name for p in state.packs} | {r.name for r in state.retired} | {i.name for i in lists}


SETTLE_TRIES = 4
#: the advice of a read that failed; cut off where the failure is quoted in something that succeeded
AGAIN = ": run the command again"


def settled(client: SeafileClient, repo_id: str, repo_path: str, head: Head, judge: "Callable[[State], set[str]]") -> "tuple[Head, set[str]]":
    """``(the head that was judged, what is wrong with it)``, where *judge* returns those of a state's files (``names_in``) it finds missing or damaged.

    **The one step between "it is not there" and "it is damaged".**  A cleanup on another machine first writes the entry that no longer names a file and then deletes the file, and a name is
    used once.  So a file that a head read *after* the judgment still names is really wrong; if that head no longer names it, it was somebody's normal work, and the newer state is judged."""
    for _try in range(SETTLE_TRIES):
        wrong = judge(head.state)
        if not wrong:
            return head, wrong
        later = read_head(client, repo_id, repo_path)
        require_resolved(later)
        check_not_rolled_back(client, repo_id, repo_path, later, (head.seq, head.digest))
        assert later is not None          # the check above refuses it
        if wrong <= names_in(later.state):
            return head, wrong
        head = later
    raise LogError(f"other machines changed the repository {SETTLE_TRIES} times while its files were looked at: run the command again")


def void_with_material(client: SeafileClient, repo_id: str, repo_path: str) -> "str | None":
    """For a head with no readable entry (``seq`` -1): the old layout an ``upgrade`` moved aside, else ``None``.  A reader must then say so and never show an empty repository (round 3, F4);
    A moved folder may supply recovery evidence. Its presence or absence never authorizes a write past a damaged tail."""
    base = repo_path.rstrip("/")
    found = entries_of(client, repo_id, base)
    aside = sorted(str(e.get("name")) for e in found if str(e.get("name")).startswith("refs.pre2-"))
    return aside[0] if aside else None


def ambiguous_tail(head: Head) -> str:
    """A readable prefix can help recovery, but cannot attest to the missing final state."""
    if head.seq == head.top and head.seq >= 0:
        return ""
    prefix = f"the last readable entry is {head.seq}" if head.seq >= 0 else "no entry is readable"
    name = entry_path("", head.top).lstrip("/")
    return (f"unreadable final log entry {head.top} ({prefix}). Stop writers, and open the history of the file {name} in the library's web interface. If it lists an earlier version, the entry was "
            "damaged after it was written: restore that version and run the command again. If it lists none, the upload may have stopped part way: restore a verified library backup, or recover "
            "into a new repository from a complete independent copy (RUNBOOK section 2, 'The newest log entry cannot be read'). Do not delete log entries")


def require_resolved(head: Head | None) -> None:
    if head is not None and (problem := ambiguous_tail(head)):
        raise LogDamaged(problem)


def writer_head(client: SeafileClient, repo_id: str, repo_path: str) -> "Head | None":
    """``read_head`` for code that is about to **change or delete** something: refuses a repository whose entries ask writers for a version above ``WRITE_SUPPORTED``.  Every deleter
    and writer goes through this (or ``commit``), so a later version's files are never judged "unnamed" by a version that cannot read where it names them (F1, round 3)."""
    head = read_head(client, repo_id, repo_path)
    require_resolved(head)
    if head is not None and head.state.write > WRITE_SUPPORTED:
        raise NewerFormat(f"this repository asks writers for version {head.state.write} and this git-remote-seafile writes version {WRITE_SUPPORTED}: "
                          "upgrade git-remote-seafile to change or clean it")
    return head


def _still_followed(reader: _Reader, seq: int, digest: str) -> "bool | None":
    """Whether the entry after *seq* names *digest* as the one it follows: that proves the log still holds an entry which itself cannot be read.  ``None``: that one cannot be read either."""
    try:
        return reader.entry(seq + 1)[1] == digest
    except (_Void, LogDamaged):
        return None


def check_not_rolled_back(
    client: SeafileClient, repo_id: str, repo_path: str, head: "Head | None", seen: tuple[int, str], *, clone: "str | None" = None
) -> None:
    """Refuse a log that no longer holds *seen*, the ``(number, id)`` of a head seen before: by the clone in the folder *clone*, or (``None``) by the command that is running.

    Only a clone remembers, so only it has something to accept, and the refusal names its folder: a snapshot's vault is not the folder the person typed the command in.  An entry that
    cannot be *read* is damage, not a log that went back: accepting is refused for a damaged end, so it is not advised there."""
    seq, digest = seen
    if head is not None and head.seq == seq and head.digest == digest:
        return
    who = "this command" if clone is None else "this clone"
    accept = ("run the command again: it starts from the repository as it is now" if clone is None else
              f"run `git-remote-seafile doctor <url> --accept-rollback` in this clone's folder, {clone}")
    if head is not None and (problem := ambiguous_tail(head)):
        raise LogDamaged(f"{problem}. {who[0].upper()}{who[1:]} has seen entry {seq}, "
                         + ("which is not readable now" if seq <= head.top else "and the log ends before it: it may also have been put back to an earlier state"))
    unreadable = False
    if head is not None and head.seq > seq:
        reader = _Reader(client, repo_id, repo_path)
        try:
            if reader.entry(seq)[0] == digest:
                return
        except (_Void, LogDamaged):          # gone (a later version pruned it) or damaged: the entry after it may still name it
            followed = _still_followed(reader, seq, digest)
            if followed:
                return
            unreadable = followed is None
        if head.state.log_base > seq:          # a newer version pruned it: refused all the same (it cannot be checked), and called what it is
            raise LogRolledBack(f"the log entries before {head.state.log_base} were pruned by a newer version, so {who} cannot check what it saw at entry {seq}. "
                                f"If nobody restored the library, {accept}" + ("" if clone is None else " (it also starts the month of the retired files again)"))
        if unreadable:
            raise LogRolledBack(f"log entries {seq} and {seq + 1} cannot be read, so {who} cannot check that the log still holds what it saw at entry {seq}. If nobody restored the library, {accept}")
    now = "has no log" if head is None else f"is at entry {head.seq}"
    raise LogRolledBack(
        f"the repository {now}, and {who} has seen entry {seq}: "
        + ("it has been put back to an earlier state. " if head is None or head.seq < seq else "it has been put back to an earlier state and written on again, or the log was replaced. ")
        + ("If its folder was deleted or moved in the web interface, restore it from the library's trash. " if head is None else "")
        + f"If that was meant (a library restore), {accept}"
    )


# -- writing ---------------------------------------------------------------------------------------


def append(client: SeafileClient, repo_id: str, repo_path: str, parent: "Head | None", state: State) -> "Head | None":
    """Write the entry after *parent*.  The new head if it is ours, ``None`` if another writer has the number.

    ``OutcomeUnknown`` when that cannot be told.  Success is never inferred from the upload's reply.
    """
    require_resolved(parent)
    seq = 0 if parent is None else parent.top + 1
    parent_id = "" if parent is None else parent.digest
    _check(parent_id, state)
    data = encode(seq, parent_id, state, os.urandom(16).hex())
    # A rejected read-back would strand the entire log behind an entry no client can read.
    if len(data) > MAX_ENTRY_BYTES:
        raise LogError(f"log entry exceeds the reader limit ({len(data)} bytes, maximum {MAX_ENTRY_BYTES}). No entry was uploaded")
    try:
        _decode(data, seq)          # by the reader itself, whatever it asks for: an entry cannot be taken back, and one that no reader accepts ends the repository for every machine
    except (_Void, LogError) as exc:
        raise LogError(f"log entry {seq} was not sent, because it could not be read back ({exc or 'its checksum does not hold'}). Nothing was written") from exc
    folder, _, name = entry_path(repo_path, seq).rpartition("/")
    sent_error = ""
    refused: "int | None" = None
    try:
        # One attempt: a second send could land after the first and leave a copy to explain.
        client.upload_file(repo_id, folder, name, data, replace=False, attempts=1)
    except (SeafileAPIError, OSError) as exc:        # requests' own errors are OSErrors
        sent_error = str(exc)                        # it may have landed all the same: the read-back says
        status = status_of(exc)
        refused = status if status is not None and 400 <= status < 500 and status != 429 else None          # an answer that says "no" (read-only share, quota, too large): not a lost answer
    try:
        ans = probe_file(client, repo_id, entry_path(repo_path, seq), max_bytes=MAX_ENTRY_BYTES)          # "nothing was written" below is never said on one "not found"
        if isinstance(ans, Unknown):
            raise OutcomeUnknown(_unknown(seq, ans.reason)) from ans.error
        stored = None if isinstance(ans, Absent) else ans.value
        if stored == data + b"\r":
            stored = data          # the server stored one CR too many; `_decode` reads it the same (W368)
        if stored is not None and stored != data:          # ours read back damaged once, or somebody else's: the second read says which
            again = probe_file(client, repo_id, entry_path(repo_path, seq), max_bytes=MAX_ENTRY_BYTES)
            if isinstance(again, Unknown):
                raise OutcomeUnknown(_unknown(seq, again.reason)) from again.error
            first = stored
            stored = None if isinstance(again, Absent) else again.value
            if stored != data and stored != first:
                raise OutcomeUnknown(_unknown(seq, "two reads of it differ"))
    except OSError as exc:
        raise OutcomeUnknown(_unknown(seq, str(exc))) from exc
    if stored == data:
        return Head(seq=seq, digest=data.split(b"\n")[1].decode("ascii"), state=state, top=seq)
    if stored is None:
        _refuse_a_folder_at(client, repo_id, folder, name, seq)
        if refused is not None:          # the server answered "no" and holds nothing at the name: that is a fact, and "run it again" repeated for ever (round 12, P1-5)
            raise SeafileAPIError(f"the server refused to store log entry {seq} and nothing was written: {sent_error}", http_status=refused)
        raise OutcomeUnknown(_unknown(seq, sent_error or "the server does not have it"))
    return None


def _refuse_a_folder_at(client: SeafileClient, repo_id: str, folder: str, name: str, seq: int) -> None:
    """A folder at the name of the next entry makes the server number every try (``<name> (1)``) and nothing ever reads back: that is neither a lost answer nor a lost race, and "run it
    again" would repeat for ever (round 12, P1-2; class A: a name that is a folder).  Said with its cause; a listing that fails says nothing here (the caller's answer stands)."""
    try:
        found = client.list_dir(repo_id, folder, fresh=True)
    except (SeafileAPIError, OSError):
        return
    if any(isinstance(e, dict) and e.get("name") == name and e.get("type") == "dir" for e in found):
        raise LogDamaged(f"{folder}/{name} is a folder, and that is where log entry {seq} goes: nothing can be written until it is moved or deleted in the web interface "
                         "(a copy of the library's trash holds what was there); the repository is otherwise unchanged")


def _unknown(seq: int, why: str) -> str:
    return (f"log entry {seq} was sent and could not be read back ({why}): the change may or may not have been made. "
            "Run the command again; it will see which")


def replace_state(state: State, **changes: Any) -> State:
    """*state* with some fields changed (a frozen state is never edited in place)."""
    return replace(state, **changes)


def start_of(head: "Head | None") -> "tuple[int, str] | None":
    """What ``commit(started_from=...)`` wants for the head an operation read first: ``None`` for no log (or only damaged entries yet)."""
    return None if head is None or head.seq < 0 else (head.seq, head.digest)


def entry_at(client: SeafileClient, repo_id: str, repo_path: str, seq: int) -> int:
    """The writer's clock in entry *seq* (0 when it has none).  A missing or unreadable entry is an error: nothing is judged old from an entry that cannot be read."""
    try:
        return _Reader(client, repo_id, repo_path).entry(seq)[2].at
    except _Void:          # it has no text, so every `gc` ended with "gc failed:" and nothing more (W755)
        raise LogDamaged(f"log entry {seq} of {repo_path} is damaged, and a cleanup needs it to know how old its lists are: in the library's web interface, open the history of the file "
                         f"{entry_path(repo_path, seq)} and restore the version before, then run the command again") from None


def packs_below_floor(packs: "Iterable[Pack]", floor: int) -> "list[str]":
    """The names of packs that started below *floor* (design 3.6.6): such a name may already be swept, so no entry may name it.  A name that does not parse counts."""
    bad = []
    for pack in packs:
        try:
            if int(pack.name.rsplit("-", 2)[1]) < floor:
                bad.append(pack.name)
        except (IndexError, ValueError):
            bad.append(pack.name)
    return bad


_NEW_START = re.compile(r"-(\d+)-[0-9a-f]{8}(?:\.pack|\.idx)?$")


def _new_names_below_floor(parent: "State", wanted: "State") -> "list[str]":
    """Names *wanted* names and *parent* does not, whose embedded start number is below the parent's floor.  Names of the older layout carry no start and are not judged."""
    old = {p.name for p in parent.packs} | {i.name for i in parent.indexes} | {r.name for r in parent.retired}
    new = [p.name for p in wanted.packs] + [i.name for i in wanted.indexes] + [r.name for r in wanted.retired]
    bad = []
    for name in new:
        match = _NEW_START.search(name)
        if name not in old and match and int(match.group(1)) < parent.floor:
            bad.append(name)
    return bad


def _new_packs_not_there(client: SeafileClient, repo_id: str, repo_path: str, parent: "State | None", wanted: "State") -> "str | None":
    """A pack *wanted* names and *parent* does not, that the pack folder does not list now at its size: the one gate for every writer that names packs (class S, round 8,
    Opus 6.5).  Asked of the server on every attempt, because what the writer saw when it uploaded may be gone by now.

    The ``.idx`` beside a pack is not asked for: it is derived from the pack, every reader regenerates one that is missing (``scratch.fetch_and_verify_pack_pair``), and an old
    repository may hold a pack without it (a push that died between the two uploads).  Asking for it here refused ``upgrade`` after it had locked older versions out, on every
    rerun (round 9, Opus F2): what counts as a usable pack is the same here and in the writers."""
    old = set() if parent is None else {p.name for p in parent.packs}
    new = [p for p in wanted.packs if p.name not in old]
    if not new:
        return None
    listed = client.list_dir(repo_id, f"{repo_path.rstrip('/')}/objects/pack2", fresh=True)          # a failed listing raises: it is not "gone", and nor is one "not found" for a folder its parent lists
    present = file_sizes(listed, {p.name for p in new})
    for pack in new:
        if present.get(pack.name) != pack.size:
            return pack.name
    return None


class _Unsettled(OutcomeUnknown):
    """An entry was renamed and what it was could not be told: the message says what to look at."""


def _stands_alone(client: SeafileClient, repo_id: str, repo_path: str, won: "Head", built_on: "Head", name: "str | None" = None) -> bool:
    """Whether the log as it is listed now has nothing above *won*, holds *won* itself (or, with *name*, holds it under that name and nothing at its number), and not the entry it was built on.
    Only its writer can tell: it had read that entry a moment before.  To anybody else a missing entry may be one that a person took out of a good log."""
    reader = _Reader(client, repo_id, repo_path)
    shards = reader.shard_numbers()
    folder, _, leaf = entry_path(repo_path, won.seq).rpartition("/")
    if won.seq // SHARD_SIZE != max(shards, default=-1):
        return False
    here = reader.sizes(won.seq // SHARD_SIZE)
    if max(here, default=-1) > won.seq or (won.seq in here) != (name is None):
        return False
    data = client.get_file_bytes(repo_id, f"{folder}/{name or leaf}", max_bytes=MAX_ENTRY_BYTES)
    try:
        if data is None or _decode(data, won.seq)[0] != won.digest:          # its digest holds a nonce: no other writer's entry has it
            return False
        if built_on.seq // SHARD_SIZE not in shards or built_on.seq not in reader.sizes(built_on.seq // SHARD_SIZE):
            return True
        return reader.entry(built_on.seq)[0] != built_on.digest
    except _Void:
        return False


def _set_aside_own(client: SeafileClient, repo_id: str, repo_path: str, won: "Head", built_on: "Head") -> "str | None":
    """The library was put back between the read of *built_on* and the write of *won*, so *won* follows nothing and no reader gets past it (W511).  Give it a name no reader takes; nothing is
    deleted.  The new name, or ``None`` when that was not right or not certain, and then it is where it was.

    The server renames whatever is at a path, so what was renamed is read afterwards: if the library was put forward again meanwhile and somebody else's entry stood there, it goes back."""
    path = entry_path(repo_path, won.seq)
    leaf = path.rpartition("/")[2]
    aside = f"{leaf}.stray-{won.digest[:8]}"
    if not _stands_alone(client, repo_id, repo_path, won, built_on):
        return None
    folder = path.rpartition("/")[0]
    copies = {n for n in (e.get("name") for e in entries_of(client, repo_id, folder)) if numbering.original_of(str(n)) == leaf}          # of writers that lost a race for the number
    try:
        client.rename_entry(repo_id, path, aside)
    except (SeafileAPIError, OSError):
        pass          # refused, or the answer was lost: the listing says which
    why = "another entry has its number"
    numbered: "list[Any]" = []
    for look in range(SETTLE_TRIES):
        try:
            if _stands_alone(client, repo_id, repo_path, won, built_on, aside):
                return aside
            names = {e.get("name") for e in entries_of(client, repo_id, folder)}
            if aside not in names:
                numbered = sorted(n for n in names - copies if numbering.original_of(str(n)) == leaf)
                if numbered:          # its name was taken as it went back
                    break
                return None
            if leaf not in names:
                client.rename_entry(repo_id, f"{folder}/{aside}", leaf)          # and looked at again
        except (LogError, SeafileAPIError, OSError) as exc:
            why = str(exc)
            time.sleep(look)
    said = "the library was put back to an earlier state while this ran, and perhaps put forward again. "
    if numbered:
        raise _Unsettled(f"{said}Another entry took the number of {path}, and the one that stood there is now {folder}/{numbered[0]}: if a machine pushed just now, its change is in that file and "
                         "does not count, so push again from there. Then run the command again")
    raise _Unsettled(f"{said}This command renamed {path} to {aside} and could not settle what holds now ({why}). Leave that file where it is and, before anybody pushes, run "
                     "'git-remote-seafile doctor <url>': it says whether the file must get its name back. Then run the command again")


def entries_set_aside(client: SeafileClient, repo_id: str, repo_path: str) -> "list[str]":
    """What to do about each entry that was set aside (``<number>.stray...``) and that was built on an entry the log holds now: a library put forward again brings its place back.  Judged by the id
    it followed, never by a number: another writer may have taken the number of the entry before it.  Only one whose files are all there gets its name back."""
    reader = _Reader(client, repo_id, repo_path)
    shards = reader.shard_numbers()
    held = [shard for shard in shards if reader.sizes(shard)]
    top = max(reader.sizes(held[-1])) if held else -1
    said: "list[str]" = []
    back: "dict[str, list[str]]" = {}          # by the name it must get
    for shard in shards:
        folder = f"{log_dir(repo_path)}/{shard}"
        for name in sorted(str(e.get("name")) for e in entries_of(client, repo_id, folder) if e.get("type") != "dir"):
            stray = STRAY.fullmatch(name)
            if stray is None or int(stray.group(1)) > top + 1:
                continue
            path, seq = f"{folder}/{name}", int(stray.group(1))
            try:
                data = client.get_file_bytes(repo_id, path, max_bytes=MAX_ENTRY_BYTES)
                if data is None:
                    raise _Void("it could not be downloaded")
                digest, parent, state = _decode(data, seq)
                below = reader.newest_at_or_below(seq - 1, shards[0] * SHARD_SIZE) if seq else None
                if parent != (below[1] if below else ""):
                    continue          # what it followed is gone: it was right to set it aside
                if seq <= top:
                    lost = "another entry has its number"
                    if seq in reader.sizes(shard) and _is_entry(reader, seq, digest):
                        continue
                else:
                    gone = something_named_is_gone(client, repo_id, repo_path, state)
                    if gone is None:
                        back.setdefault(stray.group(1), []).append(path)
                        continue
                    lost = f"{gone}, which it names, is gone"
                said.append(f"{path} holds a change that does not count: {lost}. If a push was made and its commits are not in the repository, push again; then you may delete the file")
            except (_Void, LogError) as exc:
                said.append(f"{path}, an entry that was set aside, could not be judged ({exc or 'its bytes are not a log entry'}): leave it where it is")
    for number, paths in back.items():
        if len(paths) == 1:
            said.append(f"{paths[0]} is the newest entry of the log under another name: rename it back to {number} in the library's web interface before anybody pushes")
        else:
            said.append(f"{' and '.join(paths)} each follow the newest entry of the log, and only one can: rename one of them back to {number} in the library's web interface before anybody pushes, "
                        "and push again what the others held")
    return said


def _is_entry(reader: _Reader, seq: int, digest: str) -> bool:
    try:
        return reader.entry(seq)[0] == digest
    except _Void:
        return False


def _still_there_after(client: SeafileClient, repo_id: str, repo_path: str, won: "Head", parent: "State | None", wanted: "State", built_on: "Head | None") -> None:
    """Ask once more, after the write, for what the new entry names for the first time.  The server takes no write on a condition, so a library put back between the check above and the write
    leaves an entry naming what is gone, or an entry above a gap in the log; that is said, never passed over as done."""
    seq = won.seq
    try:
        try:
            now = read_head(client, repo_id, repo_path)
        except NewerFormat as exc:          # a newer version wrote after it: this entry was written all the same, and whether it still stands can be asked without reading that one
            if not _stands(client, repo_id, repo_path, won, built_on):
                raise OutcomeUnknown(f"log entry {seq} was written, and whether it still counts is not known, because a newer version has written since: {exc}") from None
        else:
            check_not_rolled_back(client, repo_id, repo_path, now, (won.seq, won.digest))
        gone = _new_packs_not_there(client, repo_id, repo_path, parent, wanted) or _new_list_not_there(client, repo_id, repo_path, parent, wanted)
    except SeafileAPIError as exc:          # written and read back: a listing that fails now does not undo it
        sys.stderr.write(f"Warning: log entry {seq} was written; what it names could not be checked again ({str(exc).removesuffix(AGAIN)})\n")
        return
    except (LogDamaged, LogRolledBack) as exc:
        aside, unsure = None, ""
        if isinstance(exc, LogDamaged) and built_on is not None:
            try:
                aside = _set_aside_own(client, repo_id, repo_path, won, built_on)
            except _Unsettled:
                raise
            except (LogError, SeafileAPIError, OSError) as why:
                unsure = f" (it could not be settled what the log holds: {why})"
        if aside is None and isinstance(exc, LogDamaged):
            try:          # what was said above may not be so any more: the library can have been put forward again
                read_head(client, repo_id, repo_path)
                raise OutcomeUnknown(f"log entry {seq} was written while the library was being restored, and whether it still counts is not known: run the command again{unsure}") from None
            except LogDamaged as now:
                exc = now
            except (LogRolledBack, NewerFormat, SeafileAPIError, OSError):
                pass
        if aside is None:
            raise OutcomeUnknown(f"log entry {seq} was written, but the log does not hold together now (the library was restored while this ran): {exc}{unsure}") from None
        raise LogRolledBack(f"the library was put back to an earlier state while this ran, so this change does not count: its log entry {seq} followed one that is gone, and was renamed to {aside} "
                            "(kept, and read by nobody). Run the command again. A clone that had seen the log further on says so and names the step that accepts the restore") from None
    if gone:
        raise OutcomeUnknown(f"log entry {seq} was written, but {gone}, which it names, was gone right after (the library was restored while this ran): "
                             "run 'git-remote-seafile repair <url>' from a clone that has the history, then run the command again")


def _stands(client: SeafileClient, repo_id: str, repo_path: str, won: "Head", built_on: "Head | None") -> bool:
    """Whether the log holds the entry *won* under its number, and below it the one it follows: a library put back in between and written on by somebody else leaves *won* following nothing."""
    reader = _Reader(client, repo_id, repo_path)
    try:
        return all(reader.entry(head.seq)[0] == head.digest for head in (won, built_on) if head is not None and head.seq >= 0)
    except (_Void, LogError):
        return False


def something_named_is_gone(client: SeafileClient, repo_id: str, repo_path: str, state: "State | None" = None) -> "str | None":
    """A pack or large-file index the newest entry (or *state*) names that the server does not list now.  For a caller about to say that work is safe, or to delete what stands behind it:
    a ref at the right commit says what the log holds, not that its files are there (a library put back under a push leaves both true).  Retired lists and the last cleanup's record hold
    no data of any ref: ``gc`` and ``repair`` judge those themselves."""
    if state is None:
        head = read_head(client, repo_id, repo_path)
        if head is None:
            return None
        state = head.state
    return _new_packs_not_there(client, repo_id, repo_path, None, state) or _new_list_not_there(client, repo_id, repo_path, None, replace(state, retired=(), seen=None))


def require_nothing_gone(client: SeafileClient, repo_id: str, repo_path: str, state: "State", then: str) -> None:
    """Refuse to build on, or delete beside, a repository that lacks a file it names.  *then*: what was not done."""
    gone = something_named_is_gone(client, repo_id, repo_path, state)
    if gone:
        raise LogError(f"{gone}, which the repository's log names, is not on the server at the size it was stored with (a library restore, a deletion, or a damaged file), so {then}. "
                       "Restore it in the library's web interface, from the trash if it was deleted or from its history if it was damaged, or run 'git-remote-seafile repair <url>' from a clone that has the history; "
                       "then run the command again")


def _new_list_not_there(client: SeafileClient, repo_id: str, repo_path: str, parent: "State | None", wanted: "State") -> "str | None":
    """A list *wanted* names and *parent* does not (an index, a retired list, the last cleanup's record) that is not on the server now: it was written before the entry, and a library put
    back in between took it."""
    def named(state: "State | None") -> "set[str]":
        return set() if state is None else {item.name for item in (*state.indexes, *state.retired, *((state.seen,) if state.seen else ()))}

    new = named(wanted) - named(parent)
    if not new:
        return None
    from . import lists2
    listed = client.list_dir(repo_id, f"{repo_path.rstrip('/')}/{lists2.FOLDER}", fresh=True)          # a failed listing raises: it is not "gone"
    gone = new - {e["name"] for e in listed if isinstance(e, dict)}
    return min(gone) if gone else None


def _new_nested_ref(parent: "State | None", wanted: "State") -> "str | None":
    """A ref *wanted* adds that sits inside another or contains one: git cannot hold both, so no writer may make such an entry (the one gate for every writer, class S)."""
    old = set() if parent is None else set(parent.refs)
    names = set(wanted.refs)
    for name in sorted(names - old):
        parts = name.split("/")
        if any("/".join(parts[:i]) in names for i in range(1, len(parts))):
            return name
        if any(other.startswith(name + "/") for other in names):
            return name
    return None


class NothingToWrite(Exception):
    """Raised by a *change* of ``commit`` that finds nothing to write.  ``judged`` is the head it was decided on: before saying that it is as asked, that entry must still be in the log."""

    judged: "Head | None" = None


def commit(
    client: SeafileClient, repo_id: str, repo_path: str,
    change: "Callable[..., State]", *, started_from: "tuple[int, str] | None", tries: int = COMMIT_TRIES,
) -> Head:
    """Apply *change* to the newest state and write the result, again on a newer state if another writer got there first.

    *change* is called once per attempt with the state it must build on (``None`` for a repository
    with no log yet) and returns the new one.  A *change* that takes a second argument is given the
    number of the entry it would be (for what an entry records about itself: a retired list's age).
    It raises to refuse, for instance when a ref it meant
    to move has moved: a loser must judge the new state, never resend what it built on the old one.

    *started_from* is the ``(number, id)`` of the head the writer built its work on (a pack it uploaded): every attempt first checks the log
    still holds that entry, so a library restore in between is refused, never written over (design 3.6.8).  It has no default: a writer that built on nothing says ``None``.
    """
    numbered = sum(1 for p in inspect.signature(change).parameters.values() if p.default is p.empty) >= 2
    for _attempt in range(tries):
        parent = read_head(client, repo_id, repo_path)
        require_resolved(parent)          # before a callback can stage any changes, including after a lost race
        if parent is not None and parent.state.write > WRITE_SUPPORTED:
            raise NewerFormat(f"this repository asks writers for version {parent.state.write} and this git-remote-seafile writes version {WRITE_SUPPORTED}: "
                              "upgrade it to write (reading and cloning still work)")
        if started_from is not None:
            check_not_rolled_back(client, repo_id, repo_path, parent, started_from)
        seen = None if parent is None or parent.seq < 0 else replace(parent.state, refs=dict(parent.state.refs))
        try:
            wanted = change(seen, 0 if parent is None else parent.top + 1) if numbered else change(seen)
        except NothingToWrite as exc:
            exc.judged = parent
            raise
        if seen is not None:
            below = _new_names_below_floor(seen, wanted)
            if below:
                raise FloorPassed(f"{below[0]} started before the repository's floor, so a cleanup may already have deleted it; run the command again")
        gone = _new_packs_not_there(client, repo_id, repo_path, seen, wanted)
        if gone:
            raise LogError(f"{gone} is a pack this entry names, and the server does not hold it at its size (a library restore, or a cleanup, took it); nothing was written; run the command again")
        missing = _new_list_not_there(client, repo_id, repo_path, seen, wanted)
        if missing:
            raise LogError(f"{missing} is a list this entry names, and the server does not hold it (a library restore took it); nothing was written; run the command again")
        nested = _new_nested_ref(seen, wanted)
        if nested:
            raise LogError(f"{nested} would sit inside another branch or tag, or contain one, which git cannot hold; nothing was written")
        won = append(client, repo_id, repo_path, parent, wanted)
        if won is not None:
            _still_there_after(client, repo_id, repo_path, won, seen, wanted, parent)
            return won
    raise LogError(f"other writers took the next log entry {tries} times in a row: run the command again")


__all__: list[Any] = [
    "FORMAT", "SHARD_SIZE", "Head", "inflate", "ambiguous_tail", "require_resolved", "writer_head", "head_or_signs", "still_there", "names_in", "settled", "void_with_material", "LogDamaged", "LogError", "LogRolledBack", "NewerFormat", "OutcomeUnknown",
    "FloorPassed", "Listed", "entry_at", "start_of", "Pack", "packs_below_floor", "RETIRED_KINDS", "Retired", "State", "append", "check_not_rolled_back", "commit", "encode", "entry_path", "log_dir", "read_head",
]
