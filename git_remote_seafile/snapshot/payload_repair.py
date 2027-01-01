"""Repair of a damaged payload object, without deleting or renaming anything (ported from 0.10.18)."""
from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from .. import climb, object_repair
from . import common

if TYPE_CHECKING:
    from ..client import SeafileClient


_REPAIR_MAX_BYTES = object_repair._REPAIR_MAX_BYTES
_holds_object = object_repair._holds_object


def _scratch_copy(source: Path, rel: str, sha: str, size: int) -> "Path | None":
    try:
        return object_repair._scratch_copy(source, rel, sha, size)
    except object_repair.RepairSpaceError as exc:
        raise common.SnapshotError(str(exc)) from None


def repair_object(
    client: SeafileClient, rid: str, directory: str, source: Path, rel: str, sha: str, size: int,
    meter: "climb._ByteMeter | None",
) -> str:
    try:
        return object_repair.repair_object(client, rid, directory, source, rel, sha, size, meter)
    except object_repair.RepairSpaceError as exc:
        raise common.SnapshotError(str(exc)) from None
