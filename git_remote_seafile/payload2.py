"""Large files (snapshot payload) in repository format 2 (DESIGN_0.12_REDESIGN.md 3.4, 3.6).

An object is stored once under a name that is used once: ``payload2/<sha[:2]>/<sha>-<start>-<random>``, where *start* is the log number its writer
started from.  Which names are live is written in **index** list files (``lists2/index-...``), which the log's head names with their hashes.  The
head never names the objects themselves.

**The one rule: an entry is written only if every ref it adds or moves has its payload listed by an index of that very entry**: the payload of
the commit it now points at, and of every commit the entry makes newly reachable.  A hash that the head records as *lost* satisfies the rule.
This module holds the pure parts of that rule and the reads it needs; ``push2`` applies it to a push, and the snapshot tool and ``payload gc``
build on it.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from typing import Any

from . import lists2, repolog
from .client import SeafileAPIError, SeafileClient

FOLDER = "payload2"
#: What a push hands to the helper: ``<index file name>:<its SHA-256>`` (the objects and the index are uploaded and read back before the push).
HANDOFF_ENV = "GRS_PAYLOAD_INDEX"
#: The path of the manifest in a snapshot commit (the snapshot tool's ``PAYLOAD_MANIFEST``).  Kept here so the helper does not import the tool.
MANIFEST_PATH = ".seafile-payload/manifest.json"
_NAME = re.compile(r"^([0-9a-f]{64})-(\d+)-([0-9a-f]{8})$")
_HASH = re.compile(r"^[0-9a-f]{64}$")


class PayloadNotListed(SeafileAPIError):
    """A ref would point at a commit whose large files no index of the new entry lists."""


def object_name(sha: str, start: int) -> str:
    """A name for a new copy of the object whose SHA-256 is *sha*: never used before, whoever picks it."""
    return f"{sha}-{start}-{os.urandom(4).hex()}"


def parse_name(name: str) -> "tuple[str, int] | None":
    """``(sha256, start)`` of an object name, or ``None`` when it is not one."""
    match = _NAME.match(name)
    return (match.group(1), int(match.group(2))) if match else None


def object_path(repo_path: str, name: str) -> str:
    return f"{repo_path.rstrip('/')}/{FOLDER}/{name[:2]}/{name}"


def handoff_from_env(environ: "dict[str, str] | None" = None) -> "repolog.Listed | None":
    """The index a snapshot run handed to this push, or ``None``.  A value that is not ``<name>:<sha256>`` is an error: it is never guessed at."""
    value = (os.environ if environ is None else environ).get(HANDOFF_ENV, "").strip()
    if not value:
        return None
    name, _, digest = value.partition(":")
    if not name or "/" in name or not _HASH.match(digest):
        raise SeafileAPIError(f"{HANDOFF_ENV} is not '<index file>:<sha256>': {value[:60]!r}")
    return repolog.Listed(name, digest)


@dataclass
class Listing:
    """What the indexes of one state list: ``names[sha]`` is every live name of that object."""

    names: "dict[str, list[str]]"

    def hashes(self) -> "set[str]":
        return set(self.names)


def read_listing(client: SeafileClient, repo_id: str, repo_path: str, indexes: "tuple[repolog.Listed, ...]") -> Listing:
    """Read and hash-check every index the head names.  One that cannot be read is an error: reading it as empty would make everything look unlisted."""
    names: dict[str, list[str]] = {}
    for listed in indexes:
        for name in lists2.read_list(client, repo_id, repo_path, listed.name, listed.sha256):
            parsed = parse_name(name)
            if parsed is None:
                raise SeafileAPIError(f"the index {listed.name} holds {name[:70]!r}, which is not an object name")
            names.setdefault(parsed[0], []).append(name)
    return Listing(names)


def write_index(client: SeafileClient, repo_id: str, repo_path: str, start: int, names: "list[str]") -> repolog.Listed:
    """Upload an index of *names*, read it back, and return what the log records for it."""
    for name in names:
        if parse_name(name) is None:
            raise ValueError(f"not an object name: {name!r}")
    file_name, digest = lists2.write_list(client, repo_id, repo_path, "index", start, names)
    return repolog.Listed(file_name, digest)


# -- the hashes a commit needs ---------------------------------------------------------------------


def manifest_hashes(text: "str | bytes", where: str) -> "set[str]":
    """The SHA-256 of every large file a manifest names.  A manifest that cannot be understood is an error, never "names nothing"."""
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        raise SeafileAPIError(f"the payload manifest of {where} is not valid JSON") from None
    files = data.get("files") if isinstance(data, dict) else None
    if not isinstance(files, list):
        raise SeafileAPIError(f"the payload manifest of {where} has no file list")
    found: set[str] = set()
    for item in files:
        sha = item.get("sha256") if isinstance(item, dict) else None
        if not isinstance(sha, str) or not _HASH.match(sha):
            raise SeafileAPIError(f"the payload manifest of {where} has a bad SHA-256")
        found.add(sha)
    return found


def needed_by(run_git: Any, tips: "list[str]", parent_tips: "list[str]") -> "set[str]":
    """The large-file hashes of every commit reachable from *tips* and not from *parent_tips* (commits the entry makes newly reachable).

    *run_git* is ``git_util.run_git``.  A commit with no manifest needs nothing.  Anything git cannot answer is an error.
    """
    if not tips:
        return set()
    args = ["rev-list", *tips, "--not", *parent_tips]
    out, err, code = run_git(args)
    if code != 0:
        raise SeafileAPIError(f"git rev-list failed while checking large files: {err.decode('utf-8', 'replace').strip()[:200]}")
    commits = out.decode("ascii", "replace").split()
    if not commits:
        return set()
    request = "".join(f"{commit}:{MANIFEST_PATH}\n" for commit in commits).encode("ascii")
    blob, err, code = run_git(["cat-file", "--batch"], input_bytes=request)
    if code != 0:
        raise SeafileAPIError(f"git cat-file failed while checking large files: {err.decode('utf-8', 'replace').strip()[:200]}")
    need: set[str] = set()
    seen: set[str] = set()
    at = 0
    for commit in commits:                    # one record per request, in order: "<oid> blob <size>\n<bytes>\n" or "<spec> missing\n"
        eol = blob.find(b"\n", at)
        if eol < 0:
            raise SeafileAPIError("git cat-file answered fewer records than were asked for")
        header = blob[at:eol].decode("ascii", "replace").split()
        at = eol + 1
        if header[-1] == "missing":
            continue                          # no manifest: this commit has no large files
        if len(header) != 3 or header[1] != "blob" or not header[2].isdigit():
            raise SeafileAPIError(f"the payload manifest of {commit[:12]} is not a file")
        size = int(header[2])
        text = blob[at:at + size]
        at += size + 1
        if header[0] not in seen:
            seen.add(header[0])
            need |= manifest_hashes(text, commit[:12])
    return need


def check_rule(need: "set[str]", listed: "set[str]", lost: "tuple[str, ...]") -> None:
    """Raise :class:`PayloadNotListed` unless every needed hash is listed (or recorded as lost)."""
    missing = sorted(need - listed - set(lost))
    if missing:
        raise PayloadNotListed(
            f"{len(missing)} large file(s) of this push are not in the repository's payload index ({missing[0][:12]}...): "
            "push with 'git seafile-snapshot', which uploads them first"
        )
