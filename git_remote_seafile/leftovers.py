"""leftovers.py - What a stopped command left in a repository's folder, and the packfiles and large files in it: the one place that ``repair``, ``gc`` and ``doctor`` ask."""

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


def files_left_in(client: SeafileClient, repo_id: str, folder: str, depth: int = 4) -> "dict[tuple[str, str], int]":
    """Every file in a leftover *folder* and below it, by folder and name, with its size."""
    entries = entries_of(client, repo_id, folder)
    found = {(folder, name): size for name, size in file_sizes(entries).items()}
    for entry in entries:
        if entry.get("type") == "dir":
            if not depth:          # "too deep to look" is not "none": gc deleted it, and doctor said that it only takes space
                raise SeafileAPIError(f"{folder} has folders too deep to look into")
            found.update(files_left_in(client, repo_id, f"{folder}/{entry['name']}", depth - 1))
    return found


def packs_of(files: "dict[tuple[str, str], int]") -> "dict[tuple[str, str], int]":
    """The packfiles among *files*: one can be the last whole copy of what a branch needs (W746).  One the server numbered (``pack-... (1).pack``) is among them, under that name."""
    return {at: size for at, size in files.items() if is_valid_pack_name(numbering.original_of(at[1]) or at[1])}


def large_files_of(files: "dict[tuple[str, str], int]") -> "dict[tuple[str, str], int]":
    """The large files among *files*, by any name a copy gives them on its way (``payload2.copy_under_new_names``): one can be the last whole copy of what a snapshot needs (W749)."""
    return {at: size for at, size in files.items() if payload2.parse_name(numbering.original_of(at[1]) or at[1]) is not None}


def not_ours(files: "dict[tuple[str, str], int]") -> "dict[tuple[str, str], int]":
    """Those among *files* that this tool does not make: neither a packfile, nor its index, nor a large file (W750)."""
    known = {**packs_of(files), **large_files_of(files)}
    return {at: size for at, size in files.items()
            if at not in known and not (at[1].endswith(".idx") and is_valid_pack_name((numbering.original_of(at[1]) or at[1])[:-len(".idx")] + ".pack"))}


def packs_left_in(client: SeafileClient, repo_id: str, folder: str) -> "dict[tuple[str, str], int]":
    """:func:`packs_of` what is in a leftover *folder*."""
    return packs_of(files_left_in(client, repo_id, folder))
