"""soak_child.py - run ``sfblob`` with a kill planted at the Nth HTTP request (a helper of soak_blob.py).

    SOAK_KILL_AT=7 SOAK_KILL_WHEN=after python tools/soak_child.py put --pin p file

The process ends hard (``os._exit(137)``, no cleanup, no ``finally``) at the Nth request any ``requests`` session makes:
``before`` the request is sent, or ``after`` the reply came back and before the caller saw it (the lost-reply case).  A timer
kill lands mostly in interpreter start-up; this lands at a chosen point of the command's own request sequence, so every
point of a ``put`` or a ``pin`` can be hit, and a run is repeatable.  Exit 137 means "killed here".  When the command
makes fewer than N requests it simply finishes.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def _plant() -> None:
    limit = int(os.environ.get("SOAK_KILL_AT", "0") or 0)
    if limit <= 0:
        return
    when = os.environ.get("SOAK_KILL_WHEN", "before")
    import requests

    real = requests.Session.request
    count = {"n": 0}

    def counted(self, method, url, *args, **kwargs):
        count["n"] += 1
        if count["n"] == limit and when == "before":
            os._exit(137)
        reply = real(self, method, url, *args, **kwargs)
        if count["n"] == limit and when == "after":
            os._exit(137)
        return reply

    requests.Session.request = counted  # type: ignore[method-assign]


if __name__ == "__main__":
    _plant()
    from git_remote_seafile.blob.cli import main  # type: ignore[import-not-found]  # removed in 0.12 with the 0.11 commands; soak_blob.py has not been moved over

    sys.exit(main())
