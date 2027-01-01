"""Account storage quota lookup shared across commands."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .client import SeafileClient


def account_quota(client: SeafileClient) -> tuple[int, int] | None:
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
