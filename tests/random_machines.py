"""Three machines at random: every command may meet another one, be killed part way, or find the library put back to an earlier state, in any order and for many steps.

``two_writer_sweep.py`` puts one event at every request of one command, in a repository nothing has happened to.  This plays long histories in which every state is what the steps before it left.
Not in it: two commands that alternate more than once each way, a machine whose clock is wrong, answers that fail or lag, forced pushes, tags, ``upgrade`` and older clients.
A seed repeats a trial (the requests of a command are not always in the same order, so nearly always the same one): ``python tests/random_machines.py --seed 17``.

What must hold after every step, and it is judged as in ``two_writer_sweep.py``: everything the log names is there; a new clone is whole; what a push or snapshot was told is stored is in its ref
(until it is deleted, or the library is put back to before it); a command that ran alone and was refused works once the person did what it says; and at the end every machine can push, and two
cleanups and a ``doctor`` are content.

``python tests/random_machines.py [-j JOBS] [--trials N] [--steps N] [--share N/OF]``; ``test_random_machines.py`` runs a few seeds with every suite.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import copy
import hashlib
import os
import pathlib
import random
import re
import shutil
import sys
import threading
import time
import traceback
from typing import Any, Callable, NamedTuple

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(1, str(pathlib.Path(__file__).resolve().parent.parent))

import failure_sweep  # noqa: E402
import two_writer_sweep as sweep  # noqa: E402
from e2e_harness import init_repo, run_git  # noqa: E402
from git_remote_seafile import lists2, payload2, repolog  # noqa: E402

URL, MACHINES = sweep.URL, "abm"
#: Counts the requests of a command over all its processes in one file, a byte each (``W``: one that writes).  A killed process: before the n-th request is sent, or after the server did what it
#: asks and before the answer is read; ``all``: every other process of the command dies at its next request too, as when the machine goes off.
_DIE = """import os as _os
_die = _os.environ.get('GRS_DIE', '')
if _die:
    import requests as _r, threading as _t
    _path, _at, _how, _all = _die.split('|'); _lock, _send = _t.Lock(), _r.Session.send
    def _count(self, request, **k):
        with _lock:
            _fd = _os.open(_path, _os.O_APPEND | _os.O_CREAT | _os.O_WRONLY)
            _os.write(_fd, b'r' if request.method == 'GET' else b'W'); _n = _os.fstat(_fd).st_size; _os.close(_fd)
        _now = _n == int(_at) or _all == 'all' and 0 < int(_at) < _n
        if _now and _how == 'before': _os._exit(9)
        done = _send(self, request, **k)
        if _now: _os._exit(9)
        return done
    _r.Session.send = _count
"""
#: command -> how many requests it makes and which is the first that writes, until this trial has seen one
_LENGTHS = {"push": (55, 29), "snapshot": (98, 54), "gc": (150, 60), "gc --full": (131, 85), "doctor": (120, 88), "payload gc": (400, 350), "repair": (60, 30), "restore": (60, 30), "fetch": (16, 8),
            "clone": (20, 10)}
_ALL_LARGE = frozenset(hashlib.sha256(sweep._big(str(n))).hexdigest() for n in range(1, 5))


#: how long what was taken out of use stays, written here again on purpose: the package's own numbers are among what is tested
_KEEP = {"replaced": 86400, "removed": 30 * 86400}
#: these write nothing to the library, so they excuse no damage
_READERS = ("fetch", "clone", "doctor", "restore")


class Play(NamedTuple):
    """One command: its name, how to run it, the ref it deletes, and what it answered."""

    who: str
    name: str
    act: "Callable[[], tuple[Any, tuple[str, str] | None]]"
    deletes: str
    done: Any
    killed: bool


class Stopped(Exception):
    """The trial cannot go on: the violation that stopped it is in the list already."""


def _live(state: Any) -> "set[str]":
    return {f"objects/pack2/{p.name}" for p in state.packs} | {f"lists2/{i.name}" for i in state.indexes}


def _key(name: str) -> str:
    return "push" if name.split()[0] in ("push", "branch", "delete") else name


class Trial(sweep.World):
    prelude = sweep.World.prelude + _DIE

    def __init__(self, seed: int, profile: str) -> None:
        super().__init__()
        self.rng, self.seed, self.profile = random.Random(f"{profile}{seed}"), seed, profile
        self.days, self.made, self.damaged = -300.0, 0, False
        self.log: "list[str]" = []
        self.bad: "list[str]" = []
        self.told: "dict[str, list[str]]" = {}          # ref -> the commits a push of it was told are stored
        self.moments: "list[tuple[dict[str, Any], dict[str, list[str]], bool]]" = []          # the library, what was told, and whether damage was recorded in it then
        self.backs = self.counts = 0
        self.accepted: "list[str]" = []          # the options the last refusal of ``payload gc`` named, for its next run only
        self.lengths: "dict[str, tuple[int, int]]" = {}
        self.deleted: "dict[str, int]" = {}          # ref -> how often it was deleted, counted before and after each delete
        self.running: "list[str]" = []
        self.event = threading.RLock()          # held by what happens in the middle of a command
        self.waiting: "dict[str, float]" = {}          # retired list -> until when it and what it names must stay
        self.unsure: "set[str]" = set()
        self.live: "set[str] | None" = None          # what the log named at the last judgment
        self.pushed: "dict[str, int]" = {}          # ref -> as ``deleted``, for pushes
        self.pushing: "list[str]" = []          # the branches of the pushes that are going on
        self.gone: "set[str]" = set()          # branches whose delete was told ok and that nobody has pushed since
        self.trees: "dict[str, dict[str, bytes]]" = {}          # snapshot -> the files it was taken of

    # -- what a person types ---------------------------------------------------------------------

    def new_commit(self, who: str) -> None:
        self.made += 1
        self.commit(who, f"{who}{self.made}")

    def work_on(self, who: str, ref: str) -> "tuple[Any, tuple[str, str] | None]":
        """Commit on *ref* as it is known here and push it; ``(what the push did, (ref, commit))``."""
        known = self.git(who, "rev-parse", "-q", "--verify", f"refs/remotes/origin/{ref}", check=False).stdout.strip()
        if ref != "main":
            self.git(who, "checkout", "-q", "-B", ref, known or "main")
        self.new_commit(who)
        tip = self.git(who, "rev-parse", "HEAD").stdout.strip()
        done = self.git(who, "push", "origin", f"HEAD:refs/heads/{ref}", check=False)
        self.git(who, "checkout", "-q", "main")
        return done, (ref, tip)

    def judged_apart(self) -> "list[str]":
        """``judge`` in the middle of a command: its own clones and restores are not requests of that command, and are not killed with it."""
        die = self.env.pop("GRS_DIE", None)
        try:
            return sweep.judge(self, self.damaged)
        finally:
            if die is not None:
                self.env["GRS_DIE"] = die

    def meanwhile(self, event: "Callable[[], Any]", judged: bool) -> Any:
        """Another command, whole, in the middle of the one that is going on.  *judged*: after a put-back that one may be excused, and this one is not, if it found the repository sound (what it
        does about damage it found is for ``judge_now``: there, only a file that was good before is its doing)."""
        before = self.judged_apart() if judged else []
        other = event()
        if judged and other is not None:
            found = self.judged_apart()
            if before:
                found = [text for text in found if text.endswith(" is gone or damaged") and text not in before and not any("the log cannot be read" in b for b in before)]
            self.bad += [f"{text} (after {other.name} of {other.who})" for text in found]
        return other

    def take_again(self) -> None:
        """What ``payload gc`` says of missing files: a snapshot of a folder that holds them as they were uploads them again.  Both folders as they are, and then theirs must be there."""
        taken = [who for who in "ab" if self.follow(self.run_it(who, "snapshot", lambda who=who: self.snapshot(who, changed=False), "", "  as told "), True).returncode == 0]
        stored = {hashlib.sha256(data).hexdigest() for name, data in self.files.items() if f"/{payload2.FOLDER}/" in name}
        for who in taken:
            if hashlib.sha256((self.work / who / "tree" / "big.bin").read_bytes()).hexdigest() not in stored:
                self.bad.append(f"a snapshot of {who}'s unchanged folder did not upload its large file again")

    def do_as_told(self, who: str, done: Any, name: str = "") -> bool:
        """What the refusal *done* of the command *name* tells *who* to do before it is run again; whether it told anything."""
        said = str(done.stdout) + str(done.stderr)
        folder = self.folder(who)
        if "--accept-rollback" in said:
            self.cli("doctor", URL, "--accept-rollback", who=folder)
        elif "git-remote-seafile repair" in said:
            self.cli("repair", URL, who=folder)
        elif "it uploads every one that the source still has as it was" in said and (self.may_lose or self.cleaned_since_back() and "belong only to an earlier snapshot" in said):
            return True          # the library was put back to before a file was stored that no source has any more, or a cleanup took it since, as no snapshot on the server had it: said once, rightly
        elif kept := re.findall(r"((?:payload2|grs-tmp)/[^:;]+?) is in no list and was kept(?: with its folder)?, because the log records it as lost [^;]*; if nobody needs it, delete it in the "
                                r"web interface", said):
            self.put_back_or_delete(kept)
        elif name == "payload gc" and "--payload-accept-rewrite" in said and (accept := re.findall(r"--payload-accept-rewrite [\"']?(refs/cleanup-record=[0-9a-f]+)", said)):
            self.accepted = ["--payload-accept-rewrite", accept[-1]]          # only the record that was set aside: a branch that was dropped is asked about for a reason
        elif name == "payload gc" and "A snapshot of a folder that holds those files as they were uploads them again" in said:
            self.take_again()
        elif self.profile == "git" and re.search(r"fetch first|non-fast-forward|stale info|moved since|was deleted since", said):
            fetched = self.git(who, "fetch", "origin", check=False)
            if "--accept-rollback" in str(fetched.stderr):
                self.cli("doctor", URL, "--accept-rollback", who=folder)
                self.git(who, "fetch", "origin", check=False)
            self.git(who, "merge", "-q", "-m", "merge", "origin/main", check=False)
        else:
            return False
        return True

    def put_back_or_delete(self, kept: "list[str]") -> None:
        """What ``gc`` says of a copy of a lost file: one that a snapshot in the history names is put back into a folder and taken again, and must then be known; nobody needs the others."""
        needed = self.needed()
        for name in kept:
            path, sha = f"{sweep.REPO}/{name}", name.rpartition("/")[2][:64]
            if sha in needed and hashlib.sha256(self.files[path]).hexdigest() == sha:
                for who in "ab":
                    (self.work / who / "tree" / f"back-{sha[:8]}.bin").write_bytes(self.files[path])
                    if self.follow(self.run_it(who, "snapshot", lambda who=who: self.snapshot(who, changed=False), "", "  as told "), True).returncode == 0:
                        break
                state = self.head().state
                if sha in state.lost or sha not in payload2.read_listing(self.client, self.rid, sweep.REPO, state.indexes).hashes():
                    self.bad.append(f"{sha[:12]} was put back and taken again as gc says, and is still not known")
            elif sha in needed:
                self.bad.append(f"LOST: {sha[:12]} is in the history, and the copy that gc keeps is not whole")
            self.files.pop(path, None)
        self.stub.listing_cache.clear()

    def cleaned_since_back(self) -> bool:
        """Whether a cleanup of large files ran after the library was put back: only then may one be gone that an older, unpushed snapshot names."""
        back = max((i for i, line in enumerate(self.log) if "the library is put back" in line), default=None)
        return back is not None and any(": payload gc" in line for line in self.log[back:])

    def needed(self) -> "set[str]":
        """The large files that any snapshot in the history of a ref on the server names (``judge`` looks at the newest ones only)."""
        state, found = self.head().state, set()
        bare, tips = sweep.unpacked(self, state), [value for ref, value in state.refs.items() if ref not in state.broken]
        for commit in (run_git(["-C", str(bare), "rev-list", *tips], self.base, self.env).stdout.split() if tips else ()):
            shown = run_git(["-C", str(bare), "show", f"{commit}:{payload2.MANIFEST_PATH}"], self.base, self.env, check=False)
            if shown.returncode == 0:
                found |= payload2.manifest_hashes(shown.stdout, commit)
        return found

    def folder(self, who: str) -> str:
        return f"{who}/vault.git" if self.profile == "vault" and who != "m" else who

    # -- one step --------------------------------------------------------------------------------

    def command(self, who: str) -> "tuple[str, Callable[[], tuple[Any, tuple[str, str] | None]], str]":
        """``(its name, how to run it, the ref it deletes)``."""
        rng = self.rng
        if self.profile == "vault":
            if who != "m" and rng.random() < 0.8:
                return "snapshot", lambda: self.snapshot(who), ""
            name = rng.choice([n for n in ("payload gc", "gc", "gc --full", "repair", "restore") if n != "restore" or "restore" not in self.running])          # one folder for both
            act = {"payload gc": sweep.PGC.run, "gc": sweep.GC.run, "gc --full": sweep.FULL.run, "repair": sweep.REPAIR_M.run, "restore": sweep._restore}[name]
            return name, lambda: (act(self), None), ""
        name = rng.choice(["push", "push", "push", "branch", "branch", "delete", "fetch", "gc", "gc", "gc --full", "repair", "doctor", "fetch" if "clone" in self.running else "clone"])
        ref = rng.choice(["t1", "t2"])
        if name in ("push", "branch"):
            return f"{name} {ref if name == 'branch' else ''}", lambda: self.work_on(who, ref if name == "branch" else "main"), ""
        if name == "delete":
            return f"delete {ref}", lambda: (self.git(who, "push", "origin", f":refs/heads/{ref}", check=False), None), ref
        if name == "fetch":
            return name, lambda: (sweep._whole(self, self.git(who, "fetch", "origin", check=False), self.work / who), None), ""
        if name == "clone":
            return name, lambda: (sweep._clone(self), None), ""
        first, *rest = name.split()
        return name, lambda: (self.cli(first, URL, *rest, who=who), None), ""

    def snapshot(self, who: str, changed: bool = True) -> "tuple[Any, tuple[str, str] | None]":
        tree = self.work / who / "tree"
        if changed or not (tree / "big.bin").exists():
            self.made += 1
            (tree / "big.bin").write_bytes(sweep._big(str(self.rng.randint(1, 4))))
            (tree / f"{who}.txt").write_text(str(self.made), encoding="utf-8")
        done = sweep._snapshot(who).run(self)
        if done.returncode:
            return done, None
        vault = str(self.work / who / "vault.git")
        ref = run_git(["-C", vault, "symbolic-ref", "--short", "HEAD"], self.base, self.env).stdout.strip()
        commit = run_git(["-C", vault, "rev-parse", "HEAD"], self.base, self.env).stdout.strip()
        self.trees[commit] = {n.name: n.read_bytes() for n in tree.iterdir() if n.is_file()}
        return done, (ref, commit)

    def compare_restored(self, state: Any) -> None:
        """The restore ``judge`` has just made holds what the newest snapshot was taken of."""
        want, into = self.trees.get(state.refs.get(state.head, "")), self.work / "restored"
        if want is not None and not self.damaged and not state.lost and into.is_dir():
            other = [n for n, data in want.items() if not (into / n).is_file() or (into / n).read_bytes() != data]
            self.bad += [f"a restore of the newest snapshot gives another {n}" for n in other]

    def moment(self, key: str) -> int:
        """A request of the command *key* to do something at: mostly one from its first write on, where there is most to break."""
        length, first = self.lengths.get(key, _LENGTHS[key])
        return self.rng.randint(first if self.rng.random() < 0.6 else 1, max(length, first))

    def play(self, who: str, note: str = "") -> Play:
        name, act, deletes = self.command(who)
        return self.run_it(who, name, act, deletes, note, kill=self.rng.random() < 0.25)

    def run_it(self, who: str, name: str, act: "Callable[[], tuple[Any, tuple[str, str] | None]]", deletes: str, note: str = "", kill: bool = False) -> Play:
        """One command of *who*, killed or not.  What it says is stored counts; what it deletes does not count any more, whatever it says."""
        key = _key(name)
        at, how, every = (self.moment(key), self.rng.choice(["before", "after"]), self.rng.choice(["one", "all"])) if kill else (0, "", "")
        self.counts += 1
        count, outer = self.base / f"requests-{self.counts}", self.env.get("GRS_DIE")
        self.env["GRS_DIE"] = f"{count}|{at}|{how}|{every}"
        backs, deleted = self.backs, dict(self.deleted)
        self.running.append(name)
        self.pushing = [n.split()[1] for n in self.running if n.startswith("branch")]
        pushes = name.split()[1] if name.startswith("branch") else ""
        self.gone.discard(pushes)
        self.pushed[pushes] = self.pushed.get(pushes, 0) + 1
        pushed = self.pushed.get(deletes)
        self.forget(deletes)
        try:
            done, claim = act()
        finally:
            with self.event:          # a killed command ends while the server's thread is still at what happens in the middle of it
                self.running.pop()
                self.pushing = [n.split()[1] for n in self.running if n.startswith("branch")]
                self.env.pop("GRS_DIE")
                if outer is not None:
                    self.env["GRS_DIE"] = outer
        self.forget(deletes)          # again: a library put back meanwhile brought the promise back, and the delete went on
        self.gone.discard(pushes)
        self.pushed[pushes] += 1
        requests = count.read_bytes() if count.exists() else b""
        kill = kill and len(requests) >= at          # else it had ended before its moment came
        if deletes and done.returncode == 0 and backs == self.backs and self.pushed.get(deletes) == pushed and deletes not in self.pushing:
            self.gone.add(deletes)
        if done.returncode == 0 and not kill:
            self.lengths[key] = (len(requests), max(1, requests.find(b"W") + 1 or len(requests) // 2))
        self.log.append(f"{note}{who}: {name}{f' (killed {how} request {at}, {every})' if kill else ''} -> {done.returncode}, {len(requests)} requests")
        if "Traceback (most recent call last)" in str(done.stdout) + str(done.stderr):
            self.bad.append(f"a traceback of {name}: {(str(done.stdout) + str(done.stderr))[-3500:]}")
        if done.returncode == sweep.NOT_WHOLE and not self.damaged:
            self.bad.append(f"{name} said ok and is not whole")
        if claim and done.returncode == 0 and backs == self.backs and deleted.get(claim[0]) == self.deleted.get(claim[0]):          # a branch another machine deleted meanwhile promises nothing
            self.told.setdefault(claim[0], []).append(claim[1])
        return Play(who, name, act, deletes, done, kill)

    def forget(self, ref: str) -> None:
        if ref:
            self.told.pop(ref, None)
            self.deleted[ref] = self.deleted.get(ref, 0) + 1

    def follow(self, play: Play, interfered: bool) -> Any:
        """Run a refused command again, now alone, after doing what it says.  It must work, and soon."""
        done, rounds = play.done, 0
        while done.returncode and rounds < 5 and not (play.deletes and "remote ref does not exist" in str(done.stderr)):
            told = self.do_as_told(play.who, done, play.name)
            if not told and not (interfered and rounds == 0):
                self.bad.append(f"{play.name} of {play.who} ran alone and is refused without advice: {(str(done.stdout) + str(done.stderr))[-600:]}")
                return done
            done, rounds = self.run_it(play.who, play.name, play.act, play.deletes, "  again ").done, rounds + 1
            self.accepted = []
            if self.may_lose and "are NOT on the server" in str(done.stdout):          # said rightly: the library was put back to before it was stored
                return done
        if rounds == 5:
            self.bad.append(f"{play.name} of {play.who} is refused, whatever is done: {(str(done.stdout) + str(done.stderr))[-600:]}")
        elif rounds > 2 + interfered:
            self.bad.append(f"{play.name} of {play.who} worked only after {rounds} rounds of doing what it says")
        return done

    def library_goes_back(self) -> None:
        k = self.rng.randrange(max(0, len(self.moments) - 6), len(self.moments))
        state, told, damaged = self.moments[k]
        for name, value in state.items():
            held = getattr(self.stub, name)
            held.clear()
            held.update(copy.deepcopy(value))
        self.stub.listing_cache.clear()
        self.told, self.damaged = copy.deepcopy(told), self.damaged or damaged          # a list of damage comes back with the library; ``judge_now`` clears this when there is none
        self.backs += 1
        self.may_lose, self.waiting, self.live, self.gone = _ALL_LARGE, {}, _live(self.head().state), set()
        self.log.append(f"  the library is put back to before step {k}")

    def step(self) -> None:
        rng, early = self.rng, self.backs
        self.moments.append((sweep._server(self), copy.deepcopy(self.told), self.damaged))
        self.days = min(0.0, self.days + rng.choice([0, 0, 0.01, 1, 10, 40]))
        self.when(self.days)
        if rng.random() < 0.08:
            self.library_goes_back()
        who = rng.choice(MACHINES)
        events: "list[Callable[[], Any]]" = []
        if rng.random() < 0.5:
            for other in rng.sample([m for m in MACHINES if m != who], rng.choice([1, 1, 2])):
                events.append(self.library_goes_back if rng.random() < 0.15 else lambda other=other: self.play(other, "    meanwhile "))
        backs, fired = self.backs, 0
        met: "list[Play]" = []
        name, act, deletes = self.command(who)
        at = sorted(self.moment(_key(name)) for _ in events)

        def arm() -> None:
            if events:
                self.stub.beside_at, self.stub.beside = max(at.pop(0), self.stub.requests + 1), happen

        def happen() -> None:
            nonlocal fired
            with self.event:
                fired += 1
                event = events.pop(0)
                other = self.meanwhile(event, self.backs != backs and name not in _READERS)
                if other is not None:
                    met.append(other)
                arm()

        self.stub.requests = 0
        arm()
        play = self.run_it(who, name, act, deletes, kill=rng.random() < 0.25)
        with self.event:
            self.stub.beside_at = 0
        self.judge_now(self.backs != backs, play.done, writes=play.name not in _READERS)
        for one in (*met, play):
            if one.done.returncode:
                done = self.follow(one, bool(fired or one.killed or self.backs != early))
                self.log.append(f"{one.who}: {one.name}, the same after what it says -> {done.returncode}")
                self.judge_now(False, done)

    def judge_now(self, put_back_meanwhile: bool, done: Any, writes: bool = True) -> None:
        found = sweep.judge(self, self.damaged)
        if found and put_back_meanwhile:
            self.set_the_late_entry_aside()
        if found and put_back_meanwhile and writes and done.returncode:          # the library was put back under a command, which said it failed: a repair by a machine with the history mends it
            for who in MACHINES:
                folder = self.folder(who)
                self.cli("doctor", URL, "--accept-rollback", who=folder)
                self.log.append(f"{who}: repair after a put-back -> {sweep.repair_as_told(self, folder).returncode}")
            self.damaged = True
            found = sweep.judge(self, True)
        elif self.damaged and not found and not sweep.judge(self, False):
            self.damaged = False          # nothing is left of it, so everything is asked again
        self.bad += found
        state = self.head().state if not found else None
        if state is not None and not self.damaged:
            self.bad += self.waits(state, put_back_meanwhile)
        if state is None or self.bad:
            raise Stopped
        self.bad += [f"{ref} was deleted, was told ok, and is there" for ref in sorted(self.gone) if f"refs/heads/{ref}" in state.refs]
        self.compare_restored(state)
        if self.bad:
            raise Stopped
        for ref, tips in self.told.items():
            value = state.refs.get(f"refs/heads/{ref}")
            for tip in tips:
                if f"refs/heads/{ref}" in state.broken:
                    continue
                if value is None or value != tip and run_git(["-C", str(self.base / "bare"), "merge-base", "--is-ancestor", tip, value], self.base, self.env, check=False).returncode:
                    self.bad.append(f"LOST: {tip[:12]} was pushed to {ref}, was told ok, and is not in it")
                    raise Stopped

    def set_the_late_entry_aside(self) -> None:
        """What a person does whose log ends in a gap: a command that was stopped had written its entry into a library put back under it, and every command names the one file to rename."""
        said = self.cli("doctor", URL, who=self.folder("m"))
        if asked := re.search(r"rename (\S+) to (\S+) \(nothing is deleted", str(said.stdout) + str(said.stderr)):
            self.client.rename_entry(self.rid, *asked.groups())
            self.log.append(f"  a person renames {asked[1]} to {asked[2]}, as doctor says")

    def waits(self, state: Any, put_back_meanwhile: bool) -> "list[str]":
        """What was taken out of use is there until its day or month is over, and its list stays in the log as long: somebody may still be reading it, and it is the way back from a mistake."""
        now, bad, kinds = time.time() + self.days * sweep.DAY, [], {r.name: r.kind for r in state.retired}
        live = _live(state)
        if self.live is not None and not put_back_meanwhile:          # what one command took out of use and deleted at once was in no list that a judgment saw
            bad += [f"{name} was in use a moment ago, and it is deleted already" for name in sorted(self.live - live) if f"{sweep.REPO}/{name}" not in self.files]
        self.live = live
        for name, until in self.waiting.items():
            if now < until and kinds.get(name) not in _KEEP:
                bad.append(f"the list {name} is {kinds.get(name, 'gone')} {(until - now) / 3600:.0f} hours too early")
        self.waiting = {}
        for r in state.retired:
            if r.kind == "deleting":          # its wait was over and its files are going; an accepted put-back starts the wait of what is left again
                self.unsure.add(r.name)
            if r.kind not in _KEEP:
                continue
            until = repolog.entry_at(self.client, self.rid, sweep.REPO, r.since) + _KEEP[r.kind] - 3600
            self.waiting[r.name] = until
            gone = [n for n in lists2.read_list(self.client, self.rid, sweep.REPO, r.name, r.sha256) if not n.endswith("/") and f"{sweep.REPO}/{n}" not in self.files]
            if gone and put_back_meanwhile:
                self.unsure.add(r.name)          # the library was put back under the command that retired them
            elif gone and now < until and r.name not in self.unsure:
                bad.append(f"{gone[0]} was deleted {(until - now) / 3600:.0f} hours too early (list {r.name})")
        return bad

    # -- a whole trial ---------------------------------------------------------------------------

    def begin(self) -> None:
        self.when(self.days)
        (self.work / "m").mkdir()
        if self.profile == "vault":
            for who in "ab":
                (self.work / who / "tree").mkdir(parents=True)
                if who == "a":
                    done, _claim = self.snapshot("a")
                    assert done.returncode == 0, done.stdout + done.stderr
            shutil.copytree(self.work / "a" / "vault.git", self.work / "b" / "vault.git")
            run_git(["-C", str(self.work / "b" / "vault.git"), "config", "snapshot.source", str(self.work / "b" / "tree")], self.work, self.env)
            return
        shutil.rmtree(self.work / "m")
        init_repo(self.work / "a", self.env)
        self.git("a", "remote", "add", "origin", URL)
        self.new_commit("a")
        self.git("a", "push", "-q", "origin", "main")
        for who in "bm":
            self.clone(who)

    def end(self) -> None:
        self.days = 0.0
        for who in ("ab" if self.profile == "vault" else MACHINES):
            if self.profile == "vault":
                last = self.run_it(who, "snapshot", lambda who=who: self.snapshot(who), "", "at the end ")
            else:
                last = self.run_it(who, "push", lambda who=who: self.work_on(who, "main"), "", "at the end ")
            self.follow(last, True)
        for days, args in ((0, ("gc",)), (40, ("gc", "--full")), (80, ("gc", "--full")), (80, ("doctor",))):
            self.days = float(days)
            self.when(days)
            last = self.run_it("m", " ".join(args), lambda args=args: (self.cli(args[0], URL, *args[1:], who="m"), None), "", "at the end ")
            done = last.done
            if done.returncode and not self.damaged:
                done = self.follow(last, True)
            if not self.damaged:          # before the clock goes on: what this cleanup took out of use must still be there
                self.bad += self.waits(self.head().state, False)
        self.judge_now(False, done)


def shrink_history(ops: "list[Any]", fails: "Callable[[list[Any]], bool]") -> "list[Any]":
    """Delta-debugging shrinker: return a 1-minimal subsequence of *ops* for which ``fails(candidate)`` stays True.

    Removes chunks of size ``n/2, n/4, ..., 1`` until no single removal preserves the failure."""
    current = list(ops)
    if not current or not fails(current):
        return current
    chunk = max(1, len(current) // 2)
    while chunk >= 1 and current:
        removed = False
        i = 0
        while i < len(current):
            candidate = current[:i] + current[i + chunk:]
            if candidate and fails(candidate):
                current = candidate
                removed = True
            else:
                i += chunk
        if not removed:
            if chunk == 1:
                break
            chunk = max(1, chunk // 2)
        else:
            chunk = min(chunk, max(1, len(current) // 2))
    return current


def run_trial(profile: str, seed: int, steps: int) -> "tuple[int, list[str], list[str]]":
    """``(steps played, violations, what happened)``."""
    trial = Trial(seed, profile)
    played = 0
    try:
        trial.begin()
        for _ in range(steps):
            trial.step()
            played += 1
        trial.end()
    except Stopped:
        pass
    except Exception:          # noqa: BLE001 - a trial that breaks is a finding, with its history
        trial.bad.append("the trial broke: " + traceback.format_exc()[-1500:])
    finally:
        try:
            trial.close()
        except OSError as exc:          # what the trial found is told all the same
            trial.bad.append(f"its folder cannot be removed: {exc}")
    return played, trial.bad, trial.log


def main(argv: "list[str] | None" = None) -> int:
    parser = argparse.ArgumentParser(description="Three machines at random.")
    parser.add_argument("-j", type=int, default=12, help="processes at once")
    parser.add_argument("--trials", type=int, default=240)
    parser.add_argument("--first", type=int, default=1000 * int(os.environ.get("GITHUB_RUN_NUMBER", "0")) + 1, help="the first seed (on GitHub: others in every run)")
    parser.add_argument("--steps", type=int, default=15)
    parser.add_argument("--seed", type=int, help="only this one, with all it did")
    parser.add_argument("--profile", choices=("git", "vault"))
    parser.add_argument("--share", type=failure_sweep.share, default=(0, 1), metavar="N/OF")
    args = parser.parse_args(argv)
    seeds = [args.seed] if args.seed is not None else list(range(args.first, args.first + args.trials))
    work = [(p, s) for s in seeds for p in (("git", "vault") if args.profile is None else (args.profile,))][args.share[0]::args.share[1]]
    total = 0
    with concurrent.futures.ProcessPoolExecutor(args.j) as pool:
        jobs = {pool.submit(run_trial, p, s, args.steps): (p, s) for p, s in work}
        for job in concurrent.futures.as_completed(jobs):
            profile, seed = jobs[job]
            try:
                played, bad, log = job.result()
            except Exception as exc:          # noqa: BLE001 - a trial that could not run is not one without violations
                played, bad, log = 0, [f"could not run: {type(exc).__name__}: {exc}"], []
            total += len(bad)
            print(f"{profile} seed {seed}: {played} steps, {len(bad)} violation(s)", *bad, *(log if bad or args.seed is not None else ()), sep="\n  ", flush=True)
    print(f"{total} violation(s)")
    return 1 if total else 0


if __name__ == "__main__":
    sys.exit(main())
