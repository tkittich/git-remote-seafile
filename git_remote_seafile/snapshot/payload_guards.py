"""What is asked before and after large files move: quota, space, a newer tool, an incomplete history, files that changed meanwhile."""

from __future__ import annotations

import json
import os
import shutil
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .. import later
from .. import git_util
from ..client import MAX_TEXT_FILE_BYTES
from ..listing import file_of
from . import common
from . import gitrun

if TYPE_CHECKING:
    from ..client import SeafileClient


# -- Payload safeguards: provenance, preflight, markers (see PAYLOAD.md D13) --------
#
# Everything here is advisory or a refusal *before* something expensive or
# destructive starts; none of it changes what a snapshot contains.  The tool
# version goes in the commit message (a trailer), never in the tree, so a tree
# that did not change still commits nothing after an upgrade.

TOOL_TRAILER = "Git-Remote-Seafile"

#: For ``git log``: the commits a snapshot run made, by the default message or the trailer every one has since 0.9.
MADE_BY_A_RUN = ("--extended-regexp", f"--grep=^{TOOL_TRAILER}: ", "--grep=^snapshot [0-9]{4}-[0-9]{2}-[0-9]{2}T[^ ]+ on ")
#: The oldest tool that reads the payload manifests this tool writes correctly.
#: Raised only when a change to the manifest's meaning needs it, never per release.
PAYLOAD_MIN_TOOL = "0.9.0"
_VERIFIED_NAME = "verified.json"


def tool_version() -> str:
    try:
        from git_remote_seafile import __version__
    except Exception:  # a copy of this file run on its own
        return "unknown"
    return str(__version__)


def with_tool_trailer(message: str) -> str:
    """The snapshot message with the writing tool's version as a git trailer."""
    return f"{message.rstrip()}\n\n{TOOL_TRAILER}: {tool_version()}\n"


def tool_of_commit(git_dir: Path, work_tree: Path, rev: str | None) -> str | None:
    """The tool version recorded in a snapshot commit, or ``None`` (older tool)."""
    if not rev:
        return None
    proc = gitrun.git(git_dir, work_tree, ["show", "-s", "--format=%B", rev], cwd=work_tree)          # a commit that cannot be read is not "written by an older tool"
    for line in reversed(proc.stdout.splitlines()):
        key, sep, value = line.partition(":")
        if sep and key.strip() == TOOL_TRAILER:
            return value.strip() or None
    return None


def warn_if_newer_tool(git_dir: Path, work_tree: Path, rev: str | None) -> None:
    """Say so when the snapshot this run builds on was written by a newer tool."""
    theirs, ours = tool_of_commit(git_dir, work_tree, rev), tool_version()
    a, b = later.version_tuple(theirs), later.version_tuple(ours)
    if a is not None and b is not None and a > b:
        print(
            f"Warning: the snapshot this run builds on was written by git-remote-seafile {theirs}; this is "
            f"{ours}. A newer tool may have changed what a vault holds -- upgrade before "
            "relying on this run.",
            file=sys.stderr,
            flush=True,
        )


def check_min_tool(manifest: dict[str, Any], where: str) -> None:
    """Refuse a manifest that says it needs a newer tool than this one."""
    needed = manifest.get("min_git_remote_seafile")
    if later.asks_for_newer(needed):
        raise common.SnapshotError(
            f"{where} needs git-remote-seafile {needed} or newer (this is {tool_version()}). "
            "Upgrade it before restoring or running retention"
        )


# -- preflight: say it before hours of upload, not after -------------------------


def _account_quota(client: SeafileClient) -> tuple[int, int] | None:
    """``(usage, total)`` bytes of the signed-in account, or ``None`` if unknown/unlimited."""
    resp = client.session.get(f"{client.server_url}/api2/account/info/", timeout=client.timeout)
    if resp.status_code != 200:
        return None
    data = resp.json()
    usage, total = data.get("usage"), data.get("total")
    if isinstance(usage, bool) or isinstance(total, bool):
        return None
    if not isinstance(usage, int) or not isinstance(total, int) or total <= 0:
        return None
    return usage, total


def quota_note(client: SeafileClient, need_bytes: int, *, action: str = "uploads") -> str | None:
    """A warning when the upload would not fit the account's quota.

    *action* names what the run does with the bytes: a payload view copies
    server-side and moves nothing, but the quota counts each copy at its full
    size, so "uploads" would be the wrong word there.

    A warning, not a refusal: the quota that counts is the library owner's, which
    is not necessarily this account.
    """
    from . import remote_ops
    try:
        quota = _account_quota(client)
    except Exception:  # informational only
        return None
    if quota is None:
        return None
    usage, total = quota
    free = total - usage
    if need_bytes <= free:
        return None
    return (
        f"Warning: this run {action} {remote_ops.human_bytes(need_bytes)} but the account has "
        f"{remote_ops.human_bytes(max(free, 0))} of quota left ({remote_ops.human_bytes(usage)} of "
        f"{remote_ops.human_bytes(total)} used); it will probably fail partway. Free space, or "
        "ask for more, first -- already stored objects are kept and the next run resumes."
    )


def synced_payload_library_note(rid: str) -> str | None:
    """A warning when this machine's Seafile client syncs the library holding the payload."""
    try:
        import git_remote_seafile.safety as _safety
        libraries = _safety.discover_local_synced_libraries()
    except Exception as exc:          # noqa: BLE001 - said: silence reads as "it is not synced here" (W397)
        return f"Warning: could not check whether the Seafile client here syncs the library holding the payload ({exc})."
    for lib in libraries:
        if lib.get("repo_id") == rid and lib.get("auto_sync", True):
            return (
                f"Warning: the library holding the payload is synced on this machine "
                f"({lib.get('worktree')}). The desktop client will download every payload "
                "object and fight over the vault directory. Sync a different library, turn "
                "auto sync off for this one, or add the vault's path to seafile-ignore.txt."
            )
    return None


def payload_preflight(client: SeafileClient, rid: str, need_bytes: int, *, action: str = "uploads") -> None:
    for note in (synced_payload_library_note(rid), quota_note(client, need_bytes, action=action)):
        if note:
            print(note, file=sys.stderr, flush=True)


def restore_space_problem(
    files: list[dict[str, Any]], into: Path, *, allow_low_disk: bool
) -> str | None:
    """A reason the payload would not fit where it is being restored, or ``None``."""
    from . import remote_ops
    need = 0
    for item in files:
        dest = into / item["path"]
        try:
            if dest.is_file() and dest.stat().st_size == item["size"]:
                continue
        except OSError:
            pass
        need += item["size"]
    try:
        free = shutil.disk_usage(into).free
    except OSError:
        return None
    if need <= free or allow_low_disk:
        return None
    return (
        f"the payload needs {remote_ops.human_bytes(need)} and {into} has {remote_ops.human_bytes(free)} free; "
        "free space or restore elsewhere (--allow-low-disk to try anyway)"
    )


# -- server-side markers ----------------------------------------------------------


def _read_json_marker(client: SeafileClient, rid: str, base: str, name: str) -> "dict[str, Any] | None":
    """The marker; ``{}`` when there is none, ``None`` when it could not be read."""
    try:
        raw = file_of(client, rid, f"{base}/{name}", max_bytes=MAX_TEXT_FILE_BYTES)
        data = json.loads(raw) if raw else {}
    except Exception:          # noqa: BLE001 - said by the caller: read as none it printed "never verified" (W396)
        return None
    return data if isinstance(data, dict) else None


def _write_json_marker(client: SeafileClient, rid: str, base: str, name: str, data: dict[str, Any]) -> bool:
    """Write a small JSON file; ``True`` only when it reads back as written."""
    try:
        client.mkdir_p(rid, base)
        body = json.dumps(data, sort_keys=True).encode("ascii")
        client.upload_file(rid, base, name, body, replace=True)
    except Exception as exc:  # a marker must never fail the run that has just succeeded
        print(f"Warning: could not write {name}: {type(exc).__name__}: {exc}",
              file=sys.stderr, flush=True)
        return False
    # Read the marker back (ROADMAP S3, write half): the upload's 2xx is not
    # evidence the bytes are there, and a baseline that never landed erases
    # the history-rewrite fence exactly like a torn one.  The markers are
    # written rarely (once per delete or verify run), so the read costs
    # nothing that matters.
    try:
        landed = client.get_file_text(rid, f"{base}/{name}")
        # None is a 404: a 2xx upload that did not land (gemini-S2-4), not a read that proved nothing.
        if landed is None or landed.strip() != body.decode("ascii"):
            print(f"Warning: {name} did not read back as what was written; a later "
                  "run may re-decide from an empty or stale marker",
                  file=sys.stderr, flush=True)
            return False
    except Exception:
        return False  # not proven; a caller that deletes on the strength of the file must not go on
    return True


def record_verification(client: SeafileClient, rid: str, base: str, checked: int, total: int) -> None:
    _write_json_marker(client, rid, base, _VERIFIED_NAME,
                       {"at": int(time.time()), "checked": checked, "of": total})


def verification_note(client: SeafileClient, rid: str, base: str) -> str:
    data = _read_json_marker(client, rid, base, _VERIFIED_NAME)
    if data is None:
        return "last payload verify: the record of it could not be read"
    at = data.get("at")
    if isinstance(at, bool) or not isinstance(at, int):
        return "last payload verify: never (stored objects are not re-checked by a snapshot run)"
    days = max(0, int((time.time() - at) // 86400))
    return (f"last payload verify: {days} day(s) ago "
            f"({data.get('checked', '?')} of {data.get('of', '?')} object(s))")


def lost_note(client: SeafileClient, rid: str, base: str) -> str:
    """One line when the repository records large files as lost (3.4), else ``""``: the person must not learn it only from a failed restore."""
    from git_remote_seafile import payload2
    from . import payload_upload
    lost = payload2.session(client, rid, payload_upload.repo_of(base)).lost
    if not lost:
        return ""
    return (f"Warning: the repository records {len(lost)} large file(s) as lost (no copy was left when a snapshot that names them was pushed; "
            f"first: {lost[0][:12]}...): the snapshots that need them cannot be restored in full. A new upload of the same bytes clears it")


def change_time_ns(path: Path, st: os.stat_result) -> int:
    """The inode's change time, which an in-place edit moves even when the
    modification time is put back.

    On POSIX that is ``st_ctime``.  On Windows ``st_ctime`` is the *creation*
    time (Python 3.12 deprecated it for exactly that reason): it never moves, so
    a same-size in-place write followed by ``utime`` left size, mtime, inode and
    "ctime" all unchanged and the cache vouched for the old hash (measured on
    NTFS, Python 3.14).  NTFS keeps a real change time, reachable through
    ``GetFileInformationByHandleEx(FileBasicInfo)``; it moved in the same
    experiment.  Where it cannot be read on Windows the answer is 0, which the
    racy-clock guards take as "this volume's change time says nothing".
    """
    from . import payload_restore
    if os.name != "nt":
        return st.st_ctime_ns
    try:
        import ctypes
        from ctypes import wintypes

        class _Basic(ctypes.Structure):
            _fields_ = [
                ("CreationTime", ctypes.c_longlong), ("LastAccessTime", ctypes.c_longlong),
                ("LastWriteTime", ctypes.c_longlong), ("ChangeTime", ctypes.c_longlong),
                ("FileAttributes", wintypes.DWORD),
            ]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined,unused-ignore]
        kernel32.CreateFileW.restype = wintypes.HANDLE
        kernel32.CreateFileW.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
            wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
        ]
        kernel32.GetFileInformationByHandleEx.argtypes = [
            wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD,
        ]
        kernel32.GetFileInformationByHandleEx.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        # FILE_READ_ATTRIBUTES, all sharing, OPEN_EXISTING, BACKUP_SEMANTICS |
        # OPEN_REPARSE_POINT (the file itself, as lstat saw it).
        handle = kernel32.CreateFileW(
            str(payload_restore.extended_path(path)), 0x80, 7, None, 3, 0x02000000 | 0x00200000, None
        )
        if handle is None or handle == wintypes.HANDLE(-1).value:
            return 0          # not the creation time: it never moves, and would vouch for a same-size rewrite; 0 makes the guards doubt it
        try:
            info = _Basic()
            if not kernel32.GetFileInformationByHandleEx(
                handle, 0, ctypes.byref(info), ctypes.sizeof(info)
            ):
                return 0
            return int(info.ChangeTime) * 100
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        return 0


def change_time_is_not_its_own(ctime_ns: int, mtime_ns: int) -> bool:
    """True when a volume's change time says nothing the mtime does not: 0 or below (the FAT family's
    Windows driver) or the modification time reported back.

    ``change_time_ns`` returns the 1601-based Windows change time, so on Windows ``ctime == mtime``
    cannot hold, and that is right: NTFS answers a file whose last change was an ordinary write with a
    change time equal to its modification time, so comparing in a common epoch made the guard fire on
    normal files (a Note on every run, an hour-wide racy window; review c305b0a, fable-S2-2).  My
    earlier "fix" of fable-G4.1 did that and is reverted.
    """
    return ctime_ns <= 0 or ctime_ns == mtime_ns


def require_complete_history(repo: Path, *, walk: bool) -> None:
    """Refuse to decide what is unreferenced from a history that has holes.

    Retention deletes whatever no manifest in the history names, so a history
    that is missing some of its manifests makes live objects look dead.  A
    ``git fetch`` of a remote is connectivity-checked by git itself; the case it
    does not cover is a vault read *in place*, which a person may have made
    shallow (``--depth``), partial (``--filter``) or damaged (an object file
    deleted).  This tool never creates one of those -- ``cat-file --batch-check``
    cannot tell a commit with no manifest from one whose manifest blob is gone,
    so the holes are looked for directly.  A shallow or promisor repository is
    refused outright; with *walk* every reachable object is listed and a
    missing one refuses too (ROADMAP V7).
    """
    problems: list[str] = []
    if git_util.is_there(repo / "shallow"):
        problems.append("it is a shallow repository")
    config = gitrun.git(repo, None, ["config", "--get-regexp", r"^(extensions\.partialclone|remote\..*\.promisor)$"],
                 cwd=repo, check=False)
    if config.returncode not in (0, 1):          # 1: no such setting.  Anything else cannot be read as "not a partial clone": retention rests on it
        problems.append("its configuration could not be read")
    elif config.stdout.strip():
        problems.append("it is a partial clone")
    if walk and not problems:
        listing = gitrun.git(repo, None, ["rev-list", "--all", "--objects", "--missing=print"],
                      cwd=repo, check=False)
        absent = sum(1 for line in listing.stdout.splitlines() if line.startswith("?"))
        if absent or listing.returncode != 0:
            problems.append(f"{absent or 'some'} object(s) it refers to are not in its object store")
    if problems:
        raise common.SnapshotError(
            f"the history to read is incomplete ({'; '.join(problems)}), and retention decides what is "
            "unreferenced from the whole history, so it refuses rather than guess. Use a full clone "
            "of the vault (no --depth, no --filter) or repair it with 'git fsck'"
        )


def _require_whole_history(client: SeafileClient, rid: str, delete: bool, *, check: bool = True) -> bool:
    """Refuse a deletion by an account that may not see the whole history (ROADMAP B2).

    On Seafile Professional an ``invisible`` folder permission hides the folder from
    a non-owner's listing (measured, 13.0.29), so a branch or tag under it would
    read as gone and its objects as unused.  A report goes on (it deletes nothing) but
    says its count may be too high (Z34); *check* False skips the question (the report
    after a push, which deletes nothing).  Asked before the
    history is downloaded, so a non-owner is not made to pay for it to be told no (fable-E1).

    True when a report went on although the account may not see the whole history: what it read
    is not a baseline to write down (gemini-4-hydrogen-E6).
    """
    risk = client.hidden_history_risk(rid) if check else None
    if isinstance(risk, str) and risk and not delete:
        print(f"Note: {risk}. This report may count live objects as unused; delete nothing "
              "from it, and run payload gc as the library's owner for a count to rely on.")
        return True
    if isinstance(risk, str) and risk:
        from git_remote_seafile.client import owner_advice

        raise common.SnapshotError(
            f"{risk}; snapshots under a hidden folder would look unreferenced and their "
            "objects would be deleted. Nothing was deleted: " + owner_advice(risk)
        )
    return False



def _rule_text(rule: Any, min_size: Any, ratio: Any) -> str:
    if rule == "auto":
        return "auto" + (f", ratio {float(ratio):g}" if isinstance(ratio, (int, float)) else "")
    return f"--payload-min-size {min_size}"


def _rule_differs(previous: dict[str, Any], rule: str, min_size: Any, ratio: Any) -> bool:
    """Whether this run's payload rule would place files differently from *previous*'s."""
    if previous.get("rule", "size") != rule:
        return True
    if rule != "auto":
        return previous.get("min_size") != min_size
    theirs = previous.get("ratio")
    return (isinstance(theirs, (int, float)) and not isinstance(theirs, bool)
            and isinstance(ratio, (int, float)) and abs(float(theirs) - float(ratio)) > 1e-9)
