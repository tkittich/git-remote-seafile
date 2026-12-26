"""Opening a store, and whether the account's quota has room."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from ..units import format_bytes
from . import cache as cache_mod
from . import store

if TYPE_CHECKING:
    from ..client import SeafileClient


class UsageError(Exception):
    """An address that cannot be used."""


def open_store(url: str, cache_dir: "str | None") -> store.Store:
    """The store at *url*."""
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
        return store.Store(client, known["id"], parsed.repo_path, cache, verify_by_download=plain_http, factory=factory)

    return factory()


def quota_warning(client: SeafileClient, need_bytes: int) -> "str | None":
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
