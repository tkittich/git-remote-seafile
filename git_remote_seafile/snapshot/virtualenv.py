"""virtualenv.py - whether a folder with a ``pyvenv.cfg`` holds only what a virtualenv, its tools and the packages in it put there.

``python -m venv .`` in a project folder makes the project a virtualenv too, and a default exclude then left the person's own files out of the backup (W696, W700).  Each part is judged by
its own rule; what no rule knows is somebody's file, and the folder is kept.
"""

from __future__ import annotations

import csv
import os
import re
from pathlib import Path

from .. import git_util

#: What a virtualenv's own folder holds (``python -m venv``, virtualenv, uv, conda's venv-style layout).  Anything else in a folder that has a ``pyvenv.cfg`` is somebody's work:
#: ``python -m venv .`` in a project folder puts the config beside ``main.py`` (round 11b, Opus B2: the whole project folder was left out, exit 0).
_ENTRIES = frozenset({
    "bin", "scripts", "lib", "lib64", "include", "share", "etc", "man", "pyvenv.cfg", ".gitignore", "cachedir.tag", ".lock", "__pycache__",
})

#: What lies directly in ``lib``: Python's own folders, and what tools and packages with compiled parts install beside them (nodeenv, Tcl, PyPy).
_LIB = re.compile(r"(?:lib-?)?(?:python|pypy|graalpy|tcl|tk|itcl|tdbc|thread|girepository-)\d.*|site-packages|dist-packages|node_modules|lib-python|lib_pypy|pkgconfig|cmake|udev|systemd|__pycache__"
                  r"|\.DS_Store|.+\.(?:so|dll|dylib|a|la|lib|pyd|pdb|rtl)(?:\.\d+)*", re.IGNORECASE)
#: What tools put into the other folders with no record of it: folder -> the names directly in it.
_KNOWN = {
    "bin": re.compile(r"(?:de)?activate(?:\.(?:bat|ps1|fish|csh|nu|xsh))?|activate_this\.py|(?:node|npm|npx|corepack)(?:\.\w+)?|pydoc(?:\..*)?|__pycache__|\.DS_Store", re.IGNORECASE),
    "include": re.compile(r"(?:python|pypy|graalpy)\d.*|site|node|\.DS_Store", re.IGNORECASE),
    "share": re.compile(r"man|doc|info|licenses|jupyter|python-wheels|systemtap|\.DS_Store", re.IGNORECASE),
    "etc": re.compile(r"jupyter|ipython|\.DS_Store", re.IGNORECASE),
    "man": re.compile(r"man\d\w*|\.DS_Store", re.IGNORECASE),
}
_KNOWN["scripts"] = _KNOWN["bin"]
#: A program that a package manager wrote and that starts a package's own: pip, uv and distlib set ``sys.argv[0]``, setuptools signs with its name.
_LAUNCHER = re.compile(rb"#!.*[/\\](?:python|pypy|graalpy|sh\r?\n).*(?:sys\.argv\[0\] = |EASY-INSTALL)", re.DOTALL)
#: How the programs begin that npm puts beside its own on Windows: for a shell, for cmd and for PowerShell.
_NPM = (b"#!/bin/sh\nbasedir=$(dirname \"$(echo \"$0\"", b"@ECHO off\r\nGOTO start\r\n:find_dp0", b"#!/usr/bin/env pwsh\n$basedir=Split-Path $MyInvocation.MyCommand.Definition -Parent")
#: How a compiled program begins, on Windows, Linux and macOS.
_COMPILED = (b"MZ", b"\x7fELF", b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe", b"!<symlink>")


def _installed(root: Path) -> "set[str]":
    """The files outside ``site-packages`` that the packages say are theirs (``RECORD``, or ``installed-files.txt`` of old ones), below *root*, in lower case."""
    found: "set[str]" = set()
    here = [str(folder).removeprefix("\\\\?\\").replace("\\", "/").lower() + "/" for folder in (root, os.path.realpath(root))]          # Poetry writes whole paths
    for lib in ("lib", "lib64", "Lib"):
        for packages in (root / lib / "site-packages", *(root / lib).glob("[pP]y*/site-packages")):
            for record in (*packages.glob("*.dist-info/RECORD"), *packages.glob("*.egg-info/installed-files.txt")):
                text = record.read_text(encoding="utf-8", errors="replace")
                for row in csv.reader(git_util.lines(text)):
                    name = row[0].replace("\\", "/").rstrip("\r").lower() if row else ""
                    if name.startswith("../"):
                        found.add(re.sub(r"^(?:\.\./)+", "", name))
                    found |= {name[len(start):] for start in here if name.startswith(start)}
    return found


def _made_by_a_tool(entry: "os.DirEntry[str]") -> bool:
    """A program in ``bin`` that nothing records: a link, a compiled one, one that starts a package's, or a hook with no command in it (virtualenvwrapper puts those there to be filled in)."""
    if entry.is_symlink():
        return True
    if not entry.is_file(follow_symlinks=False):
        return False
    with open(entry.path, "rb") as f:
        head = f.read(65536)
    return head.startswith((*_COMPILED, *_NPM)) or _LAUNCHER.match(head) is not None or len(head) < 65536 and all(not line.strip() or line.startswith(b"#") for line in head.split(b"\n"))


def foreign_entries(root: Path) -> "list[str]":
    """The entries of the folder *root* (an ``extended_path``) that no virtualenv makes; empty when it is a pure one.  A folder that cannot be read is not pure."""
    try:
        names = os.listdir(root)
    except OSError:
        return ["(the folder could not be read)"]
    foreign = [n for n in names if n.lower() not in _ENTRIES]
    installed: "set[str] | None" = None
    for name in names:
        part = name.lower()
        if part not in ("lib", "lib64", *_KNOWN):
            continue
        known = _KNOWN.get(part, _LIB)
        try:
            with os.scandir(os.path.join(root, name)) as entries:
                for entry in entries:
                    if known.fullmatch(entry.name):
                        continue
                    if part not in ("lib", "lib64"):
                        if installed is None:
                            installed = _installed(root)
                        below = f"{part}/{entry.name.lower()}"
                        if below in installed or any(path.startswith(f"{below}/") for path in installed):
                            continue
                        if part in ("bin", "scripts") and _made_by_a_tool(entry):
                            continue
                    foreign.append(f"{name}/{entry.name}")
        except (OSError, csv.Error):
            foreign.append(f"{name} (it could not be read)")
    return sorted(foreign)
