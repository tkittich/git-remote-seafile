"""The commands of the overlay store (BLOB_FOR_A_PERSON.md section 3, draft 12; names: BLOB_NAMES.md).

These are ``sfblob``'s commands.  Every effect on the machine goes through a ``Machine`` (home, shell flavor, config folder, how a store is opened), so the tests run the real commands on the stub with no network and no real home folder.

Refusals are ``Refusal(code, reason, hint, exit_code)``: plain output is ``Error: <reason>`` and ``Hint: <hint>`` (the hint is a command that works), ``--json`` is one document with ``"schema": 1``
and ``"ok": false``.  Exit codes: 0 done, 1 a refusal, 2 a usage error, 4 a part of a ``get`` could not be restored."""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TextIO

import requests

from .. import __version__, utf8_mode
from ..client import SeafileAPIError, SeafileAuthError, SeafileConnectionError
from ..report import stderr_may_close
from ..url import AddressParser, refuse_address, store_address
from . import format_v1 as fmt
from . import names
from .names import NamesError
from .overlay_session import (CONFIG_FILE, EXIT_REFUSED, Access, Refusal, Session, _n, library_access, load_config, open_address, open_session, read_warning,  # noqa: F401
                              require_write, session_of)
from .store import StoreError, StoreTransportError, lost_connection
from . import overlay_hk as hk_mod  # noqa: F401  (read through this module by tests and callers)
from .overlay_put import OverlayWriter  # noqa: F401  (the probes use it)
from .cli_change import (cmd_delete, cmd_undo)  # noqa: F401
from .cli_common import (EXIT_PARTIAL, EXIT_TRANSPORT, EXIT_USAGE, Machine, Printer, STORE_SETTINGS, _AGE, _DURATION, _SUBSET, _ask, _ask_on_a_terminal, _candidates, _me, _modifier_of, _name_of, _pure, _quota_full, _quote, _save, _setting_now, _sha256, _show_wait, _size, _store_made_by_011, _view_at, _what, _who_wrote, account_of, default_label, parse_duration)  # noqa: F401
from .cli_put import (_Plan, _already_there, _check_child, _excluded, _hides, _is_place, _plan_put, _put_in_flight, anchor_len, cmd_put, replaced_versions)  # noqa: F401
from .cli_read import (_Target, _destination, _fetch, _ls_history, _prefetch_small, _resolve, _restore_rel, paths_under as _under, cmd_cat, cmd_get, cmd_ls)  # noqa: F401
from .cli_setup import (cmd_config, cmd_free, cmd_init, cmd_migrate, cmd_root)  # noqa: F401
from .cli_status import (_address_011, _paths, _repair, _staging, _store_status, _subset_of, _verify, cmd_status)  # noqa: F401


# ---- main ---------------------------------------------------------------------------------------------------------------------------------------------
#: The options every command takes, before the command or after it (``--store`` alone takes a value: ``_typed_verb`` skips it).
def _add_common(ap: argparse.ArgumentParser, after_the_verb: bool) -> None:
    """After the verb an option that is not typed is left out (``SUPPRESS``), or it would overwrite the one typed before the verb."""
    unset: "dict[str, Any]" = {"default": argparse.SUPPRESS} if after_the_verb else {}
    ap.add_argument("--store", metavar="NAME", **unset)
    ap.add_argument("--json", action="store_true", **unset)
    ap.add_argument("--dry-run", action="store_true", **unset)


def _typed_verb(argv: "list[str]") -> str:
    """The command word, past any common option typed before it."""
    words = iter(argv)
    for word in words:
        if word == "--store":
            next(words, None)
        elif not word.startswith("-"):
            return word
    return ""


def _parsed_line(argv: "list[str]") -> argparse.Namespace:
    parser = _parser()
    args = parser.parse_args(argv)
    refuse_address(parser, [word for name in ("name", "folder", "paths", "path", "output", "store") for word in _words(getattr(args, name, None))])
    return args


def _words(value: object) -> "list[str]":
    return [str(word) for word in value] if isinstance(value, list) else [] if value is None else [str(value)]


def _parser() -> argparse.ArgumentParser:
    ap = AddressParser(prog="sfblob", description="Store files and get them back.")
    ap.add_argument("--version", action="version", version=f"sfblob {__version__}")
    _add_common(ap, False)
    common = AddressParser(add_help=False)
    _add_common(common, True)
    sub = ap.add_subparsers(dest="verb", required=True)
    a = sub.add_parser("init", parents=[common], help="set up a store on this machine (--remove forgets one here)")
    a.add_argument("address", nargs="?", type=store_address, help="seafile://LIBRARY/FOLDER; with --remove the store's name will do")
    a.add_argument("--remove", action="store_true", help="forget the store on this machine; nothing in the library is changed")
    for verb, words in (("upgrade", "bring a store made by 0.11 up to date (names what it holds under migrated/; frees nothing)"),):
        a = sub.add_parser(verb, parents=[common], help=words)
        a.add_argument("--record", metavar="FILE", action="append", default=[], help="a record file of 0.11 (put --record) that names files")
        a.add_argument("--no-backup", action="store_true", help="do not copy the store's folder first: then only the library's history can take this back")
        a.add_argument("--forget-pins", action="store_true", help="afterwards remove 0.11's pins whose files all have a name now (a pinned store is never freed)")
        a.add_argument("--name-all", action="store_true", help="also name every object nothing names yet (for a store already stopped for 0.11 whose last naming pass did not finish)")
        a.add_argument("--yes", action="store_true")
    a = sub.add_parser("root", parents=[common], help="make a folder a root: one name on every machine")
    a.add_argument("name")
    a.add_argument("folder", nargs="?")
    a.add_argument("--remove", action="store_true")
    a = sub.add_parser("put", parents=[common], help="store files and folders")
    a.add_argument("paths", nargs="+")
    a.add_argument("--exclude", metavar="PATTERN", action="append", default=[])
    a.add_argument("--rehash", action="store_true", help="read every file again, also one that looks unchanged")
    a = sub.add_parser("get", parents=[common], help="restore what you put")
    a.add_argument("paths", nargs="+", help="paths or stored names; or sha256:HEX references, with -o")
    a.add_argument("-o", "--output", metavar="DIR", default=None, help="put the copies here; - writes one file to standard output")
    a.add_argument("--overwrite", action="store_true")
    a.add_argument("--at", metavar="ID|AGE|DATE", default=None)
    a = sub.add_parser("delete", parents=[common], help="hide paths now and free their bytes after the wait")
    a.add_argument("paths", nargs="*")
    a.add_argument("--at", metavar="ID", default=None)
    a.add_argument("--yes", action="store_true")
    a = sub.add_parser("undo", parents=[common], help="bring back what delete hid, until its undo date")
    a.add_argument("paths", nargs="*")
    a.add_argument("--at", metavar="ID", default=None)
    a = sub.add_parser("config", parents=[common], help="show or change a setting of a store")
    a.add_argument("name", nargs="?")
    a.add_argument("value", nargs="?")
    sub.add_parser("free", parents=[common], help="free the space of what is deleted, now (run after run)")
    a = sub.add_parser("status", parents=[common], help="how every store is, and what to do next")
    a.add_argument("--verify", action="store_true", help="is every stored object listed at its size? (no bytes are read)")
    a.add_argument("--deep", action="store_true", help="also read the bytes of every object and hash them")
    a.add_argument("--subset", metavar="K/N", default=None, help="verify only the K-th of N parts of the objects (a big store: one part a day)")
    a.add_argument("--repair", action="store_true")
    a.add_argument("--accept-revert", action="store_true")
    a.add_argument("--yes", action="store_true")
    a = sub.add_parser("cat", parents=[common], help="write one stored file to standard output (the same as get NAME -o -)")
    a.add_argument("paths", nargs="+", help="a path, a stored name or a sha256:HEX reference")
    a.add_argument("--at", metavar="ID|AGE|DATE", default=None)
    a = sub.add_parser("ls", parents=[common], help="list what is stored")
    a.add_argument("path", nargs="?")
    a.add_argument("--deleted", action="store_true")
    a.add_argument("--history", action="store_true")
    a.add_argument("--at", metavar="ID|AGE|DATE", default=None)
    return ap


@dataclass(frozen=True)
class Command:
    """What a command promises; ``run`` enforces it for every one, so no command tests these flags for safety itself."""
    run: "Callable[[Machine, Printer, argparse.Namespace], int]"
    dry_run: bool = True            # it has a dry run, which writes nothing (``client.WriteRefused`` stops a write it forgot); otherwise ``--dry-run`` is refused


COMMANDS = {"init": Command(cmd_init), "upgrade": Command(cmd_migrate), "free": Command(cmd_free, dry_run=False), "root": Command(cmd_root), "put": Command(cmd_put), "get": Command(cmd_get),
            "cat": Command(cmd_cat, dry_run=False),
            "delete": Command(cmd_delete), "undo": Command(cmd_undo), "config": Command(cmd_config), "status": Command(cmd_status), "ls": Command(cmd_ls, dry_run=False)}


VERBS = tuple(COMMANDS)


#: 0.11's verbs that are gone, and what to type now: a script that still uses one is told.
REMOVED_VERBS = {
    "verify": "`sfblob status --verify` checks that every stored file is listed at its size (add --deep to read and hash its bytes)",
    "gc": "`sfblob free` frees what `sfblob delete` hid, once the wait has passed",
    "pin": "there are no pins: nothing is freed unless you `sfblob delete` it",
    "unpin": "there are no pins: nothing is freed unless you `sfblob delete` it",
    "path": "`sfblob get sha256:... -o PATH` fetches a reference",
    "exists": "`sfblob ls NAME` says what the store holds",
    "stat": "`sfblob ls NAME` says what the store holds",
    "usage": "`sfblob status` shows the size",
    "cache": "there is no cache command: the cache keeps itself within bounds",
    "log": "`sfblob ls --history PATH` shows the history",
    "payload-record": "there is no payload record: a snapshot's large files belong to its repository",
}


def _hashes(args: argparse.Namespace) -> bool:
    return any(x.startswith("sha256:") for x in args.paths)


#: ``(verb, when, the options that then do nothing, what to say)``: a typed option that cannot take effect is refused, in one place (scan G6: each was accepted and dropped).
NOT_WITH: "tuple[tuple[str, Callable[[argparse.Namespace], Any], tuple[str, ...], str], ...]" = (
    ("undo", lambda a: a.at, ("paths",), "--at ID undoes that delete, so it takes no {}: give one or the other"),
    ("ls", lambda a: a.deleted, ("path", "history", "at"), "--deleted lists what can still be undone, and takes no {}"),
    ("get", _hashes, ("at", "overwrite"), "a sha256: reference names the bytes themselves, and takes no {}"),
    ("cat", _hashes, ("at",), "a sha256: reference names the bytes themselves, and takes no {}"),
)


def _refuse_what_would_be_ignored(args: argparse.Namespace) -> None:
    for verb, when, options, words in NOT_WITH:
        if args.verb != verb or not when(args):
            continue
        typed = [name for name in options if getattr(args, name, None) not in (None, False, "", [])]
        if typed:
            named = ", ".join(name if name in ("path", "paths") else "--" + name.replace("_", "-") for name in typed)
            raise Refusal("usage", words.format(named), f"sfblob {verb} --help", EXIT_USAGE)


def _known_store(m: Machine, name: "str | None") -> str:
    """*name* when this machine has a store of that name, else ``""`` (also when the list of stores cannot be read: the command says that itself)."""
    if not name:
        return ""
    try:
        return name if name in load_config(m)["stores"] else ""
    except Refusal:
        return ""


def _typed_store(argv: "list[str]") -> "str | None":
    """``--store`` as typed, for what is said before the command line is read."""
    for word, after in zip(argv, [*argv[1:], None], strict=True):
        if word == "--store":
            return after
        if word.startswith("--store="):
            return word.partition("=")[2]
    return None


def run(argv: "list[str]", m: Machine, out: "TextIO | None" = None, err: "TextIO | None" = None) -> int:
    out, err = out or sys.stdout, err or sys.stderr
    typed = _typed_verb(argv)
    if typed in REMOVED_VERBS:
        instead = names.with_store(REMOVED_VERBS[typed], _known_store(m, _typed_store(argv)))
        err.write(f"Error: `sfblob {typed}` was removed in 0.12: {instead} (UPGRADING.md, Coming from 0.11)\n")
        return EXIT_USAGE
    try:
        args = _parsed_line(argv)
    except SystemExit as exc:
        return EXIT_USAGE if exc.code else 0
    p = Printer(bool(args.json), out, err)
    p.typed_store = lambda: _known_store(m, args.store)          # asked when something is said: ``init --store NAME`` makes the store while it runs
    try:
        command = COMMANDS[args.verb]
        if args.dry_run and not command.dry_run:
            raise Refusal("no-dry-run", f"`{args.verb}` has no --dry-run: nothing was done", "`sfblob status` shows what is due to be freed" if args.verb == "free" else f"run `sfblob {args.verb}` without --dry-run", EXIT_USAGE)
        _refuse_what_would_be_ignored(args)
        m.dry_run = bool(args.dry_run)
        code = command.run(m, p, args)
        if code == 0 and p.view_incomplete:          # every way out of ls, get and cat, including a search or a dry run
            code = EXIT_PARTIAL
        for why in sorted({m.no_cache, *(c.blind for c in m.open_caches)} - {""}):
            p.note(f"Warning: this machine cannot check whether the library was reverted: {why}")
        p.finish(code)
        return code
    except Refusal as r:
        if p.view_incomplete and r.code == "not-found":
            r = Refusal("incomplete-view", "cannot confirm whether that name is stored in the unreadable history", "sfblob status")
        if not r.diagnosed and lost_connection(r):      # a handler worded it: the exit is still the network's
            r = Refusal("transport", r.reason, "check your network connection and run the same command again", EXIT_TRANSPORT)
        p.refusal(r)
        return r.exit_code
    except NamesError as exc:
        p.refusal(Refusal("name", str(exc), exc.hint))
        return EXIT_REFUSED
    except SeafileAuthError as exc:          # it is no SeafileAPIError, and a new user's first command ended in a traceback
        p.refusal(Refusal("login", str(exc), "git-remote-seafile login"))
        return EXIT_REFUSED
    except (SeafileConnectionError, StoreTransportError, requests.RequestException) as exc:
        p.refusal(Refusal("transport", f"the connection failed: {exc}", "check your network connection and run the same command again", EXIT_TRANSPORT))
        return EXIT_TRANSPORT
    except fmt.FormatError as exc:
        p.refusal(Refusal("format", f"this does not fit the store's format: {exc}", "see `sfblob config` for the limits"))
        return EXIT_REFUSED
    except (StoreError, SeafileAPIError) as exc:
        if lost_connection(exc):
            p.refusal(Refusal("transport", f"the connection failed: {exc}", "check your network connection and run the same command again", EXIT_TRANSPORT))
            return EXIT_TRANSPORT
        p.refusal(Refusal("store", str(exc)))
        return EXIT_REFUSED
    except OSError as exc:                              # this machine's own files: locked, gone, no space.  After the network's clauses: their errors are OSErrors too
        p.refusal(Refusal("local", f"a file on this machine could not be used: {exc}", "close what holds it or check the folder, then run the same command again"))
        return EXIT_REFUSED
    except KeyboardInterrupt:
        p.refusal(Refusal("interrupted", "interrupted", "run the same command again: what was already stored is kept", 130))
        return 130
    finally:
        while m.open_caches:
            m.open_caches.pop().close()


def _libraries_here() -> "list[str]":
    """The libraries the stored login can see (``GET /api2/repos/``), by name; empty when there is no login or no answer."""
    from ..client import SeafileClient
    try:
        client = SeafileClient()
        resp = client.session.get(f"{client.server_url}/api2/repos/", timeout=client.timeout)
        rows = resp.json() if resp.status_code == 200 else []
    except Exception:  # noqa: BLE001 - a listing is a convenience
        return []
    return sorted(str(r.get("name")) for r in rows if isinstance(r, dict) and r.get("name") and not r.get("encrypted"))


def _git_config_here(key: str) -> "str | None":
    from ..git_util import get_git_config
    return get_git_config(key)


def machine_here() -> Machine:
    """The real machine: home, the config and cache folders, a terminal to ask on, the account, the WSL mounts."""
    from .. import appdirs
    home = str(Path.home())
    cfg = appdirs.config_dir()
    said = appdirs.adopt_legacy_config(cfg, appdirs.legacy_config_dirs())
    if said:
        sys.stderr.write(f"Note: {said}\n")
    mounts: "dict[str, str] | None" = None
    if os.name != "nt" and Path("/proc/mounts").exists():
        try:
            mounts = names.parse_wsl_mounts(Path("/proc/mounts").read_text(encoding="utf-8", errors="replace")) or None
        except OSError:
            mounts = None
    return Machine(git_config=_git_config_here, home=home, config_dir=cfg, cache_dir=appdirs.cache_dir() / "meta", wsl_mounts=mounts, libraries=_libraries_here,
                   confirm=_ask_on_a_terminal if (sys.stdin is not None and sys.stdin.isatty()) else None)


@stderr_may_close()
def main(argv: "list[str] | None" = None) -> int:
    if argv is None:
        utf8_mode.restart_if_needed(refuse=True)
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(errors="replace")
    return run(list(sys.argv[1:] if argv is None else argv), machine_here())


if __name__ == "__main__":
    raise SystemExit(main())
