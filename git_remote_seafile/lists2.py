"""List files of repository format 2: a name used once, holding names (DESIGN_0.12_REDESIGN.md 3.4, 3.6).

The head of the log names a list file and its SHA-256; the file says what is in it.  A retired list (what a cleanup took out of use, kept for a
while before it is deleted) is one of these.  Written once under ``<repo>/lists2/<kind>-<start>-<random>``, never changed.
"""

from __future__ import annotations

import hashlib
import json

import os
from typing import Any

from . import later, repolog
from .client import ListedButUnreadableError, SeafileAPIError, SeafileClient, UploadCorruptedError
from .listing import judged
from .git_util import HEX_SHA_RE
from .refs import is_valid_ref_name

FOLDER = "lists2"
MAX_LIST_BYTES = 64 * 1024 * 1024            # about 600,000 names: a bigger file is not one this program wrote


#: how often a list file is sent: the server can store one byte too many, and a new request is split elsewhere
LIST_TRIES = 3


def write_list(client: SeafileClient, repo_id: str, repo_path: str, kind: str, start: int, names: list[str],
               extra: "dict[str, list[str]] | None" = None) -> "tuple[str, str]":
    """Upload a list of *names* (and *extra* lists of strings under other keys), read it back, and return ``(file name, SHA-256 of its bytes)``."""
    data = repolog.canonical_json({"format": 2, "names": sorted(names), **(extra or {})}).encode("ascii")
    # Count the serialized bytes, including escaping and fields outside the name list.
    if len(data) > MAX_LIST_BYTES:
        raise SeafileAPIError(f"{kind} list exceeds the reader limit ({len(data)} bytes, maximum {MAX_LIST_BYTES}). This list was not uploaded")
    _body_of(f"for {len(names)} name(s) of kind {kind}", data)          # by the reader itself: a list that no reader accepts would stop every cleanup once an entry names it
    digest = hashlib.sha256(data).hexdigest()
    folder = f"{repo_path.rstrip('/')}/{FOLDER}"
    for attempt in range(1, LIST_TRIES + 1):
        name = f"{kind}-{start}-{os.urandom(4).hex()}"          # a new name each time: what a try left is named by nothing
        try:
            client.upload_file(repo_id, folder, name, data, replace=False, attempts=1)
        except UploadCorruptedError:
            if attempt == LIST_TRIES:
                raise
            continue
        stored = client.get_file_bytes(repo_id, f"{folder}/{name}", max_bytes=MAX_LIST_BYTES)
        if stored == data:
            return name, digest
    raise SeafileAPIError(f"the list file {name} could not be read back as written")


#: the way out of a file the server lists and never gives whole: moved, not deleted, because nothing proves that it is damaged
EVERY_TIME = ("If it says this every time, try from another computer or network first. If it is the same everywhere, move that file to another folder in the web interface (do not delete it), then run "
              "'git-remote-seafile repair <url>' in a clone that has the whole history: a clone that lacks some would record it as lost")


class DamagedList(SeafileAPIError):
    """The server answered, and what it holds under that name is not the list the log records: asking again gives the same."""


def read_list(client: SeafileClient, repo_id: str, repo_path: str, name: str, sha256: str) -> list[str]:
    """The names in a list file, checked against the hash the log records for it."""
    return list(read_body(client, repo_id, repo_path, name, sha256)["names"])


#: Most names one list file holds: about 11 MB at 100,000, far below the 64 MiB a reader accepts, so a repository of any size can be listed (round 3 and round 4, F2)
MAX_NAMES_PER_LIST = 100_000


def write_lists(client: SeafileClient, repo_id: str, repo_path: str, kind: str, start: int, names: "list[str]") -> "list[tuple[str, str]]":
    """``write_list`` for any number of names, in as many files as the size limit needs (none for no names)."""
    ordered = sorted(names)
    return [write_list(client, repo_id, repo_path, kind, start, ordered[i:i + MAX_NAMES_PER_LIST]) for i in range(0, len(ordered), MAX_NAMES_PER_LIST)]


def retired(lists: "list[tuple[str, str]]", kind: str, seq: int) -> "tuple[repolog.Retired, ...]":
    """The records an entry holds for those list files."""
    return tuple(repolog.Retired(name, digest, kind, seq) for name, digest in lists)


def write_seen(client: SeafileClient, repo_id: str, repo_path: str, start: int, tips: "dict[str, str]") -> repolog.Listed:
    """The ref values a large-file cleanup saw, as a list file of ``<id> <ref>`` lines."""
    lines = [f"{sha} {ref}" for ref, sha in tips.items()]
    tips_of("of this cleanup", lines)
    return repolog.Listed(*write_list(client, repo_id, repo_path, "seen", start, lines))


def read_seen(client: SeafileClient, repo_id: str, repo_path: str, listed: "repolog.Listed | None") -> "dict[str, str]":
    """``{ref: id}`` of the last cleanup, empty if none has recorded one.  A list that cannot be read is an error: it is never read as empty."""
    if listed is None:
        return {}
    return tips_of(listed.name, read_list(client, repo_id, repo_path, listed.name, listed.sha256))


def tips_of(name: str, lines: "list[str]") -> "dict[str, str]":
    tips: "dict[str, str]" = {}
    for line in lines:
        sha, _, ref = line.partition(" ")
        if not HEX_SHA_RE.fullmatch(sha) or not is_valid_ref_name(ref):
            raise DamagedList(f"the list file {name} holds a line that is not a commit and a ref")
        tips[ref] = sha
    return tips


def _later_format(data: bytes) -> "int | None":
    """The ``format`` of a list in any spelling of JSON when it is a later one than this version's, else ``None``."""
    try:
        text = repolog.inflate(data, MAX_LIST_BYTES) if data[:2] == b"\x1f\x8b" else data
        body = json.loads(text)
    except (ValueError, RecursionError, repolog.TooLarge):
        return None
    found = body.get("format") if isinstance(body, dict) else None
    return found if isinstance(found, int) and not isinstance(found, bool) and found > 2 else None


def read_body(client: SeafileClient, repo_id: str, repo_path: str, name: str, sha256: str) -> "dict[str, Any]":
    """The whole content of a list file, checked against the hash the log records for it."""
    path = f"{repo_path.rstrip('/')}/{FOLDER}/{name}"
    not_it = DamagedList(f"the list file {name} is missing or is not the one the log records")

    def whole(data: bytes) -> bytes:
        if hashlib.sha256(data).hexdigest() != sha256:
            raise not_it
        return data

    data = judged(client, repo_id, path, whole, DamagedList, max_bytes=MAX_LIST_BYTES)          # one "not found" or one garbled answer for a listed file is "cannot tell", not damage
    if data is None:
        raise not_it
    return _body_of(name, data)


def require_a_list(name: str, data: bytes) -> "dict[str, Any]":
    """``DamagedList`` when no reader accepts *data*, whatever its hash; ``NewerFormat`` when it is a list of a later version."""
    return _body_of(name, data)


def way_on(exc: Exception, again: str) -> str:
    """What stopped the reading of a list file and what helps against that: another version, ``repair``, or *again* ("run gc again")."""
    if isinstance(exc, repolog.NewerFormat):          # says to upgrade
        return str(exc)
    if isinstance(exc, DamagedList):
        return f"{exc}. Run 'git-remote-seafile repair <url>' from a clone that has the history, then {again}"
    return f"{str(exc).removesuffix(repolog.AGAIN)}. {again[0].upper()}{again[1:]}" + (f". {EVERY_TIME}" if isinstance(exc, ListedButUnreadableError) else "")


def _body_of(name: str, data: bytes) -> "dict[str, Any]":
    """What a reader makes of the bytes of a list file; the writer asks it too, before it sends them."""
    if other := later.compression(data):
        raise repolog.NewerFormat(f"the list file {name} is compressed with {other}: upgrade git-remote-seafile to use this repository")
    try:
        if data[:2] == b"\x1f\x8b":                 # a later version may compress a list: the hash the log records is of the stored bytes, checked above; inside, the spelling is the one every list has
            try:
                body = repolog.parse_canonical(repolog.inflate(data, MAX_LIST_BYTES))          # in the same spelling as an uncompressed one: a reader can be loosened later, never tightened
            except repolog.TooLarge as exc:          # a later version's bigger list: newer, not damaged (and ``repair`` sets a damaged one aside) (round 8, R5-2b)
                raise repolog.NewerFormat(f"the list file {name} is {exc}: upgrade git-remote-seafile to use this repository") from exc
        else:
            body = repolog.parse_canonical(data)
    except (ValueError, RecursionError):
        newer = _later_format(data)          # another format may be spelled any way: it is a newer list, never a damaged one (round 12, P1-8; as for an entry, round 8 R5-2a)
        if newer is not None:
            raise repolog.NewerFormat(f"the list file {name} is in format {newer}: upgrade git-remote-seafile to use this repository") from None
        raise DamagedList(f"the list file {name} is not valid JSON in the one spelling the writers use") from None
    found = body.get("format") if isinstance(body, dict) else None
    if isinstance(found, int) and not isinstance(found, bool) and found > 2:          # a later version's list: newer, not damaged, and ``repair`` must not set it aside (round 10, R10-6)
        raise repolog.NewerFormat(f"the list file {name} is in format {found}: upgrade git-remote-seafile to use this repository")
    if not isinstance(body, dict) or body.get("format") != 2 or not isinstance(body.get("names"), list) or not isinstance(body.get(repolog.EXTENSION, {}), dict):
        raise DamagedList(f"the list file {name} is not in a format this version reads")
    if not all(isinstance(n, str) for n in body["names"]):
        raise DamagedList(f"the list file {name} holds a name that is not text")
    return body
