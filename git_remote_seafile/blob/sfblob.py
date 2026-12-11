"""``sfblob``: the dispatcher of the switch.

* ``sfblob raw ...`` runs **0.11's command line unchanged** (``cli.main``): every 0.11 verb and flag, and the 0.11 tests that call it.
* The ten verbs of the overlay store (``init``, ``root``, ``put``, ``get``, ``ls``, ``delete``, ``undo``, ``free``, ``status``, ``config``) run ``overlay_cli``.
* Any other word is a 0.11 verb typed without ``raw``: it runs as 0.11 would, after one line that says where it lives now.
* ``sfblob raw gc`` **refuses on an overlay store**: 0.11's scan would call every object a layer names unused.

The console script ``sfblob`` still points at ``cli:main``: pointing it here (``pyproject.toml``, ``tests/test_entry_points.py``, ``README.md``, ``BLOB_GUIDE.md``, ``CLI.md``) is the release switch, made when
the maintainer says so.  Until then ``python -m git_remote_seafile.blob.sfblob`` is the same program."""

from __future__ import annotations

import json
import sys

from . import cli, overlay_cli

NEW_VERBS = frozenset(overlay_cli.COMMANDS)

HELP = """usage: sfblob <command> [args]

Store large files in a Seafile library and get them back exact.

  init ADDRESS          connect a Seafile library (seafile://LIBRARY/FOLDER)
  put PATH...           store files and folders (keeps history)
  ls [PATH | TEXT]      list stored files, or search by name
  get PATH... [-o DIR]  restore files to their place (or into DIR)
  delete PATH...        hide files now; free their space after the wait
  undo [PATH]           bring back a recent delete before its undo date
  free                  free the space of what is deleted, now
  root NAME [FOLDER]    name a folder the same on every machine
  status                show stores, sizes, pending deletes, and health
  config [NAME [VALUE]] view or change store settings (wait, housekeeping)

Common flags: --store NAME  --dry-run  --json  |  sfblob raw ...  runs the 0.11 commands (deprecated; may be removed in 0.13)
"""


_OPTIONS_WITH_A_VALUE = ("--store", "--cache-dir", "--jobs")


def _first_word(args: "list[str]") -> "str | None":
    """The command word of a 0.11 command line, past the flags 0.11 allows before it (``--store URL gc``): round 27 (Gemini 4.2.3) the refusal for ``gc`` only looked at the first token."""
    i = 0
    while i < len(args):
        a = args[i]
        if a in _OPTIONS_WITH_A_VALUE:
            i += 2
        elif a.startswith("-"):
            i += 1
        else:
            return a
    return None


def _overlay_store_refusal(args: "list[str]") -> "str | None":
    """For ``raw gc``: the refusal when the store holds an overlay (``layers/`` or ``pending/``), else ``None`` (and 0.11 goes on as ever)."""
    given = None
    for i, a in enumerate(args):
        if a == "--store" and i + 1 < len(args):
            given = args[i + 1]
        elif a.startswith("--store="):
            given = a.split("=", 1)[1]
    try:
        url = cli.store_url(given)
    except cli.UsageError:  # no store named: 0.11 says so in its own words
        return None
    try:
        base = cli.open_store(url, None)
        names = {str(e.get("name", "")) for e in base._list(base.root)}
    except Exception as exc:  # noqa: BLE001 - not knowing is not "no": gc must not run on an overlay store
        return f"could not look whether this is an overlay store, so gc was not run: {exc}"
    if "layers" in names or "pending" in names:
        return ("this store is an overlay store: 0.11's gc would call every object a layer names unused. "
                "space is freed by the store's own housekeeping, which runs by itself after a put or a delete, and from a plain `sfblob status`, once `sfblob config housekeeping auto` is set (`sfblob status` shows what is waiting)")
    return None


def main(argv: "list[str] | None" = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("-h", "--help"):
        sys.stdout.write(HELP) if args else sys.stderr.write(HELP)
        return 0 if args else 2
    verb = args[0]
    if verb == "--version":
        return cli.main(args)
    rest = args[1:] if verb == "raw" else args                        # a bare ``gc`` is a 0.11 verb typed without ``raw``: the same refusal applies
    if _first_word(rest) == "gc":
        why = _overlay_store_refusal(rest)
        if why:
            sys.stderr.write(f"Error: {why}\n")
            if "--json" in rest:                                       # one document also for a refusal made here
                sys.stdout.write(json.dumps({"schema": 1, "ok": False, "code": "overlay-store", "reason": why, "hint": "sfblob status"}, sort_keys=True) + "\n")
            return 1
    if verb == "raw":
        return cli.main(args[1:])
    if verb in NEW_VERBS:
        return overlay_cli.main(args)
    if verb.startswith("-"):
        word = _first_word(args)
        if word == "raw":
            return cli.main([a for i, a in enumerate(args) if i != args.index("raw")])
        if word in NEW_VERBS:                                       # the new commands take options after the command; a 0.11 line must not run one by accident (decided 2026-12-03)
            at = args.index(word)
            sys.stderr.write(f"Error: options go after the command\nHint: sfblob {' '.join([word, *args[:at], *args[at + 1:]])}   (0.11's own `{word}` is `sfblob raw ... {word}`)\n")
            return 2
        if word is None:
            sys.stderr.write(f"Error: {verb} is not an option of sfblob\nHint: sfblob --help\n")
            return 2
        sys.stderr.write(f"Note: `{word}` is a 0.11 command; it lives under `sfblob raw` now\n")
        return cli.main(args)                                       # a command only 0.11 has: its own option order still works
    sys.stderr.write(f"Note: `{verb}` is a 0.11 command; it lives under `sfblob raw {verb}` now\n")
    return cli.main(args)


if __name__ == "__main__":
    raise SystemExit(main())
