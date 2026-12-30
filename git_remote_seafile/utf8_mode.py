"""Every command that hands names to git or to the disk runs in Python's UTF-8 mode (POSIX): :func:`restart_if_needed`, the first thing each entry point does."""

from __future__ import annotations

import codecs
import os
import sys

#: Set across the restart below; holds the PYTHONUTF8 the caller had.
_RESTART = "GRS_UTF8_RESTART"


def restart_if_needed(*, refuse: bool) -> None:
    """Start again in Python's UTF-8 mode when this process cannot name what is not ASCII.

    With a file system encoding that is not UTF-8 (ASCII in the C locale with UTF-8 mode and locale coercion off, or a Latin-1 locale) a branch such as ``caf\\u00e9`` cannot be handed to
    git: every push of it was rejected with "'ascii' codec can't encode" (EDGE_CASES E6).  A snapshot left such files out, and dropped the ones it had stored, with exit 0: git names them in
    UTF-8 and the disk was asked for them in Latin-1 (W768).  Restarted rather than patched at each call, so that every path that carries a name is covered.  Before anything is read from
    stdin.  The caller's own PYTHONUTF8 is put back for the processes this one starts.

    *refuse*: a command whose names are files.  Where the mode cannot be had it ends here, before the first write; a push of ASCII names is only warned."""
    utf8 = codecs.lookup(sys.getfilesystemencoding()).name == "utf-8"
    before = os.environ.pop(_RESTART, None)
    if before is not None:
        if before:
            os.environ["PYTHONUTF8"] = before
        else:
            os.environ.pop("PYTHONUTF8", None)
        if not utf8:      # "-X utf8=0" on the interpreter's own command line wins over the variable
            _without_it("UTF-8 mode could not be switched on", "Start Python without '-X utf8=0', '-E' and '-I'", refuse)
        return
    # Latin-1 and the like as well as ASCII: git gets the wrong bytes for the name.
    if os.name != "posix" or utf8:
        return
    env = dict(os.environ)
    env[_RESTART] = env.get("PYTHONUTF8", "")
    env["PYTHONUTF8"] = "1"
    try:
        os.execve(sys.executable, [sys.executable, *sys.orig_argv[1:]], env)
    except OSError as ex:
        _without_it(f"could not restart in UTF-8 mode ({ex})", "Set PYTHONUTF8=1", refuse)


def _without_it(why: str, cure: str, refuse: bool) -> None:
    if refuse:
        sys.stderr.write(f"Error: {why}, and in this locale a file whose name has non-ASCII characters would be left out or stored under another name, so nothing was done. {cure}.\n")
        raise SystemExit(1)
    sys.stderr.write(f"Warning: {why}; a branch or tag with non-ASCII characters cannot be pushed in this locale. {cure}.\n")
