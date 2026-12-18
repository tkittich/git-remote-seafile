"""scratch.py - what a command that reads every pack of a repository needs: a scratch repository, packs downloaded and checked into it, room for it.

(What was ``gc.py`` before 0.12 held the compaction of repositories in the old format as well; that is gone with the lock, and these helpers are what
``upgrade``, ``repair`` and ``gc`` of repositories in format 2 still use.)
"""

from __future__ import annotations

import re
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

from .client import SeafileAPIError, SeafileClient
from .git_util import run_git_checked
from .packs import fetch_pack_artifact
from .units import format_bytes

#: The object-name hash of a pack, taken from the *end* of its filename.  A name
#: is ``pack-<hash>.pack`` for packs written by git and ``pack-tail-<hash>.pack``
#: for the ones tail merge writes; the hash is the only part whose length says
#: which object format the pack is in.
_PACK_HASH_RE = re.compile(r"([0-9a-f]{64}|[0-9a-f]{40})\.pack$")


#: Scratch headroom on top of twice the packs: the scratch repository's own files, git's
#: temporary objects, and the margin a filesystem needs to stay usable.
SCRATCH_MARGIN_BYTES = 64 * 1024 * 1024


def scratch_needed(pack_bytes: int, read_back: int = 0) -> int:
    """Local space a run that downloads *pack_bytes* of packs (and their indexes) needs.

    The downloads, plus the repacked output, which is at most as large again: two
    times, and a margin.  *read_back* is a third copy a run holds at its peak: the
    tail merge keeps its downloads beside the merged pack and then downloads each new
    pack once more for the SHA-256 comparison, so it passes its largest new pack here
    (review 4f1cdd4, opus-5.5 G3.2).  A full gc does not: ``repack -ad`` has dropped
    the downloads by the time it reads back.
    """
    return 2 * max(0, pack_bytes) + max(0, read_back) + SCRATCH_MARGIN_BYTES


def scratch_shortfall(needed: int, where: str | None = None) -> str | None:
    """Why the scratch directory cannot hold *needed* bytes, or ``None`` when it can.

    gc, a tail merge and repair download packs into the system temporary directory while
    they hold the remote lock; running out of space there half-way wastes the download and
    keeps every other pusher waiting (T15).  ``None`` too when the free space cannot be read:
    a check that cannot answer must not block the run.
    """
    place = where or tempfile.gettempdir()
    try:
        free = shutil.disk_usage(place).free
    except OSError:
        return None
    if free >= needed:
        return None
    return (
        f"it needs about {format_bytes(needed)} of scratch space in {place} and "
        f"{format_bytes(free)} is free; free some space or point TMPDIR (TEMP on Windows) "
        "elsewhere"
    )


def detect_object_format(pack_names: list[str]) -> str:
    """``"sha256"`` or ``"sha1"``, from the names of a remote's packfiles.

    The pack *names* are the only format signal available before any pack is
    downloaded: a SHA-256 pack ends in a 64-hex hash, a SHA-1 pack in a 40-hex
    one.  Measured from the end of the name rather than by stripping a fixed
    ``pack-`` prefix, because tail merge writes ``pack-tail-<hash>.pack`` -- and
    a detector that counted what was left after the prefix saw ``tail-<64 hex>``
    (69 characters), answered SHA-1, and made every manual ``gc`` of a SHA-256
    remote fail once tail merge had been its only writer.
    """
    for name in pack_names:
        m = _PACK_HASH_RE.search(name)
        if m and len(m.group(1)) == 64:
            return "sha256"
    return "sha1"


def describe_size_delta(saved_kb: int) -> str:
    """Phrase a compaction's size change, including the negative case.

    Consolidating packfiles usually shrinks a repository, but not always:
    repacking can produce a slightly *larger* pack when the originals were
    already tightly packed, or when the new pack happens to delta less well.
    The delta is reported as a signed number because that is the honest value,
    but printing it raw produced ``(saved -12.0 KiB)`` -- which reads like a bug,
    and calls a growth a saving.  So the negative case says what happened.
    """
    if saved_kb < 0:
        return (
            f"grew by ~{format_bytes(abs(saved_kb) * 1024)} "
            "(repacking can do this when the existing packs were already tight)"
        )
    return f"saved ~{format_bytes(saved_kb * 1024)}"


def fetch_and_verify_pack_pair(
    client: SeafileClient,
    repo_id: str,
    pack_dir: str,
    pack_name: str,
    expected_size: Any,
    idx_expected_size: Any,
    local_pack_dir: Path,
    bare_repo: Path,
    scratch_env: dict[str, str],
    on_download_progress,
    op: str = "tail merge",
) -> str | None:
    """Download one remote .pack/.idx pair into the scratch object store.

    Returns ``None`` when both files are usable -- a missing or corrupt index
    is regenerated locally with ``index-pack`` and counts as usable, because it
    is derived from the pack bytes that were verified by size -- or a
    human-readable reason this pack cannot be trusted (truncated download,
    unreadable API response).  The pair lands in ``local_pack_dir`` under its
    remote name, so the scratch repository reads it like any installed pack.

    verify-pack and index-pack run *inside* the scratch repo (-C) so they
    inherit its object format; a SHA-256 pack would be rejected by a default
    (SHA-1) git with no repo context.
    """
    idx_name = pack_name.removesuffix(".pack") + ".idx"
    pack_file = local_pack_dir / pack_name
    idx_file = local_pack_dir / idx_name

    try:
        reason = fetch_pack_artifact(
            client, repo_id, f"{pack_dir}/{pack_name}", pack_file,
            expected_size=expected_size, progress_callback=on_download_progress,
        )
    except SeafileAPIError as exc:
        return str(exc)
    if reason == "truncated":
        return (
            f"Packfile {pack_name} downloaded size ({pack_file.stat().st_size}) does not "
            f"match expected size ({expected_size}); aborting {op}."
        )
    if reason is not None:
        return f"Failed to download {pack_name} during {op}; aborting {op} to prevent data loss."

    # A missing or truncated index is regenerable locally; only an unrepairable
    # packfile itself is worth failing over.
    try:
        idx_reason = fetch_pack_artifact(
            client, repo_id, f"{pack_dir}/{idx_name}", idx_file,
            expected_size=idx_expected_size, progress_callback=on_download_progress,
        )
    except SeafileAPIError as exc:
        return str(exc)
    if idx_reason == "truncated":
        sys.stderr.write(f"Warning: downloaded {idx_name} size mismatch; will regenerate locally.\n")
        sys.stderr.flush()
        try:
            idx_file.unlink(missing_ok=True)
        except Exception:
            pass

    verified = False
    if idx_file.is_file():
        res = run_git_checked(
            ["-C", str(bare_repo), "verify-pack", str(idx_file)],
            scratch_env,
            capture_output=True,
            check=False,
        )
        verified = (res.returncode == 0)

    if not verified:
        try:
            idx_file.unlink(missing_ok=True)
        except Exception:
            pass
        run_git_checked(
            ["-C", str(bare_repo), "index-pack", "-o", str(idx_file), str(pack_file)],
            scratch_env,
            check=True,
            capture_output=True,
        )
    return None


def init_scratch(tmp: Path, pack_names: list[str], scratch_env: dict[str, str], object_format: "str | None" = None) -> tuple[Path, Path]:
    """Create the scratch bare repository the merge runs in.

    Returns ``(bare_repo, local_pack_dir)``.  Every git command that follows
    targets this repo, not the caller's, so it must run with the scrubbed
    *scratch_env*: when a helper is launched by git, GIT_DIR points at the
    caller's repository and overrides ``-C``.

    The object format must match the remote's.  A SHA-256 remote's packs carry
    64-hex object names, and a default (SHA-1) scratch repo cannot read them:
    index-pack rejects the pack ("pack is corrupted (SHA1 mismatch)") and repack
    then dies with "bad object refs/heads/main".  The pack *names* are the only
    format signal available before any pack is read.
    """
    bare_repo = tmp / "bare.git"
    init_cmd = ["init", "--bare"]
    if (object_format or detect_object_format(pack_names)) == "sha256":          # the log records the format; a name is only a spelling, and format 2 names end in -<start>-<8 hex> (round 12, P2-2)
        init_cmd.append("--object-format=sha256")
    run_git_checked(init_cmd + [str(bare_repo)], scratch_env, check=True, capture_output=True)
    local_pack_dir = bare_repo / "objects" / "pack"
    local_pack_dir.mkdir(parents=True, exist_ok=True)
    return bare_repo, local_pack_dir
