"""leftovers.py - What a stopped command left in a repository's folder, and the packfiles in it: the one place that ``repair``, ``gc`` and ``doctor`` ask."""

from __future__ import annotations

from . import numbering, payload2
from .client import SeafileAPIError, SeafileClient
from .listing import entries_of, file_sizes
from .packs import is_valid_pack_name


def leftover_folders(client: SeafileClient, repo_id: str, base: str) -> "dict[str, bool]":
    """What a stopped command left in the repository's temporary folder, or what the server numbered because it was restored beside a new one (``objects/pack2 (1)``, ``objects (1)``,
    ``grs-tmp (1)``), and whether each is a folder.  No log entry names any of it."""
    parent, leaf = "objects", "pack2"          # ``remote2.PACK_FOLDER``, which cannot be imported here without a circle; the test holds them together
    top = {str(e.get("name")): e.get("type") == "dir" for e in entries_of(client, repo_id, base)}
    found = {f"{base}/{name}": True for name, is_folder in top.items() if is_folder and numbering.original_of(name) in (parent, payload2.TEMP_FOLDER)}
    if payload2.TEMP_FOLDER in top:
        found.update({f"{base}/{payload2.TEMP_FOLDER}/{e['name']}": e.get("type") == "dir" for e in entries_of(client, repo_id, f"{base}/{payload2.TEMP_FOLDER}")})
    found.update({f"{base}/{parent}/{e['name']}": True for e in entries_of(client, repo_id, f"{base}/{parent}") if e.get("type") == "dir" and numbering.original_of(str(e["name"])) == leaf})
    return found


def packs_left_in(client: SeafileClient, repo_id: str, folder: str, depth: int = 4) -> "dict[tuple[str, str], int]":
    """The packfiles in a leftover *folder* and below it, by folder and name, with their sizes: one can be the last whole copy of what a branch needs (W746).  One the server numbered
    (``pack-... (1).pack``) is among them, under that name."""
    entries = entries_of(client, repo_id, folder)
    found = {(folder, name): size for name, size in file_sizes(entries).items() if is_valid_pack_name(numbering.original_of(name) or name)}
    for entry in entries:
        if entry.get("type") == "dir":
            if not depth:          # "too deep to look" is not "none": gc deleted it, and doctor said that it only takes space
                raise SeafileAPIError(f"{folder} has folders too deep to look into")
            found.update(packs_left_in(client, repo_id, f"{folder}/{entry['name']}", depth - 1))
    return found
