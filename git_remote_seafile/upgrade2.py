"""``upgrade``: move a repository made by an earlier version to format 2, in place (DESIGN_0.12_REDESIGN.md 3.5), and take in what an old client wrote afterwards.

Entry 0 of the log is written last and is the only commit point; everything before it can be run again, from any machine.  Nothing is deleted: the old
packs and the renamed ref folder are named in a retired list in entry 0, and ``gc`` removes them a month later.

A snapshot vault's large files (``payload/objects``) are copied inside the library into ``payload2`` and listed in an index the first entry names (3.4); the old copies are named
in the retired list too, and ``gc`` removes them a month later.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Iterable

from . import backup, fence2, freshcopy, git_util, lists2, payload2, repolog, still
from .client import MAX_TEXT_FILE_BYTES, HiddenFromMember, ListedButUnreadableError, SeafileAPIError, SeafileClient, read_listed_text
from .diagnose import find_conflict_copies
from .listing import agreed_entries, entries_of, file_of, file_sizes, folder_is_there, holds_the_object, judged, listed_size, same_file
from .scratch import fetch_and_verify_pack_pair, init_scratch, scratch_needed, scratch_shortfall
from .git_util import HEX_SHA_RE, clean_git_env, lines as git_lines, remove_tree, run_git_checked
from .packs import is_valid_pack_name
from .report import local_failure
from .refs import is_numbered_copy, is_valid_ref_name

#: The longest an older client's lock lease can be trusted to run (0.10.18 capped it).
LEASE_CAP = 900.0
_PLACEHOLDER = fence2.PLACEHOLDER_STEM
PACK2 = "objects/pack2"


class _AlreadyUpgraded(Exception):
    """Another machine wrote entry 0 first."""


class UpgradeError(RuntimeError):
    """The upgrade cannot go on; what it says is true of the repository as found, and nothing it did can hurt."""


def _listed(client: SeafileClient, repo_id: str, folder: str) -> "list[dict[str, Any]]":
    """``listing.entries_of``, its refusal said as this module's.  A folder that answers "not found" while its parent lists it, read as empty: ``upgrade`` left packs behind, or recorded large files
    that are there as lost, or dropped them without a word (class D, W370; round 12, P2-4)."""
    try:
        return entries_of(client, repo_id, folder)
    except ListedButUnreadableError as exc:
        raise UpgradeError(str(exc)) from exc


def _agreed(client: SeafileClient, repo_id: str, folder: str) -> "list[dict[str, Any]]":
    """``listing.agreed_entries``, its refusal said as this module's."""
    try:
        return agreed_entries(client, repo_id, folder)
    except ListedButUnreadableError as exc:
        raise UpgradeError(str(exc)) from exc


def _names(client: SeafileClient, repo_id: str, folder: str) -> "dict[str, str]":
    return {e["name"]: e.get("type", "file") for e in _agreed(client, repo_id, folder)}


class _NotACommit(Exception):
    """A ref file's text is no commit id; ``_ref_text`` catches it itself."""


def _ref_text(client: SeafileClient, repo_id: str, path: str) -> "str | None":
    """The text of a ref file.  One that holds no commit id is downloaded twice: ``_refs_of`` then says to fix or remove it, which one garbled answer must not (W495)."""
    def commit(data: bytes) -> str:
        text = data.decode("utf-8", "replace").strip()
        if not HEX_SHA_RE.fullmatch(text):
            raise _NotACommit(text)
        return text

    try:
        return judged(client, repo_id, path, commit, _NotACommit, max_bytes=MAX_TEXT_FILE_BYTES)
    except _NotACommit as exc:
        return str(exc)


def _tree(client: SeafileClient, repo_id: str, folder: str) -> "dict[str, str]":
    """``{path relative to folder: text}`` of every file under *folder*, the marker left out.  A file that is listed and cannot be read is an error."""
    found: dict[str, str] = {}
    stack = [""]
    while stack:
        rel = stack.pop()
        listed = client.list_dir_checked(repo_id, f"{folder}/{rel}".rstrip("/"), fresh=True)
        if listed is None:          # a folder its parent listed that answers "not found" is a read that failed, not an empty folder (class D; round 12, P2-4)
            raise UpgradeError(f"{folder}/{rel} is listed and could not be read: run the upgrade again")
        kinds = {e["name"]: e.get("type", "file") for e in listed if isinstance(e, dict)}
        fence2.refuse_another(client, repo_id, [e for e in listed if isinstance(e, dict)], f"{folder}/{rel}".rstrip("/"))
        for name, kind in sorted(kinds.items()):
            path = f"{rel}/{name}".lstrip("/")
            if fence2.is_marker(name):
                continue
            if kind == "dir":
                stack.append(path)
                continue
            text = _ref_text(client, repo_id, f"{folder}/{path}")
            if text is None:
                raise UpgradeError(f"{folder}/{path} is listed and could not be read")
            found[path] = text.strip()
    return found


def _refs_of(tree: "dict[str, str]") -> "dict[str, str]":
    refs: dict[str, str] = {}
    for rel, sha in tree.items():
        name = f"refs/{rel}"
        if is_numbered_copy(name):
            # Said as what it is (regression audit F1: it was "does not hold a branch or tag", which a file holding a valid id does).  0.10 reads past such a file; the upgrade does not
            # decide for a person which of two values a ref should have, as it does not for a conflict copy.
            raise UpgradeError(f"{name} is a copy Seafile numbered when two writers wrote one ref at once, not a branch (it holds {sha[:12]}; 0.10 ignored it): keep the file that holds the right value, "
                               "delete the other (RUNBOOK.md section 4), and run the upgrade again")
        if not is_valid_ref_name(name) or not HEX_SHA_RE.fullmatch(sha):
            raise UpgradeError(f"{name} does not hold a branch or tag the helper can read ({sha[:40]!r}); fix or remove it, and run the upgrade again")
        refs[name] = sha
    return refs


def _packs(client: SeafileClient, repo_id: str, folder: str, say: "Callable[[str], None] | None" = None) -> "tuple[dict[str, int], dict[str, int]]":
    """``({pack name: size}, {index name: size})`` of the folder, without the placeholder.  A name that is no pack's stops the upgrade, or with *say* is said and left out."""
    packs: dict[str, int] = {}
    idx: dict[str, int] = {}
    for entry in _agreed(client, repo_id, folder):
        name = entry.get("name", "") if isinstance(entry, dict) else ""
        if name.startswith(_PLACEHOLDER) or entry.get("type") == "dir":
            continue
        if name.endswith(".pack"):
            if not is_valid_pack_name(name):
                if say is not None:          # a copy whose answer was lost and that was asked for again is numbered by the server
                    say(f"Note: {folder.strip('/')}/{name} is not a name this tool writes, and is left where it is.")
                    continue
                raise UpgradeError(f"{folder}/{name} is not a name this tool writes")
            packs[name] = _listed_size(entry)
        elif name.endswith(".idx"):
            idx[name] = _listed_size(entry)
    return packs, idx


class NotChecked(UpgradeError):
    """Git was stopped over a packfile that is what its own checksum says: nothing is known about it."""


class _Damaged(UpgradeError):
    """A packfile that downloaded whole and whose bytes are not what its own checksum says."""


def _sums_up(pack: Path) -> bool:
    """Whether the packfile ends with the checksum of what is before it: then what git could not do with it is not the file's fault (W714)."""
    import hashlib

    data = pack.stat().st_size
    for kind, length in ((hashlib.sha1, 20), (hashlib.sha256, 32)):
        digest, left = kind(), data - length
        with open(pack, "rb") as fh:
            while left > 0 and (chunk := fh.read(min(1 << 20, left))):
                digest.update(chunk)
                left -= len(chunk)
            if data > length and fh.read() == digest.digest():
                return True
    return False


def _digest(path: Path) -> str:
    import hashlib

    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


class _Walk:
    """Every pack downloaded into a scratch repository, for the hashes the log records and for checking which refs are complete."""

    def __init__(self, client: SeafileClient, repo_id: str, tmp: Path, object_format: "str | None" = None) -> None:
        self.client, self.repo_id, self.tmp, self.object_format = client, repo_id, tmp, object_format
        self.env = clean_git_env()
        self.bare: "Path | None" = None
        self.local: "Path | None" = None
        self.hashes: dict[str, str] = {}
        self.whole: "dict[tuple[str, str], bool]" = {}          # large files a stopped run left, by name and server id: read once

    def add(self, folder: str, packs: "dict[str, int]", idx: "dict[str, int]") -> None:
        if self.bare is None:
            self.bare, self.local = init_scratch(self.tmp, list(packs), self.env, self.object_format)
        assert self.bare is not None and self.local is not None
        for name, size in sorted(packs.items()):
            if name in self.hashes:
                continue
            before = ""
            for _look in range(3):
                try:
                    if size == 0:
                        raise RuntimeError("it has no bytes")
                    problem = fetch_and_verify_pack_pair(
                        self.client, self.repo_id, folder, name, size, idx.get(name[:-5] + ".idx"), self.local, self.bare, self.env,
                        lambda done, total: None)
                    break
                except RuntimeError as exc:          # W355
                    whole = size > 0 and _sums_up(self.local / name)          # asked first: a damaged header can claim a size that git has no memory for
                    got = _digest(self.local / name) if size > 0 else ""
                    (self.local / name).unlink(missing_ok=True)
                    if whole:
                        raise (NotChecked if isinstance(exc, git_util.GitStopped) else UpgradeError)(
                            f"the packfile {folder.strip('/')}/{name} could not be checked on this computer ({exc}). That does not mean it is damaged: leave it where it is, and run the "
                            "command again, or on another computer. If every computer says this of it, move it out of the folder in the web interface, keep it, and run the command again") from exc
                    if got == before:          # damaged only when two downloads agree: one may be a proxy's page in its place (W727, as W495)
                        raise _Damaged(f"the packfile {folder.strip('/')}/{name} is damaged and cannot be read ({exc}). Restore that file from the library's history, "
                                       "or move it out of the folder in the web interface, then run the command again") from exc
                    before = got
            else:
                raise NotChecked(f"the packfile {folder.strip('/')}/{name} arrived with other bytes each time it was downloaded, so whether it is damaged is not known: run the command again")
            if problem is not None:
                raise NotFetched(name, problem)
            self.hashes[name] = _digest(self.local / name)

    def incomplete(self, refs: "dict[str, str]") -> list[str]:
        """The refs whose history cannot be walked to the end in what was downloaded."""
        if not refs:
            return []
        if self.bare is None:
            return sorted(refs)

        bare = self.bare

        def walks(shas: list[str]) -> bool:
            done = run_git_checked([*git_util.inside(bare), "rev-list", "--objects", "--quiet", "--stdin"], self.env,
                                   input="\n".join(shas) + "\n", text=True, capture_output=True, check=False)
            return done.returncode == 0

        if walks(sorted(set(refs.values()))):
            return []
        return sorted(name for name, sha in refs.items() if not walks([sha]))

    def not_a_commit(self, refs: "dict[str, str]") -> list[str]:
        """The branches (``refs/heads/``) that name an object that is not a commit: a tree or a tag object.  Push refuses such a branch (round 12, P1-1), and ``clone --mirror`` fails on one
        (``trying to write non-commit object to branch``), so one an old client had made is recorded as broken, as a ref missing objects is (round 12, P5-6).  An object that cannot be read
        is ``incomplete``'s business, not this one's."""
        if self.bare is None:
            return []
        heads = {name: sha for name, sha in sorted(refs.items()) if name.startswith("refs/heads/")}
        if not heads:
            return []
        done = run_git_checked([*git_util.inside(self.bare), "cat-file", "--batch-check"], self.env, input="\n".join(sorted(set(heads.values()))) + "\n", text=True, capture_output=True)          # a missing object is answered "<sha> missing", not an exit code
        kinds = {words[0]: words[1] for words in (line.split() for line in git_lines(done.stdout)) if len(words) >= 2}
        return [name for name, sha in heads.items() if kinds.get(sha) in ("tree", "blob", "tag")]

    def is_ancestor(self, older: str, newer: str) -> bool:
        if self.bare is None:
            return False
        # merge-base peels tags. A branch written by an old client may
        # itself hold a tag object whose annotation would disappear.
        types = run_git_checked([*git_util.inside(self.bare), "cat-file", "--batch-check=%(objecttype)"], self.env,
                                input=f"{older}\n{newer}\n", text=True, capture_output=True)
        if git_lines(types.stdout) != ["commit", "commit"]:
            return False
        done = run_git_checked([*git_util.inside(self.bare), "merge-base", "--is-ancestor", older, newer], self.env, capture_output=True, check=False)
        return done.returncode == 0


Walk = _Walk          # public for the commands that check a repository against its packs (repair)


def _side_stem(name: str, taken: "set[str]") -> str:
    """*name*, or, when it sits inside a ref that is taken, the same with the folders from that ref down folded into one: no suffix gets a name out from inside a ref."""
    parts = name.split("/")
    folded = {ref.casefold() for ref in taken}
    for i in range(1, len(parts)):
        if "/".join(parts[:i]).casefold() in folded:
            name = "/".join(parts[:i - 1] + ["-".join(parts[i - 1:])])
            break
    # Leave room for -from-old-client, the collision number and Git's
    # .lock on a 255-byte volume. A 200-byte retained prefix still broke
    # update-ref on Windows once the clone's own path was counted (W283).
    leaf = name.rsplit("/", 1)[-1]
    if len(name.encode("utf-8")) > 128:
        # A ref may be just refs/<leaf>, or its first directory may
        # itself be long. Never turn the existing leaf into a directory.
        pieces = name.split("/")
        parent = "/".join(pieces[:2]) if len(pieces) > 2 and len(pieces[1].encode()) <= 24 else "refs"
        import hashlib
        digest = hashlib.sha256(name.encode("utf-8")).hexdigest()[:16]
        short = leaf.encode("utf-8")[:64].decode("utf-8", errors="ignore")
        return f"{parent}/{short}-{digest}"
    return name


def _side_name(name: str, taken: "set[str]") -> str:
    """``<name>-from-old-client``, numbered when that is taken, and never a name git could not hold beside a ref of the log."""
    base = f"{_side_stem(name, taken)}-from-old-client"
    candidate, n = base, 1
    folded = {ref.casefold() for ref in taken}
    while candidate.casefold() in folded or any(t.startswith(candidate.casefold() + "/") for t in folded):
        n += 1
        candidate = f"{base}-{n}"
    return candidate


def _survey_refs(client: SeafileClient, repo_id: str, base: str, folders: list[str]) -> dict[str, dict[str, str]]:
    """Retain the source identity even when several old clients wrote the same ref."""
    return {folder: _refs_of(_tree(client, repo_id, f"{base}/{folder}")) for folder in folders}


def _moved_aside(client: SeafileClient, repo_id: str, base: str, root: "Iterable[str]") -> "list[str]":
    """The ``refs.pre2-`` folders that hold branch files.  An empty one says nothing about where the branches are: a person moved them back, and the repository was used again since."""
    return sorted(n for n in root if n.startswith("refs.pre2-") and _tree(client, repo_id, f"{base}/{n}"))


def _way_back(client: SeafileClient, repo_id: str, base: str) -> "tuple[str | None, str | None]":
    """``(the backup copy that holds every branch and packfile that is here now, else None; an earlier copy that does not)``: the copy of a run that stopped is offered as the way back only
    while it is one (upgrade review 2026-12-25, 4)."""
    there = backup.existing(client, repo_id, base)
    if there is None:
        return None, None

    def holds(folder: str, *, moved: bool) -> "tuple[set[tuple[str, str]], set[str]]":
        root = _names(client, repo_id, folder)
        refs = (["refs"] if "refs" in root else []) + (_moved_aside(client, repo_id, folder, root) if moved else [])
        return {item for found in _survey_refs(client, repo_id, folder, refs).values() for item in found.items()}, set(_packs(client, repo_id, f"{folder}/objects/pack")[0])

    (refs, packs), (kept_refs, kept_packs) = holds(base, moved=True), holds(there, moved=False)
    return (there, None) if refs == kept_refs and packs <= kept_packs else (None, there)


def _after_move(client: SeafileClient, repo_id: str, base: str, folders: list[str], moved: str | None,
                before: dict[str, dict[str, str]], facts: _Facts) -> list[dict[str, str]]:
    after = _survey_refs(client, repo_id, base, folders)
    # Compare both observations separately. Merging dictionaries would
    # let a replacement between the two reads mask the original ID.
    for original, refs in [*before.items(), ("refs", facts.before_move)]:
        folder = moved if original == "refs" else original
        current = after.get(folder, {}) if folder else {}
        for name, sha in refs.items():
            if current.get(name) != sha:
                raise UpgradeError(f"A ref the survey read changed or disappeared ({original}, {name}). "
                                   "Nothing was written to the log. Run the upgrade again")
    return list(after.values())


def _check_sources(client: SeafileClient, repo_id: str, base: str, folders: list[str], sources: list[dict[str, str]]) -> None:
    """Every moved folder is about to be retired as a whole. Recheck even on a log retry."""
    for folder, source in zip(folders, sources, strict=True):
        if _refs_of(_tree(client, repo_id, f"{base}/{folder}")) != source:
            raise UpgradeError(f"{folder} changed during upgrade. The old refs are kept. Run the upgrade again.")


def _merge_sources(sources: "list[dict[str, str]]", walk: _Walk) -> "tuple[dict[str, str], dict[str, str]]":
    """``(refs, side refs)``: only direct branch commits can fast-forward. Preserve distinct tag IDs."""
    refs: dict[str, str] = {}
    # A third machine may have moved the same name aside again. Each divergent value needs its own ref.
    side: set[tuple[str, str]] = set()
    for source in sources:
        for name, sha in source.items():
            have = refs.get(name)
            # Two names one source already holds both of stay as they are: moving one would rename the default branch over a twin that never clashed there.
            if have is None and any(other.casefold() == name.casefold() or other.casefold().startswith(name.casefold() + "/") or name.casefold().startswith(other.casefold() + "/") for other in refs if other not in source):
                side.add((name, sha))
            elif have is None or have == sha:
                refs[name] = sha
            elif not name.startswith("refs/heads/"):
                side.add((name, sha))          # a tag names an exact object, even on the same line of history
            elif walk.is_ancestor(have, sha):
                refs[name] = sha
            elif not walk.is_ancestor(sha, have):
                side.add((name, sha))
    taken = set(refs)
    placed: dict[str, str] = {}
    for name, sha in sorted(side):
        target = _side_name(name, taken | set(placed))
        placed[target] = sha
    return refs, placed


def _wait_for_old_clients(client: SeafileClient, repo_id: str, base: str, say: Callable[[str], None],
                          sleep: Callable[[float], None] = time.sleep) -> None:
    """Wait until no older version holds the lock (a ticket, or the single lock file, within its lease): an old push or gc in flight must end before the refs are moved.

    What the locks say is judged by ``fence2.old_locks``, the same judgement the upgrade asked before its ticket: a lock it could not judge then it cannot judge now, so the only refusals left
    here are the ones another machine can cause meanwhile.
    """
    folder = f"{base}/{fence2.TICKET_FOLDER}"
    deadline = time.monotonic() + LEASE_CAP + 60
    said = said_unread = False
    while True:
        unread = None
        try:
            locks = fence2.old_locks(client, repo_id, base)
            if locks.problem:
                raise UpgradeError(locks.problem)
            wait = locks.wait
            if wait <= 0:          # none is held: take the one lock file of 0.1 to 0.4.2 too, unless one of those holds it now
                try:
                    if fence2.take_lock_file(client, repo_id, base) is not None:
                        return
                except fence2.UnreadableLock as exc:          # written to between the judgement and now: another machine
                    raise UpgradeError(f"{exc}, so it cannot be told whether an older version is pushing now; if none is, delete that file in the library's web interface, then upgrade again") from exc
                wait = 5.0
        except ListedButUnreadableError as exc:          # "cannot tell" is another look, not the end of the upgrade
            unread, wait = exc, 5.0
            if not said_unread:          # the real reason now, not after the whole lease
                say(f"{exc}. Looking again (at most {LEASE_CAP // 60:.0f} minutes)...")
                said_unread = said = True
        if time.monotonic() > deadline:
            if unread is not None:
                raise UpgradeError(str(unread)) from unread
            raise UpgradeError(f"an older version has held the repository's lock for longer than a lease can last: stop it on every machine, then upgrade again (its lock is {base}/{fence2.LOCK_FILE} "
                               f"or a ticket in {folder} other than {fence2.TICKET_NONCE}.json, which is this tool's own)")
        if not said:
            say(f"Waiting for an older version that is using the repository (at most {LEASE_CAP // 60:.0f} minutes)...")
            said = True
        with still.doing(lambda _so_far: "an older version is using the repository, and this waits for it"):
            sleep(min(5.0, wait))


#: where 0.10's cleanup put what no branch or tag reached, to be dropped after a grace period
ASIDE = "objects/aside"


def _from_aside(client: SeafileClient, repo_id: str, base: str, walk: "_Walk", wanted: "dict[str, str]", allow_low_disk: bool,
                stopped: str = "not started", say: "Callable[[str], None] | None" = None) -> "tuple[dict[str, int], dict[str, int]]":
    """The packs 0.10's cleanup set aside, all of them, when a branch or tag in *wanted* is incomplete without them; else nothing.  Once they are in *walk* they are taken: what the
    walk judges complete must be what the log names.  Not one whose name was read elsewhere already: it has the same objects, and its bytes were not looked at (W609).
    A damaged one stops an upgrade that has not started; with *say* it is named and left out, as one in ``objects/pack`` is: a take-in that stops holds up every push."""
    if not walk.incomplete(wanted):
        return {}, {}
    packs, idx = _packs(client, repo_id, f"{base}/{ASIDE}")
    packs = {n: s for n, s in packs.items() if n not in walk.hashes}
    idx = {n: s for n, s in idx.items() if n[:-4] + ".pack" in packs}
    if not packs:
        return {}, {}
    short = None if allow_low_disk else scratch_shortfall(scratch_needed(sum(packs.values()) + sum(idx.values())))
    if short:
        raise UpgradeError(f"{stopped}: {short}")
    if say is None:
        walk.add(f"{base}/{ASIDE}", packs, idx)
    else:
        _add_what_reads(walk, f"{base}/{ASIDE}", packs, idx, say)
    return packs, idx


def _from_a_stopped_run(client: SeafileClient, repo_id: str, base: str, walk: "_Walk", wanted: "dict[str, str]", allow_low_disk: bool, say: Callable[[str], None]) -> "dict[str, int]":
    """The packs only ``objects/pack2`` still holds, when a branch or tag in *wanted* is incomplete without them: copies a stopped run made of ones that were damaged, or moved away as the
    refusal said, since then.  No log names them yet, so they were taken for nothing, and the branch was recorded as broken beside its own packfile."""
    if not walk.incomplete(wanted):
        return {}
    packs, idx = _packs(client, repo_id, f"{base}/{PACK2}", say)
    packs = {n: s for n, s in packs.items() if n not in walk.hashes}
    short = None if allow_low_disk or not packs else scratch_shortfall(scratch_needed(sum(packs.values()) + sum(idx.values())))
    if short:
        raise UpgradeError(f"not started: {short}")
    _add_what_reads(walk, f"{base}/{PACK2}", packs, idx, say)
    return packs


#: a push younger than this is mentioned before anybody is locked out
RECENT = 3600


def _just_pushed(client: SeafileClient, repo_id: str, base: str) -> "str | None":
    """A sentence when a branch or tag was written less than an hour ago: somebody may be working there now."""
    newest = 0.0
    folders = [f"{base}/refs"]
    while folders:
        folder = folders.pop()
        for entry in _listed(client, repo_id, folder):
            if entry.get("type") == "dir":
                folders.append(f"{folder}/{entry.get('name')}")
            elif isinstance(entry.get("mtime"), (int, float)):
                newest = max(newest, float(entry["mtime"]))
    ago = client.get_server_time() - newest
    if not newest or ago >= RECENT:
        return None
    return f"something was pushed {max(int(ago // 60), 0)} minute(s) ago: make sure nobody is in the middle of work on it"


_SNAPSHOT_BY = re.compile(r"^snapshot (\S+) on (\S+)")
_TOOL_LINE = re.compile(r"^Git-Remote-Seafile: (\S+)", re.MULTILINE)


def _machines(walk: "_Walk", tips: "list[str]") -> "str | None":
    """For a snapshot vault: which machines took the last snapshots, when, and with which version: the ones to update."""
    if walk.bare is None or not tips:
        return None
    done = run_git_checked([*git_util.inside(walk.bare), "log", "--max-count=2000", "--date-order", "--format=%B%x00", "--stdin"],
                          input="".join(f"{t}\n" for t in tips).encode(), capture_output=True, env=walk.env, check=False)
    if done.returncode != 0:
        return f"Whether machines take snapshots here could not be read ({done.stderr.decode('utf-8', 'replace').strip()}): if any do, update each before it runs again"
    seen: "dict[str, str]" = {}
    for message in done.stdout.decode("utf-8", "replace").split("\0"):
        found = _SNAPSHOT_BY.match(message.strip())
        if found and found.group(2) not in seen:          # newest first
            tool = _TOOL_LINE.search(message)
            seen[found.group(2)] = f"{found.group(2)} (last {found.group(1)[:10]}" + (f", version {tool.group(1)})" if tool else ")")
    if not seen:
        return None
    return "Machines that take snapshots here, update each before it runs again: " + "; ".join(list(seen.values())[:20])


def _copy_and_check(client: SeafileClient, repo_id: str, base: str, source: str, target: str, wanted: "dict[str, int]", what: str) -> "set[str]":
    """Copy the files *wanted* (name to size) from *source* to *target* on the server (metadata only) under the names they have, and check that each landed at its size.  Those a stopped run
    copied are not copied again.  *what* names one of them for the person.

    Returns those whose name in *target* holds **something else than the original does now**: a stopped run copied a damaged file and the original was mended since, or the other way round.  The caller
    gives them a copy under a new name.  By size alone the damaged copy was listed, and the mended original deleted a month later (W597)."""
    into = f"{base}/{target}"
    client.mkdir_p(repo_id, into)
    there = {str(e.get("name")): e for e in _listed(client, repo_id, into)}
    todo = sorted(n for n in wanted if n not in there)
    taken = [n for n in wanted if n in there]
    now = {str(e.get("name")): e for e in _listed(client, repo_id, f"{base}/{source}")} if taken else {}
    other = {n for n in taken if not same_file(there[n], now.get(n))}
    for i in range(0, len(todo), freshcopy.BATCH):
        try:
            client.copy_entries(repo_id, f"{base}/{source}", todo[i:i + freshcopy.BATCH], into)
        except SeafileAPIError as exc:
            raise UpgradeError(f"could not copy the {what}s on the server ({exc}); nothing has been lost, run the upgrade again") from exc
    have = _names_with_sizes(client, repo_id, into)
    missing = [n for n, size in wanted.items() if n not in other and have.get(n) != size]
    if missing:
        raise UpgradeError(f"{len(missing)} copied {what}(s) are not in {target} at their size (for example {missing[0]}); run the upgrade again")
    return other


def _copy_packs(client: SeafileClient, repo_id: str, base: str, packs: "dict[str, int]", idx: "dict[str, int]", folder: str = "objects/pack") -> "dict[str, str]":
    """Copy the old packs and indexes into ``objects/pack2``; ``{old name: new name}`` of the packs that could not keep theirs."""
    other = _copy_and_check(client, repo_id, base, folder, PACK2, {**packs, **idx}, "packfile")
    if not other:
        return {}
    stems = {n.rsplit(".", 1)[0] for n in other}          # a pack and its index have one name
    renamed, _packs_made, _idx_made = _copy_packs_under_new_names(client, repo_id, base, {n: s for n, s in packs.items() if n[:-5] in stems}, idx, start=0, folder=folder)
    return {old: new for old, new in renamed.items() if old.endswith(".pack")}


def _copy_packs_under_new_names(client: SeafileClient, repo_id: str, base: str, packs: "dict[str, int]", idx: "dict[str, int]", *, start: int,
                                folder: str = "objects/pack") -> "tuple[dict[str, str], dict[str, int], dict[str, int]]":
    """Copy old packs into ``objects/pack2`` under names nobody has used: ``(new name of each old one, new packs with sizes, new indexes with sizes)``.

    A name once written is never used again (round 10, R10-1): the copy ``upgrade`` made under the old name may have been merged away, retired and deleted by
    ``gc``, and a copy that comes back under it is deleted with it (the copying itself is :mod:`freshcopy`, as for large files).  A pack and its index get the
    same new stem.  *start* is the number of the entry that will name the copies."""
    mapping: "dict[str, str]" = {}
    new_packs: "dict[str, int]" = {}
    new_idx: "dict[str, int]" = {}
    if not packs:
        return mapping, new_packs, new_idx
    wanted = {**packs, **{n: s for n, s in idx.items() if n[:-4] + ".pack" in packs}}
    stems = {n[:-5]: f"{n[:-5]}-{start}-{os.urandom(4).hex()}" for n in packs}          # one new stem for a pack and its index
    stage = f"{base}/{payload2.TEMP_FOLDER}/{start}-{os.urandom(4).hex()}"
    done, skipped = freshcopy.copy_to_fresh_names(client, repo_id, stage=stage, source=f"{base}/{folder}", target=f"{base}/{PACK2}", names=wanted,
                                                  new_name=lambda old: stems[old[:-5] if old.endswith(".pack") else old[:-4]] + old[-5 if old.endswith(".pack") else -4:])
    if skipped:
        raise UpgradeError(f"{skipped} pack file(s) could not be copied to a new name inside {PACK2}; nothing has been lost, run the command again")
    freshcopy.remove_stage(client, repo_id, stage)
    for old, new in done.items():
        mapping[old] = new
        (new_packs if new.endswith(".pack") else new_idx)[new] = wanted[old]
    return mapping, new_packs, new_idx


#: a large file 0.10 stored, or one its retention set aside
OLD_OBJECT = re.compile(r"^[0-9a-f]{64}(?:\.gc-[0-9a-f]{16})?$")


def _old_objects(client: SeafileClient, repo_id: str, base: str) -> "dict[str, dict[str, int]]":
    """``{two-hex folder: {name: size}}`` of the large files an older version stored (``payload/objects``), set-aside ``.gc-`` copies too."""
    found: "dict[str, dict[str, int]]" = {}
    old_root = f"{base}/payload/objects"
    for entry in _agreed(client, repo_id, old_root):
        prefix = entry.get("name", "") if isinstance(entry, dict) else ""
        if re.fullmatch(r"[0-9a-f]{2}", prefix) and entry.get("type") == "dir":
            names = {e["name"]: _listed_size(e) for e in _agreed(client, repo_id, f"{old_root}/{prefix}")
                     if isinstance(e, dict) and e.get("type") != "dir" and OLD_OBJECT.match(str(e.get("name", "")))}
            if names:
                found[prefix] = names
    return found


def _in_payload2(client: SeafileClient, repo_id: str, base: str) -> "dict[str, dict[str, Any]]":
    """``{name: listing entry}`` of every large file in ``payload2``.  Before the first entry of the log nothing there is out of use: it is what a stopped run copied."""
    found: "dict[str, dict[str, Any]]" = {}
    for folder in _agreed(client, repo_id, f"{base}/payload2"):
        if folder.get("type") == "dir" and re.fullmatch(r"[0-9a-f]{2}", str(folder.get("name"))):
            found.update({str(e["name"]): e for e in _agreed(client, repo_id, f"{base}/payload2/{folder['name']}")
                          if e.get("type") != "dir" and str(e.get("name"))[:2] == folder["name"] and payload2.parse_name(str(e.get("name")))})
    return found


def _whole(client: SeafileClient, repo_id: str, base: str, walk: "_Walk", entry: "dict[str, Any]") -> bool:
    """Whether a large file that only a stopped run left is what its name says.  Its original is gone or differs, so it is read: a damaged one listed would hide that the file is lost."""
    name = str(entry["name"])
    key = (name, str(entry.get("id")))
    if key not in walk.whole:
        try:
            whole = holds_the_object(client, repo_id, payload2.object_path(base, name), name[:64])
        except SeafileAPIError as exc:
            raise UpgradeError(f"payload2/{name[:2]}/{name}, a copy that a stopped upgrade made, could not be read ({exc}); nothing has been lost, run the upgrade again") from exc
        if whole is None:          # listed a moment ago: gone meanwhile is not damaged
            raise UpgradeError(f"payload2/{name[:2]}/{name}, a copy that a stopped upgrade made, was deleted or moved while it was read; run the upgrade again")
        walk.whole[key] = whole
    return walk.whole[key]


def _old_payload_sizes(client: SeafileClient, repo_id: str, base: str) -> "dict[str, int]":
    """``{name: size}`` of the same, for the preview before the lock; empty when there are none."""
    return {name: size for names in _old_objects(client, repo_id, base).values() for name, size in names.items()}


def _needed_and_lost(walk: "_Walk", tips: "list[str]", held: "set[str]", unreadable: "list[str]") -> "tuple[str, ...]":
    """The large files the history of *tips* names that *held* does not hold.  A manifest that makes no sense is added to *unreadable* and stops nothing: nobody can mend an old commit,
    and every large file that is there is copied and listed whatever the manifests say (W517)."""
    if walk.bare is None or not tips:
        return ()
    bare = walk.bare

    def run(args: "list[str]", input_bytes: "bytes | None" = None) -> "tuple[bytes, bytes, int]":
        done = run_git_checked([*git_util.inside(bare), *args], input=input_bytes, capture_output=True, env=walk.env, check=False)
        return done.stdout, done.stderr, done.returncode

    try:
        needed = payload2.needed_by(run, tips, [], unreadable)
    except SeafileAPIError as exc:
        raise UpgradeError(f"a payload manifest in the history could not be read ({exc}); run 'git-remote-seafile doctor <url>'") from exc
    return tuple(sorted(needed - held))


def _still_to_copy(client: SeafileClient, repo_id: str, base: str, packs: "dict[str, int]", folder: str = "objects/pack") -> int:
    """The bytes of *packs* (and indexes) of *folder* whose copy in ``objects/pack2`` is not there, or is of other bytes than the original's now, and so is made again."""
    there, now = ({str(e.get("name")): e for e in _listed(client, repo_id, f"{base}/{f}")} for f in (PACK2, folder))
    return sum(size for name, size in packs.items() if not same_file(there.get(name), now.get(name)))


def room_needed(client: SeafileClient, repo_id: str, base: str, no_backup: bool) -> int:
    """The bytes an upgrade of *base* still copies inside the library: the packs and large files not copied yet, and the backup unless a stopped run already moved on from it."""
    packs, idx = _packs(client, repo_id, f"{base}/objects/pack")
    needed = _still_to_copy(client, repo_id, base, {**packs, **idx})
    root = _names(client, repo_id, base)
    if "payload" in root:
        needed += sum(_old_payload_sizes(client, repo_id, base).values())
    if not no_backup and not _moved_aside(client, repo_id, base, root):
        needed += backup.total(backup.tree(client, repo_id, base, (fence2.TICKET_FOLDER, fence2.LOCK_FILE)))
    return needed


def quota_short(client: SeafileClient, needed: int) -> "str | None":
    """Why the copies would not fit in the quota, or ``None``; a quota that cannot be read (only the owner's counts) does not refuse: the copy itself says if it is full."""
    from .snapshot import payload_guards
    try:
        quota = payload_guards._account_quota(client)
    except Exception:          # noqa: BLE001 - informational
        return None
    if quota is None or quota[1] - quota[0] >= needed:
        return None
    return f"the upgrade copies {needed:,} bytes inside the library and the quota has {max(quota[1] - quota[0], 0):,} free"


def _old_cleanup_record(client: SeafileClient, repo_id: str, base: str) -> "tuple[dict[str, str], bool]":
    """What 0.10's ``payload gc`` recorded it saw (``payload/gc-seen.json``), so that the first cleanup after the upgrade still notices a branch deleted or rewritten since: ``(tips, whether a
    record is there and cannot be read)``.  A read that fails is an error, never "no record"; a file that is listed and cannot be read is "cannot be read", or the upgrade would stop at
    it for ever, after the lock (round 6)."""
    try:
        text = read_listed_text(client, repo_id, f"{base}/payload/gc-seen.json")
    except ListedButUnreadableError:
        return {}, True
    if not text:
        return {}, False
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        return {}, True
    if not isinstance(data, dict):
        return {}, True
    tips = {k: v for k, v in data.items() if isinstance(v, str) and is_valid_ref_name(k) and HEX_SHA_RE.fullmatch(v)}
    return (tips, False) if len(tips) == len(data) else ({}, True)          # a dropped line would be a branch whose deletion goes unnoticed


def _take_in_payload(client: SeafileClient, repo_id: str, base: str, walk: "_Walk", tips: "list[str]",
                     say: Callable[[str], None]) -> "tuple[tuple[repolog.Listed, ...], tuple[str, ...], list[str], list[str]]":
    """Copy a vault's large files (``payload/objects``, set-aside ``.gc-`` copies too) into ``payload2`` inside the library, and list them.

    Returns ``(index, hashes the manifests name that the old layout does not hold, the old files, the names listed)``.  Objects keep their old names, which
    nothing new ever takes (3.4).  Reruns skip what is already there and is the original's copy; one that is not is listed beside a new copy, for
    nobody has read either and a reader takes the one whose hash is right.  So is every other copy a stopped run left, unless it is the same file as one listed: its original may be
    damaged since, or gone.  A copy that did not land stops the upgrade.
    """
    found = _old_objects(client, repo_id, base)
    total = sum(len(v) for v in found.values())
    if total:
        say(f"Copying {total} large file(s) inside the library (no data is sent)...")
    again: "dict[str, dict[str, int]]" = {}
    for prefix, names in sorted(found.items()):
        other = _copy_and_check(client, repo_id, base, f"payload/objects/{prefix}", f"payload2/{prefix}", names, "large file")
        if other:
            again[prefix] = {n: names[n] for n in other}
    fresh, skipped = payload2.copy_under_new_names(client, repo_id, base, f"{base}/payload/objects", again, 0)
    if skipped:
        raise UpgradeError(f"{skipped} large file(s) could not be copied to a new name inside payload2; nothing has been lost, run the upgrade again")
    chosen: "dict[str, list[str]]" = {}
    held, first = _in_payload2(client, repo_id, base), {n for names in found.values() for n in names} | set(fresh)
    for name in sorted(held, key=lambda n: (n not in first, n)):
        same = chosen.setdefault(name[:64], [])
        if name in first or not any(same_file(held[name], held[other]) for other in same) and _whole(client, repo_id, base, walk, held[name]):
            same.append(name)
    listed_names = sorted(n for names in chosen.values() for n in names)
    if not listed_names:          # nothing to copy; what the history names is lost all the same, and a push is refused for a file that is neither listed nor recorded as lost (W517)
        return (), _needed_and_lost(walk, tips, set(), []), [], []
    indexes = tuple(payload2.write_indexes(client, repo_id, base, 0, listed_names))
    present = {n[:64] for n in listed_names}
    lost = _needed_and_lost(walk, tips, present, [])          # what cannot be read was said before the lock
    old_files = sorted(f"payload/objects/{prefix}/{n}" for prefix, names in found.items() for n in names)
    return indexes, lost, old_files, listed_names


def _listed_size(entry: "dict[str, Any]") -> int:
    """``listing.listed_size``, its refusal said as this module's."""
    try:
        return listed_size(entry)
    except ListedButUnreadableError as exc:
        raise UpgradeError(str(exc)) from exc


def _names_with_sizes(client: SeafileClient, repo_id: str, folder: str) -> "dict[str, int]":
    try:
        return file_sizes(_listed(client, repo_id, folder))
    except ListedButUnreadableError as exc:
        raise UpgradeError(str(exc)) from exc


def _object_format(refs: "dict[str, str]", packs: "dict[str, int]") -> str:
    if any(len(v) == 64 for v in refs.values()):
        return "sha256"
    if any(len(n.rsplit("-", 1)[-1].split(".")[0]) == 64 for n in packs):
        return "sha256"
    return "sha1"


def _rename_refs(client: SeafileClient, repo_id: str, base: str, facts: "_Facts | None" = None, overtaken: "Callable[[], None] | None" = None) -> "str | None":
    """Move ``refs/`` out of the way under a name never used, unless it holds only the marker; return the new name.  *facts* learns that the branch files moved only once that is
    seen (or cannot be told after a failed request): a refused rename moved nothing, and the note must not say so (round 12, P2-5).  *overtaken* is asked when the rename did not happen: another machine
    that moved ``refs/`` first is the likely reason, and the refusal must not tell this one to lift a ticket that is not its own (round 12, P5-4)."""
    root = _names(client, repo_id, base)
    if "refs" not in root:
        return None
    tree = _tree(client, repo_id, f"{base}/refs")
    if not tree:
        return None
    if facts is not None:
        # An old client's last write may be visible only on this read.
        facts.before_move = _refs_of(tree)
    new = f"refs.pre2-{os.urandom(4).hex()}"
    try:
        client.rename_dir(repo_id, f"{base}/refs", new)
    except SeafileAPIError as exc:
        try:          # a request whose answer was lost may have been done: look (class B)
            moved_anyway = new in _names(client, repo_id, base)
        except SeafileAPIError:
            if facts is not None:
                facts.refs_moved = True          # cannot tell: the note that says "finish the upgrade" is the one that is safe when it did move
            raise UpgradeError(f"the server did not answer the move of refs/ ({exc}) and it cannot be told whether it was done; run the upgrade again") from exc
        if not moved_anyway:
            if overtaken is not None:
                overtaken()          # raises when another machine is converting the folder, or has finished
            raise UpgradeError(f"the server did not move refs/ aside as asked ({exc}); run the upgrade again (nothing has been lost)") from exc
    after = _names(client, repo_id, base)
    if new not in after:
        raise UpgradeError("the server did not move refs/ aside as asked; run the upgrade again (nothing has been lost)")
    if facts is not None:
        facts.refs_moved = True
    if "refs" in after and _tree(client, repo_id, f"{base}/refs"):
        raise UpgradeError("an older version wrote refs/ again while it was being moved; run the upgrade again")
    return new


def git_folder(client: SeafileClient, repo_id: str, base: str) -> "str | None":
    """Why *base* is git's own folder copied into the library (a synced working copy, a bare repository), or ``None``: the old layout of this tool looks much like it, and converting
    one would ruin it.  The tool never writes a ``config`` file or a loose object."""
    if base.rsplit("/", 1)[-1] == ".git":
        return "it is named .git"
    if any(re.fullmatch(r"[0-9a-f]{2}", n) for n in _names(client, repo_id, f"{base}/objects")):
        return "it holds git's loose objects"
    if "config" in _names(client, repo_id, base or "/") and "[core]" in (read_listed_text(client, repo_id, f"{base}/config") or ""):
        return "it holds git's config file; if this tool did push to it, delete that file in the web interface and run again"
    return None


def describe(client: SeafileClient, repo_id: str, base: str) -> "tuple[str, list[str]]":
    """``(state, lines)``: ``"upgraded"``, ``"old"``, ``"empty"`` or ``"strays"``, and what to tell the person first."""
    head, later, _aside = repolog.head_or_signs(client, repo_id, base)
    if head is not None and (problem := repolog.ambiguous_tail(head)):
        raise UpgradeError("not started: " + problem)
    if head is not None:
        found = fence2.strays(client, repo_id, base, head.state.taken_in, sure=True)
        if found:
            return "strays", [f"This repository is in format 2, and an older version of git-remote-seafile wrote into it ({', '.join(found[:3])})."]
        return "upgraded", ["This repository is already in format 2: nothing to do."]
    if head is None:          # the one answer to "a log was here" (round 12, P5-1): an upgrade must not write entry 0 from the 0.10 refs over a repository whose log was deleted
        if later:
            raise UpgradeError("not started: " + repolog.LOG_IS_GONE.format(path=base or "the library", sign=later) + "; an upgrade would write the 0.10 branches over every branch pushed since")
    reason = git_folder(client, repo_id, base)
    if reason:
        raise UpgradeError(f"not started: {base or 'the library'} is a git folder copied into the library ({reason}), not a repository this tool made; nothing was changed")
    root = _names(client, repo_id, base)
    packs, _idx = _packs(client, repo_id, f"{base}/objects/pack")
    pre2 = [n for n in root if n.startswith("refs.pre2-")]
    has_refs = "refs" in root and bool(_tree(client, repo_id, f"{base}/refs"))
    if not packs and not pre2 and not has_refs:
        from . import doctor2
        if store := doctor2.store_here(client, repo_id, base):
            raise UpgradeError(f"not started: {store}")
        return "empty", ["There is nothing here yet, so there is nothing to upgrade: the first push makes the repository in format 2."]
    lines = [f"This repository is in the old format ({len(packs)} packfile(s)){' and holds large files, which are copied inside the library too' if 'payload' in root else ''}.",
             "After the upgrade, git-remote-seafile 0.12 and later work with it; every older version stops working with it and says so.",
             "Update every machine that uses it first. The old files stay for a month, then a gc removes them."]
    return "old", lines


class NotFetched(UpgradeError):
    """A packfile that is listed did not come; ``reason`` is what happened, for a caller that has advice of its own."""

    def __init__(self, name: str, problem: str) -> None:
        self.reason = f"{name}: {problem}"
        super().__init__(f"{self.reason}: run the command again. If it says this every time, try from another computer or network; if it is the same everywhere, restore that file "
                         "from the library's history")


class _NoNote(UpgradeError):
    """A refusal that must not be followed by advice about the lock-out: what the person should do is in the refusal itself."""


class _Overtaken(_NoNote):
    """Another machine is converting the folder: its ticket is not ours to lift."""


def _lockout_note(client: SeafileClient, repo_id: str, base: str, *, own: bool, refs_moved: bool, backup: bool) -> str:
    """What to add to a refusal that leaves the ticket behind, said from what is true and not from how far a counter got (round 10, R10-3).

    *own*: this run put the ticket (else an earlier run that stopped, or another machine's that is going on); *refs_moved*: the old branch files
    were renamed (by this run or a stopped one), so deleting the ticket alone would let older versions into a repository with no branches;
    *backup*: a complete copy of the old folder is beside the repository.

    A repository that has a log is upgraded, whatever stopped this run (another machine finished it, or the failure came after the commit): what is said then never undoes anything, because the
    log would go on from one state and the older versions from another (upgrade review 2026-12-25, 1)."""
    if repolog.has_entries(client, repo_id, base):
        return "The repository has its log now, so the upgrade is done, by this run or by another machine: do not restore, move or delete anything, and run `git-remote-seafile doctor <url>` to see that it is whole"
    if f"{fence2.TICKET_NONCE}.json" not in fence2._names(client, repo_id, f"{base}/{fence2.TICKET_FOLDER}"):
        return ""
    ticket = f"{base}/{fence2.TICKET_FOLDER}/{fence2.TICKET_NONCE}.json"
    lead = ("Older versions stay locked out of this repository until the upgrade is run again" if own else
            "If an earlier upgrade stopped, and no other machine is upgrading this repository now, older versions are locked out of it: run the upgrade again")
    root = _names(client, repo_id, base)
    held = _moved_aside(client, repo_id, base, root)
    markers = [n for n in sorted(fence2._names(client, repo_id, f"{base}/refs/heads")) if fence2.is_marker(n)]
    locks = [ticket] + ([f"{base}/{fence2.LOCK_FILE}"] if fence2.LOCK_FILE in root else [])
    if refs_moved or held:          # the branches are in refs.pre2-*
        why = ("no complete backup copy of the repository as it is now is beside it" if not backup else
               "they cannot be put back by one rename" if len(held) != 1 or "refs" in root and _tree(client, repo_id, f"{base}/refs") else "")
        if why:
            return f"{lead}. Do not delete {ticket}: the branch files were moved to {base}/refs.pre2-* and {why}, so only finishing the upgrade puts them in the log"
        # A rename, never "move the files back": a folder moved to a name that is there becomes `heads (1)`, and the marker left beside the branches stops an older gc and doctor.
        away = f"delete the folder {base}/refs (it holds nothing but the file that keeps older versions out), " if "refs" in root else ""
        lift = f"to let older versions in without finishing, restore the branches in the library's web interface, in this order: {away}rename {base}/{held[0]} to refs, then delete {' and '.join(locks)}"
    else:
        lift = f"to let them in without finishing, delete {' and '.join(locks + [f'{base}/refs/heads/{n}' for n in markers])} in the library's web interface"
    guard = "" if own else "; while another machine is upgrading, leave the file"
    return f"{lead}; {lift}{guard}"


def _said_with(exc: BaseException, note: str) -> str:
    """A refusal's words and the note that follows it, as two sentences."""
    return f"{str(exc).rstrip().rstrip('.')}. {note}"


def require_folder(client: SeafileClient, repo_id: str, base: str) -> None:
    """A path that was typed must be there: a missing folder lists as empty, and a mistyped one was "nothing here to upgrade", exit 0 (scan V8)."""
    if base and not folder_is_there(client, repo_id, base):
        raise UpgradeError(f"there is no folder {base} in this library, so there is nothing to upgrade: check the path")


@dataclass
class _Facts:
    """What is true of the lock-out, kept as it happens: a refusal in the middle of a step still says what was done before it (round 10 review, F4)."""

    own_ticket: bool = False          # this run put the ticket (else an earlier run did, or another machine's is going on)
    refs_moved: bool = False          # the old branch files were renamed, by this run or a stopped one
    has_backup: bool = False          # a complete copy of the old folder is beside the repository
    before_move: dict[str, str] = field(default_factory=dict)


def _lock_out(client: SeafileClient, repo_id: str, base: str, say: Callable[[str], None], sleep: Callable[[float], None], facts: _Facts) -> None:
    """The step both the upgrade and the take-in begin their irreversible part with: the ticket that keeps older versions out, and the wait for the ones already in.

    One function, so that what a refusal after it may say (``_lockout_note``) is asked of one place (round 10, R10-3)."""
    say("Locking out older versions...")
    facts.own_ticket = fence2.put_ticket(client, repo_id, base)
    _wait_for_old_clients(client, repo_id, base, say, sleep)


@dataclass
class _Survey:
    """What the upgrade has read and judged before it asks for anything that cannot be undone."""

    walk: "_Walk"
    seen_refs: "dict[str, str]"
    seen_side: "dict[str, str]"
    aside: "dict[str, int]"
    aside_idx: "dict[str, int]"
    warnings: "list[str]"
    backup_bytes: int
    old_payload: "dict[str, int]"
    stopped: "dict[str, int]"


def _survey(client: SeafileClient, repo_id: str, base: str, *, say: Callable[[str], None], allow_low_disk: bool, no_backup: bool, root: "dict[str, str]", pre2: "list[str]",
            packs: "dict[str, int]", idx: "dict[str, int]", sources: list[dict[str, str]], tmp: Path) -> _Survey:
    """Every packfile and every branch read, and every refusal that is made before the lock-out ticket (the dry run makes them all too).  Writes nothing."""
    widths = {len(sha) for source in sources for sha in source.values()}
    # Without a packfile in objects/pack the branches say which hash the repository uses: a SHA-256 one was read as SHA-1, and its good packfiles were "could not be checked" (W732).
    walk = _Walk(client, repo_id, tmp, None if packs or len(widths) != 1 else "sha256" if widths == {64} else "sha1")
    say("Reading every packfile and checking every branch...")
    walk.add(f"{base}/objects/pack", packs, idx)
    seen_refs, seen_side = _merge_sources(sources, walk)
    stopped = _from_a_stopped_run(client, repo_id, base, walk, {**seen_refs, **seen_side}, allow_low_disk, say)
    if stopped:
        say("Some branches are missing objects: the packs that a stopped upgrade had copied already are looked at too.")
    aside, aside_idx = _from_aside(client, repo_id, base, walk, {**seen_refs, **seen_side}, allow_low_disk)
    if aside:
        say("Some branches are missing objects: the packs that the cleanup of an older version had set aside are taken back with the others.")
    missing = sorted(walk.incomplete({**seen_refs, **seen_side}))
    machines = _machines(walk, sorted({v for n, v in {**seen_refs, **seen_side}.items() if n not in missing}))
    if machines:
        say(machines)
    warnings: "list[str]" = []
    busy = _just_pushed(client, repo_id, base)
    if busy:
        warnings.append(busy)
    backup_bytes = 0
    if no_backup:          # then only the library's history can take it back
        from .library_setup import way_back
        refusal, history_warning = way_back(client.get_history_limit(repo_id))
        warnings.append("no copy is made (--no-backup): " + (refusal or history_warning or "only the library's history could take this upgrade back"))
    elif not pre2:          # a stopped run that moved the folders has its copy already, or cannot have one
        backup_bytes = backup.total(backup.tree(client, repo_id, base, (fence2.TICKET_FOLDER, fence2.LOCK_FILE)))
    if missing:
        shown = ", ".join(missing[:5]) + (f" and {len(missing) - 5} more" if len(missing) > 5 else "")
        warnings.append(f"{len(missing)} branch(es) or tag(s) are already missing objects ({shown}); they will be recorded as broken, and nothing in this repository can bring the objects back")
    old_payload = _old_payload_sizes(client, repo_id, base) if "payload" in root else {}
    if "payload" in root and _old_cleanup_record(client, repo_id, base)[1]:          # read before the lock as well: `--dry-run` says it, and nobody is locked out by surprise
        warnings.append("payload/gc-seen.json (what the last large-file cleanup saw) cannot be read: the first cleanup will ask before it takes anything out of use")
    sound_tips = sorted({v for n, v in {**seen_refs, **seen_side}.items() if n not in missing})
    unreadable: "list[str]" = []
    there = {name[:64] for name in old_payload}
    left = {name[:64] for name, entry in _in_payload2(client, repo_id, base).items() if name[:64] not in there and _whole(client, repo_id, base, walk, entry)}
    gone = _needed_and_lost(walk, sound_tips, there | left, unreadable)
    if unreadable:
        warnings.append(f"{len(unreadable)} list(s) of large files in old commits cannot be read ({unreadable[0]}); a large file that only they name, and that is not in this repository, will not be recorded as lost")
    if gone:
        warnings.append(f"{len(gone)} large file(s) that old snapshots name are not in this repository ({gone[0][:12]}{' ...' if len(gone) > 1 else ''}); they will be recorded as lost here (if another vault holds them, nothing is lost there)")
    short_quota = quota_short(client, backup_bytes + _still_to_copy(client, repo_id, base, {**packs, **idx}) + (_still_to_copy(client, repo_id, base, {**aside, **aside_idx}, ASIDE) if aside else 0)
                              + sum(old_payload.values()))
    if short_quota:          # before the lock: a copy refused half way leaves the repository half converted
        raise UpgradeError(f"not started: {short_quota}. Free space first" + ("" if no_backup or pre2 else ", or add --no-backup (no backup copy is made then)"))
    stuck = fence2.old_locks(client, repo_id, base).problem          # before the ticket, which does not run out: and `--dry-run` must say it too
    if stuck:
        raise UpgradeError(f"not started: {stuck}")
    if packs and not (seen_refs or seen_side):          # the same refusal as after the rename, said before the ticket: it locked everyone out, made a backup copy each run, and then stopped (review of the classes A, B, C, S, X)
        raise UpgradeError("not started: the repository has packfiles and no branch or tag, which the upgrade cannot judge; run 'git-remote-seafile doctor <url>'. Nothing was changed.")
    return _Survey(walk, seen_refs, seen_side, aside, aside_idx, warnings, backup_bytes, old_payload, stopped)


def _require_whole_view(client: SeafileClient, repo_id: str, *, say: Callable[[str], None], confirm: "Callable[[str], bool] | None", check_only: bool) -> None:
    """An upgrade moves the old folders away whole, names in the log what it could list, and gives the rest to ``gc``: a branch hidden from this account by a folder
    permission would be deleted a month later, its commits with it, and nobody would be told (W583).  The person who owns the library sees all of it, so where there is
    one the upgrade is theirs to run; where there is none (a group's library) or the server does not say, the person decides."""
    risk = client.hidden_history_risk(repo_id, "branches", lost_raises=True)
    if risk is None:
        return
    if isinstance(risk, HiddenFromMember):
        raise UpgradeError(f"not started: {risk}. An upgrade takes over only the branches it can see, and a hidden one would be lost: run it as the library's owner")
    warning = f"{risk}. An upgrade takes over only the branches it can see, and a hidden one would be lost: make sure that no folder in this library has a permission of its own"
    say(f"Warning: {warning}.")
    if not check_only and confirm is not None and not confirm("Go on, with no folder hidden from this account?"):
        raise UpgradeError("not started: nothing was changed")


def upgrade(client: SeafileClient, repo_id: str, repo_path: str, *, say: Callable[[str], None],
            sleep: Callable[[float], None] = time.sleep, allow_low_disk: bool = False, confirm: "Callable[[str], bool] | None" = None,
            no_backup: bool = False, check_only: bool = False) -> str:
    """Do it.  Returns a sentence for the person; raises :class:`UpgradeError` when it cannot go on.  *confirm* is asked, before the lock and the rename that cannot be undone, whether to
    go on when branches are already missing objects (the walk has read every pack by then); ``None`` goes on after saying so."""
    base = repo_path.rstrip("/")
    state, lines = describe(client, repo_id, base)
    if state == "upgraded":
        return lines[0]
    if state == "empty":
        require_folder(client, repo_id, base)          # "nothing there" is also what a folder that does not exist looks like
        return lines[0]
    _require_whole_view(client, repo_id, say=say, confirm=confirm, check_only=check_only)
    if state == "strays":
        if check_only:
            _take_in_preflight(client, repo_id, base, allow_low_disk)          # everything the take-in refuses before its ticket, said by the dry run too (round 8, R5-3b)
            return lines[0] + " Run the upgrade again to take it in. This look did not open the packfiles of the older version, so the upgrade can still find something in them that stops it."
        return _take_in(client, repo_id, base, say=say, sleep=sleep, allow_low_disk=allow_low_disk)
    if not check_only:          # the test writes and removes a file: a check writes nothing
        say("Testing the server...")
        from . import servertest
        problem = servertest.write_once_problem(client, repo_id, base)
        if problem:
            raise UpgradeError(f"not started: {problem}")
    root = _names(client, repo_id, base)
    conflicts, truncated = find_conflict_copies(client, repo_id, base)
    if truncated:
        raise UpgradeError("not started: the walk for Seafile conflict copies stopped before the end of the repository, so it cannot be told whether branches are hidden among them; "
                           "run 'git-remote-seafile doctor <url>' and remove the copies it finds")
    conflicts = [c for c in conflicts if not fence2.is_marker(c)]
    if conflicts:
        raise UpgradeError("Seafile made conflict copies in this repository, which an upgrade cannot tell from branches:\n  " + "\n  ".join(conflicts[:10])
                           + "\nRemove them (RUNBOOK.md section 4) and run the upgrade again.")
    packs, idx = _packs(client, repo_id, f"{base}/objects/pack")
    pre2 = sorted(n for n in root if n.startswith("refs.pre2-"))
    seen_before = _survey_refs(client, repo_id, base, (["refs"] if "refs" in root else []) + pre2)
    for name in pre2 * 2:          # one that says it is empty is left out of the copy, and that was called whole: it says so three times (W807)
        if not seen_before[name]:
            seen_before.update(_survey_refs(client, repo_id, base, [name]))
    if not allow_low_disk:
        short = scratch_shortfall(scratch_needed(sum(packs.values()) + sum(idx.values())))
        if short:
            raise UpgradeError(f"not started: {short}")
    raw_head = file_of(client, repo_id, f"{base}/HEAD", max_bytes=MAX_TEXT_FILE_BYTES)
    head_text = raw_head.decode("utf-8", errors="replace").strip(" \t\r\n") if raw_head else None
    tmp = git_util.new_scratch("git-seaf-upgrade-")
    moved_before = [n for n in pre2 if seen_before[n]]          # an empty folder is no sign that the branches are aside
    facts = _Facts(refs_moved=bool(moved_before))          # what a refusal may say about lifting the lock-out follows from these facts
    if moved_before:          # a stopped run that moved the folders: its copy is there or it is not, and a refusal before the copy step must not say it is not (round 10 review, F3)
        try:
            facts.has_backup = _way_back(client, repo_id, base)[0] is not None
        except (UpgradeError, SeafileAPIError):
            facts.has_backup = False
    try:
        survey = _survey(client, repo_id, base, say=say, allow_low_disk=allow_low_disk, no_backup=no_backup, root=root, pre2=moved_before, packs=packs, idx=idx, sources=list(seen_before.values()), tmp=tmp)
        walk, seen_refs, seen_side, aside, aside_idx = survey.walk, survey.seen_refs, survey.seen_side, survey.aside, survey.aside_idx
        warnings, backup_bytes, old_payload, stopped = survey.warnings, survey.backup_bytes, survey.old_payload, survey.stopped
        if check_only:
            for warning in warnings:
                say(f"Warning: {warning}.")
            return (f"Ready to upgrade: {len(seen_refs) + len(seen_side)} branch(es) and tag(s), {len(packs)} packfile(s), {sum(packs.values()):,} bytes"
                    + (f", {len(old_payload)} large file(s)" if old_payload else "") + (f"; a backup copy of {backup_bytes:,} bytes is made first" if backup_bytes else "")
                    + ". Nothing was changed.")
        if warnings:
            for warning in warnings:
                say(f"Warning: {warning}.")
            if confirm is not None and not confirm(f"{'; '.join(warnings)}. Go on with the upgrade?"):
                raise UpgradeError("not started: nothing was changed")
        _lock_out(client, repo_id, base, say, sleep, facts)

        def not_overtaken(also: "str | None" = None) -> None:
            """Another machine that upgraded, or is upgrading, this repository since this one looked at it: its folder is no longer the old one, and a copy of it is no way back."""
            now = repolog.writer_head(client, repo_id, base)
            if now is not None:
                raise _AlreadyUpgraded()
            if sorted(n for n in _names(client, repo_id, base) if n.startswith("refs.pre2-") and n != also) != pre2:
                raise _Overtaken("another machine is upgrading this repository now: wait for it to finish, then run `doctor`")

        try:
            not_overtaken()
        except _AlreadyUpgraded:
            return "Another machine finished the upgrade first: nothing more to do here."
        if not no_backup:          # after the lock, so that nothing is pushed while it is made; before anything of the original is changed
            if moved_before:          # a run that stopped had moved folders already: the copy to go back to is the one made before that
                copied, outdated = _way_back(client, repo_id, base)
                if outdated is not None:
                    say(f"Warning: the backup copy at {outdated} does not hold what is here now (a branch or packfile differs), so it is no way back to this state, and the folder is partly "
                        "converted; only the library's history could take it back.")
                elif copied is None:
                    say("Warning: a stopped upgrade left no complete backup copy, and the folder is partly converted now; only the library's history could take it back.")
            else:
                try:
                    copied = backup.copy(client, repo_id, base, skip=(fence2.TICKET_FOLDER, fence2.LOCK_FILE, *pre2), say=say, confirm=not_overtaken)
                except _AlreadyUpgraded:
                    return "Another machine finished the upgrade first: nothing more to do here. An unfinished copy may be beside the repository; delete it."
                except SeafileAPIError as exc:
                    try:          # the copy does not match when another machine converted the folder under it: that is the thing to say
                        not_overtaken()
                    except _AlreadyUpgraded:
                        return "Another machine finished the upgrade first: nothing more to do here. An unfinished copy may be beside the repository; delete it."
                    raise UpgradeError(f"the backup copy could not be made ({exc}); nothing of the repository was changed; "
                                       "run the upgrade again, or add --no-backup to go on without a copy") from exc
            facts.has_backup = bool(copied)
            if copied:
                say(backup.steps(base, copied))          # said before anything changes, so that it is on the screen whatever happens next
        moved = None
        try:
            moved = _rename_refs(client, repo_id, base, facts, overtaken=not_overtaken)
            not_overtaken(also=moved)          # a rename that landed inside another machine's window, or found nothing to move because that machine had (round 12, P2-3)
        except _AlreadyUpgraded:
            return "Another machine finished the upgrade first: nothing more to do here." + (f" This machine's rename of refs/ landed inside that upgrade: run `git-remote-seafile doctor <url>`, which says whether {moved} (a folder that holds only the other machine's marker) is left to take in." if moved else "")
        for line in fence2.put_back(client, repo_id, base, None):
            say(f"Wrote {line}.")
        late_packs, late_idx = _packs(client, repo_id, f"{base}/objects/pack")
        if set(late_packs) - set(packs):
            walk.add(f"{base}/objects/pack", late_packs, late_idx)
            packs, idx = late_packs, late_idx
        folders = pre2 + ([moved] if moved else [])
        sources = _after_move(client, repo_id, base, folders, moved, seen_before, facts)
        if not sources or not any(sources):
            if packs:
                raise UpgradeError("the repository has packfiles and no branch or tag: this is not an upgrade the helper can judge; run 'git-remote-seafile doctor <url>'.")
        say("Copying the packfiles inside the library (no data is sent)...")
        renamed = _copy_packs(client, repo_id, base, packs, idx)
        refs, side = _merge_sources(sources, walk)
        if not aside:          # a branch moved during the lock may need them too
            aside, aside_idx = _from_aside(client, repo_id, base, walk, {**refs, **side}, allow_low_disk, "stopped, run it again")
        if aside:
            renamed.update(_copy_packs(client, repo_id, base, aside, aside_idx, ASIDE))
            refs, side = _merge_sources(sources, walk)
        broken = sorted(set(walk.incomplete({**refs, **side})) | set(walk.not_a_commit({**refs, **side})))
        payload_indexes, payload_lost, payload_old, payload_names = _take_in_payload(client, repo_id, base, walk, sorted({v for n, v in {**refs, **side}.items() if n not in broken}), say)          # a broken ref's history cannot be walked
        old_files = sorted([f"objects/pack/{n}" for n in (*packs, *idx)] + [f"{f}/" for f in folders] + payload_old)
        retired = lists2.retired(lists2.write_lists(client, repo_id, base, "retired", 0, old_files), "removed", 0)
        head_ref = head_text.split(":", 1)[1].strip(" \t") if head_text and head_text.startswith("ref:") else "refs/heads/main"
        seen: "repolog.Listed | None" = None
        seen_tips, seen_unreadable = _old_cleanup_record(client, repo_id, base) if "payload" in root else ({}, False)
        if seen_tips:
            seen = lists2.write_seen(client, repo_id, base, 0, seen_tips)
        if seen_unreadable:          # the first cleanup then asks a person, as after a record that repair set aside
            say("Warning: payload/gc-seen.json cannot be read, so the first cleanup cannot notice a branch deleted since the last one; it will ask before it takes anything out of use.")
            retired += lists2.retired(lists2.write_lists(client, repo_id, base, "damaged", 0, [f"{lists2.FOLDER}/seen-0-00000000"]), "damaged", 0)
        entry = repolog.State(
            refs={**refs, **side}, head=head_ref if is_valid_ref_name(head_ref) else "refs/heads/main",
            object_format=_object_format(refs, packs),
            packs=tuple(repolog.Pack(renamed.get(n, n), {**packs, **aside, **stopped}[n], walk.hashes[n]) for n in sorted({**packs, **aside, **stopped})),
            indexes=payload_indexes, lost=payload_lost,
            retired=retired, broken=tuple(broken), taken_in=tuple(folders), seen=seen)
        aside_left = "aside" in _names(client, repo_id, f"{base}/objects")          # asked now: after the commit nothing asks the server anything

        def first_entry(parent: "repolog.State | None", seq: int) -> repolog.State:
            if parent is not None:
                raise _AlreadyUpgraded()                # another machine wrote a good entry first
            _check_sources(client, repo_id, base, folders, sources)
            payload2.require_still_there(client, repo_id, base, payload_names, 0)
            return replace(entry, retired=tuple(replace(r, since=seq) for r in entry.retired))          # number 1 when entry 0 was stored damaged: `at` is stamped on a record of this entry's number

        try:
            repolog.commit(client, repo_id, base, first_entry, started_from=None)          # a damaged first entry blocks publication until recovery
        except _AlreadyUpgraded:
            return "Another machine finished the upgrade first: nothing more to do here."
        except repolog.LogError as exc:          # entry 0 may be there, or a newer version's: nothing to restore or delete before a look at the log (round 10 review, F1; an unknown outcome is one of these)
            raise _NoNote(f"{exc}; run `git-remote-seafile doctor <url>` to see where the repository stands, and run the upgrade again only if it says entry 0 was not written") from exc
        # The commit point is behind us: what follows only makes the sentence.  A request here that failed was reported as an upgrade that stopped, with advice that split the history (upgrade review 2026-12-25, 1).
        text = f"Upgraded: {len(refs)} branch(es) and tag(s), {len({**packs, **aside, **stopped})} packfile(s); older versions are locked out."
        if side:
            text += f" {len(side)} differing value(s) were kept as {', '.join(sorted(side))}."
        if payload_indexes:
            text += f" {len(payload_old)} large file(s) were copied inside the library."
        if payload_lost:
            text += f" Warning: {len(payload_lost)} large file(s) that old snapshots name are not in this repository and are recorded as lost here."
        if aside_left:
            text += f" '{ASIDE}' (what the cleanup of an older version had set aside) is left as it is: only `repair` reads it, when a branch cannot be read to the end; delete it when you are satisfied."
        if broken:
            text += f" Warning: {len(broken)} ref(s) were already missing objects and are recorded as broken: {', '.join(broken[:5])}."
        return text
    except (UpgradeError, repolog.LogError, SeafileAPIError, OSError, git_util.GitError) as stopped:          # a refusal after this run's own ticket says how the lock-out is lifted
        refusal = UpgradeError(local_failure(stopped)) if isinstance(stopped, OSError) else stopped          # a full disk too (W624)
        if isinstance(refusal, _NoNote):
            raise
        try:
            note = _lockout_note(client, repo_id, base, own=facts.own_ticket, refs_moved=facts.refs_moved, backup=facts.has_backup)
        except (UpgradeError, repolog.LogError, SeafileAPIError, OSError, git_util.GitError) as unlisted:
            note = f"Whether the upgrade was finished could not be looked at ({unlisted}): do not restore, move or delete anything before `git-remote-seafile doctor <url>` has said where the repository stands"
        if not note:
            if refusal is stopped:
                raise
            raise refusal from stopped
        raise UpgradeError(_said_with(refusal, note)) from stopped
    finally:
        remove_tree(tmp)


def _take_in_preflight(client: SeafileClient, repo_id: str, base: str, allow_low_disk: bool) -> tuple[repolog.Head, dict[str, dict[str, str]]]:
    """Everything the take-in refuses, asked before its ticket and before ``--dry-run`` answers: the log it works on, the refs it will read, the disk it will fill, the old locks it must wait for."""
    head = repolog.writer_head(client, repo_id, base)
    if head is None:
        raise UpgradeError("not started: the repository's log was there a moment ago and is not there now (the library was put back to an earlier state, or the folder was moved): run the upgrade again, which says what is there")
    before = _names(client, repo_id, base)
    folders = (["refs"] if "refs" in before else []) + [n for n in before if n.startswith("refs.pre2-") and n not in head.state.taken_in]
    surveyed = _survey_refs(client, repo_id, base, folders)
    coming, coming_idx = _packs(client, repo_id, f"{base}/objects/pack")          # always: it refuses a name that is no pack's before the lock, with or without --allow-low-disk (round 11, Opus O6)
    held = _names_with_sizes(client, repo_id, f"{base}/{PACK2}")
    to_copy = sum(s for n, s in coming.items() if held.get(n) != s) + sum(s for n, s in coming_idx.items() if held.get(n) != s)
    if not allow_low_disk:          # the walk downloads every pack the log names and every new one: asked before the lock, as "not started" says (round 4, F4)
        short = scratch_shortfall(scratch_needed(sum(p.size for p in head.state.packs) + to_copy))
        if short:
            raise UpgradeError(f"not started: {short}")
    # The copies count towards the quota as `upgrade` says (round 11, Opus O5: this was the one sibling that did not ask).  Large files the walk will find
    # are not counted: which are needed is known only after the walk; a quota that cannot be read does not refuse.
    full = quota_short(client, to_copy)
    if full:
        raise UpgradeError(f"not started: {full}. Free space first")
    stuck = fence2.old_locks(client, repo_id, base).problem
    if stuck:
        raise UpgradeError(f"not started: {stuck}")
    listed = _large_files_listed(client, repo_id, base, head.state.indexes, "not started")          # read again after the walk, as it is then
    repolog.require_nothing_gone(client, repo_id, base, head.state, "the upgrade was not started")          # before the lock and before anything makes the folder of a deleted pack again (W615)
    if gone := payload2.deleted_folder(client, repo_id, base, listed - set(head.state.lost), set()):
        raise UpgradeError(f"not started: {gone}, then run the upgrade again")
    return head, surveyed


def _large_files_listed(client: SeafileClient, repo_id: str, base: str, indexes: "tuple[repolog.Listed, ...]", so_far: str) -> "set[str]":
    """The hashes the large-file *indexes* list.  One that is damaged, gone or never given is said with the way out (*so_far*: what was done until now): the take-in ended in its bare name."""
    try:
        return payload2.read_listing(client, repo_id, base, indexes, again=None).hashes() if indexes else set()
    except (lists2.DamagedList, ListedButUnreadableError) as exc:
        raise UpgradeError(f"{so_far}: {lists2.way_on(exc, 'run the upgrade again')}") from exc


def _take_in(client: SeafileClient, repo_id: str, base: str, *, say: Callable[[str], None], sleep: Callable[[float], None],
             allow_low_disk: bool) -> str:
    """Take in what an older version wrote into a repository in format 2: its refs become ``<name>-from-old-client``."""
    head, seen_before = _take_in_preflight(client, repo_id, base, allow_low_disk)
    facts = _Facts()
    _lock_out(client, repo_id, base, say, sleep, facts)
    moved = _rename_refs(client, repo_id, base, facts)
    for line in fence2.put_back(client, repo_id, base, head.state):
        say(f"Wrote {line}.")
    root = _names(client, repo_id, base)
    folders = sorted(n for n in root if n.startswith("refs.pre2-") and n not in head.state.taken_in)
    if moved and moved not in folders:
        folders.append(moved)
    sources = _after_move(client, repo_id, base, folders, moved, seen_before, facts)
    old_packs, old_idx = _packs(client, repo_id, f"{base}/objects/pack")
    live = {p.name for p in head.state.packs}          # by what the log names, not by what the folder holds: a retired copy still in objects/pack2 is no part of the log (round 10, R10-1)
    new_packs = {n: s for n, s in old_packs.items() if n not in live}
    new_idx = {n: s for n, s in old_idx.items() if n[:-4] + ".pack" not in live}
    tmp = git_util.new_scratch("git-seaf-upgrade-")
    try:
        walk = _Walk(client, repo_id, tmp, head.state.object_format)
        known = {p.name: p.size for p in head.state.packs}
        walk.add(f"{base}/{PACK2}", known, {})
        walk.hashes.update({p.name: p.sha256 for p in head.state.packs})
        originals = sorted({(name, sha) for source in sources for name, sha in source.items()})
        # Reachability uses values only. Names must not collapse two histories before the pack walk.
        added = {sha: sha for _, sha in originals}
        # A pack an earlier upgrade took in, which `gc` has since merged away, is still in objects/pack for a month: its objects are in the log, so it is copied again only if a value needs it.
        before = _taken_packs(client, repo_id, base, head.state, say)
        again = {n: new_packs.pop(n) for n in sorted(new_packs) if n in before}
        again_idx = {n: new_idx.pop(n) for n in sorted(new_idx) if n[:-4] + ".pack" in again}
        _add_what_reads(walk, f"{base}/objects/pack", new_packs, new_idx, say)
        if again and walk.incomplete(added):
            _add_what_reads(walk, f"{base}/objects/pack", again, again_idx, say)
            new_packs, new_idx = {**new_packs, **again}, {**new_idx, **again_idx}
        aside, aside_idx = _from_aside(client, repo_id, base, walk, added, allow_low_disk, "stopped, run it again", say)
        incomplete = set(walk.incomplete(added))
        branches = {f"refs/heads/{sha}": sha for name, sha in originals if name.startswith("refs/heads/")}
        wrong_kind = {branches[name] for name in walk.not_a_commit(branches)}
        broken_pairs = {(name, sha) for name, sha in originals if sha in incomplete or (name.startswith("refs/heads/") and sha in wrong_kind)}
        needed = _needed_by_taken_in(walk, head, sorted({sha for name, sha in originals if (name, sha) not in broken_pairs}), folders, sorted({name for name, _sha in originals}))          # a broken value has no readable manifests.  Asked before anything is copied: it can refuse, and each run again left two more packs
        start = head.top + 1          # the entry that will name the copies
        made, fresh_packs, fresh_idx = _copy_packs_under_new_names(client, repo_id, base, new_packs, new_idx, start=start)
        aside_made, aside_fresh, aside_fresh_idx = _copy_packs_under_new_names(client, repo_id, base, aside, aside_idx, start=start, folder=ASIDE)
        for old, new in {**made, **aside_made}.items():
            if old.endswith(".pack"):
                walk.hashes[new] = walk.hashes[old]          # the bytes are the same; the name is new
        # Side names are made from the ORIGINAL ref name, inside `change`, against the log as it is then: a second take-in at the same moment must
        # not add a second side ref, or one with a doubled suffix (second review round, A6).
        copied = {**fresh_packs, **aside_fresh}
        packs = tuple(repolog.Pack(n, copied[n], walk.hashes[n]) for n in sorted(copied))
        indexes, lost, adopted_names, old_payload = _take_in_old_payload(client, repo_id, base, head, needed, say)
        old_files = sorted([f"objects/pack/{n}" for n in (*new_packs, *new_idx)] + [f"{f}/" for f in folders] + old_payload)          # what was taken in is retired like what `upgrade` takes in: `gc` removes it after a month
        retired_lists = lists2.write_lists(client, repo_id, base, "removed", head.top + 1, old_files)
        placed: dict[str, str] = {}
        missing: list[str] = []

        def change(state: "repolog.State | None", seq: int) -> repolog.State:
            state = repolog.still_there(state)
            fresh_folders = set(folders) - set(state.taken_in)
            if not fresh_folders:
                raise _AlreadyTakenIn()
            now = {p.name for p in state.packs}
            if any(p.name not in now for p in head.state.packs) or any(i not in state.indexes for i in head.state.indexes):          # a large-file cleanup replaces indexes (W380)
                # The walk judged which values are whole against the packs the log named when it began.  A `gc --full` since has taken packs out of the log
                # (what it merged or no ref reaches), and a side ref recorded now could rest on objects that only such a pack held (round 11, Opus O7;
                # the counterpart of push's check that what it built on is still reached).  Nothing is written; the next run walks the log as it is.
                raise _LogMoved()
            refs = dict(state.refs)
            _check_sources(client, repo_id, base, folders, sources)
            payload2.require_still_there(client, repo_id, base, adopted_names, state.floor)          # the copies this run made, before their hashes stop being recorded as lost
            chosen: dict[str, str] = {}
            broken_names: set[str] = set()
            for original, sha in originals:
                stems = "|".join(re.escape(s) for s in {original, _side_stem(original, set(refs))})
                side_of = re.compile(f"(?:{stems})-from-old-client(?:-\\d+)?")
                if refs.get(original) == sha or any(v == sha and side_of.fullmatch(r) for r, v in refs.items()):
                    continue          # the value is the ref now, or a side ref already holds it (another take-in got there first)
                final = _side_name(original, set(refs) | set(chosen))
                chosen[final] = sha
                if (original, sha) in broken_pairs:
                    broken_names.add(final)
            since = tuple(i for i in state.indexes if i not in head.state.indexes) if lost else ()
            missing[:] = sorted(set(lost) - _large_files_listed(client, repo_id, base, since, "nothing was taken in"))          # uploaded by another machine since this run looked: listed, so not lost (W516)
            refs.update(chosen)
            placed.clear()
            placed.update(chosen)
            known_names = {p.name for p in state.packs}
            return replace(
                state, refs=refs, packs=state.packs + tuple(p for p in packs if p.name not in known_names),
                indexes=state.indexes + tuple(i for i in indexes if i not in state.indexes),
                retired=state.retired + lists2.retired(retired_lists, "removed", seq),
                lost=tuple(sorted((set(state.lost) - {n[:64] for n in adopted_names}) | set(missing))),          # bytes found now are no longer lost
                broken=tuple(sorted(set(state.broken) | broken_names)),
                taken_in=tuple(sorted(set(state.taken_in) | set(folders))))

        try:
            won = repolog.commit(client, repo_id, base, change, started_from=repolog.start_of(head))
        except _AlreadyTakenIn:
            return "Already taken in: another machine did it first, nothing more to do here."
        except _LogMoved:
            raise UpgradeError("the repository's packfiles changed while this ran (a gc took some out of the log,  or a large-file cleanup replaced its indexes), so what was judged whole may no longer be: nothing was written; run the command again") from None
        except repolog.OutcomeUnknown as exc:
            raise UpgradeError(str(exc)) from exc
        except repolog.LogError as exc:          # the repository is in format 2 already: the ticket is never to be deleted, and there is nothing to restore
            raise UpgradeError(str(exc)) from exc
        broken_now = [n for n in placed if n in won.state.broken]
        text = f"Taken in: {len(placed)} value(s) an older version wrote, kept as {', '.join(sorted(placed)) or 'nothing new'}."
        if broken_now:
            text += f" Warning: {len(broken_now)} of them are missing objects and recorded as broken."
        if missing:
            text += f" Warning: {len(missing)} large file(s) they need were not found and are recorded as lost."
        return text + f" The log is at entry {won.seq}."
    finally:
        remove_tree(tmp)


def _add_what_reads(walk: "_Walk", folder: str, packs: "dict[str, int]", idx: "dict[str, int]", say: "Callable[[str], None]") -> None:
    """Add each of an older version's new packs, leaving out (of *packs* too: it is then neither copied nor retired) one that is damaged.  One such pack stopped every take-in,
    and with it every push; what needed it is recorded as broken instead."""
    for name, size in sorted(packs.items()):
        try:
            walk.add(folder, {name: size}, idx)
        except _Damaged as exc:
            say(f"Note: {str(exc).partition(' Restore that file')[0]} It is left where it is and not taken in; a branch or tag that needs it is recorded as broken. Once that file is "
                "restored from the library's history, run 'git-remote-seafile repair <url>'.")
            del packs[name]


def _taken_packs(client: SeafileClient, repo_id: str, base: str, state: repolog.State, say: "Callable[[str], None] | None" = None) -> "set[str]":
    """The packs in ``objects/pack`` that a retired list names: taken in already.  A list that cannot be read proves nothing, and its packs are copied again (space, not data)."""
    say = say or main_say
    taken: "set[str]" = set()
    for item in state.retired:
        if item.kind in ("removed", "deleting"):
            try:
                names = lists2.read_list(client, repo_id, base, item.name, item.sha256)
            except (SeafileAPIError, repolog.LogError) as exc:          # a list of a newer format is not read either (round 10 review, F2)
                say(f"Note: the retired list {item.name} cannot be read ({exc}), so packs it names may be copied again.")
                continue
            taken.update(n[len("objects/pack/"):] for n in names if n.startswith("objects/pack/") and n.endswith(".pack"))
    return taken


class _LogMoved(Exception):
    """A pack the take-in's walk used has left the log since it began."""


class _AlreadyTakenIn(Exception):
    """Every folder this take-in meant to take in is already named by the log."""


def _needed_by_taken_in(walk: "_Walk", head: repolog.Head, tips: "list[str]", folders: "list[str]", names: "list[str]") -> "set[str]":
    """The large files the values being taken in name and the log's branches do not.  A snapshot of a later version, or one that makes no sense, stops the take-in: which files it needs is not
    known, nothing in the log can say that it is not, and once its folder is taken in no later version looks at it again.  So the refusal names both ways out."""
    if not tips or walk.bare is None:
        return set()
    bare = walk.bare

    def run(args: "list[str]", input_bytes: "bytes | None" = None) -> "tuple[bytes, bytes, int]":
        done = run_git_checked([*git_util.inside(bare), *args], input=input_bytes, capture_output=True, env=walk.env, check=False)
        return done.stdout, done.stderr, done.returncode

    parents = sorted({v for n, v in head.state.refs.items() if n not in head.state.broken})
    settled = ("Nothing was taken in and nothing is lost, but until this is settled nobody can push here and gc deletes nothing. ")
    pushed = ", ".join(names[:10]) + (f" and {len(names) - 10} more" if len(names) > 10 else "")
    leave_out = (f"leave out all that older versions pushed there: in the library's web interface move {' and '.join(sorted(folders))} out of the repository's folder, to another folder of the "
                 f"library. That leaves out every one of these: {pushed}. Then push each of them again with this version, from a clone that has it")
    senseless: "list[str]" = []
    try:
        needed = payload2.needed_by(run, tips, parents, senseless)
    except repolog.NewerFormat as exc:
        raise UpgradeError(f"what an older version pushed cannot be taken in: {exc}. {settled}Run `git-remote-seafile upgrade <url>` with that newer version, from any machine; if you cannot, {leave_out}") from exc
    except SeafileAPIError as exc:
        raise UpgradeError(f"a payload manifest in the history could not be read ({exc}); run 'git-remote-seafile doctor <url>'") from exc
    if senseless:
        raise UpgradeError(f"what an older version pushed cannot be taken in, because no version can read a snapshot in it ({senseless[0]}). {settled}To go on, {leave_out}")
    return needed


def _out_of_use(client: SeafileClient, repo_id: str, base: str, wanted: "set[str]") -> "dict[str, dict[str, int]]":
    """One whole copy of each *wanted* large file that no index names and that is there all the same, as ``{fan-out folder: {name: size}}``: recorded as lost, one that a cleanup had taken out of
    use was deleted with its month (W710).  The folders say what is there and the bytes what it is; a retired list that is gone just now said "nowhere" (W715)."""
    found: "dict[str, dict[str, int]]" = {}
    try:
        for prefix in sorted({sha[:2] for sha in wanted}):
            folder = f"{base}/{payload2.FOLDER}/{prefix}"
            for name, size in sorted(file_sizes(agreed_entries(client, repo_id, folder)).items()):
                held = {leaf[:64] for leaf in found.get(prefix, ())}
                if payload2.parse_name(name) is not None and name[:64] in wanted - held and holds_the_object(client, repo_id, f"{folder}/{name}", name[:64]):
                    found.setdefault(prefix, {})[name] = size
    except SeafileAPIError as exc:
        raise UpgradeError(f"the large files that are out of use could not be looked through ({exc}), so nothing was taken in and nothing was recorded as lost; run the command again") from exc
    return found


def _take_in_old_payload(client: SeafileClient, repo_id: str, base: str, head: repolog.Head, needed: "set[str]",
                         say: Callable[[str], None]) -> "tuple[tuple[repolog.Listed, ...], tuple[str, ...], list[str], list[str]]":
    """The large files an older snapshot client wrote into ``payload/objects`` after the upgrade, for the values being taken in: copied inside the library under new
    names (``payload2.copy_under_new_names``: the old name would start below a floor that a sweep may have raised) and listed in an index; what they need and
    nobody holds is recorded as lost in the same entry.  ``(index or None, lost hashes, the new names, the old paths that were copied)``."""
    old_root = f"{base}/payload/objects"
    try:
        found = _old_objects(client, repo_id, base)
    except SeafileAPIError as exc:          # a listing that fails is not an empty folder: it would record every large file the history needs as lost
        raise UpgradeError(f"{old_root} could not be listed ({exc}); nothing was recorded as lost: run the command again") from exc
    held = _large_files_listed(client, repo_id, base, head.state.indexes, "nothing was taken in")
    wanted = {sha for sha in needed if sha not in held}
    if not wanted:
        return (), (), [], []
    pick = {prefix: {n: size for n, size in names.items() if n[:64] in wanted} for prefix, names in found.items()}
    pick = {prefix: names for prefix, names in pick.items() if names}
    adopted: list[str] = []
    if pick:
        say(f"Copying {sum(len(v) for v in pick.values())} large file(s) the older version wrote inside the library (no data is sent)...")
        adopted, skipped = payload2.copy_under_new_names(client, repo_id, base, old_root, pick, head.top + 1)
        if skipped:          # they are on the server: recorded as lost they would never be tried again
            raise UpgradeError(f"{skipped} large file(s) could not be copied, so nothing was taken in and nothing was recorded as lost; run the command again")
    kept = _out_of_use(client, repo_id, base, wanted - {n[:64] for n in adopted})
    if kept:
        again, skipped = payload2.copy_under_new_names(client, repo_id, base, f"{base}/{payload2.FOLDER}", kept, head.top + 1)
        if skipped:
            raise UpgradeError(f"{skipped} large file(s) could not be copied, so nothing was taken in and nothing was recorded as lost; run the command again")
        adopted += again
    indexes = tuple(payload2.write_indexes(client, repo_id, base, head.top + 1, sorted(adopted)))
    copied = {n[:64] for n in adopted}
    old_paths = sorted(f"payload/objects/{prefix}/{n}" for prefix, names in pick.items() for n in names if n[:64] in copied)
    return indexes, tuple(sorted(wanted - copied)), adopted, old_paths


def main_say(text: str) -> None:
    sys.stderr.write(text + "\n")
    sys.stderr.flush()


__all__: list[Any] = ["UpgradeError", "describe", "upgrade"]
