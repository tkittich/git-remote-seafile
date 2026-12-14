"""A test the tool makes of the server before it relies on it (DESIGN_0.12_REDESIGN.md 3.5, idea 6).

The repository log rests on one rule of the server: a file uploaded with ``replace=false`` onto a name that exists must **not**
change that name (Seafile keeps the first and stores the second as a numbered copy, or refuses it; measured on CE and Pro 13.0, PROTOCOL
F3 and F6).  A server, a proxy or a setting that overwrites instead would let two writers each believe they won an entry.  ``upgrade``,
``doctor`` and the first push to a new repository run this once; it uses two uniquely named probe files and removes them.
"""

from __future__ import annotations

import re
import uuid

from . import numbering
from .client import SeafileAPIError, SeafileClient, SeafileConnectionError


def write_once_problem(client: SeafileClient, repo_id: str, folder: str) -> "str | None":
    """Why the server cannot be trusted with write-once names in *folder*, or ``None``.

    A failure to reach the server is raised, not reported as a verdict: only a read that shows the first bytes gone is a verdict."""
    folder = folder.rstrip("/") or "/"
    nonce = uuid.uuid4().hex
    token = nonce[:12]
    name = f".git-seafile-probe-{token}"
    first, second = b"first " + nonce.encode(), b"second " + nonce.encode()
    path = f"{folder}/{name}" if folder != "/" else f"/{name}"
    try:
        client.get_file_bytes(repo_id, path)          # asked for before it exists: a proxy that remembers this "not found" then answers it after the file is made, and is refused below
        client.upload_file(repo_id, folder, name, first, replace=False)
        if client.get_file_bytes(repo_id, path) != first:
            return "the server did not store a probe file as written, so nothing can be written here safely"
        try:
            client.upload_file(repo_id, folder, name, second, replace=False)
        except SeafileAPIError as exc:          # a refusal (a 4xx answer) is as good as a numbered copy; a dropped link, a 429 or a 5xx says nothing about what the server would have done
            refused = re.search(r"HTTP (4\d\d)", str(exc))
            if isinstance(exc, SeafileConnectionError) or refused is None or refused.group(1) == "429":
                raise
        after = client.get_file_bytes(repo_id, path)
        if after != first:
            return ("the server overwrote a file that already existed although it was told not to: the repository log needs a server that keeps "
                    "the first writer's file, so this server (or a proxy or setting in front of it) cannot be used for a repository")
        return None
    finally:
        try:
            for entry in client.list_dir(repo_id, folder, fresh=True):
                leaf = entry.get("name", "") if isinstance(entry, dict) else ""
                if isinstance(leaf, str) and entry.get("type") != "dir" and numbering.copy_pattern(name).match(leaf):          # the probe, or a number Seafile gave it: nothing else
                    client.delete_entry(repo_id, f"{folder}/{leaf}" if folder != "/" else f"/{leaf}")
        except Exception:                                    # a probe file left behind is harmless (a uniquely named, hidden file)
            pass


__all__ = ["write_once_problem"]
