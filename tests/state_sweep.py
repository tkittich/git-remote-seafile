"""Every command in every situation: an account that may only read, a token that is refused, a full quota, a library that is empty, an answer that is a sign-in page, a source folder that is gone ...

The commands and what must not be lost are those of ``damage_sweep``.  For each pair the situation is made, the command is run and judged, the situation is ended, and nothing that was stored
may be missing; a command that failed must then work.  What is a violation:

* **crash**: a Python traceback;
* **mute**: it failed without a word;
* **silent**: exit 0, and it did not do what it is for;
* **lost**: something that was stored is gone;
* **wedged**: the situation is over and the command still fails;
* **slow**: it took more than two minutes.

``python tests/state_sweep.py [-j N] [--table FILE] [kind[/command[/situation]] ...]``; *FILE* gets what every command said, for a person to read: whether the words are right is not judged here.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import pathlib
import re
import sys
import time
from typing import Any, Callable

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import damage_sweep as ds  # noqa: E402
import e2e_harness  # noqa: E402
import failure_sweep as fs  # noqa: E402
from failure_sweep import World  # noqa: E402

#: what the server answers instead, or None: (method, path) -> (status, body)
Answer = Callable[[str, str], "tuple[int, bytes] | None"]
_answer: "list[Answer]" = []
PAGE = b"<!DOCTYPE html><html><body>Please sign in to the network</body></html>"


def _changes(method: str, path: str) -> bool:
    return method != "GET" or "upload-link" in path or "update-link" in path


def _refuse(status: int, body: bytes, when: "Callable[[str, str], bool]" = lambda method, path: True) -> Answer:
    return lambda method, path: (status, body) if when(method, path) else None


SERVER: "dict[str, Answer]" = {
    "read_only": _refuse(403, b'{"error_msg": "Permission denied."}', _changes),
    "token_refused": _refuse(401, b'{"detail": "Invalid token"}'),
    "may_not_list": _refuse(403, b'{"error_msg": "Permission denied."}', lambda method, path: "/dir/" in path and method == "GET"),
    "quota_full": _refuse(443, b'{"error": "Out of quota."}', lambda method, path: method == "POST" and "upload" in path),
    "maintenance": _refuse(502, b"<html><body>502 Bad Gateway</body></html>"),
    "sign_in_page": _refuse(200, PAGE),
    "rate_limited": _refuse(429, b'{"detail": "Request was throttled."}'),
}


def _empty_library(world: World) -> None:
    world.stub.files[ds.REPO_ID].clear()
    world.stub.dirs[ds.REPO_ID] = set()
    world.stub.listing_cache.clear()


def _to_file(*names: str) -> "Callable[[World], None]":
    def make(world: World) -> None:
        for name in names:
            at = world.work / name
            if at.exists():
                fs._remove(at) if at.is_dir() else at.unlink()
                at.write_bytes(b"not a folder\n")
    return make


def _gone(*names: str) -> "Callable[[World], None]":
    def make(world: World) -> None:
        for name in names:
            at = world.work / name
            if at.is_dir():
                fs._remove(at)
    return make


def _emptied(*names: str) -> "Callable[[World], None]":
    def make(world: World) -> None:
        _gone(*names)(world)
        for name in names:
            (world.work / name).mkdir(exist_ok=True)
    return make


def _no_git(world: World) -> None:
    world.env["PATH"] = str(world.base / "bin")


def _settings_damaged(world: World) -> None:
    for at in world.work.rglob("*.json"):
        at.write_bytes(b'{"cut sh')


LOCAL: "dict[str, dict[str, Callable[[World], None]]]" = {
    "git": {"empty_library": _empty_library, "settings_damaged": _settings_damaged},
    "vault": {"empty_library": _empty_library, "source_gone": _gone("tree"), "source_empty": _emptied("tree"), "source_a_file": _to_file("tree"), "vault_gone": _gone("vault.git"),
              "vault_empty": _emptied("vault.git"), "vault_a_file": _to_file("vault.git"), "no_git": _no_git, "settings_damaged": _settings_damaged},
    "store": {"empty_library": _empty_library, "folder_empty": _emptied("user/docs"), "folder_a_file": _to_file("user/docs"), "settings_gone": _gone("user/config", "user/appdata", "user/localappdata"),
              "cache_a_file": _to_file("user/cache", "user/localappdata"), "settings_damaged": _settings_damaged},
}
#: accepted, with why: patterns of ``kind/command/situation harm``
KNOWN: "dict[str, str]" = {}


def _patch() -> None:
    """The stub's handler asks ``_answer`` first."""
    handler = e2e_harness._Handler
    for method in ("GET", "POST", "PUT", "DELETE"):
        real = getattr(handler, "do_" + method)

        def do(self: Any, real: Any = real, method: str = method) -> None:
            said = _answer[0](method, self.path) if _answer else None
            if said is None:
                real(self)
                return
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.send_response(said[0])
            self.send_header("Content-Type", "text/html" if said[1].startswith(b"<") else "application/json")
            self.send_header("Content-Length", str(len(said[1])))
            self.end_headers()
            self.wfile.write(said[1])
        setattr(handler, "do_" + method, do)


def judge(world: World, kind: str, name: str, situation: str, before: "frozenset[str]") -> "tuple[list[str], str]":
    _, whole, commands = ds.KINDS[kind]
    command = commands[name]
    path = world.env["PATH"]
    if situation in SERVER:
        _answer[:] = [SERVER[situation]]
    else:
        LOCAL[kind][situation](world)
    got = world.base / "got"
    if got.exists():
        fs._remove(got)
    world.said, started = "", time.monotonic()
    try:
        code = command.run(world)
    except (FileNotFoundError, NotADirectoryError) as exc:          # nobody can start a command in a folder that is not there
        _answer.clear()
        world.env["PATH"] = path
        return [], f"not run: {exc.strerror}"
    took, said = time.monotonic() - started, world.said
    _answer.clear()
    world.env["PATH"] = path
    harms = []
    if "Traceback (most recent call last)" in said:
        harms.append("CRASH " + said.strip().splitlines()[-1][:200])
    if code and not said.strip():
        harms.append(f"MUTE exit {code}")
    if took > 120:
        harms.append(f"SLOW {took:.0f} s")
    if situation == "empty_library":
        return harms, f"exit {code}, {took:.0f} s: {said.strip()}"          # nothing is stored to compare with
    stored = {p for p in before if not re.match(command.drops, p)}
    if code == 0 and command.adds(world) - whole(world) and situation in SERVER:
        harms.append("SILENT exit 0, and what it should have stored is not there")
    if code == 0 and command.does == ds.READS and situation in SERVER:
        gave = ds._gave(world, kind, got)
        if not gave or not gave <= before:
            harms.append(f"SILENT exit 0, and it did not give what is stored: {sorted(gave)[:2]}")
    lacks = stored - whole(world) if situation in SERVER else set()
    if lacks:
        harms.append(f"LOST {sorted(lacks)[:2]}")
    if code and situation in SERVER:
        if got.exists():
            fs._remove(got)
        again = command.run(world)
        if again:
            harms.append(f"WEDGED exit {again} when it is over: {ds._last(world.said)}")
    return harms, f"exit {code}, {took:.0f} s: {said.strip()}"


def one(job: "tuple[str, str]") -> "list[tuple[str, list[str], str]]":
    kind, name = job
    build, whole, _ = ds.KINDS[kind]
    world, out = World(), []
    try:
        world.stub.explicit_dirs = True
        build(world)
        world.keep()
        before = whole(world)
        for situation in (*SERVER, *LOCAL[kind]):
            world.put_back()
            harms, said = judge(world, kind, name, situation, before)
            where = f"{kind}/{name}/{situation}"
            out.append((where, [h for h in harms if not any(re.match(k, f"{where} {h}") for k in KNOWN)], said.replace(str(world.base), "BASE")))
        return out
    finally:
        _answer.clear()
        world.close()


_patch()


def main(argv: "list[str]") -> int:
    """``state_sweep.py [-j N] [--table FILE] [kind[/command] ...]``: each command is a process of its own."""
    parser = argparse.ArgumentParser(description=main.__doc__)
    parser.add_argument("-j", type=int, default=12, help="processes at once")
    parser.add_argument("--table", help="write what every command said to this file (JSON)")
    parser.add_argument("--share", type=fs.share, default=(0, 1), metavar="N/OF", help="only every OF-th command, from the N-th (one runner of several)")
    parser.add_argument("only", nargs="*")
    args = parser.parse_args(argv)
    jobs = [(kind, name) for kind, (_b, _w, commands) in ds.KINDS.items() for name in commands if not args.only or kind in args.only or f"{kind}/{name}" in args.only][args.share[0]::args.share[1]]
    total, table = 0, {}
    with concurrent.futures.ProcessPoolExecutor(max_workers=args.j) as pool:
        for done in concurrent.futures.as_completed([pool.submit(one, job) for job in jobs]):
            for where, harms, said in done.result():
                table[where] = said
                for harm in harms:
                    total += 1
                    print(f"{where}: {harm}", flush=True)
    if args.table:
        pathlib.Path(args.table).write_text(json.dumps(table, indent=1, sort_keys=True), encoding="utf-8")
    print(f"{len(table)} situation(s), {total} violation(s)")
    return 1 if total else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
