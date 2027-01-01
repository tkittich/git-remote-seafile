"""Windows extended-length (``\\\\?\\``) and typed path helpers so paths past 260 characters and distinct path shapes stay separate."""

from __future__ import annotations

import os
import unicodedata
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class OsPath:
    """A native OS path passed to filesystem calls (never a folded comparison key or repo-relative path)."""

    raw: str

    def __fspath__(self) -> str:
        return self.raw

    def __str__(self) -> str:
        return self.raw


@dataclass(frozen=True)
class ExtendedPath:
    """A Windows extended-length path (``\\\\?\\...``) ready for OS calls past MAX_PATH."""

    raw: str

    def __fspath__(self) -> str:
        return self.raw

    def __str__(self) -> str:
        return self.raw


@dataclass(frozen=True)
class FoldedKey:
    """An NFC, char-by-char lowercased name key for case-insensitive matching (never ``str.casefold``: W581/Y1)."""

    raw: str

    def __str__(self) -> str:
        return self.raw


@dataclass(frozen=True)
class RepoRelPath:
    """A POSIX-separated repository-relative path with no leading or trailing ``/``."""

    raw: str

    def __str__(self) -> str:
        return self.raw


def to_extended(path: "str | os.PathLike[str] | OsPath") -> ExtendedPath:
    """Return *path* wrapped in :class:`ExtendedPath` (adding ``\\\\?\\`` on Windows for absolute paths)."""
    text = os.fspath(path) if not isinstance(path, OsPath) else path.raw
    if os.name != "nt":
        return ExtendedPath(text)
    bs = chr(92)
    text = text.replace("/", bs)
    prefix = bs * 2 + "?" + bs
    if text.startswith(prefix):
        return ExtendedPath(text)
    if text.startswith(bs * 2):
        return ExtendedPath(prefix + "UNC" + bs + text[2:])
    if len(text) >= 3 and text[1] == ":" and text[2] == bs:
        return ExtendedPath(prefix + text)
    return ExtendedPath(text)


def fold_key(name: str) -> FoldedKey:
    """NFC + char-by-char lower case key: keeps sharp s (``ß``) distinct from ``ss`` (W581, ROADMAP Y1)."""
    return FoldedKey("".join(c.lower() for c in unicodedata.normalize("NFC", name)))


def repo_rel_path(rel: str) -> RepoRelPath:
    """Normalize *rel* to forward slashes without leading or trailing ``/``."""
    return RepoRelPath(rel.replace("\\", "/").strip("/"))


def extended_path(path: Path) -> Path:
    """``path`` in Windows' extended-length form, so 260 characters is not a limit.

    Python reaches past MAX_PATH only when the machine opted in
    (``LongPathsEnabled``); the extended-length prefix works everywhere and costs
    nothing elsewhere.  A relative or already-prefixed path is returned unchanged.
    """
    if os.name != "nt":
        return path
    return Path(to_extended(OsPath(str(path))).raw)
