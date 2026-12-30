"""git-remote-seafile - Transparent Git remote helper for Seafile servers."""

from __future__ import annotations

import os
import sys

# The advertised minimum. Python 3.9 reached end of life in October 2025;
# supporting it would mean testing a variant of the release matrix that nobody
# should run. The check below fails at import time so a source checkout (which
# never consults requires-python) refuses loudly instead of raising a cryptic
# AttributeError mid-operation.
MINIMUM_PYTHON: tuple[int, int] = (3, 10)


def check_python_version(version_info: tuple[int, int] | None = None) -> None:
    """Raise ``RuntimeError`` if the interpreter is below the supported minimum.

    ``version_info`` defaults to the running interpreter. A two-element
    ``(major, minor)`` tuple may be passed explicitly so the check is testable
    without re-launching an older interpreter.
    """
    if version_info is None:
        current = tuple(sys.version_info[:2])
        human = sys.version.split()[0]
    else:
        current = tuple(version_info[:2])
        human = ".".join(str(part) for part in current)

    if current < MINIMUM_PYTHON:
        minimum = ".".join(str(part) for part in MINIMUM_PYTHON)
        raise RuntimeError(
            f"git-remote-seafile requires Python {minimum} or newer "
            f"(running {human}). Python 3.9 and older are not supported: "
            "3.9 reached end of life in October 2025."
        )


# Enforced at import time so a source checkout fails loudly and immediately
# instead of raising a cryptic AttributeError in the middle of a git operation.
check_python_version()

# Windows looks for a program in the current folder before PATH, and git starts the helper in the worktree: a ``git.exe`` that somebody committed ran at the next ``git fetch`` (W741).
# Here, because every way into the tool imports the package first; what it starts inherits it.
# An empty entry of PATH (``;;``) means the current folder too.  The user's own hooks get the environment as it was (``STARTED_WITH``): there git decides, not this tool.
STARTED_WITH: "dict[str, str | None]" = {}
if os.name == "nt":
    STARTED_WITH.update((name, os.environ.get(name)) for name in ("NODEFAULTCURRENTDIRECTORYINEXEPATH", "PATH"))          # in capitals, as ``os.environ`` keeps them
    os.environ["NoDefaultCurrentDirectoryInExePath"] = "1"
    os.environ["PATH"] = os.pathsep.join(entry for entry in os.environ.get("PATH", "").split(os.pathsep) if entry.strip(' "'))

__version__ = "0.12.0rc12"
