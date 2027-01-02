"""The constants and the error that every module of the snapshot tool shares."""

from __future__ import annotations


DEFAULT_BRANCH = "snapshot"
DELETER = "seafile-snapshot.git"

#: How old an unparseable lock file must be before it is reclaimed: a live run
#: writes its identity immediately after creating the file, so a fresh one may
#: simply be mid-write.
_UNPARSEABLE_LOCK_GRACE_SECONDS = 30.0

RECOMMENDED_EXCLUDES = (
    "node_modules",
    "venv",
    ".venv",
    "__pycache__",
    "*.pyc",
    "dist",
    "build",
)


class SnapshotError(RuntimeError):
    """A failure the operator can act on.  *http_status*: what the server answered, when that is what failed (a caller decides by it, never by the words)."""

    def __init__(self, *args: object, http_status: "int | None" = None) -> None:
        super().__init__(*args)
        self.http_status = http_status


def package_errors() -> "tuple[type[Exception], ...]":
    """What the tool and the package raise with words for a person.  Anything else is a bug, and its traceback is wanted."""
    import requests

    from .. import client_base, fence2, repolog, upgrade2
    return (SnapshotError, client_base.SeafileAPIError, client_base.SeafileAuthError, repolog.LogError, upgrade2.UpgradeError, fence2.WorkWaiting, requests.RequestException)


def repo_of(base: str) -> str:
    """The repository's path, from the payload folder's path that ``payload_location`` gives."""
    return base[: -len("/payload")] if base.endswith("/payload") else base


def tool_version() -> str:
    try:
        from git_remote_seafile import __version__
    except Exception:  # a copy of this file run on its own
        return "unknown"
    return str(__version__)
