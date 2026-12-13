"""List files of repository format 2: a name used once, holding names (DESIGN_0.12_REDESIGN.md 3.4, 3.6).

The head of the log names a list file and its SHA-256; the file says what is in it.  A retired list (what a cleanup took out of use, kept for a
while before it is deleted) is one of these.  Written once under ``<repo>/lists2/<kind>-<start>-<random>``, never changed.
"""

from __future__ import annotations

import hashlib
import json
import os
from typing import Any

from . import repolog
from .client import SeafileAPIError, SeafileClient

FOLDER = "lists2"
MAX_LIST_BYTES = 64 * 1024 * 1024            # about 600,000 names: a bigger file is not one this program wrote


def write_list(client: SeafileClient, repo_id: str, repo_path: str, kind: str, start: int, names: list[str],
               extra: "dict[str, list[str]] | None" = None) -> "tuple[str, str]":
    """Upload a list of *names* (and *extra* lists of strings under other keys), read it back, and return ``(file name, SHA-256 of its bytes)``."""
    data = json.dumps({"format": 2, "names": sorted(names), **(extra or {})}, sort_keys=True, separators=(",", ":")).encode("utf-8")
    digest = hashlib.sha256(data).hexdigest()
    name = f"{kind}-{start}-{os.urandom(4).hex()}"
    folder = f"{repo_path.rstrip('/')}/{FOLDER}"
    client.upload_file(repo_id, folder, name, data, replace=False, attempts=1)
    stored = client.get_file_bytes(repo_id, f"{folder}/{name}", max_bytes=MAX_LIST_BYTES)
    if stored != data:
        raise SeafileAPIError(f"the list file {name} could not be read back as written")
    return name, digest


def read_list(client: SeafileClient, repo_id: str, repo_path: str, name: str, sha256: str) -> list[str]:
    """The names in a list file, checked against the hash the log records for it."""
    names = read_body(client, repo_id, repo_path, name, sha256)["names"]
    if not all(isinstance(n, str) for n in names):
        raise SeafileAPIError(f"the list file {name} holds a name that is not text")
    return list(names)


def read_body(client: SeafileClient, repo_id: str, repo_path: str, name: str, sha256: str) -> "dict[str, Any]":
    """The whole content of a list file, checked against the hash the log records for it."""
    data = client.get_file_bytes(repo_id, f"{repo_path.rstrip('/')}/{FOLDER}/{name}", max_bytes=MAX_LIST_BYTES)
    if data is None or hashlib.sha256(data).hexdigest() != sha256:
        raise SeafileAPIError(f"the list file {name} is missing or is not the one the log records")
    try:
        if data[:2] == b"\x1f\x8b":                 # a later version may compress a list: the hash the log records is of the stored bytes, checked above
            data = repolog.inflate(data, MAX_LIST_BYTES)
        body = json.loads(data)
    except (ValueError, RecursionError):
        raise SeafileAPIError(f"the list file {name} is not valid JSON") from None
    if not isinstance(body, dict) or body.get("format") != 2 or not isinstance(body.get("names"), list):
        raise SeafileAPIError(f"the list file {name} is not in a format this version reads")
    return body
