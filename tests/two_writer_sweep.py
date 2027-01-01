"""Two people at once: a whole command B runs before each request of a command A, in turn, and then the repository is judged.

A is run once alone to count its requests.  Then, for each request, the server and every local folder are put back, A is started again, and just before that
request is answered the stub runs B to its end.  Nothing here knows which request is which, so a new one is covered when it is written.

A second kind of pair has no B: **the library is put back** at that request to an earlier moment of the same command (its start, just before its last write, or just after its
first log entry), as a person restoring the library in the web interface would.  Then a fresh clone must also be able to push.

What is a violation (``judge`` and ``_said_ok``): a pack or list the log names that is gone, a list recorded as damaged in a repository nobody damaged, a clone that
fails or is not whole, a ref whose objects are missing and that the log does not say is broken, a push that said ok and is not in its ref, a large file no index lists,
a snapshot that cannot be restored, and a command that is refused and is refused again when it is run once more.

``python tests/two_writer_sweep.py [-j JOBS] [part of a pair's name ...]`` runs the pairs, each in several processes (about an hour of one processor each for the long ones);
``test_two_writers.py`` runs one fixed point for each thing it has found.  Not covered: requests that are truly simultaneous, three machines, a B that is stopped half way.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import copy
import hashlib
import pathlib
import re
import shutil
import subprocess
import sys
import time
from typing import Any, Callable, NamedTuple

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(1, str(pathlib.Path(__file__).resolve().parent.parent))          # run as a script, another checkout may be the installed one

import failure_sweep  # noqa: E402
from e2e_harness import commit_file, init_repo, run_git, run_helper  # noqa: E402

from git_remote_seafile import payload2, repolog  # noqa: E402
from git_remote_seafile.client import SeafileClient  # noqa: E402

URL, REPO, DAY = "seafile://testlib/sweep", "/sweep", 86400
ROOT = failure_sweep.ROOT
#: how many processes share the points of one pair
SHARDS = 4
_CLOCK = "import os, time\n_skew, _real = float(os.environ.get('GRS_SKEW', '0')), time.time\nif _skew:\n    time.time = lambda: _real() + _skew\n"


class World(failure_sweep.World):
    """A server and several people's folders, with a clock that can be moved: the server's and every machine's together (``when``), or one command's (``GRS_SKEW``)."""

    #: runs first in every process of a command
    prelude = _CLOCK
    #: the large files a library that was put back may have taken with it, and that nobody has stored again since: these may be recorded as lost
    may_lose: "frozenset[str]" = frozenset()
    #: only a large-file index was damaged: the files themselves are judged all the same
    packs_are_whole = False

    def __init__(self) -> None:
        super().__init__()
        self.stub.explicit_dirs = True          # an emptied folder stays, as on a real server
        launcher = self.base / "bin" / "_grs_launcher.py"
        launcher.write_text(self.prelude + launcher.read_text(encoding="utf-8"), encoding="utf-8", newline="\n")
        self.env.update({f"GIT_{role}_{what}": "p@example.invalid" for role in ("AUTHOR", "COMMITTER") for what in ("NAME", "EMAIL")})
        self.client = SeafileClient(server_url=self.stub.base_url, token="e2e-token")
        self.rid = self.client.get_repo_id("testlib")

    @property
    def files(self) -> "dict[str, bytes]":
        return self.stub.files.setdefault(self.rid, {})

    def when(self, days: float) -> None:
        self.stub.clock = int(time.time() + days * DAY)
        self.env["GRS_SKEW"] = str(days * DAY)

    def git(self, who: str, *args: str, check: bool = True, **env: str) -> Any:
        return run_git(list(args), self.work / who, {**self.env, **env}, check=check)

    def cli(self, *args: str, who: str = "m", **env: str) -> Any:
        return run_helper(list(args), self.work / who, {**self.env, **env}, check=False)

    def snapshot_tool(self, *args: str, who: str = "m") -> Any:
        code = f"{self.prelude}import sys\nsys.path.insert(0, {str(ROOT)!r})\nsys.argv = ['git-seafile-snapshot', *sys.argv[1:]]\nfrom git_remote_seafile.snapshot import cli\nsys.exit(cli.main())"
        return subprocess.run([sys.executable, "-c", code, *args], cwd=str(self.work / who), env=self.env, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=600)

    def head(self) -> repolog.Head:
        found = repolog.read_head(self.client, self.rid, REPO)
        assert found is not None
        return found

    def commit(self, who: str, name: str) -> None:
        commit_file(self.work / who, f"{name}.txt", f"{name}\n", name, self.env)

    def clone(self, who: str) -> None:
        run_git(["clone", "-q", URL, str(self.work / who)], self.work, self.env)
        self.git(who, "config", "seafile.gcthreshold", "2")

    def beside(self, at: int, what: "Callable[[], Any]") -> None:
        """Run *what* just before request number *at*, counted from now (0: only count)."""
        self.stub.requests = 0
        self.stub.trace.clear()
        self.stub.beside_at, self.stub.beside = at, what


# -- the repositories ------------------------------------------------------------------------------


def aged(w: World) -> None:
    """A history of 100 days in which every step of ``gc`` has something to do now.  ``a`` and ``b`` hold work they have not pushed; ``m`` and ``r`` clean up; ``f`` fetches."""
    w.when(-100)
    init_repo(w.work / "a", w.env)
    w.git("a", "remote", "add", "origin", URL)

    def push_a(*names: str) -> None:
        for name in names:
            w.commit("a", name)
            w.git("a", "push", "-q", "origin", "HEAD")

    def branch_come_and_gone(name: str) -> None:
        w.git("a", "checkout", "-q", "-b", name)
        push_a(name)
        w.git("a", "push", "-q", "origin", f":{name}")
        w.git("a", "checkout", "-q", "main")

    push_a("o0", "o1")
    branch_come_and_gone("gone")
    w.clone("m")
    for args in (("gc", URL), ("gc", URL, "--full")):
        done = w.cli(*args)
        assert done.returncode == 0, done.stdout + done.stderr
    for ext in ("pack", "idx"):
        w.files[f"{REPO}/objects/pack2/pack-{'ab' * 20}-0-deadbeef.{ext}"] = b"orphan"
    w.client.list_dir(w.rid, f"{REPO}/objects/pack2", fresh=True)          # the stub dates a file when it is first listed
    push_a("p")
    w.when(0)
    push_a("n0", "n1")
    w.git("a", "checkout", "-q", "-b", "topic")
    push_a("topic")
    w.git("a", "checkout", "-q", "main")
    for who in "brf":
        w.clone(who)
    w.git("m", "fetch", "-q", "origin")
    branch_come_and_gone("gone2")
    w.commit("a", "from_a")
    w.git("a", "branch", "new_a")
    w.git("a", "checkout", "-q", "-b", "leans", "topic")
    w.commit("a", "leans")
    w.git("a", "checkout", "-q", "main")
    w.commit("b", "from_b")
    w.git("b", "branch", "new_b")
    w.git("b", "checkout", "-q", "-b", "topic", "origin/topic")
    w.commit("b", "t2")
    w.git("b", "checkout", "-q", "main")


def damaged(w: World) -> None:
    """As ``aged``, and the pack that holds an older commit of main is gone.  ``a`` has everything; ``empty`` has nothing."""
    aged(w)
    del w.files[f"{REPO}/objects/pack2/{w.head().state.packs[-3].name}"]
    init_repo(w.work / "empty", w.env)


def new(w: World) -> None:
    """Nothing is there yet, and two people are about to push."""
    w.when(0)
    for who in "ab":
        init_repo(w.work / who, w.env)
        w.git(who, "remote", "add", "origin", URL)
        w.commit(who, who)
        w.git(who, "branch", f"new_{who}")
    (w.work / "m").mkdir()


def _big(what: str) -> bytes:
    return (what * 7 + "\n").encode() * 20_000


def vault(w: World) -> None:
    """Snapshots with a large file: one version only an older snapshot needs, and one that went out of use 100 days ago."""
    w.when(-100)
    (w.work / "m").mkdir()
    tree = w.work / "a" / "tree"
    tree.mkdir(parents=True)

    def snap(what: str) -> None:
        (tree / "big.bin").write_bytes(_big(what))
        (tree / "note.txt").write_text(what, encoding="utf-8")
        done = SNAP_A.run(w)
        assert done.returncode == 0, done.stdout + done.stderr

    snap("1")
    snap("2")
    done = PGC.run(w)
    assert done.returncode == 0, done.stdout + done.stderr
    w.client.list_dir(w.rid, f"{REPO}/log/0", fresh=True)
    snap("3")
    w.when(0)
    snap("4")
    shutil.copytree(w.work / "a", w.work / "b", symlinks=True)
    run_git(["-C", str(w.work / "b" / "vault.git"), "config", "snapshot.source", str(w.work / "b" / "tree")], w.work, w.env)
    for who, big in (("a", "3"), ("b", "1")):
        (w.work / who / "tree" / "big.bin").write_bytes(_big(big))
        (w.work / who / "tree" / f"{who}.txt").write_text("new", encoding="utf-8")


def new_vault(w: World) -> None:
    """Nothing is there yet, and a first snapshot with a large file is about to run."""
    w.when(0)
    (w.work / "m").mkdir()
    tree = w.work / "a" / "tree"
    tree.mkdir(parents=True)
    (tree / "big.bin").write_bytes(_big("1"))
    (tree / "note.txt").write_text("1", encoding="utf-8")


def no_index(w: World) -> None:
    """As ``vault``, and the newest large-file index is damaged."""
    vault(w)
    w.packs_are_whole = True
    w.files[f"{REPO}/lists2/{w.head().state.indexes[-1].name}"] = b"damaged"


# -- the commands ----------------------------------------------------------------------------------


class Command(NamedTuple):
    run: "Callable[[World], Any]"
    #: ``(who, source, destination)`` of every ref it pushes (an empty source deletes)
    claims: "tuple[tuple[str, str, str], ...]" = ()
    #: whose snapshot it takes
    snaps: str = ""
    #: it may replace or delete a value **git listed for it**, so a push that was in the log by then is not lost
    replaces: bool = False


def push(who: str, *specs: str, flags: "tuple[str, ...]" = ()) -> Command:
    return Command(lambda w: w.git(who, "push", *flags, "origin", *specs, check=False), tuple((who, *spec.split(":")) for spec in specs),          # type: ignore[misc]
                   replaces="--force" in flags or any(spec.startswith(":") for spec in specs))


def cli(name: str, *args: str, who: str = "m") -> Command:
    return Command(lambda w: w.cli(name, URL, *args, who=who))


def _snapshot(who: str) -> Command:
    def _run(w: World) -> Any:
        vault = w.work / who / "vault.git"
        if not (vault / ".git").exists() and not (vault / "HEAD").exists():
            run_git(["init", "-q", str(vault)], w.work, w.env)
            run_git(["symbolic-ref", "HEAD", "refs/heads/snapshot"], vault, w.env)
            run_git(["config", "snapshot.payload", "100K"], vault, w.env)
        return w.snapshot_tool(str(w.work / who / "tree"), "--vault", str(vault), "--remote", URL, who=who)
    return Command(_run, (), who)


def then(*commands: Command) -> Command:
    """One command after the other, as long as each works."""
    def run(w: World) -> Any:
        for command in commands:
            done = command.run(w)
            if done.returncode:
                break
        return done
    return Command(run, tuple(claim for command in commands for claim in command.claims), replaces=any(command.replaces for command in commands))


def _whole(w: World, done: Any, folder: pathlib.Path) -> Any:
    """*done*, turned into a failure that is never right when what it left in *folder* is not whole."""
    if done.returncode == 0:
        looked = run_git(["fsck", "--full", "--no-dangling"], folder, w.env, check=False)
        if looked.returncode:
            done.returncode = NOT_WHOLE
            done.stderr += looked.stderr
    return done


NOT_WHOLE = 77


def _clone(w: World) -> Any:
    into = w.work / "into"
    if into.exists():
        failure_sweep._remove(into)
    return _whole(w, run_git(["clone", "-q", URL, str(into)], w.work, w.env, check=False), into)


def _restore(w: World) -> Any:
    into = w.work / "restored"
    if into.exists():
        failure_sweep._remove(into)
    done = w.snapshot_tool("restore", "--remote", URL, "--into", str(into))
    if done.returncode == 0 and not (into / "big.bin").exists():
        done.returncode = NOT_WHOLE
    return done


CLONE, RESTORE = Command(_clone), Command(_restore)
#: not a command: the library goes back to an earlier moment of the other one
PUT_BACK = Command(lambda w: None)
FETCH = Command(lambda w: _whole(w, w.git("f", "fetch", "origin", check=False), w.work / "f"))
SNAP_A, SNAP_B = _snapshot("a"), _snapshot("b")
PGC = Command(lambda w: w.snapshot_tool("payload", "gc", "--remote", URL, "--vault", str(w.work / ("b" if (w.work / "b").exists() else "a") / "vault.git"),
                                        "--payload-delete", "--payload-keep", "1", "--payload-accept-loss", *getattr(w, "accepted", ())))
GC, FULL, GC_R, FULL_R = cli("gc"), cli("gc", "--full"), cli("gc", who="r"), cli("gc", "--full", who="r")
REPAIR, REPAIR_R, REPAIR_EMPTY, REPAIR_M = cli("repair", who="a"), cli("repair", who="r"), cli("repair", who="empty"), cli("repair")
DOCTOR, SET_HEAD = cli("doctor"), cli("set-head", "topic", who="r")
A, B = push("a", "main:main"), push("b", "main:main")
NEW_A, NEW_B = push("a", "new_a:new_a"), push("b", "new_b:new_b")
FORCE_A, FORCE_B = push("a", "main:main", flags=("--force",)), push("b", "main:main", flags=("--force",))
DELETE, DELETE_A, FORCE_DELETE, TOPIC_B = push("b", ":topic"), push("a", ":topic"), push("a", ":topic", flags=("--force",)), push("b", "topic:topic")
FORCE_NEW, NEW_SAME = push("a", "new_a:same", flags=("--force",)), push("b", "new_b:same")
FORCE_TAG, TAG = push("a", "new_a:refs/tags/t", flags=("--force",)), push("b", "new_b:refs/tags/t")
DELETE_AND_FULL = then(DELETE, FULL)
TWO = then(push("b", "main:one"), push("b", "main:two"))

#: name -> (the repository, the command that is interrupted, the command that runs in the middle of it)
PAIRS: "dict[str, tuple[Callable[[World], None], Command, Command]]" = {
    "push/push": (aged, A, B), "push/push_other": (aged, A, NEW_B), "force/push": (aged, FORCE_A, B), "push/force": (aged, A, FORCE_B), "force/force": (aged, FORCE_A, FORCE_B),
    "force_delete/push": (aged, FORCE_DELETE, TOPIC_B), "force/delete": (aged, push("b", "main:topic", flags=("--force",)), DELETE_A), "force_new/new": (aged, FORCE_NEW, NEW_SAME), "force_tag/tag": (aged, FORCE_TAG, TAG),
    "push/gc": (aged, A, GC), "push/gc_full": (aged, A, FULL), "leans/delete+full": (aged, push("a", "leans:leans"), DELETE_AND_FULL), "no_pack/delete+full": (aged, push("a", "topic:again"), DELETE_AND_FULL),
    "delete/push": (aged, DELETE_A, TOPIC_B), "push/delete": (aged, TOPIC_B, DELETE_A), "delete/gc": (aged, DELETE, GC), "delete/gc_full": (aged, DELETE, FULL),
    "gc/push": (aged, GC, A), "gc/delete": (aged, GC, DELETE), "gc/gc": (aged, GC, GC_R), "gc/gc_full": (aged, GC, FULL_R),
    "gc_full/push": (aged, FULL, A), "gc_full/delete": (aged, FULL, DELETE), "gc_full/gc": (aged, FULL, GC_R), "gc_full/gc_full": (aged, FULL, FULL_R), "gc_full/set_head": (aged, FULL, SET_HEAD),
    "repair_whole/gc": (aged, REPAIR, GC), "repair_whole/gc_full": (aged, REPAIR, FULL), "gc/repair_whole": (aged, GC, REPAIR), "set_head/delete": (aged, SET_HEAD, DELETE),
    "repair/gc": (damaged, REPAIR, GC), "repair/gc_full": (damaged, REPAIR, FULL), "repair/push_other": (damaged, REPAIR, NEW_B), "repair/push": (damaged, REPAIR, B), "repair/repair": (damaged, REPAIR, REPAIR_R),
    "gc/repair": (damaged, GC, REPAIR), "gc_full/repair": (damaged, FULL, REPAIR), "push/repair": (damaged, NEW_B, REPAIR),
    "repair_empty/push_other": (damaged, REPAIR_EMPTY, NEW_B), "repair_empty/push": (damaged, REPAIR_EMPTY, B), "push/repair_empty": (damaged, NEW_B, REPAIR_EMPTY),
    "clone/push": (aged, CLONE, A), "clone/gc": (aged, CLONE, GC), "clone/gc_full": (aged, CLONE, FULL), "clone/delete": (aged, CLONE, DELETE), "clone/repair": (damaged, CLONE, REPAIR),
    "fetch/push": (aged, FETCH, A), "fetch/gc": (aged, FETCH, GC), "fetch/gc_full": (aged, FETCH, FULL), "fetch/delete": (aged, FETCH, DELETE),
    "doctor/gc": (aged, DOCTOR, GC_R), "doctor/push": (aged, DOCTOR, A), "doctor/gc_full": (aged, DOCTOR, FULL_R),
    "first/first": (new, A, B), "first/other": (new, NEW_A, NEW_B), "first/two": (new, NEW_A, TWO), "clone/first_two": (new, CLONE, TWO), "doctor/first_two": (new, DOCTOR, TWO), "gc/first_two": (new, GC, TWO),
    "snapshot/payload_gc": (vault, SNAP_A, PGC), "payload_gc/snapshot": (vault, PGC, SNAP_A), "snapshot/gc": (vault, SNAP_B, GC), "gc/snapshot": (vault, GC, SNAP_B), "snapshot/snapshot": (vault, SNAP_A, SNAP_B),
    "payload_gc/payload_gc": (vault, PGC, PGC), "payload_gc/gc": (vault, PGC, GC), "gc/payload_gc": (vault, GC, PGC), "restore/payload_gc": (vault, RESTORE, PGC), "restore/gc": (vault, RESTORE, GC), "restore/snapshot": (vault, RESTORE, SNAP_A),
    "index/snapshot": (no_index, REPAIR_M, SNAP_A), "snapshot/index": (no_index, SNAP_A, REPAIR_M), "index/gc": (no_index, REPAIR_M, GC), "gc/index": (no_index, GC, REPAIR_M), "index/index": (no_index, REPAIR_M, REPAIR_M),
    "repair_whole/payload_gc": (vault, REPAIR_M, PGC), "payload_gc/repair_whole": (vault, PGC, REPAIR_M),
    **{f"{name}/put_back": (setup, command, PUT_BACK) for name, setup, command in (
        ("push", aged, A), ("force", aged, FORCE_A), ("delete", aged, DELETE), ("first", new, A), ("first_snapshot", new_vault, SNAP_A), ("set_head", aged, SET_HEAD), ("gc", aged, GC), ("gc_full", aged, FULL),
        ("repair_whole", aged, REPAIR), ("repair", damaged, REPAIR), ("repair_empty", damaged, REPAIR_EMPTY), ("snapshot", vault, SNAP_A), ("payload_gc", vault, PGC), ("index", no_index, REPAIR_M))},
}


# -- the verdict -----------------------------------------------------------------------------------


def _sha(data: "bytes | None") -> str:
    return "" if data is None else hashlib.sha256(data).hexdigest()


def unpacked(w: World, state: repolog.State) -> pathlib.Path:
    """A bare repository of what the packs of *state* hold now."""
    bare = w.base / "bare"
    if bare.exists():
        failure_sweep._remove(bare)
    run_git(["init", "-q", "--bare", str(bare)], w.base, w.env)
    for pack in state.packs:
        data = w.files.get(f"{REPO}/objects/pack2/{pack.name}")
        if data:
            subprocess.run(["git", "-C", str(bare), "unpack-objects", "-q"], input=data, env=w.env, capture_output=True, check=False)
    return bare


def judge(w: World, damage: bool = False) -> "list[str]":
    """What is wrong with the repository now.  *damage*: something was broken on purpose, so a list may be recorded as damaged and a ref as broken."""
    try:
        head = w.head()
        repolog.require_resolved(head)
    except Exception as exc:          # noqa: BLE001 - whatever stops a reader is the finding
        return [f"the log cannot be read: {exc}"]
    state, bad = head.state, []
    bad += [f"{p.name} is gone or damaged" for p in state.packs if _sha(w.files.get(f"{REPO}/objects/pack2/{p.name}")) != p.sha256]
    lists = (*state.indexes, *state.retired, *((state.seen,) if state.seen else ()))
    bad += [f"{item.name} is gone or damaged" for item in lists if _sha(w.files.get(f"{REPO}/lists2/{item.name}")) != item.sha256]
    if not damage:
        bad += [f"{r.name} records damage and nothing was damaged" for r in state.retired if r.kind == "damaged"]
        bad += [f"{name} is recorded as broken and nothing was damaged" for name in state.broken]
    # Every ref the log calls sound is whole in the packs the log names, however the helper reads them.
    bare = unpacked(w, state)
    for name, value in state.refs.items():
        whole = run_git(["-C", str(bare), "rev-list", "--objects", value], w.base, w.env, check=False).returncode == 0
        if not whole and name not in state.broken:
            bad.append(f"{name} is broken and the log does not say so")
    if not state.broken:
        look = failure_sweep._refs(w)
        if "NOT WHOLE" in look or not look.strip() and state.refs or "cannot clone" in look:
            bad.append(f"a mirror clone: {look[:200]}" + (f" ({w.why})" if "cannot clone" in look else ""))
        elif set(look.split("\n")) - {""} != {f"{name} {value}" for name, value in state.refs.items()}:
            bad.append(f"a mirror clone shows other refs than the log: {look[:300]}")
    if state.indexes and (w.packs_are_whole or not damage) and not any(text.startswith(item.name) for item in state.indexes for text in bad):          # an index that is gone is said above
        bad += _large_files(w, state, bare)
    return bad


def _large_files(w: World, state: repolog.State, bare: pathlib.Path) -> "list[str]":
    """Every large file a ref needs is listed, and one of its listed copies holds the bytes; and a restore works."""
    listing = payload2.read_listing(w.client, w.rid, REPO, state.indexes)
    good = {sha for sha, names in listing.names.items() if any(_sha(w.files.get(payload2.object_path(REPO, n))) == sha for n in names)}
    bad = []
    for ref, value in state.refs.items():
        shown = run_git(["-C", str(bare), "show", f"{value}:{payload2.MANIFEST_PATH}"], w.base, w.env, check=False)
        if shown.returncode == 0:
            need = payload2.manifest_hashes(shown.stdout, ref)
            if need - listing.hashes() - set(state.lost):
                bad.append(f"a large file of {ref} is in no index")
            elif need - good - (set(state.lost) & w.may_lose):
                bad.append(f"a large file of {ref} is gone")
    w.may_lose -= good
    done = _restore(w)
    return bad if done.returncode == 0 else [*bad, "a restore fails: " + (done.stdout + done.stderr)[-300:]]


def _said_ok(w: World, commands: "list[tuple[Command, int]]") -> "list[str]":
    """Pushes and snapshots that said ok and are not there, of *commands* with their exit codes."""
    try:
        refs = w.head().state.refs
    except Exception:          # noqa: BLE001 - no readable log: ``judge`` says so
        return []
    look = w.base / "bare"
    bad = []

    def holds(value: "str | None", want: str) -> bool:
        return value is not None and (value == want or run_git(["-C", str(look), "merge-base", "--is-ancestor", want, value], w.base, w.env, check=False).returncode == 0)

    for command, code in commands:
        if code:
            continue
        for who, src, dst in command.claims:
            if src and not holds(refs.get(dst if dst.startswith("refs/") else f"refs/heads/{dst}"), w.git(who, "rev-parse", src).stdout.strip()):
                bad.append(f"LOST: {who} pushed {src}:{dst}, was told ok, and it is not in the ref")
        if command.snaps:
            tip = run_git(["-C", str(w.work / command.snaps / "vault.git"), "rev-parse", "HEAD"], w.base, w.env).stdout.strip()
            if not any(holds(value, tip) for value in refs.values()):
                bad.append(f"LOST: the snapshot of {command.snaps} said ok and no ref holds it")
            elif (restored := _restore(w)).returncode:          # also after damage: the snapshot had the files, and said they are stored
                bad.append(f"LOST: the snapshot of {command.snaps} said ok and cannot be restored: {(restored.stdout + restored.stderr)[-300:]}")
    return bad


def _server(w: World) -> "dict[str, Any]":
    return {name: copy.deepcopy(getattr(w.stub, name)) for name in failure_sweep._SERVER_STATE}


def _put_back_between(w: World, earlier: int, at: int) -> "list[Any]":
    """Before request *at*, the server is what it was just before request *earlier*.  The list returned gets what was put back when that happened."""
    kept: "dict[str, Any]" = {}
    done: "list[Any]" = []

    def look() -> None:
        kept.update(_server(w))
        w.stub.beside_at, w.stub.beside = at, restore

    def restore() -> None:
        for name, value in kept.items():
            held = getattr(w.stub, name)
            held.clear()
            held.update(value)
        w.stub.listing_cache.clear()
        done.append(copy.deepcopy(kept))

    w.beside(earlier, look)
    return done


def _moments(trace: "list[str]", n: int, entry: int) -> "list[int]":
    """The earlier requests a restore before request *n* goes back to: the first, the last write, and the one after the first log entry."""
    writes = [m for m, request in enumerate(trace[:n - 1], 1) if not request.startswith("GET ") or "upload-link" in request]
    return sorted({m for m in (1, writes[-1] if writes else 0, entry) if 0 < m < n})


def _restore_verdict(w: World, restored: "dict[str, Any]", code: int, damage: bool) -> "list[str]":
    """What a command did wrong around a library restore.  What the restored library itself lacks is the restore's doing.  A command that failed said so, and then ``repair``
    from a clone that has the history must mend what it left."""
    after = _server(w)

    def put(state: "dict[str, Any]") -> None:
        for name, value in state.items():
            held = getattr(w.stub, name)
            held.clear()
            held.update(copy.deepcopy(value))
        w.stub.listing_cache.clear()

    put(restored)
    before = set(judge(w, damage))
    put(after)
    bad = [text for text in judge(w, damage) if text not in before]
    if bad and code:
        mended, still = _mend(w)
        bad = [f"{text} (and repair from a clone, exit {mended.returncode}, does not mend it)" for text in [*judge(w, True), *still] if text not in before]
    return bad


def repair_as_told(w: World, here: str) -> Any:
    """``repair`` in *here*; when it asks for the folders of the lists or the large files to be made if they are gone for good (never the pack folder: a clone that has everything must manage, W490),
    that, and ``repair`` again.  The last one's result."""
    mended = w.cli("repair", URL, who=here)
    asked = re.search(r"the folders? (.+?) could not be read .*make (?:an empty folder|empty folders)", mended.stdout + mended.stderr)
    folders = asked.group(1).split(" and ") if asked else []
    if mended.returncode and folders and not any(f.endswith("/objects/pack2") for f in folders):
        person = failure_sweep._client(w)[0]          # a new client each time: ``w.client`` remembers the folders it made before the library was put back, and made nothing
        for folder in folders:
            person.mkdir_p(w.rid, folder)
        mended = w.cli("repair", URL, who=here)
    return mended


def _mend(w: World) -> "tuple[Any, list[str]]":
    """Do what the commands say, in the folder that has the history: ``repair``; and in a vault the snapshot again, which must then be restorable.  ``(the last repair, what is still wrong
    with the large files)``."""
    vault_dir = w.work / "a" / "vault.git"
    mended = repair_as_told(w, "a/vault.git" if vault_dir.exists() else "a")
    if not vault_dir.exists():
        return mended, []
    again = SNAP_A.run(w)
    return mended, [f"the snapshot after it fails: {(again.stdout + again.stderr)[-300:]}"] if again.returncode else _said_ok(w, [(SNAP_A, 0)])


def _next_push_works(w: World) -> "list[str]":
    into = w.work / "after"
    if into.exists():
        failure_sweep._remove(into)
    cloned = run_git(["clone", "-q", URL, str(into)], w.work, w.env, check=False)
    if cloned.returncode:
        return []          # ``judge`` says what a clone does not give
    commit_file(into, "after.txt", "after\n", "after", w.env)
    pushed = run_git(["push", "-q", "origin", "HEAD:refs/heads/after"], into, w.env, check=False)
    return [] if pushed.returncode == 0 else [f"the next push is refused: {pushed.stderr.strip()[-300:]}"]


def run_pair(name: str, shard: int = 0, shards: int = 1, *, only: "Callable[[str], bool]" = lambda request: True) -> "tuple[int, list[str]]":
    """``(points run, violations)`` of one share of a pair.  *only* picks the points by the request they fall before."""
    setup, first, second = PAIRS[name]
    damage = setup in (damaged, no_index)
    w = World()
    try:
        setup(w)
        w.keep()
        w.beside(0, lambda: None)
        first.run(w)
        trace = list(w.stub.trace)
        # Up to its first look into a log folder a command has listed nothing, and the request after it asks where to put its entry sends the entry.
        listed = next((n for n, request in enumerate(trace, 1) if f"/dir/?p={REPO}/log/" in request), 0)
        sent = next((n for n, request in enumerate(trace, 1) if f"/upload-link/?p={REPO}/log/" in request), len(trace)) + 1
        step = max(1, len(trace) // 150)          # a large-file cleanup lists 256 folders: every point of the rest, and a sample of those
        points = [n for n, request in enumerate(trace, 1) if only(request) and (n % step == 0 or "payload2/" not in request)]
        found: "list[str]" = []
        ran = 0
        if second is PUT_BACK:
            entry = sent + 1          # the request after the one that sends the first entry
            for n, earlier in [(at, m) for at in points for m in _moments(trace, at, entry)][shard::shards]:
                w.put_back()
                happened = _put_back_between(w, earlier, n)
                done = first.run(w)
                w.stub.beside_at = 0
                if not happened:
                    continue
                ran += 1
                bad = [] if done.returncode != NOT_WHOLE else ["a clone, fetch or restore said ok and is not whole"]
                bad += _said_ok(w, [(first, done.returncode)] if n <= sent else []) + _restore_verdict(w, happened[0], done.returncode, damage)
                if not damage:
                    bad += _next_push_works(w)
                found += [f"{name} [#{n} {trace[n - 1][:100]}; back to before #{earlier}] exit {done.returncode}: {text}" for text in bad]
            return ran, found
        for n in points[shard::shards]:
            w.put_back()
            others: "list[Any]" = []
            w.beside(n, lambda into=others: into.append(second.run(w)))
            done = first.run(w)
            w.stub.beside_at = 0
            if not others:
                continue          # this run made fewer requests
            ran += 1
            codes = (done.returncode, others[0].returncode)
            bad = [] if NOT_WHOLE not in codes else ["a clone, fetch or restore said ok and is not whole"]
            seen = [(command, code) for command, code, overwritten in ((first, codes[0], second.replaces and n > sent), (second, codes[1], first.replaces and n <= listed)) if not overwritten]
            bad += judge(w, damage) + _said_ok(w, seen)
            refused = (done.returncode != 0 and not first.claims and not damage)
            if refused and name == "set_head/delete" and "does not exist on remote" in done.stdout + done.stderr:
                refused = False          # the branch it was to point at is deleted: there is nothing to run again
            if refused and first.run(w).returncode != 0:
                bad.append(f"refused, and refused again: {(done.stdout + done.stderr)[-300:]}")
            found += [f"{name} [#{n} {trace[n - 1][:110]}] exits {codes}: {text}" for text in bad]
        return ran, found
    finally:
        w.close()


def main(argv: "list[str] | None" = None) -> int:
    parser = argparse.ArgumentParser(description="A whole command between each two requests of another.")
    parser.add_argument("-j", type=int, default=12, help="processes at once")
    parser.add_argument("--share", type=failure_sweep.share, default=(0, 1), metavar="N/OF", help="only every OF-th job, from the N-th (one runner of several)")
    parser.add_argument("pairs", nargs="*", help="parts of the names of the pairs to run (all of them without one)")
    args = parser.parse_args(argv)
    names = [n for n in PAIRS if not args.pairs or any(part in n for part in args.pairs)]
    total = 0
    with concurrent.futures.ProcessPoolExecutor(args.j) as pool:
        jobs = {pool.submit(run_pair, name, shard, SHARDS): (name, shard) for name, shard in [(n, s) for n in names for s in range(SHARDS)][args.share[0]::args.share[1]]}
        for job in concurrent.futures.as_completed(jobs):
            name, shard = jobs[job]
            try:
                ran, found = job.result()
            except Exception as exc:          # noqa: BLE001 - a share that could not run is not a share without violations
                ran, found = 0, [f"{name} share {shard} could not run: {type(exc).__name__}: {exc}"]
            total += len(found)
            print(f"{name} {shard + 1}/{SHARDS}: {ran} points, {len(found)} violation(s)", *found, sep="\n  ", flush=True)
    print(f"{total} violation(s)")
    return 1 if total else 0


if __name__ == "__main__":
    sys.exit(main())
