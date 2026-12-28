"""What older snapshots name that the kept ones do not, for ``payload gc --payload-keep``."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .. import git_util
from ..report import shown
from . import common
from . import gitrun
from . import payload_manifest
from . import payload_upload

if TYPE_CHECKING:
    from ..client import SeafileClient


def _scratch_history_repo(td: "Path | str", vault: "Path | None" = None) -> Path:
    """A bare scratch repository in *td* that git will not run maintenance in.

    ``git fetch`` otherwise may start ``gc --auto`` / ``maintenance`` in the
    background, which races with the directory being removed (seen on Linux and
    macOS as "Directory not empty").
    """
    repo = Path(td) / "history.git"
    # The vault's own object format, where there is one: it is what is fetched into this repository (W371).
    fmt = None if vault is None else gitrun.config_said(vault / ".git", None, ["--get", "extensions.objectformat"], cwd=vault).strip() or "sha1"
    made = gitrun._run(
        ["git", "init", "-q", "--bare", str(repo)],
        text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env=None if fmt is None else git_util.hash_env({k: v for k, v in os.environ.items() if k not in gitrun._REPO_ENV_VARS}, fmt),
    )
    if made.returncode != 0:
        raise common.SnapshotError(f"could not create a scratch repository: {made.stderr.strip()}")
    for key, value in (("gc.auto", "0"), ("maintenance.auto", "false")):
        gitrun._run(
            ["git", f"--git-dir={repo}", "config", key, value],
            text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
    return repo


def _manifest_paths(repo: Path, cwd: Path, commits: "set[str]") -> "set[str]":
    """Every payload path named by the manifests of *commits* (empty for a snapshot without one)."""
    found = payload_manifest.manifests_in(repo, None, sorted(commits), cwd=cwd)
    return {item["path"] for item in payload_manifest.manifest_items(repo, None, found, cwd=cwd, refusal="refusing to decide what is unreferenced")}


def paths_only_in_older_snapshots(repo: Path, cwd: Path, kept: "set[str]", everything: "set[str]") -> "tuple[str, ...]":
    """Payload paths that some snapshot ``--payload-keep`` leaves out names and no kept one does.

    Their stored versions stop being referenced when the older snapshots go, so retention deletes
    them: a file deleted on purpose long ago, and also one that ``--payload-skip-changing`` has
    kept out of every snapshot since (its only stored version is in an older one; review 9fe723f,
    gemini D1).  Naming the paths turns "N older snapshots become unrestorable" into what it costs.
    """
    return tuple(sorted(_manifest_paths(repo, cwd, everything - kept) - _manifest_paths(repo, cwd, kept)))


def lost_paths_line(paths: "tuple[str, ...]") -> str:
    """The sentence ``payload gc --payload-keep`` prints about *paths* (empty when there are none)."""
    if not paths:
        return "no payload path is held only by the older snapshots"
    first = ", ".join(map(shown, paths[:5])) + (f" (+{len(paths) - 5} more)" if len(paths) > 5 else "")
    return (f"{len(paths)} payload path(s) are in no kept snapshot, so their last stored version "
            f"goes with the older ones: {first}.  A file deleted long ago is among them, and so "
            "is one that --payload-skip-changing has left out of every snapshot since")


def drop_changed_files(
    client: SeafileClient, rid: str, server_url: str | None, base: str, source: Path,
    todo: dict[str, dict[str, Any]], manifest: dict[str, Any], left_out: list[str],
) -> tuple[list[str], dict[str, dict[str, Any]]]:
    """Take the files that changed during the upload out of *manifest*; ``(all left out, by_sha)``.

    The file chosen to upload an object may be the one that changed while another file of the same
    content stays in the manifest: that object was never uploaded, and the manifest named it (review
    c305b0a, gemini-S3-1).  It is uploaded again from the other file, until none is left out.
    """
    every_left_out = list(left_out)
    pending = todo
    while True:
        dropped = set(every_left_out)
        manifest["files"] = [item for item in manifest["files"] if item["path"] not in dropped]
        by_sha: dict[str, dict[str, Any]] = {}
        for item in sorted(manifest["files"], key=lambda e: e["path"]):
            by_sha.setdefault(item["sha256"], item)
        left_shas = {item["sha256"] for item in pending.values() if item["path"] in set(left_out)}
        pending = {sha: by_sha[sha] for sha in left_shas if sha in by_sha}
        if not pending:
            return every_left_out, by_sha
        left_out = payload_upload._upload_all(client, rid, server_url, base, source, pending, True)
        every_left_out += left_out
        if not left_out:
            return every_left_out, by_sha
