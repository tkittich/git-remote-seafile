"""config.py - Git and environment configuration resolution for git-remote-seafile."""

from __future__ import annotations

import sys
from dataclasses import dataclass
from typing import Any

from .url import without_password
from .git_util import (
    get_git_config,
    get_git_config_bool,
    get_git_config_int,
    run_git,
)


def remote_cap_key(remote_name: str | None) -> str | None:
    """The git config key that holds one remote's pack cap, or ``None`` without a remote name.

    ``remote.<name>.seafilegcmaxpackmib``: a refused upload (HTTP 413) is a fact about one
    server's proxy, so what the helper learns is kept beside that remote and not in the
    repository-wide ``seafile.gcmaxpackmib``, which would also lower the cap of every other
    remote and the tail merge's frozen-pack line there (ROADMAP Z31).  A push by URL has no
    name (git hands the helper the URL), and nothing is kept for it.
    """
    if not remote_name or "://" in remote_name or "\n" in remote_name:
        return None
    return f"remote.{remote_name}.seafilegcmaxpackmib"


def _compared(url: str) -> str:
    """Without a login: a command's own address has none by now, and git's configuration may still hold it (W711)."""
    return without_password(url.strip()).rstrip("/")


def remote_name_for_url(url: str) -> str | None:
    """The name of the configured remote whose URL is *url*, for commands given only a URL."""
    if not url:
        return None
    out, _err, code = run_git(["config", "--get-regexp", r"^remote\..*\.url$"])
    if code != 0:
        return None
    wanted = _compared(url)
    names: list[str] = []
    for line in out.decode("utf-8", errors="replace").replace("\r\n", "\n").split("\n"):
        key, _, value = line.partition(" ")
        if key.startswith("remote.") and key.endswith(".url"):
            name = key[len("remote."):-len(".url")]
            if _compared(value) == wanted:
                return name
            names.append(name)
    # Git rewrites a remote's URL by ``url.<base>.insteadOf`` before it reaches the helper, so a
    # command given the spelling the helper sees must find the remote that was configured with the
    # other one (ROADMAP G8.2: its learned pack cap was missed and a 413 repeated).
    for name in names:
        rewritten, _err, code = run_git(["ls-remote", "--get-url", name])
        if code == 0 and _compared(rewritten.decode("utf-8", errors="replace")) == wanted:
            return name
    return None


#: A pack at least this fraction of the size cap counts as full and is left
#: where it stands by the tail merge.  The cap itself cannot be the freeze
#: line: ``pack-objects --max-pack-size`` stops *before* exceeding the cap, so
#: a full pack is always a little under it and would look movable forever.
FREEZE_FRACTION = 0.5

__all__ = [
    "RemoteConfig",
    "get_git_config",
    "get_git_config_bool",
    "get_git_config_int",
]


@dataclass(frozen=True)
class RemoteConfig:
    """Resolved configuration for a remote Seafile session."""

    gc_threshold: int
    # Defaults at the dataclass level too, so constructing a config directly
    # (tests, embedded callers) never needs to know every knob.
    #: The largest pack the helper writes (``pack-objects --max-pack-size``),
    #: for pushes, tail merges and full gc alike.  Seafile deployments cap a
    #: single request -- measured on one server: 1.75 GiB accepted, 2 GiB reset --
    #: and an uncapped merge produced a pack the server would not take.  A file
    #: of 1 GiB or more is uploaded in Content-Range chunks, which is what lets
    #: one object larger than the cap through as a single larger pack.
    gc_max_pack_mib: int = 1024

    @property
    def freeze_bytes(self) -> int:
        """Packs at or above this size are left alone by the tail merge."""
        return int(self.gc_max_pack_mib * 1024 * 1024 * FREEZE_FRACTION)

    @property
    def max_pack_bytes(self) -> int:
        """The size cap handed to ``--max-pack-size``."""
        return self.gc_max_pack_mib * 1024 * 1024

    @classmethod
    def load(cls, remote_name: str | None = None) -> RemoteConfig:
        """Load configuration from Git config with documented defaults.

        *remote_name* is the remote this session talks to: its own pack cap
        (:func:`remote_cap_key`) wins over ``seafile.gcmaxpackmib``.

        Values are used as the user sets them, except where they would defeat
        the mechanism outright: a sub-1 gc threshold or pack size falls back to
        the documented default with a warning instead of being honored -- the
        config is a way to tune the tool, not to switch it off.
        """
        values: dict[str, Any] = {
            "gc_threshold": get_git_config_int("seafile.gcthreshold", 20),
            # Per-pack freeze threshold for the tail merge: packs at or above
            # this size are left where they stand, so each cycle moves only the
            # small new packs and cost stays bounded regardless of history.
            "gc_max_pack_mib": get_git_config_int("seafile.gcmaxpackmib", 1024),
        }
        cap_key = "seafile.gcmaxpackmib"
        per_remote = remote_cap_key(remote_name)
        if per_remote is not None and get_git_config(per_remote) is not None:
            cap_key = per_remote
            values["gc_max_pack_mib"] = get_git_config_int(per_remote, values["gc_max_pack_mib"])

        fallbacks: list[str] = []
        if values["gc_threshold"] < 1:
            fallbacks.append(f"seafile.gcthreshold={values['gc_threshold']} -> 20")
            values["gc_threshold"] = 20
        # A sub-1 MiB freeze threshold would make every pack -- including old,
        # large consolidated ones -- movable, defeating the bounded-cost design.
        if values["gc_max_pack_mib"] < 1:
            fallbacks.append(f"{cap_key}={values['gc_max_pack_mib']} -> 1024")
            values["gc_max_pack_mib"] = 1024
        if fallbacks:
            sys.stderr.write(
                "Warning: implausible seafile.* config ignored ("
                + "; ".join(fallbacks)
                + ").\n"
            )
            sys.stderr.flush()

        return cls(**values)
