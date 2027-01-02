"""Copy files inside a library to names nobody has used (one place for what ``payload2`` and ``upgrade2`` both did).

A name once written is never used again: a file that exists but that no entry names may have its delete on its way, so it is never named as it is
(design 3.8: acting by name after a judgment), and a pack the log retired may be deleted by the ``gc`` that follows.  Each file is copied server side
(metadata only) into a staging folder the caller made up, renamed there to a name that nobody has used, moved into its folder, and counted only when a
fresh listing shows it at the original's size.  The originals are not touched.  Round 10, R10-1: the two copies were written twice, and one of them
reused the old names.
"""

from __future__ import annotations

import sys
from typing import Callable

from .client import SeafileAPIError, SeafileClient
from .listing import Present, file_sizes, probe_folder

BATCH = 50


def copy_to_fresh_names(client: SeafileClient, repo_id: str, *, stage: str, source: str, target: str, names: "dict[str, int]",
                        new_name: "Callable[[str], str]") -> "tuple[dict[str, str], int]":
    """``({old name: new name} of every copy found at the original's size, how many were skipped)``.

    *stage* is a folder only this run uses; it is made here and left for :func:`remove_stage` (a caller that copies from several folders shares one).
    A failed copy, rename or move is said and counted, not raised: the listing afterwards is the proof, and every caller stops when anything was skipped.  Only a staging folder
    that cannot be listed after a failed rename raises, or a copy listed without a size.  The first copy that cannot be renamed ends the renaming; it and those after it are the skipped ones."""
    client.mkdir_p(repo_id, stage)
    client.mkdir_p(repo_id, target)
    listed = sorted(names)
    for i in range(0, len(listed), BATCH):
        try:
            client.copy_entries(repo_id, source, listed[i:i + BATCH], stage)
        except SeafileAPIError as exc:          # what did not arrive cannot be renamed, and is counted there
            sys.stderr.write(f"Note: not every file under {source} could be copied ({exc})\n")
    skipped = 0
    landed: "dict[str, tuple[str, int]]" = {}          # new name -> (old name, size)
    for at, old in enumerate(listed):
        new = new_name(old)
        try:
            status, landing = client.rename_entry_result(repo_id, f"{stage}/{old}", new)
            renamed = status in (200, 201) and landing == new
            why = f"the server answered HTTP {status} to a rename in {stage}"
        except SeafileAPIError as exc:
            renamed, why = False, str(exc)
        if not renamed:          # the answer may be lost and not the rename (a dropped connection, a 502 from a proxy): the folder says which.  One that cannot be listed stops the run
            there = file_sizes(client.list_dir(repo_id, stage, fresh=True), (old, new))
            renamed = old not in there and there.get(new) == names[old]
        if not renamed:          # no caller goes on without every copy, and each further rename could take a whole timeout
            sys.stderr.write(f"Note: {why}\n")
            skipped = len(listed) - at
            break
        landed[new] = (old, names[old])
    fresh = sorted(landed)
    for i in range(0, len(fresh), BATCH):
        try:
            client.move_entries(repo_id, stage, fresh[i:i + BATCH], target)
        except SeafileAPIError as exc:          # the listing below says what arrived, whatever was answered
            sys.stderr.write(f"Note: {exc}\n")
    probe = probe_folder(client, repo_id, target, fresh=True)
    entries = probe.value if isinstance(probe, Present) else []          # a folder that cannot be listed proves nothing arrived
    arrived = file_sizes(entries, landed)
    done: "dict[str, str]" = {}
    for new, (old, size) in landed.items():
        if arrived.get(new) == size:
            done[old] = new
        else:
            skipped += 1
    return done, skipped


def remove_stage(client: SeafileClient, repo_id: str, stage: str) -> None:
    """The staging folder this run made, deleted only when a fresh listing shows it empty (a folder that cannot be listed is left as it is)."""
    if client.list_dir_checked(repo_id, stage, fresh=True) == []:
        client.remove_leftover(repo_id, stage)
