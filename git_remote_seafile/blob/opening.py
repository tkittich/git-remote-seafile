"""Opening a store, and the two things a command asks around it: whether the quota has room, and what a vault's payload manifest says."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Any

from ..units import format_bytes
from . import cache as cache_mod
from . import store


class UsageError(Exception):
    """An address that cannot be used."""


def open_store(url: str, cache_dir: "str | None", *, payload_vault: bool = False) -> store.Store:
    """The store at *url*; with *payload_vault* a git vault's payload objects, read-only."""
    from ..client import SeafileClient
    from ..url import parse_seafile_url
    try:
        parsed = parse_seafile_url(url)
    except ValueError as exc:
        raise UsageError(f"not a seafile:// URL: {exc}") from None
    if parsed.path_defaulted:
        raise UsageError(
            f"{url} names a library and no folder: a store needs one, as seafile://<library>/<folder> "
            "(a bare library would silently use the helper's /git-repo folder)")
    cache = cache_mod.Cache(Path(cache_dir) if cache_dir else None)
    server = parsed.server_url
    known: "dict[str, str]" = {}          # the library is looked up once, not once per file of a folder

    def factory() -> store.Store:
        client = SeafileClient(server_url=server)
        client.wait_out_throttles()
        if "id" not in known:
            known["id"] = client.get_repo_id(parsed.library_name)
        # Decided from the server the client actually uses, not from the URL's text: ``seafile://lib/folder`` names no
        # server, and the one in the configuration may be plain http.
        plain_http = str(client.server_url or "").lower().startswith("http://")
        if payload_vault:
            from .payload_view import PayloadView
            return PayloadView(client, known["id"], parsed.repo_path, cache, verify_by_download=plain_http, factory=factory)
        return store.Store(client, known["id"], parsed.repo_path, cache, verify_by_download=plain_http, factory=factory)

    return factory()


def quota_warning(client: Any, need_bytes: int) -> "str | None":
    """A warning when the files to put could not fit the account's quota; ``None`` when they fit or it cannot be told.

    *need_bytes* is an upper bound (objects already in the store are not uploaded again), so this is a warning and
    never a refusal. The quota that counts is the library owner's, which is not necessarily this account.
    """
    from ..snapshot import payload_guards
    try:
        quota = payload_guards._account_quota(client)
    except Exception:                      # informational only
        return None
    if quota is None:
        return None
    usage, total = quota
    free = max(total - usage, 0)
    if need_bytes <= free:
        return None
    return (f"Warning: these files are up to {format_bytes(need_bytes)} but the account has {format_bytes(free)} of quota left "
            f"({format_bytes(usage)} of {format_bytes(total)} used); objects already in the store are skipped, but a "
            f"larger upload will probably fail partway. Free space or ask for more first; stored objects are kept.")


def manifest_of_vault(url: str, rev: "str | None") -> "tuple[dict[str, Any], int]":
    """The payload manifest of the vault's snapshot, and how many other files that snapshot keeps in git.  Clones the vault's git
    data (small: payload files are not in git) with the helper, into a temporary folder that is removed."""
    import subprocess

    from ..snapshot import gitrun, payload_manifest, payload_upload
    with tempfile.TemporaryDirectory(prefix="sfblob-vault-") as scratch:
        git_dir = Path(scratch) / "vault.git"
        # ``--``: an address that starts with a dash is never read as an option; the caller's GIT_DIR and friends are not inherited
        env = {k: v for k, v in os.environ.items() if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")}
        cloned = subprocess.run(["git", "clone", "--bare", "--quiet", "--", url, str(git_dir)], capture_output=True, text=True,
                                timeout=1800, env=env)
        if cloned.returncode != 0:
            raise store.StoreError(f"could not read the vault's git data from {url}: {cloned.stderr.strip()[-300:]}")
        work = Path(scratch)
        if not rev:
            heads = gitrun.git(git_dir, None, ["for-each-ref", "--sort=-committerdate", "--count=1", "--format=%(objectname)",
                                               "refs/heads"], cwd=work, check=False)
            rev = heads.stdout.strip() or "HEAD"
        manifest = payload_manifest.load_manifest(git_dir, work, rev)
        if manifest is None:
            raise store.StoreError(f"{rev[:12]} of the vault has no payload manifest ({payload_upload.PAYLOAD_MANIFEST}): "
                                   "it holds no payload files")
        listing = gitrun.git(git_dir, None, ["ls-tree", "-r", "--name-only", rev], cwd=work, check=False)
        in_git = len([line for line in listing.stdout.splitlines() if line and not line.startswith(payload_upload.PAYLOAD_RESERVED_DIR)])
        return manifest, in_git
