"""helper.py - Git remote helper protocol implementation for Seafile."""

from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

from . import fence2, push2, remote2, still
from .config import RemoteConfig
from . import repolog
from .client import (
    PUSH_ASSEMBLY_WAIT_SECONDS,
    SeafileClient,
    SeafileAPIError,
    SeafilePermanentError,
    MAX_TEXT_FILE_BYTES,
)
from .listing import Absent, folder_is_there_in_parent, probe_file, probe_folder, Unknown
from .packs import (
    check_remote_has_packs,
    fetch_and_install_pack,
    is_valid_pack_name,
    ListedPackVanishedError,
    load_installed_packs,
    packs_held,
    record_installed_packs,
)
from .refs import (
    REF_NAMESPACES,
    is_conflict_copy,
    is_unsafe_destination_component,
    EmptyRefsFolder,
    iter_refs,
    is_valid_ref_name,
)
from .report import shown
from .safety import check_preflight_safety, SafetyError
from .url import mask_url, parse_seafile_url, shell_quote, with_url
from .git_util import (
    c_unquote,
    get_git_config_bool,
    HEX_SHA_RE,
    filter_existing_objects,
    install_packfile,
    is_shallow_repository,
    lacks_objects_on_purpose,
    objects_may_be_incomplete,
    advertised_record_path,
    read_advertised_refs,
    remote_tracking_refs,
    tracked_remote_names,
    write_advertised_refs,
    write_atomic,
    GitError,
    get_git_dir,
    get_git_config,
    sweep_stale_scratch,
    tips_are_locally_complete,
    tips_lack_history,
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
    return str(text).replace("\r", " ").replace("\n", " ").strip(" \t")


def _command(line: str) -> str:
    """One line git sent, without its end.  No more than that: ``str.strip()`` also takes U+00A0 or U+3000, which may end a branch's name, and a push of ``foo<U+3000>`` moved ``foo`` (W693)."""
    return line.strip(" \t\r\n")


def _rest_of_the_push() -> "list[str]":
    """The other lines of a push, up to the empty line that ends it."""
    specs: "list[str]" = []
    while True:
        line = sys.stdin.readline()
        if not line:          # git ended first, perhaps in the middle of a name: half of ``feature-old`` deleted ``feature`` (W694)
            raise GitError("git stopped before it had sent the whole push: nothing was pushed")
        if not (line := _command(line)):
            return specs
        if line.startswith("push "):
            specs.append(line.removeprefix("push "))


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
    if re.search(r"\s", dst) and is_valid_ref_name(re.sub(r"\s", "-", dst)):          # git takes U+3000 or U+00A0 in a name, this helper takes no kind of space
        return "refusing to push a name with a space in it, of any kind: rename the branch"
    if not is_valid_ref_name(dst):
        return "refusing to push a name git would reject (git-check-ref-format)"
    for component in name.split("/"):
        problem = is_unsafe_destination_component(component)
        if problem is not None:
            return f"refusing to push a name the server stores differently: the component {problem}"
    return None



#: How many times a refused upload halves the pack cap before the push gives up.
MAX_PACK_SPLITS = 6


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
        write_atomic(path, json.dumps(state).encode("utf-8"))
    except Exception:
        pass
    return True


class RemoteHelper:
    """Implements Git remote-helper protocol over Seafile Web API."""
    remote_name: str = ""
    #: ``option atomic true`` (``git push --atomic``): a refused ref stops every ref of the push.  The log writes all refs in one entry.  A class default, so a helper built without ``__init__`` has the answer too.
    atomic: bool = False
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
    _advertised: "dict[str, str] | None" = None
    #: An ``option cas`` value that could not be read.  Git ignores the reply
    #: to that option, so answering ``unsupported`` does not stop the push: a
    #: leased deletion would go ahead unchecked.  Every push is refused instead.
    unreadable_lease: str | None = None
    #: Options already reported as ignored (git sends some twice).  Replaced, never mutated.
    _said_ignored: frozenset[str] = frozenset()
    #: The repository log's head once ``list`` has read it; ``None`` for a repository in format 1 (DESIGN_0.12_REDESIGN.md 3.1).
    #: Class defaults, because several tests build a helper without ``__init__``.
    _log: "repolog.Head | None" = None
    _log_read: bool = False
    #: What ``list`` found where it looked for a repository to read and there is none (``_what_is_there``); empty when there is one.
    nothing_here: str = ""

    def __init__(self, remote_name: str, url: str, client: SeafileClient | None = None):
        self.remote_name = remote_name
        self.raw_url = url
        parsed_url = parse_seafile_url(url)
        self.server_url = parsed_url.server_url
        self.library_name = parsed_url.library_name
        self.repo_path = parsed_url.repo_path
        self.path_defaulted = parsed_url.path_defaulted
        self.client = client if client is not None else SeafileClient(server_url=self.server_url)
        self.client.assembly_wait_cap = PUSH_ASSEMBLY_WAIT_SECONDS
        if client is None:
            self.client.layout_root = self.repo_path
        self.dry_run = False
        self.atomic = False
        #: ``option push-option seafile-payload-index=...`` values of this push (see ``payload2.PUSH_OPTION``).
        self.push_options: list[str] = []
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

    def _warn_if_made_anew(self) -> None:
        """A push to a path that holds nothing while this clone tracks its branches."""
        # A push to that same empty path still goes ahead -- it is how a deleted
        # repository is made again -- but if the folder was only *moved*, it creates a
        # one-branch repository at the old path, after which the guard above never
        # fires and other clones' `fetch --prune` drop the branches not pushed again
        # (review 06cc623, opus A1).  So it is said, once, before anything is written.
        tracked = remote_tracking_refs(self.remote_name)
        try:
            empty = tracked and not self._repository_has_objects()
        except Exception as exc:          # not knowing is not "it has packfiles": the warning was dropped, and the push made a moved repository anew (W390)
            sys.stderr.write(f"Warning: whether {self.library_name}:{self.repo_path} holds packfiles could not be checked ({exc}).\n")
            empty = bool(tracked)
        if empty:
            sys.stderr.write(
                f"Warning: {self.library_name}:{self.repo_path} holds nothing, but this "
                f"clone tracks branches from remote '{self.remote_name}' (for example "
                f"{tracked[0]}): this push creates the repository anew. If it was moved "
                f"on the server, stop and point the remote at it instead: git remote "
                f"set-url {self.remote_name} <url>.\n"
            )
            sys.stderr.flush()

    def _repository_has_objects(self) -> bool:
        """True if the remote already holds at least one packfile: in either layout (the old one's folder, or the log's)."""
        return (check_remote_has_packs(self.client, self.repo_id, self._full_path("objects/pack"))
                or check_remote_has_packs(self.client, self.repo_id, self._full_path(remote2.PACK_FOLDER)))

    def _stopped_first_push(self) -> bool:
        """Whether the packfiles here are what a first push leaves that was stopped before its log entry.  Asked only without a log: ``read_log`` has refused then whatever a later push wrote, so
        packs in the log's own folder are of a first push, and those in the old folder are of a repository in the old format whose refs did not come."""
        return not check_remote_has_packs(self.client, self.repo_id, self._full_path("objects/pack"))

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
        except Exception as exc:          # noqa: BLE001 - said, because a ``fetch --prune`` acts on what is not listed (W390)
            sys.stderr.write(f"Warning: could not check whether refs this clone tracks are hidden from this account ({exc}): do not fetch with --prune now.\n")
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
            try:
                found = list(iter_refs(
                    self.client, self.repo_id, self.repo_path, namespace,
                    strict=strict, strict_listing=True, unreadable=self._unreadable_refs,
                ))
            except EmptyRefsFolder as empty:
                # A first push makes refs/heads a moment before the marker is in it, and may be stopped there (W544).  Without a packfile of the old format there is no ref to miss.
                if empty.path != self._full_path("refs/heads") or not self._stopped_first_push():
                    raise
                continue
            for ref_name, sha in found:
                if not is_valid_ref_name(ref_name):
                    if fence2.is_marker(ref_name):
                        continue          # the marker that keeps older versions out of a repository in format 2: no ref, and nothing to warn about
                    if is_conflict_copy(ref_name):
                        sys.stderr.write(
                            f"Warning: '{ref_name}' is a Seafile conflict copy; ignoring it "
                            f"(RUNBOOK.md section 4).\n"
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

    def _what_is_there(self) -> str:
        """What an address without a repository holds, for the person who reads from it.

        A brand-new repository and a mistyped address are the same to the helper: refusing would stop the first,
        and saying nothing let a clone of the second end as a success (walk-through of 2026-12-25, finding 7).
        So what is there is said, and both readings of it."""
        where = f"'{self.repo_path}' in library '{self.library_name}'"
        if self.path_defaulted:
            where += f" (the default: {mask_url(self.raw_url)} names no folder)"
        ans = probe_folder(self.client, self.repo_id, self.repo_path)
        if isinstance(ans, Unknown):
            raise ans.error or SeafileAPIError(ans.reason)
        if isinstance(ans, Absent):
            found = f"there is no folder {where}"
        elif ans.value:
            names = sorted(str(e.get("name")) for e in ans.value)
            found = f"there is no git repository in the folder {where}, which holds {shown(', '.join(names[:3]))}" + (f" and {len(names) - 3} more" if len(names) > 3 else "")
        else:
            found = f"the folder {where} is empty"
        return (f"{found}. Either nothing has been pushed to this address yet (the first push makes the repository), or the address is mistyped, or the repository's folder was deleted, "
                "renamed or moved in the web interface (then restore it from the library's trash before anyone pushes here)")

    def cmd_list(self, for_push: bool = False) -> None:
        """List references on the remote Seafile repository."""
        self._refs_cache.clear()
        self.nothing_here = ""
        self._log, self._log_read = remote2.read_log(self), True
        if self._log is not None:          # format 2: everything is in the log's head
            remote2.list_refs(self, self._log, for_push)
            return
        try:
            self._list_old_layout(for_push)
        except SeafileAPIError as refused:          # before a line is written
            # Another machine may have made the repository, or finished its upgrade, since the log was looked for: it is looked for again before anything is called missing.
            try:
                self._log = remote2.read_log(self)
            except (SeafileAPIError, OSError):
                raise refused from None
            if self._log is None:
                raise
            remote2.list_refs(self, self._log, for_push)

    def _list_old_layout(self, for_push: bool) -> None:
        """``list`` for a repository with no log: format 1, or nothing yet."""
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
        # A file read under a folder that does not exist is a 403 or a 500 page on Seafile Professional (issue 6), and a path another
        # first pusher is making right now looks like that: the folder is asked for first, and only its absence ("not found") is "no HEAD".
        if self.client.dir_exists(self.repo_id, self._full_path("")) or folder_is_there_in_parent(self.client, self.repo_id, self._full_path("")):
            head_ans = probe_file(self.client, self.repo_id, self._full_path("HEAD"), max_bytes=MAX_TEXT_FILE_BYTES)          # no bytes at all is "no HEAD", as it was
            if isinstance(head_ans, Unknown):
                raise head_ans.error or SeafileAPIError(head_ans.reason)
            raw_head = None if isinstance(head_ans, Absent) else head_ans.value
        else:
            raw_head = None
        head_content = raw_head.decode("utf-8", errors="replace").strip(" \t\r\n") if raw_head else None
        self._advertised = dict(self._refs_cache)
        # An upgrade that moved ``refs`` away between two of the listings left the later ones empty: ``fetch --prune`` deleted every tag of a mirror (W725).  With a log now, or an upgrade
        # under way (an error of its own), what was listed is nothing to advertise.
        if remote2.read_log(self) is not None:
            raise SeafileAPIError("the repository was upgraded while its branches were listed")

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

        # The same guard for the namespace that matters most: tags that survive do not make an
        # advertisement without a single branch a complete one.  ``refs/heads`` renamed or removed
        # in the web UI left the tags, so neither check above fired, and `git fetch --prune` (a
        # --mirror clone: the branches themselves) deleted every branch and exited 0
        # (review 134c8af, fable-A1).  Raised before a line is written.
        if discovered_refs and not for_push and not any(n.startswith("refs/heads/") for n, _ in discovered_refs):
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
            if not self._stopped_first_push():          # SEAFILE_MAY_BE_THE_FIRST_PUSH=1 is set by the snapshot tool, which asks before it pushes: as git's own question before a push
                raise SeafileAPIError(
                    f"{self.library_name}:{self.repo_path} contains packfiles but no refs could be "
                    "listed. Refusing to report an empty repository -- this is usually a transient "
                    "server error (retry), or its refs/ folder was deleted or moved in the web interface (restore it from the library's trash)."
                )
            if os.environ.get("SEAFILE_MAY_BE_THE_FIRST_PUSH") != "1":
                raise SeafileAPIError(
                    f"{self.library_name}:{self.repo_path} holds packfiles and no log, so there is nothing to read yet: a first push or snapshot is still running on another machine, or was stopped before it was finished. "
                    "If none is running, run that push or snapshot again: it goes through. If this repository has been in use, its log/ folder was deleted or moved in the web interface: restore it from the "
                    "library's trash first, and push nothing before that."
                )

        if not listed_any and for_push and self._repository_has_objects() and self._stopped_first_push():
            sys.stderr.write(f"Warning: {self.library_name}:{self.repo_path} holds packfiles and no log: a first push was stopped here, or is still running on another machine, and this one makes the repository. If the repository has "
                             "been in use, stop: its log/ folder was deleted or moved in the web interface, so restore it from the library's trash first.\n")
            sys.stderr.flush()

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
            self.nothing_here = self._what_is_there()
        if listed_any and not for_push:
            self._warn_if_tracked_refs_may_be_hidden({name for name, _ in discovered_refs})
            write_advertised_refs(self.remote_name, self.raw_url, [name for name, _ in discovered_refs])

        if not listed_any and for_push and not head_content:
            self._warn_if_made_anew()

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
            target_ref = head_content.split(":", 1)[1].strip(" \t")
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
            sys.stderr.write(f"\nNotice: [git-remote-seafile NOTICE]\n{w}\n\n")
        sys.stderr.flush()

    @staticmethod
    def _report_safety_block(safe_err: SafetyError) -> None:
        """Print the guardrail banner for a condition that must block."""
        sys.stderr.write("\n====================================================================\n")
        sys.stderr.write("Error: [git-remote-seafile PRE-FLIGHT SAFETY BLOCK]\n")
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
        return clean.rpartition(":")[2] if ":" in clean else clean          # git splits at the last colon: a ref name has none, a source (``:/text``, ``@{<date 10:00>}``) may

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
        src, _colon, dst = clean_spec.rpartition(":")          # as git does (see ``_spec_destination``): the source may hold colons
        problem = _destination_error(dst)
        if problem:
            _proto_error(dst, problem)
            return None
        return force, src, dst

    def _say_ignored(self, opt: str) -> None:
        """Note once that a requested option has no effect here."""
        if opt in self._said_ignored:
            return
        self._said_ignored = self._said_ignored | {opt}
        text = _IGNORED_REQUESTS[opt]
        if opt == "filter" and ":" not in self.remote_name:          # an address for a name: no such setting, and a password may be in it (W774)
            text += (
                ". A clone made with --filter asks again on every fetch; "
                f"'git config --unset remote.{self.remote_name}.partialclonefilter' stops that"
            )
        sys.stderr.write(f"Note: seafile:// remotes do not support this; {text}.\n")
        sys.stderr.flush()

    def _ref_error(self, dst: str, message: object) -> None:
        """``_proto_error`` with this remote's address in the commands it advises."""
        text = str(message)
        _proto_error(dst, with_url(text, self.raw_url) if text else message)

    def _accept_cas(self, value: str) -> bool:
        """Record one ``option cas <ref>:<sha>``; False if it is not that shape.

        Git C-quotes the whole value when the ref name has non-ASCII characters
        (``"refs/heads/caf\\303\\251:<sha>"``, with ``core.quotePath`` on, its
        default).  A value that cannot be read is answered ``unsupported`` and
        remembered, so the push that follows is refused.
        """
        text = value.strip(" \t")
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
        if self._push_in_format_2():
            push2.dry_run(self, push_specs, self._ref_error)
        else:
            for spec in push_specs:
                self._ref_error(self._spec_destination(spec), push2.OLD_FORMAT)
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

    def _gc_advice(self) -> None:
        """Say, once a day, when merging the small packs is worth running.  A push deletes nothing itself."""
        state = self._log.state if self._log is not None else None
        if state is None:
            return
        if get_git_config("seafile.autogc") and get_git_config_bool("seafile.autogc", False):
            sys.stderr.write(
                "\nNotice: seafile.autogc was removed in 0.12: a push deletes nothing on the server. "
                f"Run 'git-remote-seafile gc {shell_quote(mask_url(self.raw_url))}' to merge the small packs.\n\n"
            )
            sys.stderr.flush()
        config = RemoteConfig.load(self.remote_name)
        small = [p.size for p in state.packs if p.size < config.freeze_bytes]
        if len(small) < config.gc_threshold or not _notice_due(mask_url(self.raw_url)):          # the key is written to a file in the home folder (W359)
            return
        sys.stderr.write(
            f"\nNotice: Remote repository has {len(small)} small packfiles (threshold: "
            f"{config.gc_threshold}), totaling {sum(small) / (1024**3):.1f} GiB.\n"
            f"Tip: Run 'git-remote-seafile gc {shell_quote(mask_url(self.raw_url))}' to merge them.\n\n"
        )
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
                f"{with_url('git-remote-seafile doctor <url> --set-history 30', self.raw_url)}\n"
            )
            sys.stderr.flush()

    def cmd_push(self, push_specs: list[str]) -> None:
        """Process push instructions."""
        sweep_stale_scratch()
        # Pre-flight safety checks (Trap 1, Trap 2, root pollution, typos)
        try:
            self._preflight_safety(push_mode=True)
        except SafetyError as safe_err:
            first_line = str(safe_err).split("\n", 1)[0]
            for spec in push_specs:
                self._ref_error(self._spec_destination(spec), f"safety check failed: {first_line}")
            sys.stdout.write("\n")
            sys.stdout.flush()
            return

        if self.unreadable_lease is not None:
            for spec in push_specs:
                self._ref_error(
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
        kept = [spec for spec in push_specs if self._split_spec(spec) is not None]
        if self.atomic and len(kept) != len(push_specs):          # one ref refused here (its name, not the log) stops every ref of an atomic push (round 12, P1-4: the rule was kept in one place of three)
            for spec in kept:
                self._ref_error(self._spec_destination(spec), "atomic push failed: another ref of this push was refused; no ref was updated")
            sys.stdout.write("\n")
            sys.stdout.flush()
            return
        push_specs = kept

        # A shallow repository cannot be pushed from: `pack-objects` stops at
        # the shallow boundary without complaint, so the ref would name commits
        # the remote does not hold and every clone of it would fail to traverse
        # parents -- a plain bare remote rejects the same push outright
        # ("shallow update not allowed"; REVIEW.sonnet-5.5 A3, reproduced).  The
        # fetch side already withholds its skip for the same repository shape.
        # A dry run is answered above: it builds no pack, so the shallow
        # boundary is not a question it needs answered.
        try:
            why = ("refusing to push from a shallow repository (git reports "
                   "--is-shallow-repository true): the pack would stop at the "
                   "shallow boundary and the ref would name commits the remote does "
                   "not hold. Run 'git fetch --unshallow' and push again (a seafile:// remote cannot send the rest: get it from where this clone was made, or work in a new, whole clone)" if is_shallow_repository() else "")
        except GitError as exc:
            why = f"{exc}; a push from a shallow clone would leave the remote unreadable, so nothing was pushed. Push again"
        if why:
            for spec in push_specs:
                self._ref_error(self._spec_destination(spec), why)
            sys.stdout.write("\n")
            sys.stdout.flush()
            return

        reported: set[str] = set()
        try:
            self._warn_without_history()
            if self._push_in_format_2():
                push2.push(self, push_specs, reported, self._ref_error)
                try:
                    self._gc_advice()
                except (OSError, ValueError, RuntimeError) as err:          # the push is made: nothing after it may say that it failed (W734)
                    sys.stderr.write(f"Warning: whether the small packfiles should be merged could not be told: {with_url(str(err), self.raw_url)}\n")
            else:
                push2.refuse_old_format(self, push_specs, reported, self._ref_error)
                sys.stderr.write(f"\nError: push refused: {with_url(push2.OLD_FORMAT, self.raw_url)}.\n")
        except Exception as err:
            for spec in push_specs:
                dst = self._spec_destination(spec)
                if dst not in reported:
                    self._ref_error(dst, err)
            sys.stderr.write(f"\nError: push failed: {with_url(str(err), self.raw_url)}\n")
            sys.stderr.flush()

        sys.stdout.write("\n")
        sys.stdout.flush()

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

    def _served(self, shas: list[str]) -> bool:
        """Whether *shas* are here with everything they reach; a partial clone of another server has done without what that server promised.
        A history too long to walk in the time a git command gets counts as whole: "cannot tell" must not download every pack again."""
        return self._objects_present(shas) and not tips_lack_history(shas, promised=lacks_objects_on_purpose())

    def _remote_packs(self) -> "tuple[str, dict[str, dict[str, Any]], dict[str, str]]":
        """``(folder, {name: listing entry}, {name: recorded sha256})`` of the packs to fetch: the log's list in format 2, the folder's listing otherwise."""
        if self._log is None and not self._log_read:
            self._log, self._log_read = remote2.read_log(self), True
        if self._log is not None:
            return remote2.listed_packs(self, self._log)
        folder = self._full_path("objects/pack")
        entries = self.client.list_dir(self.repo_id, folder)
        return folder, {e["name"]: e for e in entries if isinstance(e, dict) and "name" in e}, {}

    def _push_in_format_2(self) -> bool:
        """Whether this push goes to the repository's log: it has one, or it holds nothing (and is made in format 2).  ``False``: format 1, which is not written."""
        if not self._log_read:
            self._log, self._log_read = remote2.read_log(self), True
        if self._log is not None:
            return True
        # Only the old layout's folder counts: orphans a failed first push left in the log's pack folder are not a repository, and must not make the next push "an old one".
        if not self._advertised and not check_remote_has_packs(self.client, self.repo_id, self._full_path("objects/pack")):
            return True
        self._log = remote2.read_log(self)          # looked for again before it is called old: another machine may have finished its upgrade since git listed it
        return self._log is not None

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

            git_dir = get_git_dir(common=True)
            local_pack_dir = git_dir / "objects" / "pack"
            local_packs = packs_held(local_pack_dir)
            # What this clone has already fetched from this destination.  The
            # local-name check below is not enough on its own: a local `git gc`
            # repacks and renames, so the names stop matching while the objects
            # are still there, and every remote pack was downloaded again (A9).
            installed = load_installed_packs(git_dir, self.repo_id, self.repo_path)

            remote_pack_dir, entries_by_name, pack_hashes = self._remote_packs()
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
                nonlocal entries_by_name, pack_files, local_packs, pack_hashes
                if self._log is not None:          # a merge since our look replaced packs: read the log again
                    self._log = remote2.read_log(self)
                _folder, entries_by_name, pack_hashes = self._remote_packs()
                pack_files = [name for name in entries_by_name if name.endswith(".pack")]
                local_packs = packs_held(local_pack_dir)

            skipped_by_record: set[str] = set()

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
                        skipped_by_record.add(pack_name)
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
                        expected_sha256=pack_hashes.get(pack_name),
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
                        f"Note: {with_url(str(ex), self.raw_url)} Re-listing the remote pack directory "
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
                            "'git-remote-seafile doctor <url>' to diagnose."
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
            # the tips git asked for are not there *with their history*, discard
            # the hint and go round once more.  The tips alone are no answer: the
            # newest pack was just downloaded and holds them, while what they are
            # built on is in a pack the record skipped (W571).
            if requested_shas and skipped_by_record and not self._served(requested_shas):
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
                    "'git-remote-seafile doctor <url>' to diagnose"
                )

            record_installed_packs(git_dir, self.repo_id, self.repo_path, fetched)

            sys.stdout.write("\n")
            sys.stdout.flush()
        except Exception as ex:
            # Deliberately no protocol terminator and no normal return: writing
            # "\n" here made git treat the fetch as complete, so a clone of a
            # repository whose packs could not be downloaded "succeeded" as an
            # empty repository with exit code 0.  Re-raise instead.
            sys.stderr.write(f"Error: fetch failed: {with_url(str(ex), self.raw_url)}\n")
            sys.stderr.flush()
            raise

    def run(self) -> None:
        """Main protocol loop reading stdin from Git."""
        while True:
            line = sys.stdin.readline()
            if not line:
                break
            line = _command(line)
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
                elif opt == "push-option" and val.startswith("seafile-payload-index="):
                    # `git push -o seafile-payload-index=<index>:<sha256>`: what a snapshot run hands to its own push.  Any other push option is unsupported (git then
                    # stops: it is never silently ignored).
                    self.push_options.append(val)
                    sys.stdout.write("ok\n")
                elif opt == "pushcert" and val == "if-asked":
                    # ``push.gpgSign=if-asked``: sign if the server asks.  This one never asks, so there is nothing to sign (git died with "does not support --signed=if-asked").
                    sys.stdout.write("ok\n")
                elif opt == "atomic" and val in ("true", "false"):
                    self.atomic = val == "true"
                    sys.stdout.write("ok\n")
                elif opt == "cas" and self._accept_cas(val):
                    sys.stdout.write("ok\n")
                elif opt == "force-if-includes" and val == "true":
                    # Git makes this check itself, from the local reflog, before
                    # it sends any push line; it only needs to hear that the
                    # helper does not object, and dies otherwise.
                    sys.stdout.write("ok\n")
                elif opt in ("progress", "verbosity"):
                    if opt == "progress":          # git says false for ``-q`` and where its own output is no terminal
                        still.hush(val != "true")
                    sys.stdout.write("ok\n")
                else:
                    if opt in _IGNORED_REQUESTS and val != "false":
                        self._say_ignored(opt)
                    sys.stdout.write("unsupported\n")
                sys.stdout.flush()
            elif command == "list":
                for_push = "for-push" in line
                self.cmd_list(for_push=for_push)
                if self.nothing_here:
                    sys.stderr.write(f"Note: {self.nothing_here}.\n")
                    sys.stderr.flush()
            elif command == "push":
                self.cmd_push([line.removeprefix("push "), *_rest_of_the_push()])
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
                sys.stderr.write(f"Error: git-remote-seafile: unsupported helper command '{line}'\n")
                sys.stderr.flush()
                raise GitError(f"unsupported helper command '{line}'")
