"""A push to a repository in format 2: the pack goes up under a name used once, and one log entry moves the refs.

No lock, no ref files, nothing deleted.  What the push decided from (the head it read) is checked again against
whatever head it ends up writing on: a ref that has moved meanwhile is refused with "fetch first" and the others go
through, and a pack that left objects out because the remote had them is built again when the remote may no longer
have them (DESIGN_0.12_REDESIGN.md 3.1, 3.3, 3.6.7).

A push whose reply cannot be read back is reported as an error that says it may have been made: never as ok.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from . import fence2, payload2, remote2, repolog
from .client import SeafileAPIError, UploadCorruptedError, status_of
from .config import remote_cap_key
from .diagnose import MIB, PACK_HEADROOM, size_refusal, split_cap_bytes
from .git_util import (
    HEX_SHA_RE, GitError, GitStopped, create_packfiles, filter_existing_objects, get_git_dir, get_objects_to_push, is_ancestor, push_staging, remove_tree, rev_parse,
    run_git,
)
from .listing import file_sizes
from .refs import is_valid_ref_name
from .units import format_bytes

if TYPE_CHECKING:
    from .client import SeafileClient

#: How often the pack is built again because the remote may no longer have what it left out.
REBUILDS = 3
#: How often one pack file goes up again, under a new name, after the server stored it wrongly.
UPLOAD_TRIES = 3

_FORMAT_OF_WIDTH = {40: "sha1", 64: "sha256"}


@dataclass(frozen=True)
class Update:
    dst: str
    local: "str | None"          # the new value; None deletes the ref
    expected: "str | None"       # the value the decision was made on; None: the ref did not exist
    force: bool = False
    leased: bool = False


class PackTooBig(SeafileAPIError):
    """The server (or a proxy in front of it) refused an upload for its size: ``size`` bytes, ``status`` ``"413"`` or ``"reset"``."""

    def __init__(self, size: int, status: str, cause: BaseException) -> None:
        super().__init__(str(cause), http_status=status_of(cause))
        self.size, self.status, self.cause = size, status, cause


#: How often the pack is built again, smaller, after the server refused one for its size.
MAX_PACK_SPLITS = 6


class _Rebuild(Exception):
    """The remote may no longer have an object the pack left out."""


class _NothingToWrite(repolog.NothingToWrite):
    """Every ref this push meant to change has moved since it decided."""


def payload_parents(base: "repolog.State") -> "list[str]":
    """The tips whose large files a push may take as already there: the repository's refs **except the ones recorded as broken**, whose history is not known to be whole (round 8, R5-9b: a branch
    started from a broken one's older commit must not have that commit's files taken on trust)."""
    return sorted({v for n, v in base.refs.items() if v and n not in base.broken})


def _clashing_ref(name: str, refs: "dict[str, str]") -> "str | None":
    """A ref that cannot exist beside *name*: git keeps refs as files, so ``refs/heads/a`` and ``refs/heads/a/b`` are never both there."""
    for other in refs:
        if other != name and (other.startswith(name + "/") or name.startswith(other + "/")):
            return other
    folded = name.casefold()
    for other in refs:
        if other != name and (other.casefold() == folded or other.casefold().startswith(folded + "/") or folded.startswith(other.casefold() + "/")):
            return other                                           # a clone on Windows or macOS keeps both as one file: a new ref may not differ from an old one only in case
    return None


def _decide(helper: Any, state: "repolog.State | None", specs: list[str],
            resolved_sources: "dict[str, str | None] | None" = None) -> "tuple[list[Update], dict[str, str]]":
    """``(updates, {ref: reason it is refused})`` for the specs, judged against *state* and writing nothing.

    A forced update, and any delete, replaces only the value **git listed** (``helper._advertised``), as ``git-receive-pack`` does ("cannot lock ref"): a commit that
    landed since the listing is one nobody chose to drop.  An unforced update may go on from a newer value it holds (nothing is lost), but does not bring back a ref
    that was deleted since."""
    refs = {} if state is None else state.refs
    if helper._advertised is None:          # driven without a listing: the first look is the listing, also when the pack is built again
        helper._advertised = dict(refs)
    updates: list[Update] = []
    refused: dict[str, str] = {}
    held = dict(refs)          # the refs as this push would leave them: a name may not sit inside another of the same push either
    for spec in sorted(specs, key=lambda s: not s.startswith((":", "+:"))):          # deletions first: they make room
        parsed = helper._split_spec(spec)
        if parsed is None:
            continue
        force, src, dst = parsed
        leased = dst in helper.cas_expect
        remote, listed = refs.get(dst), helper._advertised.get(dst)
        if leased and (remote or "") != helper.cas_expect[dst]:
            refused[dst] = "stale info"
            continue
        if not src:
            if remote is None:
                refused[dst] = "remote ref does not exist"
            elif not leased and remote != listed:
                refused[dst] = _moved(dst, remote)
            else:
                updates.append(Update(dst, None, remote, force, leased))
                held.pop(dst, None)
            continue
        local = resolved_sources[src] if resolved_sources is not None and src in resolved_sources else rev_parse(src)
        if not local:
            refused[dst] = "local ref does not exist"
            continue
        kind = _object_type(local) if dst.startswith("refs/heads/") else "commit"
        if kind != "commit":          # git's own receive-pack refuses it; a branch that is a tree or a blob makes every clone --mirror fail (round 12, P1-1: class J)
            refused[dst] = f"a branch must point at a commit, and this is a {kind or 'object that git cannot read'}"
            continue
        if (force or remote is None) and not leased and remote != listed and remote != local:
            refused[dst] = _moved(dst, remote)
            continue
        clash = _clashing_ref(dst, held) if remote is None else None
        if clash is not None:
            refused[dst] = (f"{dst} cannot be created: {clash} exists, and two names that differ only in case collide on Windows and macOS" if clash.casefold() == dst.casefold()
                             else f"{dst} cannot be created: {clash} exists, and a branch or tag cannot be inside another")
            continue
        wanted = None if state is None else state.object_format
        if wanted is not None and _FORMAT_OF_WIDTH.get(len(local)) != wanted:          # the log's own record: it holds even when every ref is gone
            refused[dst] = (f"the remote repository holds {wanted} objects and this repository is "
                            f"{_FORMAT_OF_WIDTH.get(len(local), '?')}; push to a remote of the same object format")
            continue
        if remote and remote != local and dst.startswith("refs/tags/") and not force and not leased:
            refused[dst] = "already exists"          # made meanwhile: git refused this before it asked, had it been there
            continue
        if remote and not force and not leased:
            if not HEX_SHA_RE.fullmatch(remote):
                refused[dst] = "fetch first"
                continue
            try:
                if not is_ancestor(remote, local):
                    refused[dst] = "non-fast-forward"
                    continue
            except GitStopped as exc:
                refused[dst] = f"{exc}; push again"
                continue
            except GitError:
                refused[dst] = "fetch first"      # the remote's value is a commit this clone does not have
                continue
        updates.append(Update(dst, local, remote, force, leased))
        held[dst] = local
    return updates, refused


def _judge(helper: Any, head: "repolog.Head | None", specs: list[str], reported: set[str], proto_error: Callable[[str, object], None],
           prepare: "Callable[[], bool]" = lambda: True,
           resolved_sources: "dict[str, str | None] | None" = None) -> "tuple[list[Update], dict[str, str]] | None":
    """What a push of *specs* would be refused for, said; ``(what would be written, what was refused)``, or ``None`` when nothing of it goes ahead.

    The **one** list of reasons, for a push and for ``push --dry-run``: a preview with its own list answered ``ok`` to a push that was then refused (scan V6).
    It writes nothing; *prepare* is what only a real push does before the refs are judged.
    """
    from . import doctor2

    refusal = None
    if head is not None and head.state.write > repolog.WRITE_SUPPORTED:          # refused here, before anything is uploaded or written
        refusal = (f"this repository was written by a newer git-remote-seafile (it asks writers for version {head.state.write}); this one can only read it: "
                   "upgrade git-remote-seafile to push")
    elif head is None and (taken := doctor2.taken_here(helper.client, helper.repo_id, helper.repo_path)) is not None:          # before *prepare*, which would write the fence into the store
        refusal = taken
    elif not prepare():
        return None
    elif head is not None:
        found = fence2.strays(helper.client, helper.repo_id, helper.repo_path, head.state.taken_in)
        if found:
            refusal = (f"{fence2.waiting_text(found)}; "
                       "it has to be taken in before anything else is pushed: run 'git-remote-seafile upgrade <url>'")
    if refusal is not None:
        for spec in specs:
            dst = helper._spec_destination(spec)
            proto_error(dst, refusal)
            reported.add(dst)
        return None
    updates, refused = _decide(helper, None if head is None else head.state, specs, resolved_sources=resolved_sources)
    for dst, why in refused.items():
        if dst not in reported:          # a rebuilt push judges the same specs again
            proto_error(dst, why)
            reported.add(dst)
    if bool(getattr(helper, "atomic", False)) and refused:
        _fail_all(specs, helper, refused, proto_error, reported)
        return None
    return updates, refused


def dry_run(helper: Any, specs: list[str], proto_error: Callable[[str, object], None]) -> None:
    """The ``ok`` and ``error`` lines a push would give, with nothing written."""
    judged = _judge(helper, remote2.read_log(helper), specs, set(), proto_error)
    for upd in judged[0] if judged else []:
        sys.stdout.write(f"ok {upd.dst}\n")


def _tips_still_reachable(tips: "set[str]", state: repolog.State) -> bool:
    """Whether every commit the pack left out is still reached by a ref of *state*, judged with this clone's objects."""
    values = _sound_values(state)
    local = {v for v in values if _have(v)}
    for tip in tips:
        if tip in values:
            continue
        try:
            # A tag object is held only by a ref that names it: "ancestor" asks about the commit it points at.
            if _object_type(tip) != "commit" or not any(is_ancestor(tip, v) for v in local):
                return False
        except GitError:
            return False
    return True


def _sound_values(state: "repolog.State | None") -> "set[str]":
    """What the refs point at, leaving out the refs recorded as broken: a push may not lean on objects the repository may lack (design 3.6.7)."""
    if state is None:
        return set()
    return {v for n, v in state.refs.items() if v and n not in state.broken}


def _object_type(sha: str) -> "str | None":
    out, _err, code = run_git(["cat-file", "-t", sha])
    return out.decode("ascii", "replace").strip() if code == 0 else None


def _have(sha: str) -> bool:
    return run_git(["cat-file", "-e", sha])[2] == 0


def _upload_one(helper: Any, folder: str, pack_path: Path, idx_path: Path, stem: str, start: int) -> repolog.Pack:
    return upload_pack(helper.client, helper.repo_id, folder, pack_path, idx_path, stem, start)


def upload_pack(client: SeafileClient, repo_id: str, folder: str, pack_path: Path, idx_path: Path, stem: str, start: int) -> repolog.Pack:
    """Upload a pack and its index under a name nobody has used, and check the server lists both at the right size."""
    helper = type("Target", (), {"repo_id": repo_id})()
    size, idx_size = pack_path.stat().st_size, idx_path.stat().st_size
    digest = _sha256(pack_path)
    last: "Exception | None" = None
    for _try in range(UPLOAD_TRIES):
        name = f"pack-{stem}-{start}-{os.urandom(4).hex()}"
        sys.stderr.write(f"Note: uploading packfile {name[:13]} ({format_bytes(size)})...\n")
        sys.stderr.flush()
        try:
            # Index first: every reader keys on the pack's name, so a push that stops between the two leaves an inert index.
            client.upload_file(helper.repo_id, folder, f"{name}.idx", idx_path, replace=False)
            client.upload_file(helper.repo_id, folder, f"{name}.pack", pack_path, replace=False)
            sizes = file_sizes(client.list_dir(helper.repo_id, folder, fresh=True), (f"{name}.pack", f"{name}.idx"))
        except UploadCorruptedError as exc:
            last = exc                 # stored with other bytes: the name stays an orphan nobody reads
            continue
        except SeafileAPIError as exc:
            status = size_refusal(exc, size)
            if status is not None:
                raise PackTooBig(size, status, exc) from exc          # the caller builds smaller packs
            raise
        if sizes.get(f"{name}.pack") == size and sizes.get(f"{name}.idx") == idx_size:
            return repolog.Pack(f"{name}.pack", size, digest)
        last = SeafileAPIError(f"the server does not list {name}.pack at {size} bytes and {name}.idx at {idx_size} after the upload")
    raise SeafileAPIError(f"the pack could not be stored correctly after {UPLOAD_TRIES} tries: {last}")


def _sha256(path: Path) -> str:
    import hashlib

    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


#: a file this large in git itself stays in every clone for good: worth a word before it is uploaded
LARGE_FILE_BYTES = 100 << 20


def _warn_large_files(helper: Any, objects: "list[str]") -> None:
    """Name each very large file this push stores in git (not through LFS), once per push.  It does not stop the push."""
    if getattr(helper, "_warned_large", False):
        return
    helper._warned_large = True
    out, err, code = run_git(["cat-file", "--batch-check=%(objecttype) %(objectsize) %(rest)"], input_bytes=("\n".join(objects) + "\n").encode("utf-8", "surrogateescape"))
    if code != 0:
        sys.stderr.write(f"Note: the sizes of the files being pushed could not be checked ({err.decode('utf-8', 'replace').strip()[:200]}).\n")
        return
    for line in out.decode("utf-8", "replace").split("\n"):
        kind, _sep, rest = line.partition(" ")
        size, _sep, path = rest.partition(" ")
        if kind == "blob" and size.isdigit() and int(size) > LARGE_FILE_BYTES:
            sys.stderr.write(f"Warning: {path or 'a file'} is {int(size) >> 20} MiB and is stored in git itself: every clone downloads it, and removing it later means rewriting history. "
                             "For large files use git lfs (see the guide), or undo this commit before others fetch it.\n")
    sys.stderr.flush()


def _build_and_upload(helper: Any, state: "repolog.State | None", start: int, updates: list[Update],
                      max_pack_bytes: "int | None") -> "tuple[list[repolog.Pack], set[str]]":
    """Pack what the updates need and the remote lacks and upload it; where the server refuses a pack for its size, in smaller packs."""
    cap, explicit = max_pack_bytes, False
    for attempt in range(MAX_PACK_SPLITS + 1):
        try:
            result = _build_and_upload_once(helper, state, start, updates, cap)
        except PackTooBig as refused:
            smaller = split_cap_bytes(refused.size, cap)
            if smaller is None or attempt == MAX_PACK_SPLITS:
                raise refused.cause from None
            explicit = explicit or refused.status == "413"
            sys.stderr.write(f"Warning: the server refused an upload of {format_bytes(refused.size)} "
                             f"({'HTTP 413' if refused.status == '413' else 'the connection was closed'}); "
                             f"building smaller packs (at most {format_bytes(smaller)}) and trying again.\n")
            sys.stderr.flush()
            cap = smaller
            continue
        if cap and cap != max_pack_bytes:
            _remember_pack_cap(helper, cap, explicit)
        return result
    raise AssertionError("unreachable")


def _remember_pack_cap(helper: Any, cap: int, persist: bool) -> None:
    """Say which size went through, and (after a real 413) keep it for this remote's later pushes."""
    mib = max(1, int(cap * PACK_HEADROOM) // MIB)
    kept = f"set seafile.gcmaxpackmib to {mib} to start there next time"
    key = remote_cap_key(helper.remote_name)
    if persist and key is not None:
        _out, _err, code = run_git(["config", "--local", key, str(mib)])
        if code == 0:
            kept = f"{key} is now {mib} in this repository, so later pushes to this remote start there"
    sys.stderr.write(f"Notice: this push went through in packs of at most {format_bytes(cap)}; {kept}.\n")
    sys.stderr.flush()


def _build_and_upload_once(helper: Any, state: "repolog.State | None", start: int, updates: list[Update],
                           max_pack_bytes: "int | None") -> "tuple[list[repolog.Pack], set[str]]":
    """One try of :func:`_build_and_upload` with a given cap."""
    targets = [u.local for u in updates if u.local]
    exclude = _sound_values(state)
    objects = get_objects_to_push(targets, sorted(exclude)) if targets else []
    if not objects:
        return [], exclude
    _warn_large_files(helper, objects)
    try:
        git_dir: "Path | None" = get_git_dir()
    except GitError:
        git_dir = None
    staging = push_staging(git_dir)
    try:
        made = create_packfiles(objects, staged_dir=staging, max_pack_bytes=max_pack_bytes)
        packs: list[repolog.Pack] = []
        folder = helper._full_path(remote2.PACK_FOLDER)
        for stem, pack_path, idx_path in made:
            packs.append(_upload_one(helper, folder, pack_path, idx_path, stem, start))
        return packs, exclude
    finally:
        remove_tree(staging)


class _Entry:
    """What one push writes into the log, built on whatever state the log has when this push's turn comes."""

    def __init__(self, updates: list[Update], packs: list[repolog.Pack], exclude: "set[str]", helper: Any = None,
                 handoff: "tuple[repolog.Listed, ...]" = (), lost: "tuple[str, ...]" = (), atomic: bool = False) -> None:
        self.updates, self.packs, self.exclude = updates, packs, exclude
        self.atomic = atomic
        self.helper, self.handoff, self.ask_lost = helper, handoff, lost
        self.lost: "tuple[str, ...]" = ()
        self.new_lost: "tuple[str, ...]" = ()
        self.stale: dict[str, str] = {}
        self.already: "set[str]" = set()          # refs that already hold what this push sets: said ``ok``, nothing written (a late entry of this very push, round 12, P1-10)
        self._checked: "tuple[object, set[str]] | None" = None

    def _payload_rule(self, base: repolog.State, applied: "list[Update]") -> "tuple[repolog.Listed, ...]":
        """The indexes the new entry names, after checking that they list the large files of every commit it makes newly reachable and of every
        commit a ref now points at (3.4).

        A handed-over index is read and checked before the entry names it (a head that names a list that is not there breaks every later read),
        and every name in it must start at or above the parent's floor (3.6.6).  Sets ``self.lost``: what the parent recorded as lost and the
        run asked to record (never a hash an index lists), minus what the handed-over index lists again."""
        helper = self.helper
        indexes = base.indexes
        handed: "set[str]" = set()
        handed_lost: "tuple[str, ...]" = ()
        new = tuple(item for item in self.handoff if item not in indexes)
        if new:
            if helper is None:
                raise payload2.PayloadNotListed("a large-file index was handed over to a push that has no repository to check it against")
            names: "list[str]" = []
            try:
                for item in new:
                    body = payload2.lists2.read_body(helper.client, helper.repo_id, helper.repo_path, item.name, item.sha256)
                    names += [str(n) for n in body["names"]]
                    handed_lost += payload2.lost_in(body)
            except SeafileAPIError as exc:
                raise payload2.PayloadNotListed(f"the large-file index of this push could not be read back ({exc}); push again") from exc
            bad = [n for n in names if payload2.parse_name(n) is None or payload2.parse_name(n)[1] < base.floor]      # type: ignore[index]
            if bad:
                raise payload2.PayloadNotListed(
                    f"the large-file index of this push names {bad[0][:24]}..., which is not a name this repository takes (too old, or not an object); push again")
            payload2.require_still_there(helper.client, helper.repo_id, helper.repo_path, names, base.floor)          # the sibling of `list_replacements`: a restore after the upload
            handed = {n[:64] for n in names}
            indexes = indexes + new
        lost = set(base.lost) | set(self.ask_lost) | set(handed_lost)
        if lost and helper is not None:
            listed = payload2.read_listing(helper.client, helper.repo_id, helper.repo_path, base.indexes).hashes() | handed
            lost -= listed
        self.lost = tuple(sorted(lost))
        self.new_lost = tuple(sorted(lost - set(base.lost)))
        tips = sorted({u.local for u in applied if u.local})
        if not tips or helper is None:
            return indexes
        parents = filter_existing_objects(payload_parents(base))
        need = payload2.needed_by(run_git, tips, parents)
        if need:
            key = (indexes, frozenset(need), self.lost)
            if self._checked is None or self._checked[0] != key:
                listing = payload2.read_listing(helper.client, helper.repo_id, helper.repo_path, indexes)
                payload2.check_rule(need, listing.hashes(), self.lost)
                self._checked = (key, need)
        return indexes

    def _packs_hold(self, base: repolog.State) -> bool:
        """Whether this push's packs may still be named: each starts at or above the parent's floor (3.6.6), and each is listed there at its
        size now (a library restore while this push ran may have taken it out, design 3.6.8)."""
        if repolog.packs_below_floor(self.packs, base.floor):
            return False
        helper = self.helper
        if helper is None:
            return True
        folder = helper._full_path(remote2.PACK_FOLDER)
        present = file_sizes(helper.client.list_dir(helper.repo_id, folder, fresh=True), {n for p in self.packs for n in (p.name, f"{p.name[:-5]}.idx")})          # a failed listing is an error, not "present"
        return all(present.get(p.name) == p.size and f"{p.name[:-5]}.idx" in present for p in self.packs)

    def __call__(self, parent: "repolog.State | None") -> repolog.State:
        base = parent if parent is not None else repolog.State(object_format=_object_format(self.updates))
        refs = dict(base.refs)
        self.stale = {}
        self.already = set()
        applied: list[Update] = []
        held = dict(refs)
        for upd in sorted(self.updates, key=lambda u: u.local is not None):          # deletions first
            now = refs.get(upd.dst)
            if upd.local and now is None and _clashing_ref(upd.dst, held) is not None:
                self.stale[upd.dst] = f"{upd.dst} cannot be created: another branch or tag was pushed meanwhile that it would sit inside or contain"
            elif upd.local and now == upd.local:
                self.already.add(upd.dst)          # an earlier try of this push whose answer was lost landed after the list was read: the ref is as pushed, not "fetch first"
            elif now != upd.expected:          # forced or not: what is replaced is the value the push was decided on
                self.stale[upd.dst] = "stale info" if upd.leased else "fetch first" if upd.local and not upd.force else _moved(upd.dst, now)
            else:
                applied.append(upd)
                if upd.local is None:
                    held.pop(upd.dst, None)
                else:
                    held[upd.dst] = upd.local
        if not applied or (self.atomic and self.stale):
            raise _NothingToWrite()
        if any(u.local and _FORMAT_OF_WIDTH.get(len(u.local)) != base.object_format for u in applied):
            raise _Rebuild()          # a first push of the other object format landed meanwhile; planned again, it is refused
        # Also when this push sends no pack: its commit may have been left out because a ref that held it has gone since (a
        # `gc --full` then moves its objects out of use, and the ref written here would name what the repository no longer has).
        if any(u.local for u in applied) and not _tips_still_reachable(self.exclude, base):
            raise _Rebuild()
        if self.packs and not self._packs_hold(base):
            raise _Rebuild()
        for upd in applied:
            if upd.local is None:
                refs.pop(upd.dst, None)
            else:
                refs[upd.dst] = upd.local
        used = self.packs if any(u.local for u in applied) else []
        indexes = self._payload_rule(base, applied)
        # A ref this push set or deleted is no longer the broken one: the pack leaves out only what sound refs reach (3.6.7).
        broken = tuple(n for n in base.broken if n not in {u.dst for u in applied})
        return replace(base, refs=refs, packs=base.packs + tuple(used), indexes=indexes, lost=self.lost, broken=broken, head=_head(base, refs, applied))


def push(helper: Any, specs: list[str], reported: set[str], proto_error: Callable[[str, object], None]) -> None:
    """Make the push in format 2.  Writes ``ok`` and ``error`` lines (not the closing blank line) and notes in *reported* what it answered."""
    config_cap = _max_pack_bytes(helper)
    resolved_sources: dict[str, str | None] = {}
    for spec in specs:
        parsed = helper._split_spec(spec)
        if parsed is not None and parsed[1] and parsed[1] not in resolved_sources:
            resolved_sources[parsed[1]] = rev_parse(parsed[1])
    active_specs = list(specs)
    for _attempt in range(REBUILDS):
        active_specs = [s for s in active_specs if helper._spec_destination(s) not in reported]
        if not active_specs:
            return
        head = remote2.read_log(helper)
        repolog.require_resolved(head)          # before the fence, server probe and pack upload
        helper._log, helper._log_read = head, True
        state = None if head is None else head.state
        judged = _judge(helper, head, active_specs, reported, proto_error,
                        prepare=partial(_ready_to_write, helper, head, active_specs, reported, proto_error),
                        resolved_sources=resolved_sources)
        if judged is None:
            return
        updates, _refused = judged
        atomic = bool(getattr(helper, "atomic", False))
        if not updates:
            return
        start = 0 if head is None or head.seq < 0 else head.top + 1
        packs, exclude = _build_and_upload(helper, state, start, updates, config_cap)
        entry = _Entry(updates, packs, exclude, helper, payload2.handoff_from_options(list(getattr(helper, 'push_options', []))), (), atomic)

        try:
            won = repolog.commit(helper.client, helper.repo_id, helper.repo_path, entry,
                                 started_from=None if head is None or head.seq < 0 else (head.seq, head.digest))
        except _Rebuild:
            sys.stderr.write("Note: the repository changed while the pack was uploading, so the pack is built again.\n")
            sys.stderr.flush()
            continue
        except _NothingToWrite as nothing:
            if atomic and entry.stale:
                _fail_all(active_specs, helper, entry.stale, proto_error, reported)
                return
            for dst, why in entry.stale.items():
                proto_error(dst, why)
                reported.add(dst)
            _already_there(helper, nothing.judged, sorted(entry.already), reported, proto_error)
            return
        except (repolog.OutcomeUnknown, repolog.LogRolledBack, payload2.PayloadNotListed) as exc:
            for upd in updates:
                proto_error(upd.dst, exc)
                reported.add(upd.dst)
            return
        for dst, why in entry.stale.items():
            proto_error(dst, why)
            reported.add(dst)
        for upd in updates:
            if upd.dst not in entry.stale:
                sys.stdout.write(f"ok {upd.dst}\n")
                reported.add(upd.dst)
        if entry.new_lost:
            sys.stderr.write(f"Warning: this push recorded {len(entry.new_lost)} large file(s) as lost ({entry.new_lost[0][:12]}...): they are in no index, "
                             f"so a restore of the commits that need them will say so. The snapshot run that handed over the index recorded it.\n")
            sys.stderr.flush()
        helper._log = won
        helper._advertised = dict(won.state.refs)
        remote2.remember_head(helper, won)
        return
    for upd in updates:
        proto_error(upd.dst, f"the repository kept changing under this push ({REBUILDS} packs were built); push again")
        reported.add(upd.dst)


def _already_there(helper: Any, judged: "repolog.Head | None", dsts: "list[str]", reported: "set[str]", proto_error: "Callable[[str, object], None]") -> None:
    """Answer for refs that held what is pushed in *judged*, the entry they were looked at in.  As after a write, the log must still hold that entry (the library can be put back at any
    moment), and the clone remembers it.  Where the refs point *now* is not asked: somebody who moved one on since replaced what was there, and "push again" would undo that."""
    if not dsts:
        return
    head = judged
    try:
        now = remote2.read_log(helper)
        assert judged is not None          # a ref was there
        repolog.check_not_rolled_back(helper.client, helper.repo_id, helper.repo_path, now, (judged.seq, judged.digest))
        head = now          # remembered only once it is known to follow the judged one
    except SeafileAPIError as exc:          # it was read there: a look that fails now does not undo it (as after a write)
        sys.stderr.write(f"Warning: what is pushed was there already; it could not be checked again ({str(exc).removesuffix(repolog.AGAIN)})\n")
    except repolog.LogError as exc:
        for dst in dsts:
            proto_error(dst, exc)
            reported.add(dst)
        return
    for dst in dsts:
        sys.stdout.write(f"ok {dst}\n")
        reported.add(dst)
    if head is not None:
        helper._log = head
        remote2.remember_head(helper, head)


def _server_tested(helper: Any, specs: list[str], reported: set[str], proto_error: Callable[[str, object], None]) -> bool:
    """The first push into a new repository tests the server once (``servertest``); ``False`` after saying why the push cannot go on."""
    from . import servertest

    if not any((helper._split_spec(spec) or (False, "", ""))[1] for spec in specs):          # a delete into a place with no log writes nothing, so it tests nothing
        return True
    try:
        helper.client.mkdir_p(helper.repo_id, helper.repo_path)
        problem = servertest.write_once_problem(helper.client, helper.repo_id, helper.repo_path)
    except Exception as exc:
        problem = f"the server could not be tested before the first push: {exc}"
    if problem is None:
        return True
    for spec in specs:
        dst = helper._spec_destination(spec)
        proto_error(dst, problem)
        reported.add(dst)
    return False


def _fail_all(specs: list[str], helper: Any, why: "dict[str, str]", proto_error: Callable[[str, object], None], reported: set[str]) -> None:
    """``git push --atomic``: one ref was refused, so none is written; every ref of the push is answered with an error (the log takes all or nothing)."""
    first_dst, first_why = next(iter(why.items()))
    for spec in specs:
        dst = helper._spec_destination(spec)
        if dst in reported:
            continue
        proto_error(dst, why.get(dst) or f"atomic push failed: {first_dst} was refused ({first_why}); no ref was updated")
        reported.add(dst)


def _ready_to_write(helper: Any, head: "repolog.Head | None", specs: list[str], reported: set[str], proto_error: Callable[[str, object], None]) -> bool:
    """What only a real push does before the refs are judged: keep older versions out (fence2) by writing back what is missing, and try the server before a first push."""
    for what in fence2.put_back(helper.client, helper.repo_id, helper.repo_path, head.state if head is not None else None):          # before any refusal: an old version that got in may go on deleting until the fence is whole
        if head is not None:
            sys.stderr.write(f"Note: {what} was missing from this repository and has been written again.\n")
            sys.stderr.flush()
    return head is not None or _server_tested(helper, specs, reported, proto_error)


def _moved(dst: str, now: "str | None") -> str:
    what = "tag" if dst.startswith("refs/tags/") else "branch"
    return f"the {what} was deleted since it was listed" if now is None else f"the {what} moved since it was listed (now {now[:12]})"


def _object_format(updates: list[Update]) -> str:
    local = next((u.local for u in updates if u.local), None)
    return _FORMAT_OF_WIDTH.get(len(local), "sha1") if local else "sha1"


def _head(base: repolog.State, refs: dict[str, str], applied: list[Update]) -> str:
    """HEAD stays; in a repository that had no branch it becomes the first branch pushed."""
    # A tag-only initial push leaves the default placeholder behind. Preserve any
    # selected non-default branch and an existing branch choice even if it is deleted now.
    if base.head in refs or base.head != repolog.State.head or any(n.startswith("refs/heads/") for n in base.refs):
        return base.head
    first = next((u.dst for u in applied if u.local and u.dst.startswith("refs/heads/") and is_valid_ref_name(u.dst)), None)
    return first or base.head


def _max_pack_bytes(helper: Any) -> "int | None":
    from .config import RemoteConfig

    try:
        return RemoteConfig.load(helper.remote_name).max_pack_bytes
    except Exception as exc:          # a damaged git config must not stop a push: the pack just has no size cap
        sys.stderr.write(f"Note: the pack size setting could not be read ({exc}); packs are not split.\n")
        sys.stderr.flush()
        return None


OLD_FORMAT = ("this repository is in the old format, which this version does not write: run 'git-remote-seafile upgrade <url>' once "
              "(update every machine that uses it first)")


def refuse_old_format(helper: Any, specs: list[str], reported: set[str], proto_error: Callable[[str, object], None]) -> None:
    """Answer every spec of a push to a repository in format 1: it must be upgraded, and nothing is written."""
    for spec in specs:
        dst = helper._spec_destination(spec)
        proto_error(dst, OLD_FORMAT)
        reported.add(dst)


__all__ = ["OLD_FORMAT", "Update", "dry_run", "push", "refuse_old_format", "upload_pack"]
