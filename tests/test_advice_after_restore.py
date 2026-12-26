"""The library is put back to an earlier moment while a command runs (or before it); then the advice the command printed is followed, step by step, and must lead back to ordinary work.

``test_ways_out.py`` plays a fixed list of messages.  Here nothing knows which message comes: the text that was really printed is read, the command it names is checked against the
commands and options that exist, and it is run where the message says, each time as a new client (a client remembers the folders it made before the library was put back).  What is asked:

* a refused command says what to do, and the same words do not come back when that has been done; after at most ``LIMIT`` messages the command is done, or refused for a reason that is a fact;
* nothing the library held after it was put back is lost: every branch, every object it needs, every large file a snapshot needs; and a push that said ok is there;
* then a push from the clone that has the history, a fetch in another clone, and ``doctor`` all work.

The suite runs a few points of each kind (the test classes below).  A point whose refusal is known to lead nowhere is an expected failure, and ``KNOWN`` says why.  ``python tests/test_advice_after_restore.py [-j N] [--every N] [command ...]``
runs the commands with the library put back before each write, each request after a write and the last request (``--every N``: also before every N-th request), to each moment in ``BACK``.

A person is modelled who has one clone with the whole history (``a``) and one more clone (``m``), and who cannot take anything back from the library's trash.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import contextlib
import copy
import hashlib
import io
import os
import pathlib
import re
import signal
import sys
import time
import traceback
import unittest
from typing import Any, Callable, NamedTuple
from unittest.mock import patch
from urllib.parse import unquote

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(1, str(pathlib.Path(__file__).resolve().parent.parent))

import failure_sweep  # noqa: E402
import format1  # noqa: E402
import two_writer_sweep as sweep  # noqa: E402
from e2e_harness import init_repo, run_git  # noqa: E402

from git_remote_seafile import cli, payload2, repolog  # noqa: E402
from git_remote_seafile.client import SeafileClient  # noqa: E402
from git_remote_seafile.snapshot import subcommands  # noqa: E402

URL, REPO = sweep.URL, sweep.REPO
#: messages followed before a person gives up
LIMIT = 4
#: what the library is put back to: as the command found it; just before its last write; just after its first log entry; one push (or more) before it began; to before there was a repository;
#: and, only before the first request, as another command left it that was stopped just after it wrote its entry into a library that had been put back: the newest entry stands above a gap
BACK = ("start", "write", "entry", "older", "empty", "gap")


class Typed(NamedTuple):
    """A command as a person types it."""

    where: str                  # the folder under the work folder, or a whole path
    program: str                # git, git-remote-seafile or git-seafile-snapshot
    args: "tuple[str, ...]"

    def __str__(self) -> str:
        return f"[{pathlib.Path(self.where).name}] {self.program} {' '.join(self.args)}"


class Act(NamedTuple):
    """Something the advice asks for in the web interface: ``make`` a folder, ``move`` a folder out of the repository, ``empty`` one the same way, or ``rename`` a file to the name *to*.
    ``snapshot`` is the snapshot command, which the advice names without its options."""

    what: str
    path: str
    to: str = ""


class NoWayOut(Exception):
    pass


class World(sweep.World):
    """The two-writer world, whose commands can run in this process (0.7 s less for each)."""

    #: every command in a process of its own, and a fetch in the other clone after every state (the suite: after those the clone notices)
    thorough = False
    older: "dict[str, Any]"

    def type(self, typed: Typed) -> "tuple[int, str]":
        folder = self.work / typed.where
        if typed.program == "git":
            done = run_git(list(typed.args), folder, self.env, check=False)
        elif typed.program == "git-seafile-snapshot":
            done = self.snapshot_tool(*typed.args, who=str(folder))
        elif self.thorough:
            done = self.cli(*typed.args, who=str(folder))
        else:
            return self._here(folder, typed.args)
        return done.returncode, done.stdout + done.stderr

    def _here(self, folder: pathlib.Path, args: "tuple[str, ...]") -> "tuple[int, str]":
        said, was = io.StringIO(), os.getcwd()
        os.chdir(folder)
        try:
            with patch.dict(os.environ, self.env, clear=True), patch.object(sys, "argv", ["git-remote-seafile", *args]), patch.object(sys, "stdin", io.StringIO()), \
                    patch.object(signal, "signal"), contextlib.redirect_stdout(said), contextlib.redirect_stderr(said):
                try:
                    return cli.main(), said.getvalue()
                except Exception:          # noqa: BLE001 - what the program would show: the traceback is the find
                    return 1, said.getvalue() + traceback.format_exc()
        finally:
            os.chdir(was)

    def put(self, state: "dict[str, Any]") -> None:
        for name, value in state.items():
            held = getattr(self.stub, name)
            held.clear()
            held.update(copy.deepcopy(value))
        self.stub.listing_cache.clear()

    def person(self) -> SeafileClient:
        return SeafileClient(server_url=self.stub.base_url, token="e2e-token")

    def log(self) -> "repolog.State | None":
        head = repolog.read_head(self.person(), self.rid, REPO)
        return None if head is None or head.seq < 0 else head.state


# -- the repositories ------------------------------------------------------------------------------


def _two_clones(w: World) -> None:
    """``a`` has everything and work to push; ``m`` is a clone that cleans up.  ``gone`` was deleted, so no branch reaches ``alt`` and ``gc --full`` has something to do."""
    w.when(0)
    init_repo(w.work / "a", w.env)
    w.git("a", "remote", "add", "origin", URL)
    w.commit("a", "one")
    w.git("a", "push", "-q", "origin", "main")
    w.git("a", "checkout", "-q", "-b", "topic")
    w.commit("a", "topic")
    w.git("a", "push", "-q", "origin", "topic")
    w.older = sweep._server(w)
    w.git("a", "checkout", "-q", "-b", "alt", "main")
    w.commit("a", "alt")
    w.git("a", "checkout", "-q", "main")
    w.commit("a", "two")
    w.git("a", "push", "-q", "origin", "main", "alt:gone", "topic:refs/tags/v1")
    w.git("a", "push", "-q", "origin", ":gone")
    w.clone("m")
    w.commit("a", "mine")


def _a_pack_gone(w: World) -> None:
    _two_clones(w)
    state = w.log()
    assert state is not None
    del w.files[f"{REPO}/objects/pack2/{state.packs[0].name}"]


def _nothing(w: World) -> None:
    sweep.new(w)
    w.older = sweep._server(w)


def _old_format(w: World) -> None:
    """A repository of 0.10, and an empty folder ``m`` the upgrade is typed in."""
    w.when(0)
    init_repo(w.work / "a", w.env)
    w.git("a", "remote", "add", "origin", URL)
    w.commit("a", "one")
    format1.push(w.client, w.rid, REPO, w.work / "a", w.env, ["refs/heads/main"])
    w.older = sweep._server(w)
    w.git("a", "branch", "topic")
    w.commit("a", "two")
    format1.push(w.client, w.rid, REPO, w.work / "a", w.env, ["refs/heads/main", "refs/heads/topic"])
    (w.work / "m").mkdir()


def _old_client_again(w: World) -> None:
    """Upgraded, and then an older version pushed: the next ``upgrade`` takes it in."""
    _old_format(w)
    code, said = w.type(UPGRADE)
    assert code == 0, said
    w.older = sweep._server(w)
    w.git("a", "checkout", "-q", "-b", "late")
    w.commit("a", "late")
    format1.push(w.person(), w.rid, REPO, w.work / "a", w.env, ["refs/heads/late"])


def _a_vault(w: World) -> None:
    """Two snapshots, each with a large file of its own, and a third to take."""
    sweep.new_vault(w)
    tree = w.work / "a" / "tree"
    for what in "12":
        (tree / "big.bin").write_bytes(sweep._big(what))
        w.older = sweep._server(w)
        code, said = w.type(_snapshot(w))
        assert code == 0, said
    (tree / "big.bin").write_bytes(sweep._big("3"))


def _no_vault(w: World) -> None:
    sweep.new_vault(w)
    w.older = sweep._server(w)


# -- the commands ----------------------------------------------------------------------------------


def _grs(where: str, *args: str) -> Typed:
    return Typed(where, "git-remote-seafile", args)


def _push(*args: str) -> Typed:
    return Typed("a", "git", ("push", *args[:-1], "origin", args[-1]))


def _snapshot(w: World) -> Typed:
    return Typed("a", "git-seafile-snapshot", ("--source", str(w.work / "a" / "tree"), "--vault", str(w.work / "a" / "vault.git"), "--remote", URL, "--payload-min-size", "100K"))


def _payload_gc(w: World) -> Typed:
    return Typed("m", "git-seafile-snapshot", ("payload", "gc", "--remote", URL, "--vault", str(w.work / "a" / "vault.git"), "--payload-delete", "--payload-keep", "1", "--payload-accept-loss"))


def _restore(w: World) -> Typed:
    return Typed("m", "git-seafile-snapshot", ("restore", "--remote", URL, "--into", str(w.work / "into")))


UPGRADE = _grs("m", "upgrade", URL, "--yes")


class Command(NamedTuple):
    setup: "Callable[[World], None]"
    typed: "Callable[[World], Typed]"
    #: branch -> what it holds in ``a`` when the command said ok (``None``: deleted)
    makes: "dict[str, str | None]" = {}          # noqa: RUF012
    #: words of a refusal that is a fact after the library was put back, and not something to do
    fact: str = ""


#: words (a pattern) of a refusal that was found to lead nowhere, and is reported -> why it is wrong.  A long run counts these apart; the suite holds one point of each as an expected failure
KNOWN = {
    "^traceback: .*the download gave ": "`doctor` ends with a traceback when an entry that was listed is gone when it is read (cli._doctor asks repolog.read_head outside its handler)",
    "not in the 0.12 format, so its large files": "a log folder with nothing but a stray entry in it: `payload gc` says to run `upgrade`, which says there is nothing to upgrade, for ever; a snapshot works",
    "could not be read back; not merged": "gc exits 1 and does not say to run it again, which gives the message with the way out",
    "Failed to download .* during upgrade": "repair names an upgrade nobody runs, and does not say to run it again, which gives the message with the way out",
    "the download gave ": "an entry was listed, and gone when it was read: the refusal does not say to run the command again, which gives the message with the way out",
    "contains packfiles but no refs could be listed": "packs and no log, as a first push that was stopped leaves them: every later snapshot is refused, and `doctor` says to run `doctor`",
    "Failed to set HEAD:$": "an assertion with no words (cli._cmd_set_head): the log was gone at the second look; typed again, the command says what holds",
    "the server overwrote a file that already existed": "false: the library was put back between the two uploads of the probe, and the first file went with it; typed again, the command works",
    "the server did not store a probe file as written": "the probe went with the library that was put back; it does not say to run the command again, which works",
    "write probe did not round-trip cleanly": "the same for the probe of doctor itself",
    "object not found on the server Once the cause is fixed": "restore goes on with the snapshot it began, which the library no longer holds, and says the same for ever; a restore into a new folder works",
    "could not be read back as uploaded; nothing was moved": "gc --full exits 1 and does not say to run it again, which works",
}


COMMANDS: "dict[str, Command]" = {
    "push": Command(_two_clones, lambda w: _push("main"), {"refs/heads/main": "main"}),
    "push_no_pack": Command(_two_clones, lambda w: _push("topic:copy"), {"refs/heads/copy": "topic"}),
    "force": Command(_two_clones, lambda w: _push("--force", "alt:main"), {"refs/heads/main": "alt"}),
    "delete": Command(_two_clones, lambda w: _push(":topic"), {"refs/heads/topic": None}, "remote ref does not exist"),
    "first_push": Command(_nothing, lambda w: _push("main"), {"refs/heads/main": "main"}),
    "set_head": Command(_two_clones, lambda w: _grs("m", "set-head", URL, "topic"), {}, "does not exist on remote"),
    "gc": Command(_two_clones, lambda w: _grs("m", "gc", URL)),
    "gc_full": Command(_two_clones, lambda w: _grs("m", "gc", URL, "--full")),
    "repair": Command(_two_clones, lambda w: _grs("a", "repair", URL), {}, "so there is nothing to upgrade"),
    "repair_pack": Command(_a_pack_gone, lambda w: _grs("a", "repair", URL)),
    "doctor": Command(_two_clones, lambda w: _grs("m", "doctor", URL)),
    "upgrade": Command(_old_format, lambda w: UPGRADE, {}, "there is nothing to upgrade"),
    "take_in": Command(_old_client_again, lambda w: UPGRADE, {}, "there is nothing to upgrade"),
    "snapshot": Command(_a_vault, _snapshot),
    "first_snapshot": Command(_no_vault, _snapshot),
    "payload_gc": Command(_a_vault, _payload_gc, {}, "nothing is at"),
    "restore": Command(_a_vault, _restore, {}, "nothing is at"),
}


# -- what a message asks for -----------------------------------------------------------------------

_NAMED = re.compile(r"(?:['`]|run: |Next: )(git-remote-seafile|git[- ]seafile-snapshot) ([^'`]*?)(?=['`]| -- | \(|$)")
_FOLDER = re.compile(r"in this clone's folder, (.+?)(?=\)?$|\); | \(it also)", re.MULTILINE)
_HISTORY = re.compile(r"(?:from|in) a clone that has (?:the|the whole) history|in a clone that has (?:it|these commits)")
_AGAIN = re.compile(r"\bagain\b|\b[Rr]etry\b|\b[Tt]ake a new snapshot\b")


def unknown_command(program: str, args: "list[str]") -> "str | None":
    """Why no such command exists, or ``None``."""
    flags = [a.split("=", 1)[0] for a in args if a.startswith("--")]
    if program == "git-remote-seafile":
        table = {name: {word for flag, _help in options for word in flag.split() if word.startswith("--")} for name, _usage, _summary, options in cli._COMMANDS}
        if not args or args[0] not in table:
            return f"there is no command {args[:1]}"
        return next((f"{args[0]} has no option {flag}" for flag in flags if flag not in table[args[0]]), None)
    try:
        mode, _rest = subcommands.split_command(args)
    except subcommands.UsageError as exc:
        return str(exc)
    return next((f"{mode} has no option {flag}" for flag in flags if mode != "snapshot" and flag not in subcommands.ALLOWED[mode]), None)


def failure_of(said: str) -> str:
    """What is said from the first error on (for a report: its failed findings), in one line; git's own summary of a push is not advice of ours."""
    failed = [line for line in said.splitlines() if line.lstrip().startswith("[FAIL]")]
    if failed:
        return " ".join(failed)
    at = re.search(r"(?m)^Warning:" if "see the warnings above" in said else r"(?im)^.*(?:\berror\b|\bfatal\b|rejected)", said)
    lines = said[at.start():].splitlines() if at else said.splitlines()
    return " ".join(line.strip() for line in lines if not line.startswith(("hint:", "error: failed to push some refs", "To seafile:", "Note:", *(() if "see the warnings above" in said else ("Warning:",)))))


def advice(said: str, typed: Typed, history: str) -> "list[list[Typed | Act]]":
    """What the failure *said* asks for before the command is typed again: each way out it offers, the one that loses least first.  Empty: it offers none."""
    text = failure_of(said)
    ways: "list[list[Typed | Act]]" = []
    folder = _FOLDER.search(said)          # by line: the folder ends where the line does
    at_history = _HISTORY.search(text)
    where = folder.group(1) if folder else history if at_history or "In the vault, run" in text else typed.where
    commands: "list[Typed | Act]" = []
    for program, line in _NAMED.findall(text):
        args = [URL if word == "<url>" else word for word in line.split()]
        program = program.replace("git seafile", "git-seafile")
        if wrong := unknown_command(program, args):
            raise NoWayOut(f"the advice names a command that is not there ({wrong}): {text[-600:]}")
        if args[0] == "upgrade" and "--dry-run" not in args:
            args.append("--yes")          # typed on a terminal, and answered there
        step = Typed(where, program, tuple(args))
        if step not in commands:
            commands.append(step)
    if "move its folders objects and lists2 to another folder" in text:
        ways.append([Act("move", f"{REPO}/objects"), Act("move", f"{REPO}/lists2"), *([] if typed.where == history else [Typed(history, "git", ("push", "origin", "main") if history == "a" else ("push", URL, "snapshot"))])])
    elif "run repair in a clone that has the whole history" in text:
        ways.append([_grs(history, "repair", URL)])
        if "move what is in that folder to another one" in text:
            ways.append([Act("empty", f"{REPO}/objects/pack2")])
    if asked := re.search(r"the folders? (\S+(?: and \S+)*) could not be read .*make (?:an empty folder|empty folders)", text):
        ways.append([Act("make", name) for name in asked.group(1).split(" and ")])
    if asked := re.search(r"rename (\S+) to (\S+) \(nothing is deleted", text):
        ways.append([Act("rename", *asked.groups())])
    if "the first push makes the repository" in text:
        ways.append([Typed(history, "git", ("push", "origin", "--all") if history == "a" else ("push", URL, "snapshot"))])
    if "--no-backup goes on without a copy" in text:
        ways.append([typed._replace(args=(*typed.args, "--no-backup"))])
    if "push with 'git seafile-snapshot'" in text:
        ways.append([Act("snapshot", "")])
    if "add the option listed below for each" in text:
        ways.append([typed._replace(args=(*typed.args, *(word for pair in re.findall(r"(--payload-accept-[a-z]+) (\S+)", text) for word in pair)))])
    if commands and not ways:
        ways.append(commands)
    if not ways and _AGAIN.search(text):
        ways.append([])
    return ways


def _shape(text: str) -> str:
    return re.sub(r"[0-9a-f]{7,}|\d+", "#", text)


class Person:
    """Types a command, reads what it says, and does that."""

    def __init__(self, w: World, history: str) -> None:
        self.w, self.history = w, history
        self.did: "list[str]" = []
        self.heard: "list[str]" = []

    def wants(self, typed: Typed, fact: str = "") -> bool:
        """A new errand: what was heard on the way to the last one does not count against it."""
        self.heard.clear()
        return self.get_done(typed, fact)

    def get_done(self, typed: Typed, fact: str = "") -> bool:
        """Whether *typed* worked in the end; ``False``: it was refused for the reason *fact*."""
        while True:
            code, said = self.w.type(typed)
            text = failure_of(said)
            self.did.append(f"{typed} -> exit {code}" + ("" if code == 0 else f": {text[:900]}"))
            if code == 0:
                return True
            if "Traceback" in said:
                self.did.append(f"traceback: {said.strip().splitlines()[-1]}")
                raise NoWayOut("a traceback")
            if fact and fact in said:
                return False
            ways = advice(said, typed, self.history)
            before = self.heard.count(_shape(text))
            self.heard.append(_shape(text))
            if not ways:
                raise NoWayOut("the refusal does not say what to do; typed again all the same, the command " + ("works" if self.w.type(typed)[0] == 0 else "is refused"))
            if before >= len(ways):
                raise NoWayOut("the same words again after what they ask was done")
            if len(self.heard) > LIMIT:
                raise NoWayOut(f"refused {len(self.heard)} times, each time with other advice")
            for step in ways[before]:
                if isinstance(step, Typed):
                    self.get_done(step, fact)
                elif step.what == "snapshot":
                    self.get_done(_snapshot(self.w), fact)
                else:
                    self.web(step)

    def web(self, act: Act) -> None:
        self.did.append(f"(web interface) {act.what} {act.path}")
        person = self.w.person()
        if act.what == "make":
            person.mkdir_p(self.w.rid, act.path)
            return
        if act.what == "rename":
            person.rename_entry(self.w.rid, act.path, act.to)
            return
        for path in [p for p in self.w.files if p.startswith(act.path + "/")]:
            self.w.files["/moved" + path] = self.w.files.pop(path)
        if act.what == "move":
            folders = self.w.stub.dirs.get(self.w.rid, set())
            folders -= {d for d in folders if (d.rstrip("/") + "/").startswith(act.path + "/")}
        self.w.stub.touch(self.w.rid, act.path + "/x")
        self.w.stub.listing_cache.clear()


# -- one state -------------------------------------------------------------------------------------


class Point(NamedTuple):
    """Before which request the library is put back (its number, or a part of it, with ``$`` for its end, and which of those it is), and to what."""

    at: "int | tuple[str, int]"
    back: str


def _is_write(request: str) -> bool:
    return not request.startswith("GET ") or "upload-link" in request


def _set_up(w: World, point: Point) -> "list[dict[str, Any]]":
    """Put the library back when the request comes; the list returned then holds what it was put back to."""
    start = sweep._server(w)
    empty = {name: {rid: type(held)(p for p in (held.items() if isinstance(held, dict) else held) if not str(p[0] if isinstance(p, tuple) else p).startswith(REPO))
                    if isinstance(held, (dict, set)) else held for rid, held in value.items()} for name, value in start.items()}
    moments = {"start": start, "older": w.older, "empty": empty}
    entries = [path for path in sorted(w.files) if path.startswith(f"{REPO}/log/")]
    if len(entries) - sum(path.startswith(f"{REPO}/log/") for path in w.older["files"].get(w.rid, {})) > 1:
        moments["gap"] = copy.deepcopy(w.older)
        moments["gap"]["files"][w.rid][entries[-1]] = w.files[entries[-1]]
    done: "list[dict[str, Any]]" = []
    seen: "list[int]" = []

    def each() -> None:
        w.stub.beside_at += 1
        request = unquote(w.stub.trace[-1])
        if isinstance(point.at, int):
            now = w.stub.requests == point.at
        else:
            meant = request.endswith(point.at[0][:-1]) if point.at[0].endswith("$") else point.at[0] in request
            seen.extend([1] * meant)
            now = meant and len(seen) == point.at[1]
        if now and point.back in moments:
            w.put(moments[point.back])
            done.append({**copy.deepcopy(moments[point.back]), "request": w.stub.requests})
            w.stub.beside_at = 0
            return
        if "entry" not in moments and point.back == "entry" and any(p.startswith(f"{REPO}/log/") and p not in start["files"].get(w.rid, {}) for p in w.files):
            moments["entry"] = sweep._server(w)
        if point.back == "write" and _is_write(request):
            moments["write"] = sweep._server(w)

    w.beside(1, each)
    return done


def play(w: World, name: str, point: Point) -> "tuple[list[str], list[str]] | None":
    """``(what was done, what is wrong)``, or ``None`` when the command never came to that point."""
    command = COMMANDS[name]
    vault = command.setup in (_a_vault, _no_vault)
    w.put_back()
    typed = command.typed(w)
    happened = _set_up(w, point)
    person = Person(w, "a/vault.git" if vault else "a")
    first, kind = w.type, w.type

    def watched(what: Typed) -> "tuple[int, str]":          # the library is put back once, in the first command
        w.type = kind          # type: ignore[method-assign]
        try:
            return first(what)
        finally:
            w.stub.beside_at = 0

    w.type = watched          # type: ignore[method-assign, assignment]
    wrong: "list[str]" = []
    try:
        done = person.wants(typed, command.fact)
        if not happened:
            return None
        sent = any(f"/upload-link/?p={REPO}/log/" in request for request in w.stub.trace[:happened[0]["request"] - 1])
        if done and not (sent and len(person.did) == 1):          # put back after the entry was in the log: nothing the command could still see
            wrong += _claimed(w, command)
        if vault:
            person.wants(_snapshot(w))
        else:
            _ordinary_work(w, person, w.thorough or point.back in ("older", "empty"))
        code, said = w.type(_grs("m", "doctor", URL))
        if code:
            wrong.append(f"doctor is not content: {failure_of(said)[-600:]}")
    except NoWayOut as exc:
        if not happened:
            return None
        wrong.append(f"NO WAY OUT: {exc}")
    finally:
        w.type = kind          # type: ignore[method-assign]
        w.stub.beside_at = 0
    wrong += _lost(w, command, happened[0], vault, name == "payload_gc")
    return person.did, wrong


def _sha(w: World, where: str, name: str) -> str:
    return w.git(where, "rev-parse", name).stdout.strip()


def _claimed(w: World, command: Command) -> "list[str]":
    """A push that said ok, and is not there."""
    state = w.log()
    refs = {} if state is None else state.refs
    return [f"{ref} is {refs.get(ref)} after a push of {source or 'a delete'} that said ok" for ref, source in command.makes.items()
            if refs.get(ref) != (None if source is None else _sha(w, "a", source))]


def _ordinary_work(w: World, person: Person, both: bool) -> None:
    """The next push from the clone that has the history, and with *both* a fetch in the other one (``_lost`` makes a new clone in any case)."""
    person.wants(Typed("a", "git", ("push", "origin", "HEAD:refs/heads/after")))
    if both and (w.work / "m" / ".git").exists():
        person.wants(Typed("m", "git", ("fetch", "origin")))


def _lost(w: World, command: Command, restored: "dict[str, Any]", vault: bool, dropped: bool) -> "list[str]":
    """What the library held when it was put back and does not hold now, and what the log names that is not there."""
    after, where = sweep._server(w), "a/vault.git" if vault else "a"
    w.put({name: held for name, held in restored.items() if name != "request"})
    try:
        old = w.log()
        before = {} if old is None else dict(old.refs)
        stored = _large(w, old) if vault else set()
    except repolog.LogError as exc:
        before, stored = {}, set()
        note = [f"(the library as it was put back cannot be read: {exc})"]
    else:
        note = []
    before = before or _old_branches(w)
    w.put(after)
    try:
        state = w.log()
    except repolog.LogError as exc:
        return [f"the log cannot be read: {exc}"]
    if state is None:
        return [f"LOST: {ref} was at {value[:12]}, and there is no log" for ref, value in before.items() if _old_branches(w).get(ref) != value]
    bad = [f"{p.name} is gone or damaged" for p in state.packs if sweep._sha(w.files.get(f"{REPO}/objects/pack2/{p.name}")) != p.sha256]
    listed: "list[Any]" = [*state.indexes, *state.retired]
    bad += [f"{i.name} is gone or damaged" for i in listed if sweep._sha(w.files.get(f"{REPO}/lists2/{i.name}")) != i.sha256]
    bad += [f"{ref} is recorded as broken" for ref in state.broken]
    for ref, value in before.items():
        now = state.refs.get(ref)
        kept = now is not None and (now == value or w.git(where, "merge-base", "--is-ancestor", value, now, check=False).returncode == 0)
        if not kept and ref not in command.makes:
            bad.append(f"LOST: {ref} was at {value[:12]} and is {now}")
    look = failure_sweep._refs(w)
    if "NOT WHOLE" in look or "cannot clone" in look or any(f"{value} " not in look and value not in look for value in state.refs.values()):
        bad.append(f"a clone is not whole: {look[:300]}")
    if vault:
        have = _large(w, state)
        need: "set[str]" = set()
        for tip in state.refs.values():
            for commit in [tip] if dropped else w.git(where, "rev-list", tip).stdout.split():
                shown = w.git(where, "show", f"{commit}:{payload2.MANIFEST_PATH}", check=False)
                if shown.returncode == 0:
                    names = payload2.manifest_hashes(shown.stdout, commit)
                    need |= names if commit == tip else names & stored
        if need - have:
            bad.append(f"LOST: {len(need - have)} large file(s) that a snapshot needs")
        restored_now = sweep._restore(w)
        if restored_now.returncode:
            bad.append("a restore fails: " + (restored_now.stdout + restored_now.stderr)[-300:])
    return bad + (note if bad else [])


def _old_branches(w: World) -> "dict[str, str]":
    """The branches of a repository still in the old format, which are files."""
    return {path[len(REPO) + 1:]: data.decode().strip() for path, data in w.files.items() if path.startswith(f"{REPO}/refs/heads/") and re.fullmatch(rb"[0-9a-f]{40}\n?", data)}


def _large(w: World, state: "repolog.State | None") -> "set[str]":
    """The hashes of the large files the indexes of *state* list and whose bytes are there."""
    if state is None or not state.indexes:
        return set()
    listing = payload2.read_listing(w.person(), w.rid, REPO, state.indexes)
    return {sha for sha, names in listing.names.items() if any(hashlib.sha256(w.files.get(payload2.object_path(REPO, n), b"")).hexdigest() == sha for n in names)}


def told(name: str, point: Point, did: "list[str]", wrong: "list[str]") -> str:
    return "\n    ".join([f"{name}, the library put back to {point.back!r} before request {point.at}:", *did, *(f"** {text}" for text in wrong)])


# -- the suite -------------------------------------------------------------------------------------


class _States(unittest.TestCase):
    """The states of the commands that start from one repository, made once."""

    w: World
    #: expected failures that failed for another reason than the one that is known: an expected failure hides that, so the class says it at its end
    stale: "list[str]"

    @classmethod
    def make(cls, setup: "Callable[[World], None]") -> None:
        cls.w, cls.stale = World(), []
        cls.addClassCleanup(cls.w.close)
        setup(cls.w)
        cls.w.keep()

    @classmethod
    def tearDownClass(cls) -> None:
        if cls.stale:
            raise AssertionError("an expected failure is no longer the one that is known:\n" + "\n".join(cls.stale))

    def known(self, name: str, at: str, back: str, words: str, nth: int = 1) -> None:
        """A state of which *words* are the known refusal that leads nowhere."""
        played = play(self.w, name, Point((at, nth), back))
        did, wrong = played or ([""], ["the command never came to that point"])
        report = told(name, Point((at, nth), back), did, wrong)
        if wrong and not (re.search(words, did[-1]) and all(text.startswith("NO WAY OUT") for text in wrong)):
            self.stale.append(report)
        self.assertEqual(wrong, [], report)

    def follow(self, name: str, at: str, back: str, *words: str, nth: int = 1) -> None:
        """Put the library back to *back* before the *nth* request that holds *at*; the first refusal must hold the first of *words*, the next the second, and so on (so that the state is still the one meant)."""
        played = play(self.w, name, Point((at, nth), back))
        self.assertIsNotNone(played, f"{name} made no request {nth} with {at!r}: choose the point again")
        assert played is not None
        did, wrong = played
        report = told(name, Point((at, nth), back), did, wrong)
        refusals = [line for line in did if "-> exit 1" in line]
        for want, line in zip(words, [*refusals, *[""] * len(words)], strict=False):
            self.assertIn(want, line, report)
        self.assertEqual(wrong, [], report)


LOG = f"/upload-link/?p={REPO}/log/"          # the entry is about to be sent


class ARepositoryPutBack(_States):
    @classmethod
    def setUpClass(cls):
        cls.make(_two_clones)

    def test_a_push_into_a_library_from_before_the_first_push(self):
        self.follow("push", f"/upload-link/?p={REPO}/objects/pack2", "empty", "this command has seen entry", "move its folders objects and lists2", "--accept-rollback")

    def test_a_set_head_after_a_command_that_was_stopped_when_its_entry_was_written(self):
        self.follow("set_head", "/api2/repos/", "gap", "rename /sweep/log/0/0000000003 to 0000000003.stray", "--accept-rollback")

    @unittest.expectedFailure          # "log entry 3 is listed at 1077 bytes and the download gave nothing", and no word of running it again (KNOWN)
    def test_a_set_head_whose_entry_is_listed_and_then_gone(self):
        self.known("set_head", f"/file/?p={REPO}/log/", "older", "the download gave nothing")

    @unittest.expectedFailure          # "Failed to set HEAD:" and nothing after it (KNOWN)
    def test_a_set_head_whose_log_is_gone_at_the_second_look(self):
        self.known("set_head", f"/dir/?p={REPO}/log", "empty", "Failed to set HEAD:$", nth=5)

    @unittest.expectedFailure          # exits 1 with "could not be read back as uploaded; nothing was moved" and does not say to run it again (KNOWN)
    def test_a_full_gc_whose_new_packs_are_gone(self):
        self.known("gc_full", f"/upload-link/?p={REPO}/objects/pack2", "start", "could not be read back as uploaded; nothing was moved", nth=4)

    @unittest.expectedFailure          # "[FAIL] write probe did not round-trip cleanly" and no word of running it again (KNOWN)
    def test_a_doctor_whose_probe_is_gone(self):
        self.known("doctor", f"/file/?p={REPO}/.git-seafile-doctor-", "start", "write probe did not round-trip cleanly")


    @unittest.expectedFailure          # a traceback (KNOWN)
    def test_a_doctor_whose_entry_is_listed_and_then_gone(self):
        self.known("doctor", f"/raw/{self.w.rid}?p={REPO}/log/", "older", "^traceback: ")

    @unittest.expectedFailure          # "Failed to download ... during upgrade; aborting upgrade", from repair, and no way on (KNOWN)
    def test_a_repair_whose_pack_is_gone_while_it_reads(self):
        self.known("repair", f"/raw/{self.w.rid}?p={REPO}/objects/pack2/", "empty", "Failed to download .* during upgrade", nth=5)


class ANewRepositoryPutBack(_States):
    @classmethod
    def setUpClass(cls):
        cls.make(_nothing)

    @unittest.expectedFailure          # calls the server unfit for a repository, which is not so (KNOWN)
    def test_a_first_push_whose_probe_is_gone_before_it_is_written_again(self):
        self.known("first_push", f"/upload-link/?p={REPO}$", "start", "the server overwrote a file that already existed", nth=3)


class AnOldRepositoryPutBack(_States):
    @classmethod
    def setUpClass(cls):
        cls.make(_old_format)

    def test_an_upgrade_whose_packs_are_gone_when_the_first_entry_is_written(self):
        self.follow("upgrade", LOG, "start", "git-remote-seafile repair", "make an empty folder", "an older version wrote into this repository")

    def test_an_upgrade_whose_backup_copy_is_gone(self):
        self.follow("upgrade", f"/dir/?p={REPO}.pre-0.12", "start", "--no-backup goes on without a copy", nth=3)


class AVaultPutBack(_States):
    @classmethod
    def setUpClass(cls):
        cls.make(_a_vault)

    def test_a_snapshot_whose_pack_is_gone_when_its_entry_is_written(self):
        self.follow("snapshot", LOG, "start", "git-remote-seafile repair")

    @unittest.expectedFailure          # says to run `upgrade`, which has nothing to upgrade, for ever (KNOWN)
    def test_a_payload_gc_that_left_a_stray_entry_and_no_more(self):
        self.known("payload_gc", LOG, "empty", "not in the 0.12 format, so its large files")

    @unittest.expectedFailure          # the restore goes on with a snapshot the library no longer holds, and says "run the same command again" for ever (KNOWN)
    def test_a_restore_whose_snapshot_is_gone(self):
        self.known("restore", f"?p={REPO}/payload2/", "older", "object not found on the server")


class ANewVaultPutBack(_States):
    @classmethod
    def setUpClass(cls):
        cls.make(_no_vault)

    @unittest.expectedFailure          # `doctor` says to run `doctor`, and no later snapshot is taken (KNOWN)
    def test_a_first_snapshot_that_left_packs_and_no_log(self):
        self.known("first_snapshot", f"/upload-link/?p={REPO}/lists2", "empty", "contains packfiles but no refs could be listed")


# -- a long run ------------------------------------------------------------------------------------


def _points(w: World, name: str, every: int) -> "list[int]":
    w.put_back()
    w.beside(0, lambda: None)
    w.type(COMMANDS[name].typed(w))
    trace = [unquote(request) for request in w.stub.trace]
    return [n for n, request in enumerate(trace, 1) if n in (1, len(trace)) or _is_write(request) or n > 1 and _is_write(trace[n - 2]) or every and n % every == 0]


def _share(job: "tuple[str, int, int, int, tuple[str, ...], bool]") -> "tuple[str, int, list[str], list[str], list[str], float]":
    name, share, shares, every, moments, thorough = job
    started, ran = time.monotonic(), 0
    bad: "list[str]" = []
    good: "list[str]" = []
    known: "list[str]" = []
    w = World()
    w.thorough = thorough
    try:
        COMMANDS[name].setup(w)
        w.keep()
        for point in [Point(n, back) for n in _points(w, name, every) for back in moments if back != "gap" or n == 1][share::shares]:
            try:
                played = play(w, name, point)
            except Exception as exc:          # noqa: BLE001 - a point that could not be played is not one without a find, and the others are still run
                played = [], [f"could not be played: {type(exc).__name__}: {exc}"]
            if played is None:
                continue
            ran += 1
            (good if not played[1] else known if all(text.startswith("NO WAY OUT") for text in played[1]) and any(re.search(words, played[0][-1]) for words in KNOWN) else bad).append(told(name, Point((unquote(w.stub.trace[point.at - 1]) if isinstance(point.at, int) and len(w.stub.trace) >= point.at else "?", point.at), point.back)          # type: ignore[arg-type]
                                                     , *played))
    finally:
        w.close()
    return name, ran, bad, known, good, time.monotonic() - started


def main(argv: "list[str] | None" = None) -> int:
    parser = argparse.ArgumentParser(description="Put the library back while each command runs, and do what is said then.")
    parser.add_argument("-j", type=int, default=3, help="processes at once")
    parser.add_argument("--every", type=int, default=0, metavar="N", help="also before every N-th request (1: all of them)")
    parser.add_argument("--back", default=",".join(BACK), help="the moments the library is put back to, with commas (default: all)")
    parser.add_argument("--in-process", action="store_true", help="look only as far as the suite does: git-remote-seafile in this process, and fewer fetches (faster)")
    parser.add_argument("--show", action="store_true", help="print also what was done where nothing new is wrong")
    parser.add_argument("commands", nargs="*", choices=[[], *COMMANDS], metavar="command")
    args = parser.parse_args(argv)
    back = tuple(args.back.split(","))
    if not set(back) <= set(BACK):
        parser.error(f"--back takes {', '.join(BACK)}")
    total = 0
    with concurrent.futures.ProcessPoolExecutor(args.j) as pool:
        jobs = [pool.submit(_share, (name, share, 3, args.every, back, not args.in_process)) for name in args.commands or COMMANDS for share in range(3)]
        for job in concurrent.futures.as_completed(jobs):          # a job that raised stops the run, loudly
            name, ran, bad, known, good, seconds = job.result()
            total += len(bad)
            print(f"{name}: {ran} point(s), {len(bad)} wrong, {len(known)} known, {seconds:.0f}s", *bad, *([*known, *good] if args.show else []), sep="\n  ", flush=True)
    print(f"{total} wrong")
    return 1 if total else 0


if __name__ == "__main__":
    sys.exit(main())
