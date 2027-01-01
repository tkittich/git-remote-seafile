"""A test the tool makes of the server before it relies on it (DESIGN_0.12_REDESIGN.md 3.5, idea 6).

The repository log rests on one rule of the server: a file uploaded with ``replace=false`` onto a name that exists must **not**
change that name (Seafile keeps the first and stores the second as a numbered copy, or refuses it; measured on CE and Pro 13.0, PROTOCOL
F3 and F6).  A server, a proxy or a setting that overwrites instead would let two writers each believe they won an entry.  ``upgrade``,
``doctor`` and the first push to a new repository run this once; each probe has a name of its own and is removed.
"""

from __future__ import annotations

import uuid
from typing import Callable

from . import numbering
from .client import SeafileAPIError, SeafileClient


def _seen_twice(probe: "Callable[[], str | None]") -> "str | None":
    """What two probes found wrong, or ``None``: when the first finds nothing, or when three in a row find nothing after a first that did.

    One bad answer does not show what the server does: a library put back to an earlier state between a probe's write and its read takes the file away, and a good server was then called unfit for
    a repository.  *probe* uses a new name each time.  Three clean ones, because a server that
    overwrites only now and then (one bad node of several) must not pass easily."""
    if probe() is None:
        return None
    return probe() or probe() or probe()


def write_once_problem(client: SeafileClient, repo_id: str, folder: str) -> "str | None":
    """Why the server cannot be trusted with write-once names in *folder*, or ``None``."""
    return _seen_twice(lambda: _write_once_probe(client, repo_id, folder))


def _write_once_probe(client: SeafileClient, repo_id: str, folder: str) -> "str | None":
    """One probe of the rule.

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
        except SeafileAPIError as exc:          # only the server saying no is as good as a numbered copy: a dropped link, a full quota or a 5xx says nothing about what it would do
            if exc.never_sent or exc.http_status not in (403, 409, 412):          # a refused link: the second write was never tried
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
                    client.remove_leftover(repo_id, f"{folder}/{leaf}" if folder != "/" else f"/{leaf}")
        except Exception:                                    # a probe file left behind is harmless (a uniquely named, hidden file)
            pass


def store_problem(client: SeafileClient, repo_id: str, folder: str) -> "str | None":
    """Why a file written to *folder* cannot be counted on to be there, or ``None``.  A write or a delete that is refused is raised."""
    return _seen_twice(lambda: _store_probe(client, repo_id, folder))


def _store_probe(client: SeafileClient, repo_id: str, folder: str) -> "str | None":
    body = b"git-seafile doctor"
    name = f".git-seafile-doctor-{uuid.uuid4().hex[:8]}"
    path = f"{folder.rstrip('/')}/{name}"
    client.upload_file(repo_id, folder, name, body, replace=True)
    landed = None
    read_err: SeafileAPIError | OSError | None = None
    try:
        landed = client.get_file_bytes(repo_id, path)
    except (SeafileAPIError, OSError) as exc:
        read_err = exc
    try:
        client.delete_entry(repo_id, path)
    except SeafileAPIError:
        if read_err is None:
            raise
    if read_err is not None:
        raise read_err
    if any(entry.get("name") == name for entry in client.list_dir(repo_id, folder, fresh=True)):
        return f"the server answered that it deleted a file in {folder}, and the file is still there"
    return None if landed == body else f"write probe did not round-trip cleanly in {folder}, twice: what is written there does not read back as it was written"


__all__ = ["store_problem", "write_once_problem"]
