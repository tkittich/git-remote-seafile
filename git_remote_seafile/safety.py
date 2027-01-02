"""safety.py - Pre-flight safety checks preventing repository corruption and sync loops."""

from __future__ import annotations

from typing import TYPE_CHECKING

import fnmatch
import os
import sys
from pathlib import Path

from .client_base import AmbiguousLibraryError, LibraryNotFoundError, status_of
from .git_util import get_trusted_git_config_bool, may_be_there, run_git
from .url import shell_quote
from .seafile_paths import get_candidate_db_paths
from .sqlite_read import open_live_sqlite_ro, read_repo_properties

if TYPE_CHECKING:
    from .client import SeafileClient


class SafetyError(Exception):
    """Raised when an operation would lead to repository corruption or desktop sync chaos."""
    pass


def removed_skip_switch_note() -> str | None:
    """A note for a machine that still has the switch 0.12 took away, which turned every check off; else ``None``."""
    env_val = os.environ.get("SEAFILE_SKIP_SAFETY_CHECKS", "").strip().lower()
    if env_val not in ("1", "true", "yes", "on") and not get_trusted_git_config_bool("seafile.skipsafetychecks", False):
        return None
    return ("Warning: SEAFILE_SKIP_SAFETY_CHECKS / seafile.skipsafetychecks was removed in 0.12 and does nothing; "
            "the safety checks run. Unset it to stop this warning.")


def get_local_work_tree() -> Path | None:
    """Return the absolute path of the current Git working tree, if any."""
    out, err, code = run_git(["rev-parse", "--show-toplevel"])
    if code == 0:
        raw = out.decode("utf-8", errors="replace").strip()
        if raw:
            p = Path(raw)
            return p.resolve()
    return None


def _fold_part(part: str) -> str:
    """One path component, folded the way the *platform's filesystem* compares.

    ``os.path.normcase`` folds case on Windows and is the identity on POSIX, so
    on its own it leaves the macOS default (case-insensitive APFS/HFS+) treated
    as case-sensitive: ``~/seafile/Docs`` and ``~/Seafile/docs`` are one
    directory there and two strings here.  Darwin is folded explicitly.  Linux
    stays case-sensitive -- two directories can genuinely differ only by case
    there -- which is the one place folding would claim a collision that is not.
    """
    part = os.path.normcase(part)
    if sys.platform == "darwin":
        part = part.casefold()
    return part


def safe_relative_to(target: Path, base: Path) -> Path | None:
    """*target* relative to *base*, or ``None`` when target is not inside base.

    The two ways of being wrong are not symmetric for a guard.  Refusing a path
    that is not really inside a synced library costs the user a message and an
    override; allowing one that is lets the sync client churn ``.git/`` -- the
    failure the guard exists to prevent.  So where the platform's case rule
    cannot be known from the path alone (macOS), this folds case and errs
    toward refusing.

    ``Path.relative_to`` is already case-insensitive on Windows
    (``PureWindowsPath`` casefolds its parts); the component comparison below
    handles the platforms where it is not.  The returned path keeps the
    target's own spelling, because that is what the user sees in their file
    manager.
    """
    resolved_target, resolved_base = target.resolve(), base.resolve()
    try:
        return resolved_target.relative_to(resolved_base)
    except ValueError:
        pass
    target_parts, base_parts = resolved_target.parts, resolved_base.parts
    if len(target_parts) < len(base_parts):
        return None
    # ``strict=False`` is the point, not a default: the comparison is a prefix
    # test, so it must stop at the shorter (base) sequence.
    for target_part, base_part in zip(target_parts, base_parts, strict=False):
        if _fold_part(target_part) != _fold_part(base_part):
            return None
    remainder = target_parts[len(base_parts):]
    return Path(*remainder) if remainder else Path(".")


#: A torn copy of a live database is usually whole a moment later.
_DISCOVERY_ATTEMPTS = 3
_DISCOVERY_RETRY_SECONDS = 0.25
#: Paths already warned about in this process; discovery runs several times a push.
_UNREADABLE_WARNED: set[str] = set()


def discover_local_synced_libraries() -> list[dict]:
    """Find all libraries actively synced by the local Seafile desktop client.
    
    Reads repo.db from local Seafile client configuration.
    Returns list of dicts:
    [{'repo_id', 'name', 'worktree' (Path), 'server_url', 'username',
      'auto_sync' (bool)}]
    """
    candidates = get_candidate_db_paths("repo.db")

    results = []
    seen_ids = set()

    for rdb in candidates:
        if not may_be_there(rdb):          # one that cannot be asked is read below, and named when that fails too (W636)
            # Most candidate locations do not exist on any one machine; there
            # is nothing to retry and nothing to warn about.
            continue
        # A copy taken while the desktop client is writing can be torn, and then
        # reads as "no database" -- exactly when the guard matters.  Try again a
        # few times, and say so if the file is there and still cannot be read:
        # a silent empty result means the synced-folder check did not run.
        props, readable, _ = read_repo_properties(
            rdb,
            attempts=_DISCOVERY_ATTEMPTS,
            retry_delay=_DISCOVERY_RETRY_SECONDS,
            open_fn=open_live_sqlite_ro,
        )
        if not readable:
            if may_be_there(rdb) and str(rdb) not in _UNREADABLE_WARNED:
                _UNREADABLE_WARNED.add(str(rdb))
                sys.stderr.write(
                    f"Warning: could not read the Seafile client's database {rdb} (it may be "
                    "being written); the synced-library check cannot see libraries from it "
                    "this run.\n"
                )
                sys.stderr.flush()
            continue

        for rid, kv in props.items():
            if rid in seen_ids:
                continue
            wt = kv.get("worktree")
            if wt:
                wt_path = Path(wt).resolve()
                if may_be_there(wt_path):
                    seen_ids.add(rid)
                    results.append({
                        "repo_id": rid,
                        "name": wt_path.name,  # Folder basename as local name
                        "worktree": wt_path,
                        "server_url": kv.get("server-url", ""),
                        "username": kv.get("username", ""),
                        # The daemon persists a per-library "auto sync" disable as
                        # RepoProperty('auto-sync', 'false') (seaf-daemon's
                        # repo-mgr.c, key REPO_AUTO_SYNC); an absent or other
                        # value means auto sync is on.  When it is off the client
                        # un-watches the worktree and will not rewrite files under
                        # it in the background -- a fact the snapshot tool's guard
                        # relies on before letting such a path through.
                        "auto_sync": kv.get("auto-sync", "").strip().lower() != "false",
                    })

    return results


def read_seafile_ignore_rules(worktree: Path) -> list[str]:
    """Read patterns from <worktree>/seafile-ignore.txt."""
    ignore_file = worktree / "seafile-ignore.txt"
    if not ignore_file.is_file():
        return []
    try:
        lines = ignore_file.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n").split("\n")
        rules = []
        for line in lines:
            stripped = line.strip()
            if stripped and not stripped.startswith("#"):
                rules.append(stripped)
        return rules
    except Exception as ex:
        # Returning [] here is what makes Trap 2 tell the user to add a rule
        # that may already be in the file, so say why the file was not read.
        sys.stderr.write(
            f"Warning: could not read {ignore_file} ({ex}); treating it as empty. "
            f"Rules it contains will not be honoured for this run.\n"
        )
        sys.stderr.flush()
        return []


def covering_ignore_rule(rel_path: str, rules: list[str]) -> str | None:
    """Return the first ignore rule covering rel_path (e.g. 'code/myproject'), or None.

    Seafile ignore rules are anchored at the library root.
    A rule 'code/' matches 'code', 'code/', and 'code/anything'.
    A rule 'code' matches 'code', 'code/', and 'code/anything'.

    Two deliberate leniencies, and they cut in the permissive direction: both
    make this return a rule more often than the desktop client's own matcher
    would, so a Trap-2 block can be suppressed for a rule the client would
    not honor (e.g. a rule written 'Code/' while the synced folder is 'code/'
    on a case-sensitive POSIX client), and fnmatch wildcards match across
    path separators ('*.tmp' matches 'a/b/tmp'), broader than the client's
    anchored globs.  Matching the client exactly would require porting its
    (platform-dependent, version-dependent) matcher; the guard's job is to
    catch the common mistake.
    """
    clean_path = rel_path.strip("/").lower()
    path_parts = [p for p in clean_path.split("/") if p]

    for r in rules:
        clean_rule = r.strip("/").lower()
        if not clean_rule:
            continue

        # 1. Glob / wildcard match
        if fnmatch.fnmatch(clean_path, clean_rule) or fnmatch.fnmatch(clean_path, f"{clean_rule}/*"):
            return r

        # 2. Directory prefix match
        rule_parts = [p for p in clean_rule.split("/") if p]
        if path_parts[:len(rule_parts)] == rule_parts:
            return r

    return None


def is_path_ignored(rel_path: str, rules: list[str]) -> bool:
    """True if rel_path matches any of the library's ignore rules."""
    return covering_ignore_rule(rel_path, rules) is not None


def check_preflight_safety(
    client: SeafileClient,
    library_name: str,
    repo_path: str,
    local_worktree: Path | None = None,
    push_mode: bool = True,
    synced_libs: list[dict] | None = None,
) -> list[str]:
    """Perform pre-flight sanity and safety checks.
    
    Returns a list of warning strings (if any).
    Raises SafetyError on dangerous conditions.
    """
    if not library_name:
        return []

    note = removed_skip_switch_note()
    warnings: list[str] = [note] if note else []

    # 1. Check Library Root Pollution
    clean_repo_path = repo_path.strip("/")
    if not clean_repo_path:
        raise SafetyError(
            f"Cannot use the library root '/' as a Git remote destination.\n"
            f"You must specify a repository subfolder name (e.g. 'seafile://{library_name}/myproject' "
            f"or 'seafile://{library_name}/seafile-git/myproject')."
        )

    # 2. Confirm the library resolves.  RemoteHelper.__init__ already resolved
    # it, so this is normally a cache hit.  The typo suggestion now lives in
    # SeafileClient.get_repo_id (built from the listing it already fetched), so
    # a miss is simply re-raised as a SafetyError rather than re-fetched here.
    target_repo_id = None
    if client:
        try:
            target_repo_id = client.get_repo_id(library_name)
        except Exception as ex:
            if isinstance(ex, LibraryNotFoundError) or status_of(ex) == 404:
                raise SafetyError(str(ex)) from ex
            if isinstance(ex, AmbiguousLibraryError):
                raise SafetyError(f"Ambiguous library '{library_name}': {ex}") from ex
            # Anything else is a transient failure, not an answer.  Silently
            # degrading to folder-name matching (the old behavior) reads, on a
            # renamed sync folder, exactly like "no collision possible" -- say
            # the check could not run instead.
            sys.stderr.write(
                f"Warning: could not confirm the target library '{library_name}' "
                f"against the server ({ex}); the collision checks fall back to "
                "local folder names and may miss a renamed sync folder.\n"
            )
            sys.stderr.flush()

    # 3. Discover local synced libraries
    if synced_libs is None:
        synced_libs = discover_local_synced_libraries()

    if not synced_libs:
        return warnings  # Client not running or no synced libraries

    if local_worktree is None:
        local_worktree = get_local_work_tree()
    if local_worktree is None:
        # `git clone` runs the helper in the directory the user is standing in,
        # which is the *parent* of the directory being created -- and that
        # parent is not a repository yet, so git cannot name a work tree.
        # Checking it is the whole point: `git clone seafile://Documents/code/x`
        # run from inside the synced Documents/ library is exactly the Trap 1
        # collision the README warns about, and until now clone was unguarded.
        # Git exports GIT_DIR pointing at the *destination* repository it just
        # created (<destination>/.git, absolute), so its parent is the
        # directory being written -- the path that actually needs checking.
        # That closes the clone-from-outside-the-synced-library gap the cwd
        # fallback could never see. GIT_WORK_TREE wins when set.
        git_work_tree = os.environ.get("GIT_WORK_TREE")
        git_dir = os.environ.get("GIT_DIR")
        try:
            if git_work_tree:
                local_worktree = Path(git_work_tree).resolve()
            elif git_dir:
                candidate = Path(git_dir).resolve()
                local_worktree = candidate.parent if candidate.name == ".git" else candidate
            else:
                local_worktree = Path.cwd()
        except OSError:
            local_worktree = None

    # Find if the target library is actively synced locally.
    # Prefer matching by unique repo_id since the local worktree folder name may
    # differ from the server library name.
    target_synced_lib = None
    if target_repo_id:
        for lib in synced_libs:
            if lib.get("repo_id") == target_repo_id:
                target_synced_lib = lib
                break
    else:
        # Only fall back to name matching when target_repo_id is unknown
        for lib in synced_libs:
            if lib.get("name", "").lower() == library_name.lower():
                target_synced_lib = lib
                break

    # 4. Check Trap 1: Working Tree & Remote Path Collision
    if local_worktree and target_synced_lib:
        worktree_path = target_synced_lib["worktree"].resolve()
        rel_local = safe_relative_to(local_worktree, worktree_path)
        if rel_local is not None:
            rel_posix = rel_local.as_posix().lower()
            clean_repo = clean_repo_path.lower()
            is_collision = (
                rel_posix in ("", ".")
                or clean_repo == rel_posix
                or clean_repo.startswith(rel_posix + "/")
                or rel_posix.startswith(clean_repo + "/")
            )
            if is_collision:
                raise SafetyError(
                    f"DANGEROUS PATH COLLISION DETECTED (Trap 1)!\n"
                    f"  Local working tree: {local_worktree}\n"
                    f"  Remote destination: seafile://{library_name}/{clean_repo_path}\n\n"
                    f"Your local Git working tree is inside the synced '{library_name}' library, "
                    f"and your remote URL points to the EXACT SAME path.\n"
                    f"Pushing bare Git packfiles and refs here will overwrite and corrupt your active files!\n\n"
                    f"Recommended Solutions:\n"
                    f"  1. (Recommended) Push to a dedicated, unsynced library (e.g. 'code'):\n"
                    f"     git remote set-url origin {shell_quote(f'seafile://code/{Path(clean_repo_path).name}')}\n"
                    + (f"  2. Push to an ignored subfolder within '{library_name}':\n"
                       f"     git remote set-url origin {shell_quote(f'seafile://{library_name}/seafile-git/{Path(clean_repo_path).name}')}\n"
                       f"     (and add 'seafile-git/' to {worktree_path / 'seafile-ignore.txt'})"
                       if rel_posix not in ("", ".") else "")          # the whole library is the working tree: every place in it is inside
                )

    # 5. Check Trap 2: Download Reflection Loop in Synced Library
    if push_mode and target_synced_lib:
        worktree_path = target_synced_lib["worktree"].resolve()
        ignore_rules = read_seafile_ignore_rules(worktree_path)
        top_folder = clean_repo_path.split("/")[0]

        if not is_path_ignored(clean_repo_path, ignore_rules):
            raise SafetyError(
                f"UNIGNORED REMOTE PATH IN SYNCED LIBRARY (Trap 2 - Download Reflection)!\n"
                f"  Remote destination: seafile://{library_name}/{clean_repo_path}\n"
                f"  Local synced folder: {worktree_path}\n\n"
                f"The target library '{library_name}' is actively synced by Seafile desktop client, "
                f"but '{top_folder}/' is NOT listed in:\n"
                f"  {worktree_path / 'seafile-ignore.txt'}\n\n"
                f"If you push here, the desktop client will detect the uploaded packfiles on the server "
                f"and immediately download them back down to your local drive.\n\n"
                f"Recommended Solutions:\n"
                f"  1. (Recommended) Push to a dedicated, unsynced library (e.g. 'code'):\n"
                f"     git remote set-url origin seafile://code/{clean_repo_path}\n"
                f"  2. Add '{top_folder}/' to {worktree_path / 'seafile-ignore.txt'} at the library root before pushing."
            )

    # 6. Check Active Working Tree in Synced Library Warning
    if local_worktree:
        for lib in synced_libs:
            wt_path = lib["worktree"].resolve()
            rel_local = safe_relative_to(local_worktree, wt_path)
            if rel_local is not None:
                ignore_rules = read_seafile_ignore_rules(wt_path)
                rel_posix = rel_local.as_posix()
                if not is_path_ignored(rel_posix, ignore_rules):
                    top_part = rel_posix.split("/")[0]
                    warnings.append(
                        f"Notice: Your active Git working tree ({local_worktree}) is inside synced library '{lib['name']}'\n"
                        f"and is not listed in {wt_path / 'seafile-ignore.txt'}.\n"
                        f"The Seafile desktop sync daemon may churn on .git/ files and lock your repository.\n"
                        f"Consider moving your code outside synced folders or adding '{top_part}/' to seafile-ignore.txt."
                    )
                break

    return warnings
