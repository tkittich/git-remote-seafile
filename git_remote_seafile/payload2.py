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
import sys
from dataclasses import dataclass, replace
from typing import Any, Iterable, Iterator

from . import freshcopy, later, lists2, repolog, winpaths
from .client import _server_reads, SeafileAPIError, SeafileClient
from .listing import agreed_entries, entries_of, file_sizes, folder_is_there, GONE_FOR_GOOD, holds_the_object, if_gone_for_good, make_again, same_file
from .report import shown

FOLDER = "payload2"
#: What a snapshot run hands to the push it makes: ``git push -o seafile-payload-index=<index file name>:<its SHA-256>`` (the objects and the index are uploaded and read back
#: first).  A push option belongs to that one push: nothing in the environment can outlive it or reach another push.  The index file also carries ``lost``: the large files this
#: run records as lost (an earlier snapshot names them, their bytes are on no server and no disk any more, 3.4), so what is handed over and what is recorded cannot disagree.
PUSH_OPTION = "seafile-payload-index"
#: The path of the manifest in a snapshot commit (the snapshot tool's ``PAYLOAD_MANIFEST``).  Kept here so the helper does not import the tool.
MANIFEST_PATH = ".seafile-payload/manifest.json"
#: The newest manifest format this version understands (the snapshot tool's ``PAYLOAD_FORMAT``)
MANIFEST_FORMAT = 2
#: A name made by 0.12 (``<sha>-<start>-<rand>``), or one an upgrade took in with its old name (``<sha>``, or ``<sha>.gc-<run>`` for a copy a 0.10 cleanup had set aside): start 0.
_NAME = re.compile(r"^([0-9a-f]{64})(?:-(\d+)-[0-9a-f]{8}|\.gc-[0-9a-f]{16})?$")
_HASH = re.compile(r"^[0-9a-f]{64}$")
#: a large file 0.10 stored, or one its retention set aside
OLD_OBJECT = re.compile(r"^[0-9a-f]{64}(?:\.gc-[0-9a-f]{16})?$")


class PayloadNotListed(SeafileAPIError):
    """A ref would point at a commit whose large files no index of the new entry lists."""


def object_name(sha: str, start: int) -> str:
    """A name for a new copy of the object whose SHA-256 is *sha*: never used before, whoever picks it."""
    return f"{sha}-{start}-{os.urandom(4).hex()}"


def require_still_there(client: SeafileClient, repo_id: str, repo_path: str, names: "Iterable[str]", floor: int) -> None:
    """Raise unless every object in *names* started at or above *floor* and is listed on the server now.  Asked as the entry that lists them is written: between the upload and that
    entry a library can be put back, and a cleanup can raise the floor over an upload an earlier run left (design review 2026-12-25)."""
    folders: "dict[str, set[str]]" = {}
    for name in names:
        parsed = parse_name(name)
        if parsed is None or parsed[1] < floor:
            raise PayloadNotListed(f"the large file {name[:24]}... is too old for this repository to take (a cleanup may delete it); run again")
        prefix = parsed[0][:2]
        if prefix not in folders:
            folders[prefix] = {str(e.get("name")) for e in client.list_dir(repo_id, f"{repo_path.rstrip('/')}/{FOLDER}/{prefix}", fresh=True)}
        if name not in folders[prefix]:
            raise PayloadNotListed(f"the large file {name[:24]}... is not on the server (a library restore, or a cleanup, took it); run again")


def parse_name(name: str) -> "tuple[str, int] | None":
    """``(sha256, start)`` of an object name, or ``None`` when it is not one."""
    match = _NAME.match(name)
    return (match.group(1), int(match.group(2) or 0)) if match else None


def object_path(repo_path: str, name: str) -> str:
    return f"{repo_path.rstrip('/')}/{winpaths.repo_rel_path(f'{FOLDER}/{name[:2]}/{name}').raw}"


def handoff_from_options(options: "list[str]") -> "tuple[repolog.Listed, ...]":
    """The indexes a snapshot run handed to this push (its ``-o seafile-payload-index=<name>:<sha256>[,<name>:<sha256>...]``), none without one.  A malformed or repeated option is an
    error: it is never guessed at."""
    values = [o.partition("=")[2] for o in options if o.partition("=")[0] == PUSH_OPTION]
    if not values:
        return ()
    if len(values) > 1:
        raise SeafileAPIError(f"-o {PUSH_OPTION} was given {len(values)} times; one push hands over its indexes once")
    handed = []
    for value in values[0].strip().split(","):
        name, _, digest = value.partition(":")
        if not name or "/" in name or not _HASH.match(digest):
            raise SeafileAPIError(f"-o {PUSH_OPTION} is not '<index file>:<sha256>': {values[0][:60]!r}")
        handed.append(repolog.Listed(name, digest))
    return tuple(handed)


def lost_in(body: "dict[str, object]") -> "tuple[str, ...]":
    """The hashes an index file records as lost (none when it has no ``lost``).  Anything that is not a list of SHA-256 is an error."""
    found = body.get("lost", [])
    if not isinstance(found, list) or not all(isinstance(h, str) and _HASH.match(h) for h in found):
        raise lists2.DamagedList("an index file's lost list is not a list of SHA-256")
    return tuple(sorted(set(found)))


@dataclass
class Listing:
    """What the indexes of one state list: ``names[sha]`` is every live name of that object."""

    names: "dict[str, list[str]]"

    def hashes(self) -> "set[str]":
        return set(self.names)


def has_whole_copy(client: SeafileClient, repo_id: str, listed: "dict[str, dict[str, Any] | None]", sha: str, *, same_as: "dict[str, Any] | None" = None) -> bool:
    """Whether any listed copy in *listed* (``{path: entry or None}``) is whole: either the same server file as *same_as*, or read and confirmed to hold *sha*."""
    if same_as is not None and any(same_file(same_as, entry) for entry in listed.values()):
        return True
    for path, entry in listed.items():
        if entry is not None and holds_the_object(client, repo_id, path, sha):
            return True
    return False


def find_whole_copies(client: SeafileClient, repo_id: str, base: str, wanted: "set[str]") -> "dict[str, dict[str, int]]":
    """One whole copy of each *wanted* large file found under ``payload2/<prefix>``, as ``{fan-out folder: {name: size}}``.

    Uses :func:`agreed_entries` for folder listings and :func:`holds_the_object` for bytes so a damaged copy is never taken for the file."""
    found: "dict[str, dict[str, int]]" = {}
    for prefix in sorted({sha[:2] for sha in wanted}):
        folder = f"{base}/{FOLDER}/{prefix}"
        for name, size in sorted(file_sizes(agreed_entries(client, repo_id, folder)).items()):
            held = {leaf[:64] for leaf in found.get(prefix, ())}
            if parse_name(name) is not None and name[:64] in wanted - held and holds_the_object(client, repo_id, f"{folder}/{name}", name[:64]):
                found.setdefault(prefix, {})[name] = size
    return found


def read_listing(client: SeafileClient, repo_id: str, repo_path: str, indexes: "tuple[repolog.Listed, ...]", *, again: "str | None" = "run the same command again") -> Listing:
    """Read and hash-check every index the head names.  One that cannot be read is an error: reading it as empty would make everything look unlisted.
    A damaged one is said with the way out, and then to do *again* what stopped (``None``: the caller says it)."""
    names: dict[str, list[str]] = {}
    for listed in indexes:
        try:
            for sha, name in _names_in(listed.name, lists2.read_list(client, repo_id, repo_path, listed.name, listed.sha256)):
                names.setdefault(sha, []).append(name)
        except lists2.DamagedList as damaged:
            raise damaged if again is None else lists2.DamagedList(lists2.way_on(damaged, again)) from damaged
    return Listing(names)


def _names_in(index: str, names: "list[str]") -> "Iterator[tuple[str, str]]":
    """``(hash, name)`` of each object name an index holds."""
    for name in names:
        parsed = parse_name(name)
        if parsed is None:
            raise lists2.DamagedList(f"the index {index} holds {name[:70]!r}, which is not an object name")
        yield parsed[0], name


def require_entries(name: str, body: "dict[str, Any]") -> None:
    """``DamagedList`` when what the list file *name* holds is not what the readers of its kind take.  Not an index's ``lost``: only the push that made it reads that."""
    if name.startswith("index-"):
        for _entry in _names_in(name, body["names"]):
            pass
    elif name.startswith("seen-"):
        lists2.tips_of(name, body["names"])


def names_judged(client: SeafileClient, repo_id: str, repo_path: str, item: "repolog.Listed | repolog.Retired") -> "list[str]":
    """The names in the list file *item*, judged as ``repair`` judges it."""
    body = lists2.read_body(client, repo_id, repo_path, item.name, item.sha256)
    require_entries(item.name, body)
    return list(body["names"])


def write_index(client: SeafileClient, repo_id: str, repo_path: str, start: int, names: "list[str]", lost: "tuple[str, ...] | list[str]" = ()) -> repolog.Listed:
    """Upload an index of *names* (and the hashes this run records as *lost*), read it back, and return what the log records for it."""
    for name in names:
        if parse_name(name) is None:
            raise ValueError(f"not an object name: {name!r}")
    file_name, digest = lists2.write_list(client, repo_id, repo_path, "index", start, names, {"lost": sorted(set(lost))} if lost else None)
    return repolog.Listed(file_name, digest)


#: Most names one index file holds: about 8 MB at 100,000 names, far below the 64 MiB a reader accepts, so a vault of any size can be indexed (round 3, L40: one index of ~600,000 names could no longer be read)
MAX_NAMES_PER_INDEX = 100_000


def write_indexes(client: SeafileClient, repo_id: str, repo_path: str, start: int, names: "list[str]", lost: "tuple[str, ...] | list[str]" = ()) -> "list[repolog.Listed]":
    """``write_index`` for any number of names, in as many index files as the size limit needs (none for no names and nothing *lost*; the first one carries *lost*)."""
    ordered = sorted(names)
    chunks = [ordered[i:i + MAX_NAMES_PER_INDEX] for i in range(0, len(ordered), MAX_NAMES_PER_INDEX)] or ([[]] if lost else [])
    return [write_index(client, repo_id, repo_path, start, chunk, lost if n == 0 else ()) for n, chunk in enumerate(chunks)]


#: The one folder of a repository that temporaries go in, named ``<start>-<anything>``.  Nothing outside it is ever swept by a name's
#: shape: at a repository that is the library's root the top level is the person's own files (W184).
TEMP_FOLDER = "grs-tmp"


def copy_under_new_names(client: SeafileClient, repo_id: str, base: str, source_root: str, candidates: "dict[str, dict[str, int]]",
                         start: int) -> "tuple[list[str], int]":
    """Copy existing large-file objects to names nobody has used, inside the library; ``(the new names, how many were skipped)``.

    A file that exists but that no entry names may have its delete on its way, so it is never named as it is (design 3.8: acting by name after a
    judgment).  *candidates* is ``{fan-out folder: {name: size}}`` of files under *source_root*.  Each is copied (server side, metadata only) into a folder
    this run makes, renamed there to ``<sha>-<start>-<random>``, and moved into ``payload2/<fan-out folder>``; only a copy that a fresh listing shows at
    the original's size is returned.  *start* is the number of the entry that will name the copies, so a sweep that has raised the floor cannot take
    them first.  The originals are not touched."""
    stage = f"{base}/{TEMP_FOLDER}/{start}-{os.urandom(4).hex()}"
    adopted: list[str] = []
    skipped = 0

    def new_name(old: str) -> str:
        parsed = parse_name(old)
        assert parsed is not None
        return f"{parsed[0]}-{start}-{os.urandom(4).hex()}"

    todo = sorted(candidates.items())
    for at, (prefix, found) in enumerate(todo):
        done, short = freshcopy.copy_to_fresh_names(client, repo_id, stage=stage, source=f"{source_root}/{prefix}", target=f"{base}/{FOLDER}/{prefix}", names=found, new_name=new_name)
        adopted += list(done.values())
        if short:          # no caller goes on without every copy
            skipped = short + sum(len(rest) for _prefix, rest in todo[at + 1:])
            break
    if candidates:
        freshcopy.remove_stage(client, repo_id, stage)
    return adopted, skipped


# -- the hashes a commit needs ---------------------------------------------------------------------


def _refuse_later(manifest: "dict[str, Any]", where: str) -> None:
    fmt, needed = manifest.get("format"), manifest.get("min_git_remote_seafile")
    if isinstance(fmt, int) and fmt > MANIFEST_FORMAT:
        raise repolog.NewerFormat(f"the payload manifest of {where} is in format {fmt}: upgrade git-remote-seafile to use this snapshot")
    if later.asks_for_newer(needed):
        raise repolog.NewerFormat(f"the payload manifest of {where} needs git-remote-seafile {shown(str(needed)[:40])} or newer: upgrade git-remote-seafile to use this snapshot")


def manifest_hashes(text: "str | bytes", where: str) -> "set[str]":
    """The SHA-256 of every large file a manifest names.  A manifest that cannot be understood is an error, never "names nothing".

    One of a later format, or that asks for a later version, is ``NewerFormat`` whatever else is in it: it may name its files elsewhere too, and a push would pass with files missing."""
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        raise SeafileAPIError(f"the payload manifest of {where} is not valid JSON") from None
    if isinstance(data, dict):
        _refuse_later(data, where)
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


def _entries(tree: bytes, width: int) -> "Iterator[tuple[bytes, tuple[bytes, str]]]":
    """``(name, (mode, id))`` of each entry of a raw git tree: ``<mode> <name>\\0<id>``, the id in *width* bytes."""
    at = 0
    while at < len(tree):
        end = tree.index(b"\0", at)
        mode, _, name = tree[at:end].partition(b" ")
        yield name, (mode, tree[end + 1:end + 1 + width].hex())
        at = end + 1 + width


_TREES_AT_ONCE = 1000          # git's whole answer is held in memory: 3,000 folders of 1,000 names took 264 MB


def _trees(run_git: Any, specs: "list[str]") -> "Iterator[dict[bytes, tuple[bytes, str]]]":
    """What each of *specs* (a tree) holds, ``{name: (mode, id)}``, in one process for a thousand.  One that git cannot read, or that is no tree, is an error."""
    for start in range(0, len(specs), _TREES_AT_ONCE):
        part = specs[start:start + _TREES_AT_ONCE]
        said, err, code = run_git(["cat-file", "--batch"], input_bytes="".join(f"{s}\n" for s in part).encode("ascii"))
        at = 0
        for spec in part:          # "<id> tree <size>\n<entries>\n", or "<spec> missing\n"
            eol = said.find(b"\n", at)
            header = said[at:eol].split() if eol >= 0 else []
            if code != 0 or len(header) != 3 or header[1] != b"tree" or not header[2].isdigit():
                raise SeafileAPIError(f"git could not read {spec[:12]} while checking large files ('git fsck' says what is damaged): {err.decode('utf-8', 'replace').strip()[:200]}")
            size = int(header[2])
            yield dict(_entries(said[eol + 1:eol + 1 + size], len(header[0]) // 2))
            at = eol + size + 2


def unread_manifest(run_git: Any, commits: "list[str]") -> "str | None":
    """The first of *commits* whose tree lists a payload manifest, or ``None``: for those of which git said "missing", which it also says for one that is there and damaged (W518).

    Two processes for a thousand commits: a git that writes a line on its error output at every start (a trace, a warning) would otherwise cost one or more for each."""
    folder, _, name = MANIFEST_PATH.rpartition("/")
    held = []
    for commit, root in zip(commits, _trees(run_git, [f"{c}^{{tree}}" for c in commits]), strict=True):
        mode, oid = root.get(folder.encode("ascii"), (b"", ""))
        if mode == b"40000":          # a folder: a file or a submodule of that name holds no manifest
            held.append((commit, oid))
    for (commit, _oid), inside in zip(held, _trees(run_git, [oid for _c, oid in held]), strict=True):
        if name.encode("ascii") in inside:
            return commit
    return None


def needed_by(run_git: Any, tips: "list[str]", parent_tips: "list[str]", unreadable: "list[str] | None" = None) -> "set[str]":
    """The large-file hashes of every commit reachable from *tips* and not from *parent_tips* (commits the entry makes newly reachable).

    *run_git* is ``git_util.run_git``.  A commit with no manifest needs nothing.  Anything git cannot answer is an error, and so is a manifest that makes no
    sense, unless the caller passes *unreadable*: the reason of each such manifest is then added there, once, and what only it names is left out.
    A later version's manifest is ``NewerFormat`` in every case: it makes sense, to a later version.
    """
    if not tips:
        return set()
    # The commits the entry makes newly reachable, and the commits the refs now point at (a ref may be moved or created onto a commit that was
    # reachable already, whose payload a cleanup has taken out of use).
    commits: list[str] = []
    seen_commits: set[str] = set()          # a set: a list membership test made this quadratic in the number of commits
    ranges = ((["rev-list", "--stdin"], [*tips, *(f"^{p}" for p in parent_tips)]), (["rev-list", "--no-walk", "--stdin"], tips))          # on stdin: a command line is too short for many refs
    for args, revs in ranges:
        out, err, code = run_git(args, input_bytes="".join(f"{r}\n" for r in revs).encode("ascii"))
        if code != 0:
            raise SeafileAPIError(f"git rev-list failed while checking large files: {err.decode('utf-8', 'replace').strip()[:200]}")
        for c in out.decode("ascii", "replace").split():
            if c not in seen_commits:
                seen_commits.add(c)
                commits.append(c)
    if not commits:
        return set()
    request = "".join(f"{commit}:{MANIFEST_PATH}\n" for commit in commits).encode("ascii")
    blob, err, code = run_git(["cat-file", "--batch"], input_bytes=request)
    if code != 0:
        raise SeafileAPIError(f"git cat-file failed while checking large files: {err.decode('utf-8', 'replace').strip()[:200]}")
    need: set[str] = set()
    seen: set[str] = set()
    none: list[str] = []
    at = 0
    for commit in commits:                    # one record per request, in order: "<oid> blob <size>\n<bytes>\n" or "<spec> missing\n"
        eol = blob.find(b"\n", at)
        if eol < 0:
            raise SeafileAPIError("git cat-file answered fewer records than were asked for")
        header = blob[at:eol].decode("ascii", "replace").split()
        at = eol + 1
        if header[-1] == "missing":
            none.append(commit)          # no manifest: this commit has no large files (looked at again below)
            continue
        if len(header) != 3 or not header[2].isdigit():
            raise SeafileAPIError(f"git cat-file gave an answer that cannot be read for the payload manifest of {commit[:12]}")
        size = int(header[2])
        text = blob[at:at + size]
        at += size + 1
        if header[0] not in seen:
            seen.add(header[0])
            try:
                if header[1] != "blob":
                    raise SeafileAPIError(f"the payload manifest of {commit[:12]} is not a file")
                need |= manifest_hashes(text, commit[:12])
            except SeafileAPIError as exc:
                if unreadable is None:
                    raise
                unreadable.append(str(exc))
    if none and err.strip() and (damaged := unread_manifest(run_git, none)):          # git says why it could not read one on its error output only
        raise SeafileAPIError(f"the payload manifest of {damaged[:12]} is there and git could not read it: {err.decode('utf-8', 'replace').strip()[:200]}")
    return need


def check_rule(need: "set[str]", listed: "set[str]", lost: "tuple[str, ...]") -> None:
    """Raise :class:`PayloadNotListed` unless every needed hash is listed (or recorded as lost)."""
    missing = sorted(need - listed - set(lost))
    if missing:
        raise PayloadNotListed(
            f"{len(missing)} large file(s) of this push are not in the repository's payload index ({missing[0][:12]}...): "
            "push with 'git seafile-snapshot', which uploads them first; if that is what pushed, a cleanup or a repair took them out of the index while it ran: run it again"
        )


# -- one run's view of the repository's large files ------------------------------------------------


def object_folder(repo_path: str, sha: str) -> str:
    return f"{repo_path.rstrip('/')}/{FOLDER}/{sha[:2]}"


def deleted_folder(client: SeafileClient, repo_id: str, repo_path: str, named: "set[str]", adding: "set[str]") -> "str | None":
    """What to say when storing the hashes *adding* would make a folder again that somebody deleted with large files in it that the repository still names (*named*), or ``None``.

    The library's trash does not list a deleted folder once one of that name exists again (F40), so the upload took the way back away and reported success.  What *adding* brings back itself is no
    reason to stop: a run that has every file of the folder mends it."""
    if not named:
        return None
    others = named - adding
    base = f"{repo_path.rstrip('/')}/{FOLDER}"
    if folder_is_there(client, repo_id, base):
        there = {str(e.get("name")) for e in entries_of(client, repo_id, base)}
        if GONE_FOR_GOOD in there:          # looked for first: one that nobody needed stayed, and agreed to a deletion of months later (review of W635)
            given_up = {sha for sha in others if sha[:2] not in there}
            print(make_again(client, repo_id, base, {sha[:2] for sha in given_up}, len(given_up)), flush=True)
            return None
        gone = {sha[:2] for sha in adding} - there
        others = {sha for sha in others if sha[:2] in gone}
        folders = [f"{base}/{prefix}" for prefix in sorted({sha[:2] for sha in others})]
    else:
        folders = [base]
    if not others:
        return None
    return (f"the folder {folders[0]}{f' and {len(folders) - 1} more like it' if len(folders) > 1 else ''} was deleted, with {len(others)} large file(s) that snapshots here still name and this run does not have: "
            f"restore it from the library's trash ({if_gone_for_good(base)})")


def not_there(client: SeafileClient, repo_id: str, repo_path: str, named: "Iterable[str]") -> "dict[str, str]":
    """``{hash: a name of it}`` for each large file of which no name in *named* is in its folder with bytes in it.  Names and "not empty" only: an index says no size."""
    folders: "dict[str, set[str]]" = {}
    for name in named:
        folders.setdefault(name[:2], set()).add(name)
    there = {str(e.get("name")) for e in entries_of(client, repo_id, f"{repo_path.rstrip('/')}/{FOLDER}")} if folders else set()          # all of it gone: one answer, not three questions for each
    prefixes = sorted(folders)
    listed = _server_reads([p for p in prefixes if p in there], lambda prefix: file_sizes(client.list_dir(repo_id, f"{repo_path.rstrip('/')}/{FOLDER}/{prefix}", fresh=True), folders[prefix]))
    held = {name[:64] for sizes in listed for name, size in sizes.items() if size}
    return {name[:64]: name for prefix in prefixes for name in sorted(folders[prefix]) if name[:64] not in held}


class Session:
    """What a snapshot run knows about the repository's large files: the live names, and the names this run has uploaded and read back.

    A name enters ``fresh`` only after its upload was read back at the right size; nothing names it until the index of this run is written
    and a push puts that index in an entry.  An upload left by an earlier run is never adopted (3.4): it may have been named once, retired, and
    have a delete on its way.
    """

    def __init__(self, client: SeafileClient, repo_id: str, repo_path: str) -> None:
        self.client, self.repo_id, self.repo_path = client, repo_id, repo_path.rstrip("/")
        head = repolog.read_head(client, repo_id, self.repo_path)
        #: ``None`` for a repository with no log (the old layout, readable only).
        self.head = head
        self.start = 0 if head is None else head.top + 1
        self.listing = Listing({}) if head is None else read_listing(client, repo_id, self.repo_path, head.state.indexes)
        self.lost: tuple[str, ...] = () if head is None else head.state.lost
        self.fresh: dict[str, str] = {}
        self.indexes: "tuple[repolog.Listed, ...]" = ()
        #: Hashes of an earlier, unpushed snapshot that no copy and no source can supply any more: recorded in the entry of the push (3.4).
        self.newly_lost: set[str] = set()
        #: Hashes this run uploaded again although an index lists a name for them (that name was damaged or gone): the new copy needs an entry
        #: even when the run has no commit to push (EDGE_CASES W13).
        self.replaced: set[str] = set()
        self._retired_cache: "dict[str, list[str]]" = {}
        #: retired lists that could not be asked for (``{name: why}``): while there is one, "no copy was found" is not an answer
        self.unread: "dict[str, str]" = {}

    def names_for(self, sha: str) -> "list[str]":
        """Every name that may hold the object: this run's copy first, then the live ones."""
        names = [self.fresh[sha]] if sha in self.fresh else []
        return names + [n for n in self.listing.names.get(sha, []) if n not in names]

    def retired_names_for(self, sha: str) -> "list[str]":
        """Names of the object that a cleanup took out of use and that are still on the server (a month for large files).

        Read from the retired lists the head names.  This is a search for a second chance, so it never raises: a list that is damaged is said and
        skipped, and one that could not be asked for is said and kept in ``unread``, so that a caller does not take "not found" for an answer."""
        if self.head is None:
            return []
        found: list[str] = []
        prefix = f"{FOLDER}/{sha[:2]}/{sha}"
        for item in self.head.state.retired:
            if item.name in self.unread:
                continue
            if item.name not in self._retired_cache:          # one download per list for the whole run, not one per missing object
                try:
                    self._retired_cache[item.name] = self._read_retired(item)
                except (SeafileAPIError, OSError, repolog.LogError) as exc:          # LogError: a list of a newer format (round 10 review, F2) is not read, and not raised
                    sys.stderr.write(f"Warning: the retired list {item.name} could not be read ({exc}), so copies it names are not looked at\n")
                    self.unread[item.name] = str(exc)
                    continue
            for path in self._retired_cache[item.name]:
                if path.startswith(prefix) and parse_name(path.rsplit("/", 1)[-1]) is not None:
                    found.append(path.rsplit("/", 1)[-1])
        return found

    def _read_retired(self, item: repolog.Retired) -> "list[str]":
        """What one retired list names; nothing when it is damaged (said: it cannot hold the run up for ever) or was forgotten since this run began (its files are deleted too)."""
        assert self.head is not None
        names: "list[str]" = []
        why: "list[str]" = []

        def damaged(state: repolog.State) -> "set[str]":
            if all(r.name != item.name for r in state.retired):
                return set()
            try:
                names[:] = lists2.read_list(self.client, self.repo_id, self.repo_path, item.name, item.sha256)
            except lists2.DamagedList as exc:
                why.append(str(exc))
                return {item.name}
            return set()

        if repolog.settled(self.client, self.repo_id, self.repo_path, self.head, damaged)[1]:
            sys.stderr.write(f"Warning: a retired list is damaged ({why[-1]}), so copies it names are not looked at\n")
        return names

    def held(self, wanted: "dict[str, int | None]") -> "dict[str, int]":
        """``{sha: size}`` of the objects among *wanted* (``sha -> expected size or None``) that a listed name holds, and the size it holds.

        Lists only the fan-out folders the hashes fall in (at most 256).  When several names exist, one at the expected size wins.
        """
        out: dict[str, int] = {}
        for prefix in sorted({sha[:2] for sha in wanted}):
            folder = f"{self.repo_path}/{FOLDER}/{prefix}"
            try:
                sizes = file_sizes(self.client.list_dir(self.repo_id, folder, fresh=True), {n for sha in wanted if sha[:2] == prefix for n in self.names_for(sha)})
            except SeafileAPIError as exc:
                raise SeafileAPIError(f"listing {folder}: {exc}", http_status=exc.http_status) from exc
            for sha in wanted:
                if sha[:2] != prefix:
                    continue
                for name in self.names_for(sha):
                    size = sizes.get(name)
                    if size is not None and (sha not in out or size == wanted[sha]):
                        out[sha] = size
        return out

    def deleted_folder(self, adding: "set[str]") -> "str | None":
        """:func:`deleted_folder` for what this run read of the repository."""
        return deleted_folder(self.client, self.repo_id, self.repo_path, self.listing.hashes() - set(self.lost) - self.newly_lost, adding)

    def note_uploaded(self, sha: str, name: str) -> None:
        self.fresh[sha] = name
        if self.listing.names.get(sha) or sha in self.lost:          # a listed name made good again, or bytes recorded as lost found again: either needs an entry even with no push
            self.replaced.add(sha)

    def list_replacements(self, *, all_uploads: bool = False) -> bool:
        """Write one entry that lists this run's index when it holds a replacement of a listed name and no push has listed it yet.

        *all_uploads*: also when it holds an upload the log says nothing of.  For a run whose snapshot the remote already has: no push comes, so whatever it had to upload is a large file that
        snapshot names and no index does (a rebuilt index lists only what was still there), and nothing else would ever list it (W493).

        Returns whether an entry was written.  Nothing else is changed by it: no ref moves, no name leaves an index."""
        if not (self.fresh if all_uploads else self.replaced):
            return False
        listed = self.make_indexes()
        if not listed:
            return False
        head = repolog.read_head(self.client, self.repo_id, self.repo_path)
        if (head is None or head.seq < 0) and self.head is not None and self.head.seq >= 0:          # one empty listing of ``log``: not "nothing was pushed yet" (W775)
            raise PayloadNotListed("the repository had a log when this run began and it cannot be seen now")
        if head is None or head.seq < 0 or all(item in head.state.indexes for item in listed):
            return False

        def change(state: "repolog.State | None") -> "repolog.State":
            if state is None:
                raise PayloadNotListed("the repository has no log to list a repaired large file in")
            fresh = tuple(item for item in listed if item not in state.indexes)
            if not fresh:
                return state
            require_still_there(self.client, self.repo_id, self.repo_path, self.fresh.values(), state.floor)
            return replace(state, indexes=state.indexes + fresh, lost=tuple(h for h in state.lost if h not in self.fresh))          # uploaded again: no longer lost

        repolog.commit(self.client, self.repo_id, self.repo_path, change, started_from=repolog.start_of(self.head if self.head is not None else head))          # the entry this session began from, not the one read a moment ago (round 3)
        return True

    def make_indexes(self) -> "tuple[repolog.Listed, ...]":
        """Write the index of this run's uploads once, and give it back for the push (nothing when nothing was uploaded)."""
        if not self.indexes and (self.fresh or self.newly_lost):
            self.indexes = tuple(write_indexes(self.client, self.repo_id, self.repo_path, self.start, sorted(self.fresh.values()), sorted(self.newly_lost)))
        return self.indexes


_SESSIONS: "dict[tuple[str, str], Session]" = {}


def session(client: SeafileClient, repo_id: str, repo_path: str) -> Session:
    """The run's session for this repository (made on first use)."""
    key = (repo_id, repo_path.rstrip("/"))
    found = _SESSIONS.get(key)
    if found is None:
        found = _SESSIONS[key] = Session(client, repo_id, repo_path)
    return found


def reset() -> None:
    """Forget every session: a run is over, or the next one must read the repository afresh."""
    _SESSIONS.clear()
