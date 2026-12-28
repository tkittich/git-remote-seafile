"""Every stored file and folder of a repository, a vault and an ``sfblob`` store, deleted or damaged by hand, and then every command.

``failure_sweep`` starts from a whole library and lets a request fail; here the requests work and the library was harmed before the command began.  Nothing here knows
what a file is for: whatever a build stores is harmed, so a new kind of file is covered when it is written.  After each command:

* **crash**: a traceback.
* **silent**: a command that reads said nothing and gave something else than what was stored; a command that checks passed what is not whole.
* **remade**: a folder somebody deleted is there again without what it held: the library's trash does not list the deleted one any more (F40).
* **lost**: the person then does what the messages say -- puts the harmed file back as the web interface does, and runs ``repair`` once if that is not enough -- and
  something stored before, or something the command said it stored, is still not there.

``python tests/damage_sweep.py [-j N] [kind[/command] ...]`` runs all of it, side by side; ``test_damage_sweep.py`` runs a small part.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import pathlib
import re
import sys
import time
from dataclasses import dataclass
from typing import Callable

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import failure_sweep as fs  # noqa: E402
from e2e_harness import REPO_ID, commit_file, init_repo, run_git, run_helper  # noqa: E402
from failure_sweep import URL, World  # noqa: E402

HARMS = ("delete", "cut", "flip", "empty")
READS, CHECKS, WRITES = "reads", "checks", "writes"


@dataclass(frozen=True)
class Command:
    does: str
    run: "Callable[[World], int]"
    adds: "Callable[[World], frozenset[str]]" = lambda world: frozenset()          # what is stored too when it said yes
    drops: str = "(?!)"          # what it may take away: a pattern of :func:`whole` lines


def _files(world: World) -> "dict[str, bytes]":
    return world.stub.files.setdefault(REPO_ID, {})


def _hashed(world: World, folder: str) -> "set[str]":
    """The stored contents below *folder* that are what their names promise."""
    return {f"content {found[0]}" for path, data in _files(world).items() if f"/{folder}/" in path and (found := re.findall(r"[0-9a-f]{64}", path)) and hashlib.sha256(data).hexdigest() == found[0]}


# --- git

def _git_build(world: World) -> None:
    src = init_repo(world.work / "src", world.env)
    run_git(["remote", "add", "origin", URL], src, world.env)
    for n in range(3):
        commit_file(src, f"f{n}.txt", f"{n}\n" * 50, f"c{n}", world.env)
        run_git(["push", "-q", "origin", "main"], src, world.env)
    assert run_helper(["gc", URL, "--full"], src, world.env, check=False).returncode == 0          # a retired list, and packs only it names
    commit_file(src, "after.txt", "after\n" * 50, "after", world.env)
    run_git(["push", "-q", "origin", "main"], src, world.env)
    run_git(["push", "-q", "origin", "main:going"], src, world.env)
    run_git(["clone", "-q", URL, str(world.work / "seen")], world.work, world.env)
    stranger = init_repo(world.work / "stranger", world.env)          # a machine that never saw this repository: it remembers nothing of its log
    run_git(["remote", "add", "origin", URL], stranger, world.env)
    commit_file(stranger, "s.txt", "s\n" * 50, "stranger", world.env)
    run_git(["checkout", "-q", "-b", "extra"], src, world.env)
    commit_file(src, "extra.txt", "extra\n" * 50, "extra", world.env)


def _git_whole(world: World) -> "frozenset[str]":
    refs = fs._refs(world)
    return frozenset() if "NOT WHOLE" in refs else frozenset(line for line in refs.splitlines() if line.startswith("refs/"))


def _git(*args: str, at: str = "src") -> "Callable[[World], int]":
    return lambda world: world.ran(run_git(list(args), world.work / at, world.env, check=False))


def _helper(*args: str, at: str = "src") -> "Callable[[World], int]":
    return lambda world: world.ran(run_helper([args[0], URL, *args[1:]], world.work / at, world.env, check=False))


def _extra(world: World) -> "frozenset[str]":
    return frozenset({"refs/heads/extra " + run_git(["rev-parse", "extra"], world.work / "src", world.env).stdout.strip()})


def _stranger(world: World) -> "frozenset[str]":
    return frozenset({"refs/heads/stranger " + run_git(["rev-parse", "HEAD"], world.work / "stranger", world.env).stdout.strip()})


GIT = {
    "clone": Command(READS, lambda world: world.ran(run_git(["clone", "-q", "--mirror", URL, str(world.base / "got")], world.base, world.env, check=False))),
    "fetch": Command(WRITES, _git("fetch", "-q", "origin", at="seen")),
    "push": Command(WRITES, _git("push", "-q", "origin", "extra"), _extra),
    "push_stranger": Command(WRITES, _git("push", "-q", "origin", "HEAD:refs/heads/stranger", at="stranger"), _stranger),
    "delete": Command(WRITES, _git("push", "-q", "origin", ":going"), drops="refs/heads/going "),
    "gc": Command(WRITES, _helper("gc")),
    "gc_full": Command(WRITES, _helper("gc", "--full")),
    "repair": Command(WRITES, _helper("repair")),
    "doctor": Command(CHECKS, _helper("doctor")),
    "upgrade": Command(WRITES, _helper("upgrade", "--yes")),
    "set_head": Command(WRITES, _helper("set-head", "main")),
}


# --- vault

def _vault_args(world: World) -> "list[str]":
    return ["--source", str(world.work / "tree"), "--vault", str(world.work / "vault.git"), "--remote", URL, "--payload-min-size", "100K"]


def _vault_build(world: World) -> None:
    fs._a_snapshot(world)
    tree = world.work / "tree"
    (tree / "second.bin").write_bytes(b"second " * 60_000)
    (tree / "big.bin").unlink()          # only the first snapshot names it now
    assert fs._snapshot_tool(world, *_vault_args(world)) == 0, world.said
    (tree / "third.bin").write_bytes(b"third " * 60_000)
    (tree / "note.txt").write_text("changed\n", encoding="utf-8")


def _vault_whole(world: World) -> "frozenset[str]":
    tree = fs._restored(world)
    return _git_whole(world) | _hashed(world, "payload2") | ({f"newest {tree}"} if tree != "cannot restore" else set())


def _tool(*args: str) -> "Callable[[World], int]":
    return lambda world: fs._snapshot_tool(world, *args, "--vault", str(world.work / "vault.git"), "--remote", URL)


NEWEST = "refs/heads/snapshot |newest "          # a new snapshot takes the place of both
VAULT = {
    "snapshot": Command(WRITES, lambda world: fs._snapshot_tool(world, *_vault_args(world)),
                        lambda world: frozenset({"content " + hashlib.sha256(b"third " * 60_000).hexdigest(), "newest " + fs._tree(world.work / "tree")}), drops=NEWEST),
    "restore": Command(READS, lambda world: fs._snapshot_tool(world, "restore", "--remote", URL, "--into", str(world.base / "got"))),
    "verify": Command(CHECKS, _tool("payload", "verify")),
    "payload_gc": Command(WRITES, _tool("payload", "gc")),
    "gc": Command(WRITES, lambda world: world.ran(run_helper(["gc", URL], world.work, world.env, check=False))),
    "repair": Command(WRITES, lambda world: world.ran(run_helper(["repair", URL], world.work / "vault.git", world.env, check=False))),
    "doctor": Command(CHECKS, lambda world: world.ran(run_helper(["doctor", URL], world.work, world.env, check=False))),
}


# --- sfblob

def _store_build(world: World) -> None:
    docs = fs._a_store(world)
    (docs / "a.txt").write_bytes(b"same\n")
    (docs / "gone.txt").write_bytes(b"gone\n")
    for args in (("put", "docs"), ("delete", "docs/gone.txt", "--yes"), ("config", "wait", "45d")):
        done = fs._sfblob(world, *args)
        assert done.returncode == 0, done.stdout + done.stderr
    (docs / "gone.txt").unlink()
    (docs.parent / "new.txt").write_bytes(b"new\n")
    (world.work / "stranger").mkdir()          # a machine that never saw what the store holds
    (world.work / "stranger" / "new.txt").write_bytes(b"new\n")
    assert fs._sfblob(world, "init", "seafile://testlib/store", who="stranger").returncode == 0


def _store_whole(world: World) -> "frozenset[str]":
    tree = fs._stored(world)
    return frozenset(_hashed(world, "blobs") | ({f"file {line}" for line in tree.splitlines()} if tree != "cannot get" else set()))


def _sf(*args: str, who: str = "user") -> "Callable[[World], int]":
    return lambda world: world.ran(fs._sfblob(world, *args, who=who))


def _file(name: str, text: str) -> "Callable[[World], frozenset[str]]":
    sha = hashlib.sha256(text.encode()).hexdigest()
    return lambda world: frozenset({f"file {name} {sha[:12]}", f"content {sha}"})


STORE = {
    "put": Command(WRITES, _sf("put", "new.txt"), _file("new.txt", "new\n")),
    "put_stranger": Command(WRITES, _sf("put", "new.txt", who="stranger"), _file("new.txt", "new\n")),
    "get_stranger": Command(READS, lambda world: world.ran(fs._sfblob(world, "get", "/", "-o", str(world.base / "got"), who="stranger"))),
    "verify_stranger": Command(CHECKS, _sf("status", "--verify", "--deep", who="stranger")),
    "put_same": Command(WRITES, _sf("put", "docs"), _file("docs/a.txt", "same\n")),
    "get": Command(READS, lambda world: world.ran(fs._sfblob(world, "get", "/", "-o", str(world.base / "got")))),
    "delete": Command(WRITES, _sf("delete", "docs/b.txt", "--yes"), drops="file docs/b.txt "),
    "undo": Command(WRITES, _sf("undo", "docs/gone.txt"), _file("docs/gone.txt", "gone\n")),
    "ls": Command(WRITES, _sf("ls")),
    "status": Command(WRITES, _sf("status")),
    "verify": Command(CHECKS, _sf("status", "--verify", "--deep")),
    "repair": Command(WRITES, _sf("status", "--repair")),
    "free": Command(WRITES, _sf("free")),
    "config": Command(WRITES, _sf("config", "wait", "60d")),
}

KINDS: "dict[str, tuple[Callable[[World], None], Callable[[World], frozenset[str]], dict[str, Command]]]" = {
    "git": (_git_build, _git_whole, GIT), "vault": (_vault_build, _vault_whole, VAULT), "store": (_store_build, _store_whole, STORE)}

#: accepted, with why: patterns of ``kind/command harm path: ``
KNOWN: "dict[str, str]" = {
    r"(git|vault)/(clone|restore|doctor|push_stranger) folder /sweep:": "W618: a deleted repository looks like a new address to a machine that never saw it; clone, fetch and doctor say so",
    r"(git|vault)/(doctor|restore|push_stranger) delete /sweep/log/0/\d+: ": "W618: the newest entry gone is an older state, which only a machine that saw the newer one can tell",
    r"(git|vault)/doctor flip /sweep/(objects/pack2|payload2)/": "doctor says that it looks at names and sizes, and which command reads the contents",
    r"vault/doctor cut /sweep/payload2/": "the same: the index of large files says no size",
    r"vault/verify \w+ /sweep/payload2/fd": "W618: it says that it reads the newest snapshot only; doctor finds one of an older snapshot that is gone",
    r"store/get(_stranger)? (delete|folder) /store/deletes": "W614: a delete record removed by hand shows the file again",
}


def harms(world: World) -> "list[tuple[str, str]]":
    """``(harm, path)`` for every stored file, and every folder with a file below it."""
    files = sorted(_files(world))
    folders = sorted({"/".join(path.split("/")[:n]) for path in files for n in range(2, path.count("/") + 1)})
    return [("folder", folder) for folder in folders] + [(harm, path) for path in files for harm in HARMS if _harmed(harm, _files(world)[path]) != _files(world)[path]]


def _harmed(harm: str, data: bytes) -> "bytes | None":
    middle = len(data) // 2
    return {"delete": None, "cut": data[:middle], "flip": data[:middle] + bytes(b ^ 1 for b in data[middle:middle + 1]) + data[middle + 1:], "empty": b""}[harm]


def do_harm(world: World, harm: str, path: str) -> "dict[str, bytes]":
    """Harm *path* as the web interface or another program would; what was there before."""
    files = _files(world)
    if harm == "folder":
        was = {p: files.pop(p) for p in sorted(files) if p.startswith(path + "/")}
        world.stub.dirs[REPO_ID] = {d for d in world.stub.dirs.get(REPO_ID, set()) if not (d + "/").startswith(path + "/")}
    else:
        was = {path: files.pop(path)}
        left = _harmed(harm, was[path])
        if left is not None:
            files[path] = left
        parent = path.rpartition("/")[0]
        if parent:
            world.stub.dirs.setdefault(REPO_ID, set()).add(parent)          # a folder stays when its last file goes
    world.stub.listing_cache.clear()
    return was


def undo_harm(world: World, harm: str, was: "dict[str, bytes]") -> None:
    """Put it back as the web interface does: a deleted name only where nothing took it since, a damaged file by its earlier version."""
    files = _files(world)
    for path, data in was.items():
        if path not in files or harm not in ("delete", "folder"):
            files[path] = data
    world.stub.listing_cache.clear()


def judge(world: World, kind: str, name: str, harm: str, path: str, before: "frozenset[str]") -> "str | None":
    """What is wrong with *name* run on the harmed library, or ``None``."""
    _, whole, commands = KINDS[kind]
    command = commands[name]
    was = do_harm(world, harm, path)
    world.said = ""
    if (got := world.base / "got").exists():
        fs._remove(got)
    code = command.run(world)
    said = world.said
    if "Traceback (most recent call last)" in said:
        return "CRASH: " + said.strip().splitlines()[-1][:200]
    stored = {p for p in before if not re.match(command.drops, p)}
    quiet = code == 0 and not re.search(r"(?i)\b(?:warning|error|note|fail|problem)", said)
    if command.does == READS and code == 0:
        gave = _gave(world, kind, got)
        if not gave <= before or not gave and quiet:          # nothing, with a note: a deleted repository looks like a new address
            return f"SILENT: exit 0 and not what was stored: {sorted(gave)[:3]}"
    again = harm == "folder" and (path in world.stub.dirs.get(REPO_ID, set()) or any(p.startswith(path + "/") for p in _files(world)))
    if again or command.does == CHECKS and code == 0:
        lacks = stored - whole(world)
        if lacks and again:
            return f"REMADE: exit {code}, and without {len(lacks)} thing(s) it held: {_last(said)}"
        if lacks:
            return f"SILENT: the check passed and {len(lacks)} thing(s) are missing: {sorted(lacks)[:2]}"
    wanted = stored | (command.adds(world) if code == 0 else frozenset())
    undo_harm(world, harm, was)
    lacks = wanted - whole(world)
    if lacks and kind != "store":
        at = world.work / ("src" if kind == "git" else "vault.git")
        run_helper(["repair", URL], at, world.env, check=False)
        lacks = wanted - whole(world)
    if lacks:
        return f"LOST: exit {code}, everything was put back and {len(lacks)} thing(s) are missing: {sorted(lacks)[:2]}: {_last(said)}"
    return None


def _last(said: str) -> str:
    return " / ".join(said.strip().splitlines()[-2:])[:300]


def _gave(world: World, kind: str, got: pathlib.Path) -> "frozenset[str]":
    """What a command that reads left in *got*, in the words of the kind's ``whole``."""
    if kind == "git":
        listed = run_git(["for-each-ref", "--format=%(refname) %(objectname)"], got, world.env, check=False)
        return frozenset(listed.stdout.splitlines()) if run_git(["fsck", "--full"], got, world.env, check=False).returncode == 0 else frozenset()
    if kind == "vault":
        return frozenset({f"newest {fs._tree(got)}"})
    return frozenset(f"file {line}" for line in fs._tree(got).splitlines())


def sweep(kind: str, name: str, every: int = 1, first: int = 0, only: "Callable[[str, str], bool]" = lambda harm, path: True) -> "tuple[int, list[str]]":
    """Run *name* on every harm of *kind*; ``(cases, findings)``."""
    build, whole, _ = KINDS[kind]
    world = World()
    try:
        world.stub.explicit_dirs = True
        build(world)
        world.keep()
        before = whole(world)
        assert before, f"{kind}: the build cannot be read"
        world.put_back()
        found: "list[str]" = []
        cases = [case for case in harms(world) if only(*case)][first::every]
        for harm, path in cases:
            world.put_back()
            wrong = judge(world, kind, name, harm, path, before)
            if wrong and not any(re.match(known, f"{kind}/{name} {harm} {path}: ") for known in KNOWN):
                found.append(f"{kind}/{name} {harm} {path}: {wrong}")
        return len(cases), found
    finally:
        world.close()


def _one(job: "tuple[str, str, int, int]") -> "tuple[tuple[str, str, int, int], int, list[str], float]":
    kind, name, share, shares = job
    started = time.monotonic()
    count, found = sweep(kind, name, shares, share)
    return job, count, found, time.monotonic() - started


def main(argv: "list[str]") -> int:
    """``damage_sweep.py [-j N] [kind[/command] ...]``: shares of each command, each a process of its own."""
    parser = argparse.ArgumentParser(description=main.__doc__)
    parser.add_argument("-j", type=int, default=12, help="processes at once")
    parser.add_argument("--shares", type=int, default=6, help="parts each command is cut into")
    parser.add_argument("--share", type=fs.share, default=(0, 1), metavar="N/OF", help="only every OF-th job, from the N-th (one runner of several)")
    parser.add_argument("which", nargs="*", metavar="kind[/command]")
    args = parser.parse_args(argv)
    names = [(kind, name) for kind, (_b, _w, commands) in KINDS.items() for name in commands]
    unknown = [w for w in args.which if not any(w in (kind, f"{kind}/{name}") for kind, name in names)]
    if unknown:
        parser.error(f"no such command: {', '.join(unknown)}")
    jobs = [(kind, name, part, args.shares) for kind, name in names if not args.which or kind in args.which or f"{kind}/{name}" in args.which for part in range(args.shares)]
    total = cases = 0
    with concurrent.futures.ProcessPoolExecutor(max_workers=args.j) as pool:
        for done in concurrent.futures.as_completed([pool.submit(_one, job) for job in jobs[args.share[0]::args.share[1]]]):
            (kind, name, part, shares), count, found, seconds = done.result()          # a job that raised stops the run, loudly
            total += len(found)
            cases += count
            print("\n".join([f"{kind}/{name} [{part + 1}/{shares}]: {count} cases, {len(found)} finding(s), {seconds:.0f}s", *found]), flush=True)
    print(f"damage_sweep: {cases} cases, {total} finding(s)")
    return 1 if total else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
