"""helper.py - Git remote helper protocol implementation for Seafile."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, NamedTuple

from .client import (
    REF_WRITE_READ_TIMEOUT_SECONDS,
    RefusedWrite,
    SeafileClient,
    SeafileAPIError,
    SeafilePermanentError,
    TransferAborted,
    _is_seafile_copy_of,
    is_listed_file,
    read_listed_text,
)
from .config import RemoteConfig, remote_cap_key
from .diagnose import MIB, PACK_HEADROOM, size_refusal, split_cap_bytes
from .lock import (
    LEASE_LOST,
    LEASE_PREEMPTED,
    LEASE_UNKNOWN,
    RemoteLock,
    describe_ownership_failure,
)
from .packs import (
    check_remote_has_packs,
    fetch_and_install_pack,
    is_valid_pack_name,
    ListedPackVanishedError,
    load_installed_packs,
    record_installed_packs,
)
from .refs import (
    REF_NAMESPACES,
    conflict_copies_of,
    is_conflict_copy,
    is_unsafe_destination_component,
    iter_refs,
    is_valid_ref_name,
)
from .safety import check_preflight_safety, SafetyError
from .units import format_bytes
from .url import mask_url, parse_seafile_url
from .git_util import (
    c_unquote,
    HEX_SHA_RE,
    create_packfile,
    filter_existing_objects,
    get_objects_to_push,
    install_packfile,
    is_ancestor,
    is_shallow_repository,
    objects_may_be_incomplete,
    advertised_record_path,
    read_advertised_refs,
    remote_tracking_refs,
    tracked_remote_names,
    write_advertised_refs,
    GitError,
    rev_parse,
    get_git_dir,
    get_git_config,
    remove_tree,
    run_git,
    sweep_stale_scratch,
    tips_are_locally_complete,
)


#: The only ref namespaces this helper will write.  A module constant so the
#: real push path and its `--dry-run` preview cannot drift apart on what counts
#: as a legal destination.
_ALLOWED_REF_PREFIXES = tuple(f"{ns}/" for ns in REF_NAMESPACES)


_FORMAT_OF_WIDTH = {40: "sha1", 64: "sha256"}


def _flatten(text: object) -> str:
    """Collapse a message onto a single line.

    git reads the helper's stdout a line at a time.  An exception whose text
    carries a newline -- a git stderr dump, a path with a CRLF in it -- would
    otherwise be read as a second, arbitrary protocol line, which is how a
    failed push turns into an invented one.
    """
    return str(text).replace("\r", " ").replace("\n", " ").strip()


#: Options git sends for something the user asked for and this helper cannot do.
#: Git drops the "unsupported" reply without a word, so the helper says it.
_IGNORED_REQUESTS = {
    "depth": "--depth is ignored: the whole history is fetched, not a shallow one",
    "deepen-since": "--shallow-since is ignored: the whole history is fetched",
    "deepen-not": "--shallow-exclude is ignored: the whole history is fetched",
    "deepen-relative": "--deepen is ignored: the whole history is fetched",
    "filter": "--filter is ignored: every object is fetched, not a partial clone",
    "refetch": "--refetch is ignored: packs this clone already holds are not downloaded again",
    "family": "-4/-6 is ignored: the address family is chosen by the system",
}


#: A deletion of a ref that no longer holds what ``list`` showed git.
_REF_MOVED = (
    "the ref changed since this push listed it (now {now}); fetch, "
    "look at what was added, and delete it again if you still mean to"
)


#: The error after a ref write or delete whose lease was then proven lost.  The client
#: whose push this one may have replaced was told ``ok``; its commits are only in its
#: own clone until it pushes again, which is what the reader has to pass on (review
#: 4f1cdd4, opus-5.5 A4).
_LEASE_LOST_AFTER_WRITE = (
    "the lock was lost while this ref was being {verb} ({why}), so another client may have "
    "pushed meanwhile and this change may have replaced its commit, which is then only in "
    "that client's clone until it pushes again; fetch, check the remote, and push again"
)


def _proto_error(dst: str, message: object) -> None:
    """Report one failure to git as ``error <dst> <message>``.

    Every error the helper emits goes through here, so the flattening above is
    a property of the protocol layer rather than a step each call site is
    trusted to remember.  It was not: six call sites open-coded
    ``str(ex).replace(...)`` while the delete path emitted the raw exception,
    and the documentation claimed a shared sanitizer existed.  Now one does.
    """
    # An exception with no text (a bare TimeoutError) would leave git printing a
    # rejection with an empty reason.
    reason = _flatten(message) or (
        f"{type(message).__name__} (no further detail)" if isinstance(message, BaseException)
        else "no further detail"
    )
    sys.stdout.write(f"error {dst} {reason}\n")


def _destination_error(dst: str) -> str | None:
    """Why ``dst`` is not a ref this helper may write, or ``None`` if it is.

    Two checks, because they catch different things.  The prefix test keeps the
    helper inside the namespaces it advertises.  ``is_valid_ref_name`` is git's
    own rule, and applying it to *destinations* is new: it was already applied
    to every ref the helper lists, so a name that could never be advertised
    could still be written or deleted.

    The middle check is the one with teeth.  ``refs/heads/`` and
    ``refs/heads/a/`` satisfy the prefix test, and ``is_valid_ref_name`` says
    nothing about a trailing slash -- like git-check-ref-format, it judges
    components, not the separator.  But ``_full_path`` strips the slash and the
    deletion path removes what remains, and a *directory* is a legal target for
    ``delete_entry``.  So ``git push origin :refs/heads/`` deleted every branch
    in the repository.  A destination must name a ref, not a namespace.

    The last check is about the *server*, not git: Seafile stores names
    NFC-normalised and rewrites a double quote, so two spellings of one name
    are one file there while they are two refs here -- pushing the second
    silently overwrote the first's value (REVIEW.sonnet-5.5 A6, reproduced on
    the real server through the helper).  It applies to destinations only; a
    listing cannot change what is stored, and refusing to advertise an existing
    ref would make one planted file unfetchable.
    """
    for prefix in _ALLOWED_REF_PREFIXES:
        if dst.startswith(prefix):
            name = dst[len(prefix):]
            break
    else:
        return "refusing to push outside refs/heads and refs/tags"
    if not name or name.endswith("/"):
        return "refusing to push a ref name with an empty or trailing component"
    if not is_valid_ref_name(dst):
        return "refusing to push a name git would reject (git-check-ref-format)"
    for component in name.split("/"):
        problem = is_unsafe_destination_component(component)
        if problem is not None:
            return f"refusing to push a name the server stores differently: the component {problem}"
    return None



#: How many times a refused upload halves the pack cap before the push gives up.
MAX_PACK_SPLITS = 6



def _say_folder_left(folder: str, why: str) -> None:
    """An empty folder under refs/ that could not be removed: a fetch of the whole repository stops at it, so it is never left silently."""
    sys.stderr.write(f"Warning: the empty folder {folder} could not be removed ({why}). A fetch of this repository stops at it; delete it in the Seafile web interface.\n")
    sys.stderr.flush()

class _PackListingFailed(Exception):
    """The listing that verifies an upload could not be read: that proves nothing."""


class _PackVerifyFailed(RuntimeError):
    """The listing was read and some names are missing or at the wrong size.  *wrong* are the ones it **showed** at another size; only those are proved bad."""

    def __init__(self, message: str, wrong: set[str], unlisted: "set[str] | None" = None) -> None:
        super().__init__(message)
        self.wrong, self.unlisted = wrong, unlisted or set()


class _UploadRefused(Exception):
    """The server refused a pack's size; carries what to split by and the original error."""

    def __init__(self, size: int, status: str, cause: BaseException) -> None:
        super().__init__(str(cause))
        self.size, self.status, self.cause = size, status, cause


class _PendingUpdate(NamedTuple):
    """A ref update that passed its checks and is waiting for the pack."""

    dst: str
    local_sha: str
    expected: str | None
    force: bool


_FOUR_GIB = 4 * 1024**3


def _warn_if_checkout_may_stall(largest_pack_bytes: int) -> None:
    """Warn before a fetch whose checkout git for Windows cannot do.

    Measured on git 2.55 for Windows: with ``core.autocrlf=true`` (its default)
    a blob of 4 GiB or more is silently *truncated* by ``git add`` (the size
    wraps at 32 bits -- 5 GiB came out as 1 GiB) and a ``git clone`` of one
    does not finish (240 s timeout, one core at 100 %), while with
    ``core.autocrlf=false`` the same 5 GiB blob adds in 110 s and clones in
    11 s, byte-identical.  The helper is not involved in either step, but it is
    the one place that sees the pack sizes before git starts checking out.
    """
    if os.name != "nt" or largest_pack_bytes < _FOUR_GIB:
        return
    value = (get_git_config("core.autocrlf") or "").strip().lower()
    if value in ("false", "input"):
        return
    sys.stderr.write(
        f"Warning: this repository holds a pack of {largest_pack_bytes / 1024**3:.1f} GiB. "
        "Git for Windows cannot check out a blob of 4 GiB or more while core.autocrlf is on "
        "(it is on by default): the checkout stalls, and adding such a file silently truncates it. "
        "Clone with 'git clone -c core.autocrlf=false <url>' (or set it before the checkout).\n"
    )
    sys.stderr.flush()


_NOTICE_INTERVAL_SECONDS = 24 * 60 * 60


def _notice_due(key: str, now: float | None = None) -> bool:
    """True at most once a day per *key*; records the time it said yes.

    A notice that appears on every push gets filtered out by the reader, so the
    advisory about unmerged packs is shown once a day per remote.  The state is
    a small JSON file in the user's home; any problem reading or writing it
    means "show it", never "stay silent about a real condition".
    """
    path = Path.home() / ".git-seafile-notices.json"
    stamp = time.time() if now is None else now
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(state, dict):
            state = {}
    except Exception:
        state = {}
    last = state.get(key)
    if isinstance(last, (int, float)) and 0 <= stamp - last < _NOTICE_INTERVAL_SECONDS:
        return False
    state[key] = stamp
    try:
        path.write_text(json.dumps(state), encoding="utf-8")
    except Exception:
        pass
    return True


class RemoteHelper:
    """Implements Git remote-helper protocol over Seafile Web API."""
    remote_name: str = ""
    raw_url: str = ""
    server_url: str | None = None
    library_name: str = ""
    repo_path: str = ""
    _repo_id: str = ""
    path_defaulted: bool = False
    #: Set from ``option dry-run true``, which git sends for ``git push
    #: --dry-run``.
    dry_run: bool
    #: ``{ref: expected remote sha}`` from ``option cas <ref>:<sha>``, which
    #: git sends for ``--force-with-lease``.  An empty expectation means "the
    #: ref must not exist".  Replaced, never mutated, so the class default is
    #: safe to share.
    cas_expect: dict[str, str] = {}
    #: ``{ref: sha}`` as the last ``list`` showed it to git.  A deletion is refused
    #: when the ref has moved since.  Replaced, never mutated.
    _advertised: dict[str, str] = {}
    #: An ``option cas`` value that could not be read.  Git ignores the reply
    #: to that option, so answering ``unsupported`` does not stop the push: a
    #: leased deletion would go ahead unchecked.  Every push is refused instead.
    unreadable_lease: str | None = None
    #: Options already reported as ignored (git sends some twice).  Replaced, never mutated.
    _said_ignored: frozenset[str] = frozenset()
    #: Hash width (40 or 64) of the refs already on the remote, probed at most
    #: once per push under the lock; ``None`` is "no ref to read" or "could not
    #: tell", and the string ``"unprobed"`` is "not asked yet".  Reset per push.
    _remote_width: "int | None | str" = "unprobed"
    #: Upload rate (MiB/s) this push measured, or ``None`` when it moved too little
    #: to tell; lowers the automatic merge's download budget on a slow link.
    _push_link_mibs: float | None = None

    def __init__(self, remote_name: str, url: str, client: SeafileClient | None = None):
        self.remote_name = remote_name
        self.raw_url = url
        parsed_url = parse_seafile_url(url)
        self.server_url = parsed_url.server_url
        self.library_name = parsed_url.library_name
        self.repo_path = parsed_url.repo_path
        self.path_defaulted = parsed_url.path_defaulted
        self.client = client if client is not None else SeafileClient(server_url=self.server_url)
        if client is None:
            self.client.layout_root = self.repo_path
        self.dry_run = False
        #: ``(risk,)`` once :meth:`_risk_of_unseen_refs` has asked; ``None`` before.
        self._history_risk: tuple[str | None] | None = None
        self._refs_cache: dict[str, str] = {}  # refname -> sha1
        self._unreadable_refs: list[str] = []  # listed refs a listing could not read (AA39)

    @property
    def repo_id(self) -> str:
        """The library's repo id, resolved on first use.

        Not in ``__init__``: git asks ``capabilities`` before anything else, and
        that answer needs no server.  Resolving here keeps a bare handshake --
        which IDEs and prompt integrations trigger constantly -- off the
        network.  A library that does not exist is still reported, at the first
        operation that needs it.
        """
        if not self._repo_id:
            self._repo_id = self.client.get_repo_id(self.library_name)
        return self._repo_id

    @repo_id.setter
    def repo_id(self, value: str) -> None:
        self._repo_id = value

    def _full_path(self, rel_path: str) -> str:
        """Combine repo_path with relative subpath."""
        clean_rel = rel_path.strip("/")
        return f"{self.repo_path}/{clean_rel}".rstrip("/")

    def _risk_of_unseen_refs(self) -> str | None:
        """Why this account may not see every ref (a Pro non-owner), asked once per session.

        A failed question is a risk, not an absence of one: "cannot tell" must not switch off
        a guard that exists for the case where the answer matters.
        """
        if self._history_risk is None:
            try:
                risk = self.client.hidden_history_risk(self.repo_id)
            except Exception as ex:
                risk = f"could not ask the server who owns this library ({_flatten(ex)})"
            self._history_risk = (risk if isinstance(risk, str) and risk else None,)
        return self._history_risk[0]

    def _prune_empty_ref_parents(self, ref_path: str) -> None:
        """Prune empty parent directories up to (and including) the namespace.

        ``refs/heads`` itself is removed when the last branch under it is
        deleted, not left behind as an existing-but-empty directory.  That
        state is poison for the listing guard in ``refs._listing`` -- "a
        directory that exists and answers empty is a read failure" -- which is
        the right answer for a server glitch but the wrong one for a namespace
        this tool emptied itself.  Removing the directory keeps the two
        distinguishable, and ``mkdir_p`` recreates it on the next push.

        Not for an account that may not see the whole repository (Seafile Pro, not the
        owner): a folder permission can leave a child out of that account's listing, so a
        parent it reads as empty may hold refs it cannot see, and the delete is recursive.
        Measured on Pro 13.0.29 (ROADMAP Z29): the non-owner's ``DELETE`` of such a parent
        answered success and the hidden child's contents were gone.  The empty folder stays;
        the refs listing's "exists and answers empty" guard then stops every fetch of the
        repository at that folder, naming it, until the owner removes it or a branch is pushed
        there again (ROADMAP Z49).  That guard stays as it is: relaxing it for a nested folder
        would bring back the issue-6 failure it exists for, a ref made as a folder reading as
        "no such branch".  The question is asked only once a folder would really be deleted.
        """
        parent = os.path.dirname(ref_path).replace("\\", "/")
        stop_points = {"refs", ""}
        while parent and parent not in stop_points:
            full_parent = self._full_path(parent)
            try:
                entries = self.client.list_dir(self.repo_id, full_parent)
                # list_dir answers [] for both a genuinely empty directory and
                # a missing/unreachable one; dir_exists() re-asks and only
                # confirms on an explicit 200 (raising on anything that is
                # neither 200 nor 404), so a transient failure reads as "stop"
                # rather than "delete this parent" -- the outer except below
                # catches the raise and breaks the loop.
                if (
                    isinstance(entries, list)
                    and len(entries) == 0
                    and self.client.dir_exists(self.repo_id, full_parent)
                    # The delete is recursive, and a peer may have created a
                    # sibling ref in the round trips since the listing above:
                    # look once more, as close to the delete as one request
                    # allows, and leave the directory if it is no longer empty.
                    and self.client.list_dir(self.repo_id, full_parent) == []
                ):
                    # Only here, once a folder would really go: a push that leaves refs in its
                    # parent has nothing to say, and the owner question costs requests.
                    risk = self._risk_of_unseen_refs()
                    if risk:
                        sys.stderr.write(
                            f"Note: left the empty folder {parent} in place: {risk}. Removing a "
                            "folder deletes everything inside it, including what this account "
                            "cannot see. Until the owner removes it (or a branch is pushed there "
                            "again) a fetch of this repository stops at that folder and says so.\n"
                        )
                        sys.stderr.flush()
                        return
                    if not self.client.delete_entry(self.repo_id, full_parent):
                        _say_folder_left(parent, "the server refused to delete it")
                        return
                    # The directory cache must forget this path or it will
                    # never be recreated (a future D/F ref conflict).
                    self.client.evict_known_dir(self.repo_id, full_parent)
                    parent = os.path.dirname(parent).replace("\\", "/")
                else:
                    break
            except Exception as ex:          # noqa: BLE001 - said
                _say_folder_left(parent, _flatten(ex))
                break

    def _repository_has_objects(self) -> bool:
        """True if the remote already holds at least one packfile."""
        return check_remote_has_packs(self.client, self.repo_id, self._full_path("objects/pack"))

    def cmd_capabilities(self) -> None:
        """Report supported capabilities to Git."""
        sys.stdout.write("fetch\n")
        sys.stdout.write("push\n")
        sys.stdout.write("option\n")
        sys.stdout.write("object-format\n")
        sys.stdout.write("\n")
        sys.stdout.flush()

    def _warn_if_tracked_refs_may_be_hidden(self, advertised: set[str]) -> None:
        """Warn when branches this clone tracks are missing and Pro could be hiding them.

        On Seafile Professional an ``invisible`` folder permission leaves a branch out
        of a non-owner's listing, and the advertisement then reads exactly like a
        branch deleted on the server: ``git fetch --prune`` drops the tracking ref,
        and a ``--mirror`` clone the branch (review 06cc623, glm A1, reproduced on the
        stub).  The helper cannot tell the two apart, so it says so -- only when
        something tracked is missing *and* the server says this account may not see
        everything, so an ordinary deletion on Community Edition stays quiet.
        """
        try:
            missing = sorted(tracked_remote_names(self.remote_name) - advertised)
            risk = self.client.hidden_history_risk(self.repo_id) if missing else None
        except Exception:
            return
        if not (missing and isinstance(risk, str) and risk):
            return
        sys.stderr.write(
            f"Warning: {len(missing)} ref(s) this clone tracks from '{self.remote_name}' are "
            f"not listed by the server (for example {missing[0]}), and {risk}. If they were "
            "not deleted on purpose, do not fetch with --prune (or fetch.prune) from this "
            "account: it would delete them here too.\n"
        )
        sys.stderr.flush()

    def _remote_hash_width(self, this_ref: str | None) -> int | None:
        """40 or 64 from the refs the remote holds *now*; ``None`` when there are none to read.

        The ref being pushed answers it for free when it exists.  Otherwise the
        first readable ref in the allowed namespaces does, probed once per push.
        A listing that fails is "cannot tell", not a refusal: the pushes behind
        it go through the same listing and fail loudly if the server is down.
        """
        if isinstance(this_ref, str) and HEX_SHA_RE.fullmatch(this_ref):
            return len(this_ref)
        if self._remote_width != "unprobed":
            return self._remote_width  # type: ignore[return-value]
        width: int | None = None
        try:
            stack = [self._full_path(ns) for ns in reversed(REF_NAMESPACES)]
            listings = 0
            while stack and width is None and listings < 64:
                path = stack.pop()
                listings += 1
                for entry in self.client.list_dir(self.repo_id, path):
                    if not isinstance(entry, dict):
                        continue
                    name, kind = str(entry.get("name", "")), entry.get("type")
                    if kind == "dir":
                        stack.append(f"{path}/{name}")
                    elif kind == "file" and not is_conflict_copy(name):
                        sha = self.client.get_file_text(self.repo_id, f"{path}/{name}")
                        if isinstance(sha, str) and HEX_SHA_RE.fullmatch(sha.strip()):
                            width = len(sha.strip())
                            break
        except Exception:
            width = None
        if width is None:
            width = self._pack_hash_width()
        self._remote_width = width
        return width

    def _pack_hash_width(self) -> int | None:
        """40 or 64 from the pack names when no ref answers; 0 when both are there.

        A remote whose refs were all deleted still holds its packs, and it is not an
        empty remote: a push of the other format then wrote 40-hex packs and refs
        beside 64-hex ones, and gc and every clone failed (review 06cc623, gemini B3).
        """
        from .gc import _PACK_HASH_RE

        try:
            entries = self.client.list_dir(self.repo_id, self._full_path("objects/pack"))
        except Exception:
            return None
        widths = {
            len(m.group(1))
            for entry in entries if isinstance(entry, dict)
            for m in [_PACK_HASH_RE.search(str(entry.get("name", "")))] if m
        }
        if len(widths) > 1:
            return 0
        return widths.pop() if widths else None

    def _detect_remote_object_format(self, discovered_refs: list[tuple[str, str]]) -> str:
        """Return "sha1" or "sha256" from a non-empty ref listing.

        Every SHA that reaches here was already validated against HEX_SHA_RE, so
        it is exactly 40 or 64 hex characters and the first ref always decides.
        The pack-name and local-format fallbacks that used to follow were
        therefore unreachable from the only call site (cmd_list, guarded by
        ``if discovered_refs``) and have been removed rather than left to read as
        a live safety net.  ``cmd_list`` emits no ``:object-format`` at all for an
        empty remote, so this is never called with an empty list.
        """
        for _, sha in discovered_refs:
            if len(sha) == 64:
                return "sha256"
            if len(sha) == 40:
                return "sha1"
        return "sha1"

    def _discover_refs(self, out: list[tuple[str, str]]) -> None:
        """Append every valid remote ref to *out* and record it in the refs cache."""
        for namespace in REF_NAMESPACES:
            # SEAFILE_STRICT_REFS=1 is set by a caller that decides what to
            # *delete* from what it fetches (the snapshot tool's payload gc): a
            # ref this listing would only warn about and omit is, to it, a
            # branch whose objects look unreferenced.
            strict = os.environ.get("SEAFILE_STRICT_REFS") == "1"
            for ref_name, sha in iter_refs(
                self.client, self.repo_id, self.repo_path, namespace,
                strict=strict, strict_listing=True, unreadable=self._unreadable_refs,
            ):
                if not is_valid_ref_name(ref_name):
                    if is_conflict_copy(ref_name):
                        sys.stderr.write(
                            f"Warning: '{ref_name}' is a Seafile conflict copy; ignoring it "
                            f"(RUNBOOK.md, \"Conflict Artifacts\").\n"
                        )
                    else:
                        sys.stderr.write(f"Warning: ignoring malformed ref name '{ref_name}'\n")
                    sys.stderr.flush()
                    continue
                if not HEX_SHA_RE.fullmatch(sha):
                    if strict:
                        raise SeafileAPIError(
                            f"the ref {ref_name} does not hold an object id, so it cannot "
                            "be advertised; restore its content or remove the file"
                        )
                    # Listed but not an object id (a proxy's 200 page, a truncated write): the
                    # same case as an unreadable ref, so a fetch that knew it stops instead of
                    # pruning it (fable-G9.1).  The body is shown quoted, never raw (fable-C4).
                    self._unreadable_refs.append(ref_name)
                    sys.stderr.write(f"Warning: ignoring invalid SHA {sha[:80]!r} for ref '{ref_name}'\n")
                    sys.stderr.flush()
                    continue
                self._refs_cache[ref_name] = sha
                out.append((ref_name, sha))

    def cmd_list(self, for_push: bool = False) -> None:
        """List references on the remote Seafile repository."""
        self._refs_cache.clear()

        # 1. Discover branches and tags.  iter_refs walks recursively, so refs
        # whose names contain a slash ("refs/heads/feature/auth") are included.
        # A single-level listing would hide them -- and a hidden ref is not just
        # missing from the advert, it is also treated as garbage by compaction.
        discovered_refs: list[tuple[str, str]] = []
        for attempt in (1, 2):
            self._refs_cache.clear()
            self._unreadable_refs.clear()
            discovered_refs = []
            try:
                self._discover_refs(discovered_refs)
                break
            except SeafilePermanentError:
                # A missing library or a refused token is the same on the second
                # try; the retry only added a Warning: that read like a flaky server.
                raise
            except SeafileAPIError as ex:
                # A refs directory that its parent listed and that then 404s is
                # a branch deleted between the two requests (the second listing
                # is consistent) or a server failing -- and advertising the
                # rest as if it were the whole repository is how a fetch quietly
                # loses branches.  One retry, then say so.
                if attempt == 2:
                    raise
                sys.stderr.write(
                    f"Warning: listing the remote refs failed ({_flatten(ex)}); retrying once.\n"
                )
                sys.stderr.flush()
                time.sleep(0.5)

        # HEAD is read *before* anything is written.  A transient failure here
        # used to surface after the ref lines were already on stdout, leaving
        # git with a partial advertisement and a helper that then died; read
        # first, the failure is raised while the listing is still empty and git
        # sees a helper that failed, not one that answered wrongly.
        head_content = self.client.get_file_text(self.repo_id, self._full_path("HEAD"))
        self._advertised = dict(self._refs_cache)

        # A ref this clone fetched before, listed now but unreadable, is not "a planted file":
        # leaving it out makes ``git fetch --prune`` delete it here (a --mirror clone loses the
        # branch itself) and exit 0, and the record would forget it (review 9fe723f, fable-G9.1).
        # A name the record never held keeps the warning-and-skip, so one planted file still
        # cannot make a repository unfetchable.  Raised before a line is written.
        if self._unreadable_refs and not for_push:
            known = set(read_advertised_refs(self.remote_name, self.raw_url))
            lost = [name for name in self._unreadable_refs if name in known]
            if lost:
                raise SeafileAPIError(
                    f"the ref {lost[0]}"
                    + (f" (and {len(lost) - 1} more)" if len(lost) > 1 else "")
                    + " is listed but its content could not be read, and this clone fetched it "
                    "before: advertising the rest would let `git fetch --prune` delete it here. "
                    "Nothing was fetched. Retry; if it stays, restore the ref's file on the server or, "
                    "to let the ref go, delete it there."
                )

        # Emit the object-format ref list keyword when refs exist.  An empty
        # remote emits nothing: it has no format yet to advertise, and git's
        # push to an empty remote is exercised by the e2e suite.
        if discovered_refs:
            obj_format = self._detect_remote_object_format(discovered_refs)
            sys.stdout.write(f":object-format {obj_format}\n")

        for ref_name, sha in discovered_refs:
            sys.stdout.write(f"{sha} {ref_name}\n")

        listed_any = bool(discovered_refs)

        # An empty ref listing is the correct answer for a brand-new repository.
        # But Seafile reports a missing directory as 404, which is also what a
        # transient failure looks like, and from the listing alone the two are
        # indistinguishable.  So cross-check the object store: a repository that
        # already holds packfiles is not empty, and advertising it as empty makes
        # clone/fetch/ls-remote quietly do nothing while exiting 0.
        # Skip this check when listing for push: pushing into an empty repository
        # or one where all refs were deleted must be allowed.
        if not listed_any and not for_push and self._repository_has_objects():
            raise SeafileAPIError(
                f"{self.library_name}:{self.repo_path} contains packfiles but no refs could be "
                "listed. Refusing to report an empty repository -- this is usually a transient "
                "server error. Retry, or run 'git-remote-seafile test <url>' to diagnose."
            )

        # Nothing at all -- no ref, no HEAD, no pack -- is a new repository, or
        # one that is gone: Seafile answers 404 for a folder moved or deleted in
        # the web UI exactly as for one nobody has pushed to.  A clone that tracks
        # branches from this remote knows which it is, and an empty advertisement
        # would make `git fetch --prune` delete every one of them and exit 0
        # (review 4f1cdd4, glm-5.3 B1, reproduced; ROADMAP B1).  A first clone
        # tracks nothing, and a push (for_push) is how a deleted repository is
        # made again, so neither is refused.
        if not listed_any and not for_push and not head_content:
            tracked = remote_tracking_refs(self.remote_name)
            # What this remote advertised before, for the shapes configuration cannot see: a
            # command-line refspec (a bare clone has none) and tags (ROADMAP Z27).
            recorded = [] if tracked else read_advertised_refs(self.remote_name, self.raw_url)
            if tracked:
                raise SeafileAPIError(
                    f"{self.library_name}:{self.repo_path} holds no HEAD, no refs and no "
                    f"packfiles, but this clone tracks branches from remote "
                    f"'{self.remote_name}' (for example {tracked[0]}): the repository was "
                    "moved, renamed or deleted on the server, or the URL now points somewhere "
                    "else. Nothing was fetched and no tracking branch was pruned. If it moved, "
                    f"point the remote at it: git remote set-url {self.remote_name} <url>; if it "
                    "was deleted on purpose, delete the remote's tracking branches "
                    f"(git branch -r -d {self.remote_name}/<branch>) or push to recreate it."
                )
            if recorded:
                raise SeafileAPIError(
                    f"{self.library_name}:{self.repo_path} holds no HEAD, no refs and no "
                    f"packfiles, but this clone fetched {len(recorded)} ref(s) from remote "
                    f"'{self.remote_name}' before (for example {recorded[0]}): the repository "
                    "was moved, renamed or deleted on the server, or the URL now points "
                    "somewhere else. Nothing was fetched, and a fetch --prune would have deleted "
                    "those refs here. If it moved, point the remote at it: git remote set-url "
                    f"{self.remote_name} <url>; if it was deleted on purpose, forget what it "
                    f"advertised by deleting {advertised_record_path(self.remote_name)}."
                )
        # The same guard for the namespace that matters most: tags that survive do not make an
        # advertisement without a single branch a complete one.  ``refs/heads`` renamed or removed
        # in the web UI left the tags, so neither check above fired, and `git fetch --prune` (a
        # --mirror clone: the branches themselves) deleted every branch and exited 0
        # (review 134c8af, fable-A1).  Raised before a line is written.
        if listed_any and not for_push and not any(n.startswith("refs/heads/") for n, _ in discovered_refs):
            had_branches = [n for n in read_advertised_refs(self.remote_name, self.raw_url)
                            if n.startswith("refs/heads/")] or [
                n for n in remote_tracking_refs(self.remote_name)
                if n.startswith(("refs/heads/", "refs/remotes/"))]
            if had_branches:
                raise SeafileAPIError(
                    f"{self.library_name}:{self.repo_path} lists no branch, but this clone has "
                    f"fetched {len(had_branches)} from remote '{self.remote_name}' (for example "
                    f"{had_branches[0]}): `refs/heads` was moved, renamed or deleted on the "
                    "server, or the account can no longer see it. Nothing was fetched, and a "
                    "fetch --prune would have deleted those branches here. If it moved, restore "
                    "the folder; if every branch was deleted on purpose, forget what the remote "
                    f"advertised by deleting {advertised_record_path(self.remote_name)} and "
                    f"delete the tracking branches (git branch -r -d {self.remote_name}/<branch>)."
                )
        if listed_any and not for_push:
            self._warn_if_tracked_refs_may_be_hidden({name for name, _ in discovered_refs})
            write_advertised_refs(self.remote_name, self.raw_url, [name for name, _ in discovered_refs])

        # A push to that same empty path still goes ahead -- it is how a deleted
        # repository is made again -- but if the folder was only *moved*, it creates a
        # one-branch repository at the old path, after which the guard above never
        # fires and other clones' `fetch --prune` drop the branches not pushed again
        # (review 06cc623, opus A1).  So it is said, once, before anything is written.
        if not listed_any and for_push and not head_content:
            tracked = remote_tracking_refs(self.remote_name)
            try:
                empty = tracked and not self._repository_has_objects()
            except Exception:
                empty = False
            if empty:
                sys.stderr.write(
                    f"Warning: {self.library_name}:{self.repo_path} holds nothing, but this "
                    f"clone tracks branches from remote '{self.remote_name}' (for example "
                    f"{tracked[0]}): this push creates the repository anew. If it was moved "
                    f"on the server, stop and point the remote at it instead: git remote "
                    f"set-url {self.remote_name} <url>.\n"
                )
                sys.stderr.flush()

        # 2. Read HEAD symbolic ref.  The target is validated before it is
        # echoed because this line goes straight to git's stdout: a HEAD file
        # carrying a newline (or any other control character) would append a
        # second, invented line to the ref listing.  That is the same injection
        # the ``_proto_error`` discipline exists to stop, on the one line that
        # discipline does not cover -- it guards ``error`` lines only.  A
        # malformed HEAD is skipped rather than fatal: git then treats the
        # remote as having no default branch, which is exactly what a HEAD we
        # cannot parse means.
        if head_content and head_content.startswith("ref:"):
            target_ref = head_content.split(":", 1)[1].strip()
            # A HEAD naming a deleted branch made ``git clone`` exit 0 and leave a ``.git`` with no
            # HEAD, so no restore of the library worked (review r54).  An empty repository keeps it:
            # the clone takes the branch name from it.
            if is_valid_ref_name(target_ref) and (
                    not discovered_refs or any(name == target_ref for name, _ in discovered_refs)):
                sys.stdout.write(f"@{target_ref} HEAD\n")
            elif is_valid_ref_name(target_ref):
                pass
            else:
                # ``!r`` so a target carrying control characters is shown
                # escaped rather than replayed into the log.
                sys.stderr.write(f"Warning: ignoring malformed HEAD target {target_ref!r}\n")
                sys.stderr.flush()

        # Empty line ends the ref listing
        sys.stdout.write("\n")
        sys.stdout.flush()

    @staticmethod
    def _report_safety_warnings(warnings: list[str]) -> None:
        """Print the non-fatal guardrail notices (safety.py check 6)."""
        for w in warnings:
            sys.stderr.write(f"\n[git-remote-seafile NOTICE]\n{w}\n\n")
        sys.stderr.flush()

    @staticmethod
    def _report_safety_block(safe_err: SafetyError) -> None:
        """Print the guardrail banner for a condition that must block."""
        sys.stderr.write("\n====================================================================\n")
        sys.stderr.write("[git-remote-seafile PRE-FLIGHT SAFETY BLOCK]\n")
        sys.stderr.write(f"{safe_err}\n")
        sys.stderr.write("====================================================================\n\n")
        sys.stderr.flush()

    def _preflight_safety(self, push_mode: bool) -> list[str]:
        """Run the guardrails for this remote, printing notices as it goes.

        Raises SafetyError when the operation must be blocked; the caller
        decides how to signal that in its own half of the protocol.
        """
        try:
            warnings = check_preflight_safety(
                self.client,
                self.library_name,
                self.repo_path,
                push_mode=push_mode,
            )
        except SafetyError as safe_err:
            self._report_safety_block(safe_err)
            raise
        self._report_safety_warnings(warnings)
        return warnings

    # ------------------------------------------------------------------
    # Push
    #
    # cmd_push is a sequence of named steps.  The two decisions a dry run must
    # answer exactly as a real push does -- "is this spec acceptable" and "may
    # this ref move" -- are _split_spec and _decide_update, and both paths call
    # them, so the dry run cannot drift from the real thing.
    # ------------------------------------------------------------------

    @staticmethod
    def _spec_destination(spec: str) -> str:
        """Best-effort destination of *spec*, for reporting a failure that
        happened before it was parsed."""
        clean = spec.lstrip("+")
        return clean.split(":", 1)[1] if ":" in clean else clean

    def _split_spec(self, spec: str) -> tuple[bool, str, str] | None:
        """Parse one push spec into ``(force, src, dst)``.

        Writes the protocol error line and returns ``None`` when the spec
        cannot be acted on: a malformed spec (git itself never sends one without
        the colon, but a hand-driven protocol can, and a ValueError here would
        kill the helper mid-protocol with no error line for git to read) or a
        destination outside the allowed namespaces.
        """
        force = spec.startswith("+")
        clean_spec = spec.lstrip("+")
        if ":" not in clean_spec:
            _proto_error(clean_spec, "invalid refspec (missing ':')")
            return None
        src, dst = clean_spec.split(":", 1)
        problem = _destination_error(dst)
        if problem:
            _proto_error(dst, problem)
            return None
        return force, src, dst

    def _decide_update(self, src: str, dst: str, force: bool) -> tuple[str, str | None] | str:
        """Decide whether *dst* may move to what *src* points at.

        Returns ``(local_sha, remote_sha)`` when it may, or the reason string
        git will be shown when it may not.  Reads only; it is the whole of what
        a dry run needs.  The remote value is read fresh and noted in the refs
        cache, which is only ever a record of what was last seen.
        """
        local_sha = rev_parse(src)
        if not local_sha:
            return "local ref does not exist"
        remote_sha = self.client.get_file_text(self.repo_id, self._full_path(dst))
        if remote_sha:
            self._refs_cache[dst] = remote_sha
        else:
            self._refs_cache.pop(dst, None)
            # "Not there" decides that no ancestry check is needed, so it has to be
            # true.  A ref the file host would not serve (a 404 for that one file after
            # the API gave a link) or whose body is empty read the same as a missing
            # one, and a push of unrelated history overwrote the branch as
            # "[new branch]" (review 4f1cdd4, opus-5.5 C1).  The listing tells them
            # apart; it is asked only when the ref looks absent and the push is not a
            # plain --force, which overwrites whatever is there by request.  A lease
            # of "must not exist" is asked too: absence is exactly its condition.
            if not (force and dst not in self.cas_expect) and self._listed_as_file(dst):
                return (
                    "the remote lists this ref (or could not list its folder) but its content "
                    "could not be read, so it cannot be checked before it is overwritten; "
                    "run 'git-remote-seafile "
                    f"test {mask_url(self.raw_url)}', and fetch once it reads"
                )
        # The list that told git the remote's object format was read before the
        # lock; a peer of the other format may have pushed since (the first push
        # to an empty remote assumes the local format).  Re-derive it here, from
        # what the remote holds now, or a 64-hex ref lands beside 40-hex ones
        # and every clone fails in index-pack.
        remote_width = self._remote_hash_width(remote_sha)
        if remote_width == 0:
            return (
                "the remote repository holds packs of both object formats (sha1 and sha256), "
                "so it cannot be pushed to safely; run 'git-remote-seafile repair <url> "
                "--dry-run' and compare with a clone"
            )
        if remote_width is not None and remote_width != len(local_sha):
            return (
                f"the remote repository holds {_FORMAT_OF_WIDTH.get(remote_width, '?')} "
                f"objects and this repository is {_FORMAT_OF_WIDTH.get(len(local_sha), '?')}; "
                "push to a remote of the same object format"
            )
        if dst in self.cas_expect:
            # --force-with-lease: the push may rewrite history, but only over
            # exactly the value the user last saw.  Git sends no ``+`` for it,
            # so the lease is what permits the non-fast-forward.
            if (remote_sha or "") != self.cas_expect[dst]:
                return "stale info"
            return local_sha, remote_sha
        if remote_sha and not force:
            # A ref file's content is whatever the server returned.  It reaches
            # git's argv below, where `--stdin` is an option and `HEAD` or
            # `main` is a revision resolved in the *local* repository -- which
            # answers "ancestor" for them and lets the push overwrite the ref.
            # Only a full object id can be compared with the local tip.
            if isinstance(remote_sha, str) and not HEX_SHA_RE.fullmatch(remote_sha):
                return "fetch first"
            try:
                if not is_ancestor(remote_sha, local_sha):
                    return "non-fast-forward"
            except GitError:
                return "fetch first"
        return local_sha, remote_sha

    def _listed_as_file(self, dst: str) -> bool:
        """True when *dst*'s folder lists it as a file (a missing folder lists as empty).

        It is asked only when the ref already read as absent.  A listing that fails
        twice answers True -- "cannot tell" refuses the update: a false refusal costs a
        retry, a false absence costs another machine's branch.  Answering False let a
        single 502 here turn the refusal off (review 06cc623, deepseek G2.1).
        """
        try:
            return is_listed_file(self.client, self.repo_id, self._full_path(dst))
        except Exception:
            return True

    def _listed_a_file_for_sure(self, dst: str) -> bool:
        """True only when a listing that answered shows *dst* as a file."""
        try:
            return bool(is_listed_file(self.client, self.repo_id, self._full_path(dst)))
        except Exception as ex:          # noqa: BLE001 - said; the caller answers "may or may not"
            sys.stderr.write(f"Warning: the folder of {dst} could not be listed ({_flatten(ex)}).\n")
            sys.stderr.flush()
            return False

    def _say_ignored(self, opt: str) -> None:
        """Note once that a requested option has no effect here."""
        if opt in self._said_ignored:
            return
        self._said_ignored = self._said_ignored | {opt}
        text = _IGNORED_REQUESTS[opt]
        if opt == "filter":
            text += (
                ". A clone made with --filter asks again on every fetch; "
                f"'git config --unset remote.{self.remote_name}.partialclonefilter' stops that"
            )
        sys.stderr.write(f"Note: seafile:// remotes do not support this; {text}.\n")
        sys.stderr.flush()

    def _accept_cas(self, value: str) -> bool:
        """Record one ``option cas <ref>:<sha>``; False if it is not that shape.

        Git C-quotes the whole value when the ref name has non-ASCII characters
        (``"refs/heads/caf\\303\\251:<sha>"``, with ``core.quotePath`` on, its
        default).  A value that cannot be read is answered ``unsupported`` and
        remembered, so the push that follows is refused.
        """
        text = value.strip()
        if text.startswith('"'):
            text = c_unquote(text) or ""
        ref, sep, sha = text.partition(":")
        if not sep or not ref.startswith("refs/") or (sha and not HEX_SHA_RE.fullmatch(sha)):
            self.unreadable_lease = value
            return False
        if set(sha) == {"0"}:
            # "The ref must not exist", as git spells it (``--force-with-lease`` of a
            # branch with no tracking ref).  Compared as an id it never matched.
            sha = ""
        self.cas_expect = {**self.cas_expect, ref: sha}
        return True

    def _push_dry_run(self, push_specs: list[str]) -> None:
        """Report what cmd_push() *would* do, and write nothing.

        Git asks for this by sending ``option dry-run true`` ahead of the push
        commands -- that is `git push --dry-run` -- and then reads exactly the
        same ``ok``/``error`` lines a real push emits.  So the accuracy of those
        lines *is* the feature, and they come from the same decisions the real
        path makes (:meth:`_split_spec`, :meth:`_decide_update`).

        Deliberately takes no lock and performs no write.  A dry run is an
        advisory snapshot by definition, so the read-then-decide race that the
        real path closes with the lock plus a CAS re-check is not one this can
        close; taking the lock to answer a question nobody will act on would
        also park a genuine push behind the settlement window.  Skipping the
        pack build is what makes it fast, and that is safe because this helper
        builds packs from the *local* repository -- git never hands it objects
        that would then have to be consumed.
        """
        for spec in push_specs:
            parsed = self._split_spec(spec)
            if parsed is None:
                continue
            force, src, dst = parsed
            try:
                # Branch deletion: report it, delete nothing.
                if not src:
                    # The same question the real deletion asks first, so the
                    # preview does not say "ok" to what git would refuse.
                    current = self.client.get_file_text(self.repo_id, self._full_path(dst))
                    if not current:
                        _proto_error(dst, "remote ref does not exist")
                    elif dst in self.cas_expect and current != self.cas_expect[dst]:
                        _proto_error(dst, "stale info")
                    elif dst not in self.cas_expect and self._advertised.get(dst, current) != current:
                        _proto_error(dst, _REF_MOVED.format(now=current[:12]))
                    else:
                        sys.stdout.write(f"ok {dst}\n")
                    continue
                verdict = self._decide_update(src, dst, force)
                if isinstance(verdict, str):
                    _proto_error(dst, verdict)
                else:
                    sys.stdout.write(f"ok {dst}\n")
            except Exception as ex:
                _proto_error(dst, ex)

        sys.stdout.write("\n")
        sys.stdout.flush()

    def _note_defaulted_path(self) -> None:
        """First push into an empty location with no path in the URL: say where
        it is going, once, because "seafile://code" quietly meaning
        "code/git-repo" is the kind of default people only learn by looking in
        the library."""
        if self.path_defaulted and not self._refs_cache:
            sys.stderr.write(
                f"Note: {mask_url(self.raw_url)} names no path, so this repository lives at "
                f"'{self.repo_path}' in library '{self.library_name}'. Use "
                f"seafile://{self.library_name}{self.repo_path} to say so explicitly.\n"
            )
            sys.stderr.flush()

    def _delete_remote_ref(self, lock: RemoteLock, dst: str) -> None:
        """Handle ``push :<ref>``: write ``ok`` or a protocol error for *dst*."""
        ref_file = self._full_path(dst)
        try:
            # Read the ref before removing it, for three reasons.  It proves the
            # target is a *file*: a ref is a file under refs/, while
            # `delete_entry` removes files and directories alike, so deleting
            # blind is how `:refs/heads/` took every branch with it.  It turns
            # deleting a ref that is not there into git's own "remote ref does
            # not exist" instead of an `ok` for a no-op.  And it gives the lease
            # fence something to be checked *before* -- a deletion is as
            # destructive as a ref write.
            existing = self.client.get_file_text(self.repo_id, ref_file)
            if not existing:
                _proto_error(dst, "remote ref does not exist")
            elif dst in self.cas_expect and existing != self.cas_expect[dst]:
                _proto_error(dst, "stale info")
            elif dst not in self.cas_expect and self._advertised.get(dst, existing) != existing:
                # The wait for the lock can be long, and somebody may have pushed in it.
                # Git's own server refuses this: a deletion names the value it deletes.
                _proto_error(dst, _REF_MOVED.format(now=existing[:12]))
            elif not lock.verify_ownership():
                state = lock.ownership_state()
                _proto_error(
                    dst,
                    "could not confirm lock ownership before deleting a ref "
                    f"({describe_ownership_failure(state)})",
                )
            elif not self.client.delete_entry(self.repo_id, ref_file):
                _proto_error(dst, "failed to delete ref on remote")
            elif self._still_there(ref_file, existing):
                # Seafile answers 200 to a delete it did not perform (a missing
                # file measured so; a broken or hostile server could do it for
                # a present one).  The write path reads back; so does this.
                _proto_error(dst, "the server accepted the delete but the ref is still there")
            elif not lock.verify_ownership(fresh=True) and lock.ownership_state() != LEASE_UNKNOWN:
                _proto_error(dst, _LEASE_LOST_AFTER_WRITE.format(
                    verb="deleted", why=describe_ownership_failure(lock.ownership_state())
                ))
            else:
                if lock.ownership_state() == LEASE_UNKNOWN:
                    # The same rule as after a write: unproven is not lost (B1 above).
                    sys.stderr.write(
                        f"Warning: {dst} was deleted, but the lock could not be proven "
                        f"afterwards ({describe_ownership_failure(LEASE_UNKNOWN)}).\n"
                    )
                    sys.stderr.flush()
                # Forget it here as well.  The cache is read back as a push
                # exclusion list, and it is only truthful while the ref still
                # exists on the remote -- a stale SHA would have a later push
                # exclude objects on the strength of a ref that is gone.
                self._refs_cache.pop(dst, None)
                self._prune_empty_ref_parents(dst)
                self._warn_if_head_dangles(dst)
                sys.stdout.write(f"ok {dst}\n")
        except Exception as ex:
            _proto_error(dst, ex)

    def _still_there(self, ref_file: str, before: str) -> bool:
        """True only when a read-back returns the very value that was deleted.

        A read that fails proves nothing either way and is not an error (the
        delete itself was acknowledged), but it is said.
        """
        try:
            after = read_listed_text(self.client, self.repo_id, ref_file)
        except Exception as ex:
            sys.stderr.write(
                f"Warning: {ref_file} could not be read back after deleting it ({_flatten(ex)}); "
                "the deletion is unverified. 'git ls-remote' shows whether it is gone.\n"
            )
            sys.stderr.flush()
            return False
        return isinstance(after, str) and isinstance(before, str) and after == before

    def _warn_if_head_dangles(self, deleted_ref: str) -> None:
        """Say so when the branch just deleted is the one remote HEAD names.

        Git itself leaves a bare repository's HEAD pointing at a deleted branch
        and warns on the next clone; saying it here, with the command that
        fixes it, is the difference between a puzzling warning and a next step.
        Best effort: a failure to read HEAD must never fail the deletion.
        """
        if not deleted_ref.startswith("refs/heads/"):
            return
        try:
            head = self.client.get_file_text(self.repo_id, self._full_path("HEAD"))
        except Exception:
            return
        if head and head.startswith("ref:") and head.split(":", 1)[1].strip() == deleted_ref:
            sys.stderr.write(
                f"Warning: the remote's default branch (HEAD) was {deleted_ref}, which no longer "
                f"exists, so clones will have no default branch. Point it at another branch with "
                f"'git-remote-seafile set-head {mask_url(self.raw_url)} <branch>'.\n"
            )
            sys.stderr.flush()

    def _known_remote_tips(
        self, pending_updates: list[_PendingUpdate], renew: Callable[[], None] | None = None
    ) -> set[str]:
        """The commits the remote holds *now*, which the new pack may leave out.

        Whatever is reachable from a ref the remote still has is on the remote,
        so the pack need not repeat it.  Which refs it still has is only known
        under the lock: the listing ``list for-push`` produced was taken before
        it, and a branch deleted since then (with a ``gc`` run in the window)
        takes its unique commits with it.  A pack that left those out would be
        accepted, the ref would be written, and the repository would name an
        object it does not have -- for good, because a later push excludes it
        the same way.  So the refs are read again here.  When they cannot be
        read the exclusion shrinks to the tips verified under the lock (each
        ``expected``): a bigger pack, never a missing object.
        """
        known: set[str] = set()
        try:
            for namespace in REF_NAMESPACES:
                for _name, sha in iter_refs(
                    self.client, self.repo_id, self.repo_path, namespace, strict=True,
                    renew=renew,
                ):
                    if sha:
                        known.add(sha)
        except Exception as ex:
            sys.stderr.write(
                f"Warning: could not re-read the remote refs under the lock ({_flatten(ex)}); "
                "sending every object the new tips need.\n"
            )
            sys.stderr.flush()
            known = set()
        for upd in pending_updates:
            if upd.expected:
                known.add(upd.expected)
        return known

    def _upload_push_pack(
        self,
        lock: RemoteLock,
        pending_updates: list[_PendingUpdate],
        max_pack_bytes: int | None = None,
    ) -> None:
        """Upload what the pending updates need, in smaller packs if the server refuses the size.

        A reverse proxy with a small body limit used to turn every large push into
        a failure after the lock was taken, cured only by finding
        ``doctor --upload-limit`` and setting ``seafile.gcmaxpackmib`` by hand.  A
        refused upload now halves the pack cap and rebuilds, a few times at most;
        a status of 413 (not a bare reset, which may be the network) also keeps
        the cap that worked in this repository's git config for the next push.
        """
        cap = max_pack_bytes
        explicit = False
        for attempt in range(MAX_PACK_SPLITS + 1):
            try:
                self._upload_push_pack_once(lock, pending_updates, cap)
            except _UploadRefused as refused:
                smaller = split_cap_bytes(refused.size, cap)
                if smaller is None or attempt == MAX_PACK_SPLITS:
                    raise refused.cause from None
                explicit = explicit or refused.status == "413"
                sys.stderr.write(
                    f"Warning: the server refused an upload of {format_bytes(refused.size)} "
                    f"({'HTTP 413' if refused.status == '413' else 'the connection was closed'}); "
                    f"building smaller packs (at most {format_bytes(smaller)}) and trying again.\n"
                )
                sys.stderr.flush()
                cap = smaller
                continue
            if cap and cap != max_pack_bytes:
                self._remember_pack_cap(cap, explicit)
            return

    def _remember_pack_cap(self, cap: int, persist: bool) -> None:
        # The cap that worked is an upper bound on packs that were smaller, and a body carries
        # multipart overhead: a real nginx at 48 MiB took 32 MiB packs, and refuses near 45.
        # Keep the fifth to spare that doctor --upload-limit leaves.
        mib = max(1, int(cap * PACK_HEADROOM) // MIB)
        kept = f"set seafile.gcmaxpackmib to {mib} to start there next time"
        # Per remote (ROADMAP Z31): a refusal is one server's proxy, and the repository-wide key
        # would also lower the cap, and the tail merge's frozen-pack line, of every other remote.
        # A push by URL has no remote name and keeps nothing.
        key = remote_cap_key(self.remote_name)
        if persist and key is not None:
            _out, _err, code = run_git(["config", "--local", key, str(mib)])
            if code == 0:
                kept = f"{key} is now {mib} in this repository, so later pushes to this remote start there"
        sys.stderr.write(
            f"Notice: this push went through in packs of at most {format_bytes(cap)}; {kept}. "
            "'git-remote-seafile doctor <url> --upload-limit' measures the server's exact limit.\n"
        )
        sys.stderr.flush()

    def _upload_push_pack_once(
        self,
        lock: RemoteLock,
        pending_updates: list[_PendingUpdate],
        max_pack_bytes: int | None = None,
    ) -> None:
        """Build one pack of everything the pending updates need and upload it.

        Raises on any failure; the caller reports it against every pending ref.
        """
        target_shas = [u.local_sha for u in pending_updates]

        def renew_during_compute() -> None:
            # The pack build can outlast the lease (a first push of a large
            # repository is minutes of pack-objects), and so can reading the
            # remote's refs just below it (~33 ms a ref on a real server: a few
            # thousand tags outlast a 60 s lease that nothing renewed).  A
            # renewal that cannot be made says nothing on its own -- the next
            # fence decides -- so it is swallowed here and the work is allowed
            # to finish.
            try:
                lock.maybe_renew(20.0)
            except Exception:
                pass

        exclude = list(self._known_remote_tips(pending_updates, renew=renew_during_compute))

        def on_upload_progress(transferred: int, total: int) -> None:
            # S5: a lost lease paces the renewal but must also stop the
            # transfer.  maybe_renew's False is ambiguous ("not due yet"), so
            # only a state that proves the lease gone aborts; the fence before
            # each ref write remains the backstop.
            if not lock.maybe_renew(20.0) and lock.ownership_state() in (
                LEASE_LOST,
                LEASE_PREEMPTED,
            ):
                raise TransferAborted(
                    f"aborting the upload: {describe_ownership_failure(lock.ownership_state())}"
                )

        lock.maybe_renew(20.0)
        objects_to_push = get_objects_to_push(target_shas, exclude)
        if not objects_to_push:
            return
        try:
            git_dir = get_git_dir()
        except Exception:
            git_dir = None
        staging_dir = Path(tempfile.mkdtemp(prefix="grs-push-", dir=str(git_dir) if git_dir else None))
        try:
            pack_sha, pack_data, idx_data = create_packfile(
                objects_to_push, staged_dir=staging_dir, max_pack_bytes=max_pack_bytes,
                renew=renew_during_compute,
            )
            lock.maybe_renew(20.0)
            if isinstance(pack_data, (bytes, bytearray)):
                pack_size = len(pack_data)
                has_pack = bool(pack_size)
            else:
                pack_path = Path(pack_data)
                has_pack = pack_path.is_file()
                pack_size = pack_path.stat().st_size if has_pack else 0
            if not has_pack:
                return
            # More than one pack when the objects exceed the size cap: each is
            # self-contained, so they upload independently.
            uploads: list[tuple[str, Any, Any]] = [(pack_sha, pack_data, idx_data)]
            if not isinstance(pack_data, (bytes, bytearray)):
                for extra in sorted(staging_dir.glob("pack-*.pack")):
                    extra_sha = extra.name[len("pack-"):-len(".pack")]
                    if extra_sha != pack_sha:
                        uploads.append((extra_sha, extra, extra.with_suffix(".idx")))
            pack_dir = self._full_path("objects/pack")
            # A pack's name is the hash of its object set, so this push can upload a name the
            # remote already holds (a stale clone re-sending what a newer push built on).  What
            # was listed before the first upload is never this push's to remove (fable-B1).
            # ``None`` when the listing failed: then nothing is known to be ours.
            held_before = self._pack_names_on_remote(pack_dir)
            landed: dict[str, int] = {}
            held_ok: dict[str, int] = {}   # held at our size: checked again, never ours to delete
            self._push_link_mibs = None
            sent_bytes, sent_seconds = 0, 0.0
            for up_sha, up_pack, up_idx in uploads:
                up_size = len(up_pack) if isinstance(up_pack, (bytes, bytearray)) else Path(up_pack).stat().st_size
                sys.stderr.write(f"Uploading packfile pack-{up_sha[:8]} ({format_bytes(up_size)})...\n")
                sys.stderr.flush()
                # Index first, pack second: every reader of the remote keys on
                # `.pack` names, so an interrupted publish leaves an inert
                # orphan `.idx` instead of a pack whose pair never landed.
                # A name the remote held before this push is not sent again: ``replace=True``
                # over it, with the upload landing truncated, destroyed a pack an earlier push
                # relied on, and the cleanup then removed it (fable-B1, AA37).  Same name, same
                # object set, so the ref this push writes is still served.
                idx_name, pack_name = f"pack-{up_sha}.idx", f"pack-{up_sha}.pack"
                # Only a name held at this push's own size is skipped, and then it is checked
                # again below.  A name held at another size is damage the helper itself can leave
                # (a verify that could not list, a lost lease, a swallowed delete): the upload
                # goes over it and heals it, as before AA37 (fable-G0.1).
                idx_size = len(up_idx) if isinstance(up_idx, (bytes, bytearray)) else Path(up_idx).stat().st_size
                have_idx = held_before is not None and held_before.get(idx_name, -1) == idx_size
                have_pack = held_before is not None and held_before.get(pack_name, -1) == up_size
                if have_idx or have_pack:
                    sys.stderr.write(
                        f"Note: {' and '.join(n for n, h in ((idx_name, have_idx), (pack_name, have_pack)) if h)} "
                        "already on the remote; not uploaded again.\n"
                    )
                    sys.stderr.flush()
                if have_idx:
                    held_ok[idx_name] = idx_size
                if have_pack:
                    held_ok[pack_name] = up_size
                if have_idx and have_pack:
                    continue
                started = time.monotonic()
                idx_sent = False
                try:
                    if not have_idx:
                        self.client.upload_file(
                            self.repo_id, pack_dir, idx_name, up_idx, replace=True
                        )
                        idx_sent = True
                    started = time.monotonic()
                    if not have_pack:
                        self.client.upload_file(
                            self.repo_id,
                            pack_dir,
                            pack_name,
                            up_pack,
                            replace=True,
                            progress_callback=on_upload_progress,
                        )
                except TransferAborted:
                    raise
                except Exception as ex:
                    status = size_refusal(ex, up_size)
                    if status is None:
                        raise
                    # Nothing of this attempt may stay: the retry's packs have other names.
                    # Only while this push still holds the lease: a name another push adopted
                    # since the listing is not ours (fable-A1).
                    for name in [*landed, idx_name, pack_name]:
                        if held_before is None or name in held_before:
                            continue
                        if not self._lease_allows_cleanup(lock, name):
                            continue
                        try:
                            gone = self.client.delete_entry(self.repo_id, f"{pack_dir}/{name}")
                        except Exception:
                            gone = False
                        # Only a file known to have landed: the others may never have existed.
                        if not gone and (name in landed or (idx_sent and name == idx_name)):
                            sys.stderr.write(
                                f"Warning: could not remove {pack_dir}/{name}, left by the refused "
                                "attempt. 'git-remote-seafile gc <url>' tidies it up.\n"
                            )
                    raise _UploadRefused(up_size, status, ex) from ex
                if not have_pack:
                    sent_bytes += up_size
                    sent_seconds += time.monotonic() - started
                    landed[pack_name] = up_size
                if not have_idx:
                    landed[idx_name] = (
                        len(up_idx) if isinstance(up_idx, (bytes, bytearray)) else Path(up_idx).stat().st_size
                    )
            from .gc import link_rate_mibs

            self._push_link_mibs = link_rate_mibs(sent_bytes, sent_seconds)
            try:
                self._verify_packs_landed(pack_dir, {**held_ok, **landed})
            except Exception as verify_failure:
                # A pack that landed truncated under a 2xx is a landmine at its
                # final name: every later fetch dies in index-pack on it and gc
                # dies in the same place, so the repository is unusable until
                # someone deletes the file by hand (RUNBOOK 4).  What this push
                # posted, this push removes -- the old packs are untouched.
                #
                # Only what the listing *proved* wrong, and only a name that was not
                # on the remote before the push.  A listing that could not be read
                # proves nothing (a 502, a 429 out of retries): removing on it took a
                # pack the remote already relied on (fable-B1).
                if not isinstance(verify_failure, _PackVerifyFailed):
                    sys.stderr.write(
                        "Warning: the upload could not be verified (the pack listing could not "
                        "be read); nothing was removed from the remote and no ref was updated. "
                        "Run the push again.\n"
                    )
                    sys.stderr.flush()
                    raise
                removed = 0
                # What the listing showed wrong is a landmine whoever put it there; the rest
                # goes only when the pre-upload listing says it was not there before.
                ours = sorted(
                    verify_failure.wrong
                    | {n for n in landed if held_before is not None and n not in held_before and n not in verify_failure.unlisted}          # a name the check did not show is not deleted
                )
                for name in ours:
                    if not self._lease_allows_cleanup(lock, name):
                        continue
                    try:
                        if self.client.delete_entry(self.repo_id, f"{pack_dir}/{name}"):
                            removed += 1
                    except Exception:
                        pass
                sys.stderr.write(
                    f"Warning: the upload could not be verified and {removed} of {len(landed)} "
                    "file(s) this push uploaded were removed from the remote; the old "
                    "packfiles are untouched and no ref was updated.\n"
                )
                sys.stderr.flush()
                raise
        finally:
            remove_tree(staging_dir)

    def _lease_allows_cleanup(self, lock: Any, name: str) -> bool:
        """True while this push still holds the lease; otherwise say what was left and why.

        The two cleanups of a push's own upload delete a name a hash chose, which another push
        may have adopted since the pre-upload listing (fable-A1); a lease that is lost or unknown
        could mean it did, so the file stays and is named.
        """
        if lock is None or lock.verify_ownership():
            return True
        sys.stderr.write(
            f"Warning: left {name} on the remote: this push no longer holds the lock, so it "
            "cannot tell whether another push relies on that name now. If a later clone "
            "fails on it, run `git-remote-seafile repair <url>`.\n"
        )
        sys.stderr.flush()
        return False

    def _pack_names_on_remote(self, pack_dir: str) -> dict[str, int | None] | None:
        """The file names in ``objects/pack`` now with their sizes, or ``None`` when the listing fails.

        A size the server did not give (or gave as something else than a number) is ``None``.
        """
        try:
            found: dict[str, int | None] = {}
            for e in self.client.list_dir(self.repo_id, pack_dir):
                if not (isinstance(e, dict) and e.get("name")):
                    continue
                size = e.get("size")
                found[str(e["name"])] = size if isinstance(size, int) and not isinstance(size, bool) else None
            return found
        except Exception:
            return None

    def _verify_packs_landed(self, pack_dir: str, expected: dict[str, int]) -> None:
        """Raise unless every uploaded file is listed on the remote at its local size.

        An upload that answered 2xx is not evidence the bytes are there: a
        truncated write, or a proxy that answered for a quota error, looks the
        same from here.  This proves the *size* only: ``gc`` goes further (it
        downloads its new pack and compares SHA-256 before deleting anything),
        and a push deliberately does not (DESIGN section 4.5, a recorded cost
        decision).  The check runs before a ref is published, because a ref naming
        a pack that is not there is a repository nobody can clone.
        """
        try:
            listing = self.client.list_dir(self.repo_id, pack_dir)
        except Exception as ex:
            raise _PackListingFailed(f"the pack listing could not be read ({ex})") from ex
        remote = {
            e.get("name"): e.get("size")
            for e in listing
            if isinstance(e, dict) and e.get("name")
        }
        problems: list[str] = []
        bad: set[str] = set()
        unlisted: set[str] = set()
        for name, size in sorted(expected.items()):
            got = remote.get(name)
            try:
                got_int = int(got) if got is not None else None
            except (TypeError, ValueError):
                got_int = None
            if got_int is None:
                problems.append(f"{name} is not listed on the remote with a readable size")
                if name not in remote:
                    unlisted.add(name)
            elif got_int != size:
                problems.append(f"{name} is {got_int} bytes on the remote but {size} locally")
                bad.add(name)
        if problems:
            raise _PackVerifyFailed(
                "the uploaded packfile could not be verified on the remote ("
                + "; ".join(problems)
                + "); no ref was updated",
                bad,
                unlisted,
            )

    def _absent_ref_folders(self, folder: str) -> list[str]:
        """The folders from *folder* upwards that do not exist yet, outermost first.

        The upload makes them before it writes the ref (AA10); when it then fails they are
        empty, and an empty folder under ``refs/heads`` makes every later fetch refuse the
        listing (a folder made by hand answers the same way, and is not guessed at).  Empty
        when they all exist, and when the server cannot say: nothing is then ever removed.
        """
        absent: list[str] = []
        current = folder
        try:
            while current.rstrip("/") != self.repo_path.rstrip("/") and not self.client.dir_exists(
                self.repo_id, current
            ):
                absent.insert(0, current)
                current = current.rstrip("/").rpartition("/")[0]
        except Exception:
            return []
        return absent

    def _ref_after_failed_write(self, dst: str) -> str | None:
        """The ref's text as the remote shows it after a write that failed, or ``None`` if unreadable.

        One read, no retry loop and no write: it only tells the user what is there.
        """
        try:
            text = self.client.get_file_text(self.repo_id, self._full_path(dst))
        except Exception:
            return None
        return text.strip() if isinstance(text, str) and text.strip() else None

    def _drop_empty_folders(self, folders: list[str], lock: Any = None) -> None:
        """Best effort: delete the folders a failed ref write made, deepest first, while empty.

        Run under the push lock, so no other push is writing into them; a folder that lists
        anything, or any failure, ends it (a leftover folder is the old behaviour, no worse).
        A folder the server does not have is skipped, not deleted: a listing answers ``[]`` for
        a folder that was never made (the mkdir failed), and the outer folders that were made
        still have to go (fable-G0.3b).  The delete is the one destructive step of a push, so
        it needs the lease this push still holds, like every other one (DESIGN 3.3; G0.3c): a
        lease that is lost or unknown leaves the folder, which is the old behaviour.
        """
        if lock is not None and not lock.verify_ownership():
            return
        for path in reversed(folders):
            try:
                if not self.client.dir_exists(self.repo_id, path):
                    continue
                if self.client.list_dir(self.repo_id, path) != []:
                    return
                if not self.client.delete_entry(self.repo_id, path):
                    _say_folder_left(path, "the server refused to delete it")
                    return
            except Exception as ex:          # noqa: BLE001 - said
                _say_folder_left(path, _flatten(ex))
                return

    def _listed_as_folder(self, parent: str, name: str) -> bool:
        """True only when *parent*'s listing shows *name* as a folder."""
        try:
            return any(isinstance(e, dict) and e.get("name") == name and e.get("type") == "dir"
                       for e in self.client.list_dir(self.repo_id, parent))
        except Exception:
            return False

    def _warn_numbered_copies(self, dst: str, parent: str, name: str) -> bool:
        """Name any ``<name> (N)`` file a ``replace=0`` write left beside the ref; True if there is one."""
        try:
            copies = [str(e.get("name")) for e in self.client.list_dir(self.repo_id, parent)
                      if isinstance(e, dict) and e.get("type") == "file"
                      and _is_seafile_copy_of(name, str(e.get("name")))]
        except Exception:
            return False
        if copies:
            sys.stderr.write(
                f"Warning: {', '.join(copies)} is beside {dst} (the request was sent twice, or "
                "something else took the name at the same moment). It is not a ref and is ignored; "
                "delete it in the web UI.\n"
            )
            sys.stderr.flush()
        return bool(copies)

    def _warn_lost_update(self, dst: str, parent: str, name: str) -> None:
        """Name the conflict copy a refused update leaves beside the ref."""
        try:
            copies = conflict_copies_of(self.client.list_dir(self.repo_id, parent), name)
        except Exception:
            return
        if copies:
            sys.stderr.write(
                f"Note: The server kept the other value of {dst} and stored this push's beside it as "
                f"{', '.join(copies)}. It is not a ref and is ignored; delete it in the web UI.\n"
            )
            sys.stderr.flush()

    def _publish_ref(self, dst: str, local_sha: str, expected_remote_sha: str | None, force: bool,
                     lock: Any = None) -> bool:
        """Move one remote ref and report it; True when ``ok`` was written.

        CAS re-check, write, read-back, conflict-copy check, default HEAD.
        Writes the protocol error itself for the failures it can name; an
        unexpected exception propagates to the caller.
        """
        # CAS check: verify remote ref hasn't changed since fast-forward check
        current_remote = self.client.get_file_text(self.repo_id, self._full_path(dst))
        head = ""
        if current_remote is not None:
            # An existing ref: the library's head, and only then the ref again.  The order is
            # the guard: the server refuses an update of a ref that changed after this commit,
            # whatever the lock says by then (a machine that slept, a request that arrived
            # late, two holders).  A ref read before the head could change between the two and
            # be overwritten.  A new ref needs no head (``replace=0``).
            head = self.client.head_commit_id(self.repo_id)
            current_remote = self.client.get_file_text(self.repo_id, self._full_path(dst))
        if current_remote != expected_remote_sha and not force:
            _proto_error(dst, "fetch first")
            return False

        dst_parent = self._full_path(os.path.dirname(dst))
        dst_filename = os.path.basename(dst)
        # Before anything is created: a ref must never replace a folder of refs.
        self.client.refuse_folder(self.repo_id, self._full_path(dst))
        # A ref the server does not hold is written so that it cannot replace anything that
        # appeared since: the server then stores "<name> (1)", and the read-back below fails.
        # "Does not hold" needs both reads to say so: a forced push whose second read failed
        # must still replace the ref, not leave a copy beside it and report ok.
        creating = current_remote is None and expected_remote_sha is None
        # One attempt and a short wait.  The fence that proved ownership is
        # moments old; a write that is resent after a timeout may land after a
        # competitor's, and one the server takes minutes to answer is not worth
        # waiting for.  Either way the outcome is unknown, and said to be.
        updating = current_remote is not None
        made = [] if updating else self._absent_ref_folders(dst_parent)
        try:
            if updating:
                self.client.update_file(
                    self.repo_id,
                    self._full_path(dst),
                    f"{local_sha}\n".encode("utf-8"),
                    head=head,
                    read_timeout=REF_WRITE_READ_TIMEOUT_SECONDS,
                )
            else:
                self.client.upload_file(
                    self.repo_id,
                    dst_parent,
                    dst_filename,
                    f"{local_sha}\n".encode("utf-8"),
                    replace=not creating,
                    attempts=1,
                    read_timeout=REF_WRITE_READ_TIMEOUT_SECONDS,
                )
        except RefusedWrite:
            self._drop_empty_folders(made, lock)
            raise
        except Exception as ex:
            # A dropped connection or a timeout may come after the server applied the write
            # (a lost reply).  Reading the ref is harmless, so it is read once and the push says
            # what it found: when the ref holds this push's own commit the push did succeed.
            # The write is still never resent.
            seen = self._ref_after_failed_write(dst)
            if seen == local_sha:
                sys.stderr.write(
                    f"Note: the connection failed while {dst} was being written ({_flatten(ex)}), but "
                    "the ref holds this push's commit: it was written.\n"
                )
                sys.stderr.flush()
            else:
                self._drop_empty_folders(made, lock)
                if seen is not None:
                    # The ref holds another value: a refused update leaves this push's value as a
                    # conflict copy beside it, and a repeated create a numbered one; name it, as the
                    # ordinary read-back below does.
                    if updating:
                        self._warn_lost_update(dst, dst_parent, dst_filename)
                    elif creating:
                        self._warn_numbered_copies(dst, dst_parent, dst_filename)
                if isinstance(ex, SeafileAPIError):
                    found = (f"; read back just now it held {seen}, not this push's commit (a write "
                             "the server applies late would not show yet)"
                             if seen else "")
                    raise SeafileAPIError(
                        f"{ex}; the ref may or may not have been written and the write was not "
                        f"resent{found} -- fetch, check the remote, and push again"
                    ) from ex
                # A dropped connection or a timeout on the mkdir or the upload link is not a
                # SeafileAPIError, and left the same empty folder behind (fable-G0.1).
                raise

        # Read the ref back.  An update that lost to another writer is answered like one that
        # won (the server keeps theirs and stores ours as a conflict copy), so an update is
        # ``ok`` only once the ref is read and holds our commit.
        #
        # For a new ref, only a *string* that differs proves a lost write.  A read that cannot
        # settle the question -- None (the ref is not there), an exception, or a
        # client that returns something that is not a string at all -- is a
        # warning, never an error: the upload already returned success, and
        # telling the user a good push failed is its own bug.  The same
        # tri-state reasoning as the lock's LEASE_HELD / LOST / UNKNOWN.
        try:
            landed = self.client.get_file_text(self.repo_id, self._full_path(dst))
        except Exception as ex:
            if updating:
                _proto_error(dst, f"the ref may or may not have been updated: it could not be read back "
                                  f"({_flatten(ex)}). Fetch, check the remote, and push again")
                return False
            if not self._listed_a_file_for_sure(dst):
                _proto_error(dst, f"the ref may or may not have been written: it could not be read back or found in its folder ({_flatten(ex)}). Fetch, check the remote, and push again")
                return False
            sys.stderr.write(
                f"Warning: could not re-read {dst} after writing it "
                f"({ex}); the write is unverified.\n"
            )
            sys.stderr.flush()
        else:
            if updating and not isinstance(landed, str):
                _proto_error(dst, "the ref may or may not have been updated: it is not there to read "
                                  "back. Fetch, check the remote, and push again")
                return False
            if isinstance(landed, str) and landed != local_sha:
                _proto_error(dst, "fetch first")
                if updating:
                    self._warn_lost_update(dst, dst_parent, dst_filename)
                if creating:
                    self._warn_numbered_copies(dst, dst_parent, dst_filename)
                sys.stderr.write(
                    f"\nPush error for {dst}: the remote ref holds "
                    f"{landed} after this push wrote {local_sha} -- "
                    "another client updated it concurrently. "
                    "Fetch and retry.\n"
                )
                sys.stderr.flush()
                return False
            if landed is None:
                # "Not readable" is a warning, but a folder where the ref should be is proof.
                if self._listed_as_folder(dst_parent, dst_filename):
                    _proto_error(dst, "the ref was not written: a folder with that name appeared")
                    return False
                if creating and self._warn_numbered_copies(dst, dst_parent, dst_filename):
                    _proto_error(dst, "the ref was not written: something else holds that name")
                    return False
                if creating and not self._listed_a_file_for_sure(dst):          # the server answered yes and nothing shows the ref: not "ok"
                    _proto_error(dst, "the ref may or may not have been written: it is not there to read or to list afterwards. Fetch, check the remote, and push again")
                    return False
                sys.stderr.write(
                    f"Warning: {dst} was not visible immediately after "
                    "writing it; the write is unverified.\n"
                )
                sys.stderr.flush()

        # The fence that came before the write is moments old, but nothing bounds
        # "moments": a process suspended between the final read and the request
        # (a closed laptop, a paused VM) can resume after its lease was reaped and
        # another client pushed, overwrite that push, and read back its own value
        # -- which matches.  Proving the lease again is what tells that case from
        # an ordinary write; a lost lease is reported, not ``ok``.  A lease that
        # could not be *proven* either way (LEASE_UNKNOWN: the ticket could not be
        # read or rewritten) is a transport failure after a write that was read back:
        # the same rule as an unverifiable read-back, a warning (review 4f1cdd4,
        # deepseek-v4.1-flash B1).  A suspended holder's reaped ticket reads as
        # LEASE_LOST, so that case still fails.
        if lock is not None and not lock.verify_ownership(fresh=True):
            state = lock.ownership_state()
            if state == LEASE_UNKNOWN:
                sys.stderr.write(
                    f"Warning: {dst} was written and read back, but the lock could not be "
                    f"proven afterwards ({describe_ownership_failure(state)}); if another "
                    "client pushed at the same moment, fetch and check the remote.\n"
                )
                sys.stderr.flush()
            else:
                reason = _LEASE_LOST_AFTER_WRITE.format(
                    verb="written", why=describe_ownership_failure(state)
                )
                _proto_error(dst, reason)
                sys.stderr.write(f"\nPush error for {dst}: {reason}\n")
                sys.stderr.flush()
                return False

        # A concurrent writer leaves its copy *beside* the ref, and the
        # read-back above cannot see that: it reads our path, which holds one of
        # the two values.  Measured on a real server, simultaneous writes to one
        # path all report success and leave "<ref> (SFConflict ...)" files next
        # to it.
        try:
            siblings = self.client.list_dir(self.repo_id, dst_parent)
            copies = conflict_copies_of(siblings, dst_filename)
        except Exception:
            copies = []
        if creating:
            self._warn_numbered_copies(dst, dst_parent, dst_filename)
        if copies:
            sys.stderr.write(
                f"Warning: another client wrote {dst} at the same time; Seafile "
                f"kept its version as {', '.join(copies)}. This push is recorded, "
                f"but decide which commit is right and delete the copy "
                f"(RUNBOOK.md, \"Conflict Artifacts\").\n"
            )
            sys.stderr.flush()

        # If HEAD does not exist, set default branch.  Only point HEAD to a
        # branch in refs/heads/, never to a tag.
        if dst.startswith("refs/heads/"):
            # Best effort: the ref is already written and verified, so a
            # failure here must not turn a landed push into "remote rejected".
            try:
                head_path = self._full_path("HEAD")
                # A HEAD the folder lists but the file host will not serve raises
                # here (to the warning below) instead of reading as "no HEAD": that
                # replaced the default branch with the branch being pushed (review
                # 06cc623, gemini G2.1c).
                if read_listed_text(self.client, self.repo_id, head_path) is None:
                    self.client.upload_file(
                        self.repo_id,
                        self.repo_path,
                        "HEAD",
                        f"ref: {dst}\n".encode("utf-8"),
                        replace=False,          # one set meanwhile stays (ours lands as "HEAD (1)")
                        attempts=1,
                        read_timeout=REF_WRITE_READ_TIMEOUT_SECONDS,
                    )
            except Exception as ex:
                sys.stderr.write(
                    f"Warning: {dst} was pushed, but the remote's default branch (HEAD) could "
                    f"not be set ({_flatten(ex)}). Set it with "
                    f"'git-remote-seafile set-head {mask_url(self.raw_url)} <branch>'.\n"
                )
                sys.stderr.flush()

        self._refs_cache[dst] = local_sha
        sys.stdout.write(f"ok {dst}\n")
        return True

    def _auto_gc_advice(self, session_config: RemoteConfig) -> int:
        """Decide whether a tail merge is due, and tell the user what applies.

        Returns the movable-pack count when one should run after the lock is
        released, else 0.  Only *decides*: running it under the push lock
        self-deadlocks, because tail_merge acquires the same lock and
        RemoteLock is not reentrant.
        """
        try:
            pack_entries = self.client.list_dir(self.repo_id, self._full_path("objects/pack"))
            freeze_at = session_config.freeze_bytes
            # Movable vs frozen is decided by size alone -- the same split
            # tail_merge makes under the lock, so this decision cannot drift
            # from what the merge itself will do.
            pack_info = [
                (e["name"], int(e.get("size") or 0))
                for e in pack_entries if e["name"].endswith(".pack")
            ]
            movable_count = sum(1 for _, size in pack_info if size < freeze_at)
            movable_bytes = sum(size for _, size in pack_info if size < freeze_at)
            threshold = session_config.gc_threshold
            auto_gc = session_config.auto_gc

            if movable_count < threshold:
                return 0
            # Tail merge downloads only the small packs and re-uploads their
            # union.  Above the download budget it merges the smallest packs
            # that fit (tail_merge re-decides under the lock); only when not
            # even two fit does it defer to a manual off-hours run.
            from .gc import auto_merge_budget, select_within_budget

            budget = auto_merge_budget(session_config, self._push_link_mibs)
            if (
                auto_gc
                and movable_bytes > budget
                and not select_within_budget(
                    [(name, size) for name, size in pack_info if size < freeze_at], budget
                )
            ):
                sys.stderr.write(
                    f"\nNotice: Movable packs total {movable_bytes / (1024**3):.1f} GiB across "
                    f"{movable_count} packfile(s), above the automatic download budget "
                    f"({budget // (1024 * 1024)} MiB"
                    + (
                        f", lowered to {self._push_link_mibs:.1f} MiB/s x 150 s by this push's own "
                        "upload rate"
                        if self._push_link_mibs and budget < session_config.gc_max_mib * 1024 * 1024
                        else ", 2 x seafile.gcmaxpackmib"
                    )
                    + ").\n"
                    f"Auto tail-merge was deferred: it downloads and re-uploads those packs.\n"
                    f"Run 'git-remote-seafile gc {mask_url(self.raw_url)}' manually when the time cost suits.\n\n"
                )
                sys.stderr.flush()
                return 0
            if auto_gc:
                return movable_count
            if _notice_due(self.raw_url):
                sys.stderr.write(
                    f"\nNotice: Remote repository has {movable_count} small packfiles (threshold: {threshold}), "
                    f"totaling {movable_bytes / (1024**3):.1f} GiB.\n"
                    f"Tip: Run 'git-remote-seafile gc {mask_url(self.raw_url)}' to optimize remote storage,\n"
                    f"     or run 'git config seafile.autogc true' to enable automatic tail merge\n"
                    f"     (an automatic run merges at most 2 x seafile.gcmaxpackmib of the smallest packs).\n\n"
                )
                sys.stderr.flush()
        except Exception:
            pass
        return 0

    def _run_auto_tail_merge(self, movable_count: int, session_config: RemoteConfig) -> None:
        """Merge the small packs, after the push lock is released.

        It must never disturb the per-ref ok/error lines already written: the
        push succeeded, and a tail-merge problem is a separate, recoverable
        event (gc can always be run by hand).  Under genuine contention with
        another machine this may still time out, which is correct -- it just
        must not self-inflict it.
        """
        try:
            sys.stderr.write(
                f"Auto-merging remote repository tail ({movable_count} small packfiles detected)...\n"
            )
            sys.stderr.flush()
            from .gc import tail_merge

            # The threshold and budget are re-checked inside, under the lock, so
            # growth between this decision and the merge is covered.
            # The push is already done, so an optional merge does not queue for long: with the
            # session's wait it could hold ``git push`` open behind another's large upload.
            merged = tail_merge(
                self.client,
                self.repo_id,
                self.repo_path,
                config=replace(session_config, lock_timeout=min(session_config.lock_timeout, 15)),
                verbose=True,
                link_mibs=self._push_link_mibs,
            )
            if merged.get("status") != "ok" and merged.get("message"):
                sys.stderr.write(f"Auto tail-merge did not merge: {_flatten(merged['message'])}\n")
                sys.stderr.flush()
        except Exception as ex:
            sys.stderr.write(f"Auto tail-merge skipped: {_flatten(ex)}\n")
            sys.stderr.flush()

    def _warn_without_history(self) -> None:
        """Say once per push when the library keeps no history, the only undo on the server.

        Only the library's owner can read the setting; for anyone else, and on any error,
        nothing is said.
        """
        try:
            days = self.client.get_history_limit(self.repo_id)
        except Exception:
            return
        if type(days) is int and days == 0:
            sys.stderr.write(
                "Warning: this library keeps no history, so nothing deleted or overwritten on "
                "the server can be restored. See Library settings -> History Setting, or "
                "git-remote-seafile doctor <url> --set-history 30\n"
            )
            sys.stderr.flush()

    def cmd_push(self, push_specs: list[str]) -> None:
        """Process push instructions."""
        sweep_stale_scratch()
        # Pre-flight safety checks (Trap 1, Trap 2, root pollution, typos)
        try:
            self._preflight_safety(push_mode=True)
        except SafetyError as safe_err:
            first_line = str(safe_err).splitlines()[0]
            for spec in push_specs:
                _proto_error(self._spec_destination(spec), f"safety check failed: {first_line}")
            sys.stdout.write("\n")
            sys.stdout.flush()
            return

        if self.unreadable_lease is not None:
            for spec in push_specs:
                _proto_error(
                    self._spec_destination(spec),
                    "could not read the --force-with-lease value git sent "
                    f"({self.unreadable_lease!r}); nothing was changed",
                )
            sys.stdout.write("\n")
            sys.stdout.flush()
            return

        self._note_defaulted_path()

        # A dry run answers the same question a push does -- what would change --
        # and must change nothing to answer it.  Handled before the lock is
        # taken, because taking the lock is itself a side effect.
        if self.dry_run:
            self._push_dry_run(push_specs)
            return

        # Destination validation comes before anything about the repository's
        # state: the destination checks are pure string work and their errors
        # name the actual mistake -- a malformed destination must not be
        # shadowed by an answer about shallowness (v0.9.14's first CI run:
        # ten POSIX legs reported "shallow" for destinations that were simply
        # invalid).  _split_spec reports and drops the unparseable ones; only
        # valid destinations reach the checks below.
        push_specs = [spec for spec in push_specs if self._split_spec(spec) is not None]

        # A shallow repository cannot be pushed from: `pack-objects` stops at
        # the shallow boundary without complaint, so the ref would name commits
        # the remote does not hold and every clone of it would fail to traverse
        # parents -- a plain bare remote rejects the same push outright
        # ("shallow update not allowed"; REVIEW.sonnet-5.5 A3, reproduced).  The
        # fetch side already withholds its skip for the same repository shape.
        # A dry run is answered above: it builds no pack, so the shallow
        # boundary is not a question it needs answered.
        if is_shallow_repository():
            for spec in push_specs:
                _proto_error(
                    self._spec_destination(spec),
                    "refusing to push from a shallow repository (git reports "
                    "--is-shallow-repository true): the pack would stop at the "
                    "shallow boundary and the ref would name commits the remote does "
                    "not hold. Run 'git fetch --unshallow' and push again",
                )
            sys.stdout.write("\n")
            sys.stdout.flush()
            return

        auto_gc_movable_count = 0
        reported: set[str] = set()
        session_config: RemoteConfig | None = None

        try:
            # Loaded once and reused for the push lock and the post-lock tail
            # merge, so these values resolve through one documented dataclass.
            session_config = RemoteConfig.load(self.remote_name)
            self._warn_without_history()
            with RemoteLock(self.client, self.repo_id, self.repo_path, config=session_config) as lock:
                pending = self._stage_updates(lock, push_specs, reported)

                if pending:
                    try:
                        self._upload_push_pack(lock, pending, session_config.max_pack_bytes)
                    except Exception as ex:
                        for upd in pending:
                            _proto_error(upd.dst, ex)
                            reported.add(upd.dst)
                        sys.stderr.write(f"\nPush pack upload error: {ex}\n")
                        sys.stderr.flush()
                        pending.clear()

                    if pending and not lock.verify_ownership():
                        reason = (
                            "could not confirm lock ownership before updating refs "
                            f"({describe_ownership_failure(lock.ownership_state())})"
                        )
                        for upd in pending:
                            _proto_error(upd.dst, reason)
                            reported.add(upd.dst)
                        sys.stderr.write(f"\nPush error: {reason}\n")
                        sys.stderr.flush()
                        pending.clear()

                    for upd in pending:
                        # Each ref is several round trips, so a long multi-ref
                        # push can outlive the lease it took the fence under.
                        # Re-check before every ref, as a deletion does:
                        # DESIGN section 6.3 says fencing is at every
                        # destructive step, and a ref write is one.
                        if not lock.verify_ownership():
                            reason = (
                                "could not confirm lock ownership before updating this ref "
                                f"({describe_ownership_failure(lock.ownership_state())})"
                            )
                            _proto_error(upd.dst, reason)
                            sys.stderr.write(f"\nPush error for {upd.dst}: {reason}\n")
                            sys.stderr.flush()
                            reported.add(upd.dst)
                            continue
                        try:
                            self._publish_ref(upd.dst, upd.local_sha, upd.expected, upd.force, lock)
                        except Exception as ex:
                            _proto_error(upd.dst, ex)
                            sys.stderr.write(f"\nPush error for {upd.dst}: {ex}\n")
                            sys.stderr.flush()
                        reported.add(upd.dst)

                auto_gc_movable_count = self._auto_gc_advice(session_config)
        except Exception as lock_err:
            for spec in push_specs:
                dst = self._spec_destination(spec)
                if dst not in reported:
                    _proto_error(dst, lock_err)
            sys.stderr.write(f"\nPush failed: {lock_err}\n")
            sys.stderr.flush()

        if auto_gc_movable_count and session_config is not None:
            self._run_auto_tail_merge(auto_gc_movable_count, session_config)

        sys.stdout.write("\n")
        sys.stdout.flush()

    def _stage_updates(
        self, lock: RemoteLock, push_specs: list[str], reported: set[str]
    ) -> list[_PendingUpdate]:
        """Handle every spec that needs no pack, and return those that do.

        Deletions are carried out here (under the lock, each fenced); updates
        are decided and returned as ``(dst, local_sha, remote_sha)`` so one
        pack can serve them all.  Anything refused is reported and added to
        *reported* so the caller's failure path does not report it twice.
        """
        pending: list[_PendingUpdate] = []
        self._remote_width = "unprobed"
        for spec in push_specs:
            parsed = self._split_spec(spec)
            if parsed is None:
                reported.add(self._spec_destination(spec))
                continue
            force, src, dst = parsed

            if not src:
                self._delete_remote_ref(lock, dst)
                reported.add(dst)
                continue

            try:
                # Always re-read the ref under the lock to catch concurrent pushes.
                verdict = self._decide_update(src, dst, force)
            except Exception as ex:
                _proto_error(dst, ex)
                sys.stderr.write(f"\nPush error for {dst}: {ex}\n")
                sys.stderr.flush()
                reported.add(dst)
                continue
            if isinstance(verdict, str):
                _proto_error(dst, verdict)
                reported.add(dst)
                continue
            pending.append(_PendingUpdate(dst, verdict[0], verdict[1], force))
        return pending

    @staticmethod
    def _objects_present(shas: list[str]) -> bool:
        """True when every one of *shas* resolves in the local object store.

        "Cannot tell" answers False on purpose.  The only caller uses this to
        decide whether to trust the record of packs fetched on earlier runs, and
        a redundant download is a far better outcome than a skip that leaves git
        without the objects it asked for.
        """
        try:
            existing = set(filter_existing_objects(shas))
        except Exception:
            return False
        return len(existing) == len(set(shas))

    def cmd_fetch(self, fetch_specs: list[str]) -> None:
        """Download remote packfiles to local .git/objects/pack/.

        Failures must not be swallowed.  This used to catch every exception,
        write the protocol terminator and return, so a transport error looked
        like a *successful* fetch of nothing: ``git clone`` finished with an
        empty repository and exited 0, and the user found out much later.  The
        error is now re-raised, so the helper exits non-zero and git says so.

        The guardrails run here too.  They used to run only on push, so
        ``git clone seafile://Documents/code/myproject`` executed from inside
        the synced ``Documents/`` library was not blocked: the clone wrote a
        whole repository into a synced folder and started exactly the
        churn/reflection cycle they exist to prevent.  Fetch is read-only
        against the *server*, but it writes a repository locally, and that is
        what the collision check is about.
        """
        sweep_stale_scratch()
        # The fetch half of the protocol has no ``error <ref>`` line, so a block
        # here can only be signalled by exiting non-zero -- the same reasoning as
        # the failure path below.  The banner is already on stderr.
        self._preflight_safety(push_mode=False)

        try:
            # Smart Pack Fetch Filtering (M-9):
            # If all requested commit objects already exist in the local repository,
            # skip downloading redundant remote packfiles.
            # The skip reasons from *tip-commit presence*, which only implies a
            # complete object store in a full clone; the guard below withholds it
            # in shallow and partial clones, where the tip can be present while
            # its trees and blobs are not.
            requested_shas: list[str] = []
            for spec in fetch_specs:
                parts = spec.split()
                # `fullmatch`, matching the validation in `filter_existing_objects`
                # and in `cmd_list`.  `str.split()` already makes a trailing
                # newline unreachable here, but a regex that means "the whole
                # string" should be asked for the whole string (A12.2).
                if parts and HEX_SHA_RE.fullmatch(parts[0]):
                    requested_shas.append(parts[0])
                else:
                    requested_shas = []
                    break

            if requested_shas and len(requested_shas) == len(fetch_specs):
                if not objects_may_be_incomplete() and tips_are_locally_complete(requested_shas):
                    try:
                        existing = set(filter_existing_objects(requested_shas))
                        if len(existing) == len(set(requested_shas)):
                            sys.stdout.write("\n")
                            sys.stdout.flush()
                            return
                    except Exception:
                        pass

            git_dir = get_git_dir()
            local_pack_dir = git_dir / "objects" / "pack"
            local_packs = {p.name for p in local_pack_dir.glob("pack-*.pack")} if local_pack_dir.is_dir() else set()
            # What this clone has already fetched from this destination.  The
            # local-name check below is not enough on its own: a local `git gc`
            # repacks and renames, so the names stop matching while the objects
            # are still there, and every remote pack was downloaded again (A9).
            installed = load_installed_packs(git_dir, self.repo_id, self.repo_path)

            remote_pack_dir = self._full_path("objects/pack")
            remote_entries = self.client.list_dir(self.repo_id, remote_pack_dir)
            entries_by_name = {e["name"]: e for e in remote_entries if isinstance(e, dict) and "name" in e}
            pack_files = [name for name in entries_by_name if name.endswith(".pack")]
            _warn_if_checkout_may_stall(
                max((int(entries_by_name[n].get("size") or 0) for n in pack_files), default=0)
            )

            def refresh_remote_listing() -> None:
                """Re-read the remote pack directory and the local pack names.

                Both snapshots go stale in exactly the same window: a concurrent
                gc merges packs and installs the result while this fetch runs,
                so the fresh listing drops the dead names and names whatever
                replaced them, and the fresh glob sees what the first download
                attempts already installed.
                """
                nonlocal entries_by_name, pack_files, local_packs
                remote_entries = self.client.list_dir(self.repo_id, remote_pack_dir)
                entries_by_name = {e["name"]: e for e in remote_entries if isinstance(e, dict) and "name" in e}
                pack_files = [name for name in entries_by_name if name.endswith(".pack")]
                local_packs = {p.name for p in local_pack_dir.glob("pack-*.pack")} if local_pack_dir.is_dir() else set()

            def download_missing(already_fetched: dict[str, int]) -> dict[str, int | None]:
                """Install every remote pack this clone does not already hold.

                ``already_fetched`` is the hint from earlier runs.  It is a
                parameter rather than a closed-over name so the retry below can
                pass an empty one.
                """
                fetched: dict[str, int | None] = {}
                for pack_name in pack_files:
                    if not is_valid_pack_name(pack_name):
                        sys.stderr.write(f"Warning: ignoring invalid remote packfile name: {pack_name}\n")
                        continue
                    size = entries_by_name[pack_name].get("size")
                    # Both are recorded, not just the downloads: a pack found
                    # under its own local name is proof this clone has it, and
                    # recording that is what lets the state file heal itself
                    # after the first fetch that follows a repack.
                    fetched[pack_name] = size
                    if pack_name in local_packs:
                        continue  # already downloaded, still under its own name
                    if pack_name in already_fetched:
                        continue  # already downloaded; a local repack renamed it

                    idx_name = pack_name.removesuffix(".pack") + ".idx"
                    expected_idx_size = entries_by_name.get(idx_name, {}).get("size")
                    fetch_and_install_pack(
                        self.client,
                        self.repo_id,
                        remote_pack_dir,
                        pack_name,
                        git_dir,
                        expected_size=size,
                        expected_idx_size=expected_idx_size,
                        installer=install_packfile,
                    )
                return fetched

            # A pack that was in the listing but is gone at download time was
            # merged and removed by a concurrent gc between our listing and the
            # GET. One re-list-and-retry serves it: the fresh listing drops the
            # dead name and names whatever replaced it. A second failure -- and
            # requested tips still missing after the retry -- propagates,
            # because a fetch that cannot serve its refs must fail loudly
            # rather than quietly return half a repository.
            relists_left = 1
            vanished_once = False

            def download_retrying(already_fetched: dict[str, int]) -> dict[str, int | None]:
                nonlocal relists_left, vanished_once
                try:
                    return download_missing(already_fetched)
                except ListedPackVanishedError as ex:
                    if relists_left <= 0:
                        raise
                    relists_left -= 1
                    vanished_once = True
                    sys.stderr.write(
                        f"Note: {ex} Re-listing the remote pack directory "
                        "and retrying the download.\n"
                    )
                    sys.stderr.flush()
                    refresh_remote_listing()
                    try:
                        return download_missing(already_fetched)
                    except ListedPackVanishedError as ex2:
                        raise SeafileAPIError(
                            f"{ex2} It was still missing after the remote pack directory "
                            "was re-listed and the download retried once; run "
                            "'git-remote-seafile test <url>' to diagnose."
                        ) from ex2

            fetched = download_retrying(installed)

            # The recorded list is a *hint*, and a hint must never outrank
            # evidence.  It says "this clone fetched that pack", which implies
            # the objects are still here only if something still reaches them:
            # the helper installs every remote pack, whatever git asked for, so
            # a single-branch clone holds objects no local ref reaches, and a
            # later `git gc --prune` drops them legitimately.  The hint would
            # then suppress exactly the download that is needed, and git would
            # die with "did not send all necessary objects" and nothing in the
            # output to explain it.  So ask the object store directly, and when
            # the tips git asked for are not all present, discard the hint and
            # go round once more.
            if requested_shas and installed and not self._objects_present(requested_shas):
                sys.stderr.write(
                    "Warning: packfiles recorded as already fetched do not provide "
                    "every requested object -- a local repack or prune drops objects "
                    "no ref reaches. Downloading them again.\n"
                )
                sys.stderr.flush()
                fetched.update(download_retrying({}))

            # The retry healed the listing, not the remote: if the requested
            # tips are in no pack we could install, the fetch cannot serve
            # them.  Saying so here beats git dying later with "did not send
            # all necessary objects" and nothing in the output to explain it.
            if vanished_once and requested_shas and not self._objects_present(requested_shas):
                raise SeafileAPIError(
                    "the requested objects are in no remote packfile even after the pack "
                    "directory was re-listed -- the remote may have lost packs; run "
                    "'git-remote-seafile test <url>' to diagnose"
                )

            record_installed_packs(git_dir, self.repo_id, self.repo_path, fetched)

            sys.stdout.write("\n")
            sys.stdout.flush()
        except Exception as ex:
            # Deliberately no protocol terminator and no normal return: writing
            # "\n" here made git treat the fetch as complete, so a clone of a
            # repository whose packs could not be downloaded "succeeded" as an
            # empty repository with exit code 0.  Re-raise instead.
            sys.stderr.write(f"Fetch failed: {ex}\n")
            sys.stderr.flush()
            raise

    def run(self) -> None:
        """Main protocol loop reading stdin from Git."""
        while True:
            line = sys.stdin.readline()
            if not line:
                break
            line = line.strip()
            if not line:
                continue

            # First token, not a prefix: "listing" or "pushed" is not "list" or
            # "push", and a hand-driven session should hear about it.
            command = line.split(None, 1)[0]

            if command == "capabilities":
                self.cmd_capabilities()
            elif command == "option":
                parts = line.split(None, 2)
                opt = parts[1] if len(parts) > 1 else ""
                val = parts[2] if len(parts) > 2 else ""
                if opt == "object-format" and val in ("", "true", "sha1", "sha256"):
                    # No value: git 2.34 to 2.36 send the bare option and exit
                    # 128 without a word on any reply but "ok" (issue 7).
                    # gitremote-helpers(7) documents {'true'|algorithm}: "true"
                    # asks the helper to report the format -- cmd_list does,
                    # from the refs themselves.  An explicit algorithm pins the
                    # helper to it, which this helper cannot enforce; accepting
                    # and then advertising the format the refs actually use is
                    # what lets git's own check catch a real mismatch, instead
                    # of failing operations that would have worked.
                    sys.stdout.write("ok\n")
                elif opt == "dry-run":
                    # `git push --dry-run` makes git send this, and git *dies*
                    # on "unsupported" -- "helper seafile does not support
                    # dry-run", exit 128 -- before it writes a single push
                    # command.  So accepting the option is what makes the flag
                    # usable at all; cmd_push() then reports without writing.
                    self.dry_run = val == "true"
                    sys.stdout.write("ok\n")
                elif opt == "cas" and self._accept_cas(val):
                    sys.stdout.write("ok\n")
                elif opt == "force-if-includes" and val == "true":
                    # Git makes this check itself, from the local reflog, before
                    # it sends any push line; it only needs to hear that the
                    # helper does not object, and dies otherwise.
                    sys.stdout.write("ok\n")
                elif opt in ("progress", "verbosity"):
                    sys.stdout.write("ok\n")
                else:
                    if opt in _IGNORED_REQUESTS and val != "false":
                        self._say_ignored(opt)
                    sys.stdout.write("unsupported\n")
                sys.stdout.flush()
            elif command == "list":
                for_push = "for-push" in line
                self.cmd_list(for_push=for_push)
            elif command == "push":
                push_specs = [line.removeprefix("push ").strip()]
                # Collect all remaining push lines until empty line
                while True:
                    next_line = sys.stdin.readline()
                    if not next_line or not next_line.strip():
                        break
                    if next_line.startswith("push "):
                        push_specs.append(next_line.removeprefix("push ").strip())
                self.cmd_push(push_specs)
            elif command == "fetch":
                fetch_specs = [line.removeprefix("fetch ").strip()]
                while True:
                    next_line = sys.stdin.readline()
                    if not next_line or not next_line.strip():
                        break
                    if next_line.startswith("fetch "):
                        fetch_specs.append(next_line.removeprefix("fetch ").strip())
                self.cmd_fetch(fetch_specs)
            else:
                # Git sends no unknown commands today, but an empty line would be read as a
                # successful no-op; fail loudly instead.  The failure must be
                # on stderr and must stop the loop: "error unsupported" on stdout is not
                # a line git's helper reader recognizes, so writing it and continuing
                # leaves the protocol in an undefined state.  The
                # comment about empty lines was stale besides -- run() consumes empty
                # lines at the top of the loop and never reaches this branch with one.
                sys.stderr.write(f"git-remote-seafile: unsupported helper command '{line}'\n")
                sys.stderr.flush()
                raise GitError(f"unsupported helper command '{line}'")
