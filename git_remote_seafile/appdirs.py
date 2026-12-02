"""Where this machine keeps what it needs, in one place for every tool (the blob commands, the helper, the snapshot tool).

Two kinds, never mixed: **config** (small, what the person chose: the list of stores, named roots; worth backing up) and **cache** (disposable, can be gigabytes: objects, the record cache, the
put log; never worth backing up).  Each goes where the operating system keeps that kind, under the folder name ``git-remote-seafile``:

======  ==========================================================  =================================================
        config                                                      cache
======  ==========================================================  =================================================
Windows ``%APPDATA%\\git-remote-seafile``                            ``%LOCALAPPDATA%\\git-remote-seafile``
macOS   ``~/Library/Application Support/git-remote-seafile``        ``~/Library/Caches/git-remote-seafile``
Linux   ``$XDG_CONFIG_HOME`` or ``~/.config`` / ``git-remote-seafile``  ``$XDG_CACHE_HOME`` or ``~/.cache`` / ``git-remote-seafile``
======  ==========================================================  =================================================

WSL is Linux.  Overrides, first match wins: ``GIT_REMOTE_SEAFILE_CONFIG_DIR`` / ``GIT_REMOTE_SEAFILE_CACHE_DIR`` (that kind only), ``GIT_REMOTE_SEAFILE_HOME`` (both, as ``config/`` and ``cache/``
under it: the single-folder mode, and what tests and probes use).  The credentials file (``~/.git-seafile.json``, ``SEAFILE_TOKEN``, the desktop client's account) is the helper's contract and is
not here.  Nothing else in the package reads ``APPDATA``, ``XDG_*`` or builds a path to ``.config`` or ``.cache`` (``tests/test_appdirs.py`` checks).
"""

from __future__ import annotations

import os
import shutil
import sys
from collections.abc import Mapping
from pathlib import Path

APP = "git-remote-seafile"
ENV_HOME = "GIT_REMOTE_SEAFILE_HOME"
ENV_CONFIG = "GIT_REMOTE_SEAFILE_CONFIG_DIR"
ENV_CACHE = "GIT_REMOTE_SEAFILE_CACHE_DIR"
#: What 0.12 wrote before the folder had one name: the blob commands' config folder.
LEGACY_CONFIG_NAME = "sfblob"
LEGACY_FILES = ("overlay.json", "roots.json")


def _absolute_env(env: Mapping[str, str], name: str) -> "Path | None":
    value = env.get(name)
    return Path(value) if value and os.path.isabs(value) else None        # the XDG rule: a relative value is ignored


def _under(env: Mapping[str, str], kind: str, platform: str, home: Path) -> Path:
    if platform == "win32":
        if kind == "config":
            return (_absolute_env(env, "APPDATA") or home / "AppData" / "Roaming") / APP
        return (_absolute_env(env, "LOCALAPPDATA") or home / "AppData" / "Local") / APP
    if platform == "darwin":
        return home / "Library" / ("Application Support" if kind == "config" else "Caches") / APP
    if kind == "config":
        return (_absolute_env(env, "XDG_CONFIG_HOME") or home / ".config") / APP
    return (_absolute_env(env, "XDG_CACHE_HOME") or home / ".cache") / APP


def _resolve(kind: str, env: "Mapping[str, str] | None", platform: "str | None", home: "Path | None") -> Path:
    env = os.environ if env is None else env
    own = env.get(ENV_CONFIG if kind == "config" else ENV_CACHE)
    if own:
        return Path(own)
    root = env.get(ENV_HOME)
    if root:
        return Path(root) / kind
    return _under(env, kind, sys.platform if platform is None else platform, Path.home() if home is None else home)


def config_dir(env: "Mapping[str, str] | None" = None, platform: "str | None" = None, home: "Path | None" = None) -> Path:
    """The folder of this machine's settings (the list of stores, the named roots)."""
    return _resolve("config", env, platform, home)


def cache_dir(env: "Mapping[str, str] | None" = None, platform: "str | None" = None, home: "Path | None" = None) -> Path:
    """The folder of everything that can be rebuilt: the object cache (``blobs/``), the record cache (``meta/``), the put log."""
    return _resolve("cache", env, platform, home)


def legacy_config_dirs(env: "Mapping[str, str] | None" = None, platform: "str | None" = None, home: "Path | None" = None) -> "list[Path]":
    """Where 0.12 kept the blob commands' config before this module (``sfblob`` under the config base; on Windows it also honoured ``XDG_CONFIG_HOME``)."""
    env = os.environ if env is None else env
    platform = sys.platform if platform is None else platform
    home = Path.home() if home is None else home
    out = []
    xdg = _absolute_env(env, "XDG_CONFIG_HOME")
    if platform == "win32":
        base = _absolute_env(env, "APPDATA") or home / "AppData" / "Roaming"
        out += [xdg / LEGACY_CONFIG_NAME] if xdg else []
        out.append(base / LEGACY_CONFIG_NAME)
    else:
        out.append((xdg or home / ".config") / LEGACY_CONFIG_NAME)
    return out


def adopt_legacy_config(new: Path, legacy: "list[Path]") -> "str | None":
    """If *new* has none of the config files and an old folder has, **copy** them (never move, never delete the old).  Returns the sentence to tell the person, or ``None``."""
    if any((new / n).exists() for n in LEGACY_FILES):
        return None
    for old in legacy:
        found = [n for n in LEGACY_FILES if (old / n).is_file()]
        if not found:
            continue
        try:
            new.mkdir(parents=True, exist_ok=True)
            for n in found:
                shutil.copy2(old / n, new / n)
        except OSError:
            return None                                                  # not writable: keep reading the old place's files by hand; the commands say what they cannot find
        return f"copied the settings of the blob commands from {old} to {new} (the old folder is left as it was; nothing else moved)"
    return None


def describe(env: "Mapping[str, str] | None" = None, platform: "str | None" = None, home: "Path | None" = None) -> "list[tuple[str, str]]":
    """``(what, where)`` rows for ``sfblob status --paths``."""
    env = os.environ if env is None else env
    return [("config", str(config_dir(env, platform, home))),
            ("cache", str(cache_dir(env, platform, home))),
            ("credentials", "SEAFILE_TOKEN, else ~/.git-seafile.json, else the Seafile desktop client's account (not moved by anything here)")]
