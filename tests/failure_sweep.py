"""Every request a command makes, every git command it starts and every change it makes on the local disk, failing in turn: the command must fail loudly or leave the result of a clean run, and a rerun must get there.

A command is run once cleanly to count its requests and to learn the result.  Then, for each request and each way of failing (a 500, a "yes" that did
nothing, a dropped connection), the server and the local folder are put back and it is run again.  Nothing here knows which request is which, so a
new one is covered when it is written.  The local disk fails in two ways (``DISK``): one file or folder that cannot be made, changed, renamed or removed however often it is tried (another
program holds it, or no permission), and a disk that is full from some moment on.  Python tells of every such change before it makes it (an audit hook), so these need no list either.

* **silent**: exit 0 and the result is not the clean one -- the worst.
* **broken**: the result is neither the old one nor the new one.
* **wedged**: a rerun without the fault does not reach the clean result.
* **misleading**: the run failed, the log is there and whole, and the error tells the person to restore, move or delete something: following it takes a finished change apart (upgrade review
  2026-12-25, 1: a listing that failed after the commit; the states above were all right, and only the words were not).
* **raw**: a failure that a person gets as a Python traceback, or without a word (the local disk only).

``python tests/failure_sweep.py [-j N] [scenario ...]`` runs them in full, side by side; ``test_failure_sweep.py`` runs a small part of them.
"""

from __future__ import annotations

import argparse
import contextlib
import concurrent.futures
import copy
import hashlib
import json
import os
import pathlib
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest.mock
from typing import Any, Callable

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(1, str(pathlib.Path(__file__).resolve().parent.parent))          # run as a script, another checkout may be the installed one

import format1  # noqa: E402
from e2e_harness import SeafileStub, commit_file, init_repo, make_helper_env, run_git, run_helper  # noqa: E402

#: the tree whose helper is swept: this one, or another checkout (a released version, to see that the sweep finds what was wrong with it)
from git_remote_seafile import git_util  # noqa: E402
from git_remote_seafile.client import SeafileClient  # noqa: E402
from git_remote_seafile.repolog import UNFINISHED_UPGRADE as UNFINISHED  # noqa: E402

ROOT = pathlib.Path(os.environ.get("SWEEP_ROOT") or pathlib.Path(__file__).resolve().parent.parent)
URL = "seafile://testlib/sweep"
MODES = ("error", "lie", "drop", "late", "stuck", "gone")          # gone: one read answered "not found"; late: the write is applied and its answer is lost (round 11, Opus O1: the first three all fail *before* the write); stuck: the same request fails however often it is sent, so a read fails too
GIT = "git"          # another way of failing: not a request but a git command that one of our processes starts answers with an error
#: What a killed command may leave in a person's own folder: names with a random part, which a run of a later day takes away.
LEFT = re.compile(r"\.git-seafile-[0-9a-z_]{8}\.tmp|\.sfblob\.\d+\.[0-9a-f]{8}\.tmp|" + git_util.PARTIAL.pattern)
KILLED, UNSENT, UNHEARD = KILLS = ("killed", "unsent", "unheard")          # the command and all it started are gone from one moment to the next: before a change of the disk, before a request, after its answer
HELD, FULL = DISK = ("held", "full")          # and the person's own disk: see _DISK_FAILS
_SERVER_STATE = ("files", "dirs", "mtimes", "birth", "heads")


#: loaded by every Python the scenario starts: counts the git commands of the package and makes one of them fail
_GIT_FAILS = """import os, sys
at = os.environ.get("GRS_SWEEP_GIT")
if at:
    sys.path.insert(0, ROOT)
    from git_remote_seafile import children
    real = children.Child.__init__
    def start(self, cmd, *args, **kwargs):
        if str(cmd[0]) == "git":
            try:
                with open(os.path.join(at, "seen"), "a", encoding="utf-8") as seen:
                    seen.write(ascii(" ".join(map(str, cmd[1:]))) + chr(10))
            except OSError:          # the disk is full (_DISK_FAILS)
                pass
            with open(os.path.join(at, "seen"), encoding="utf-8") as seen, open(os.path.join(at, "fail"), encoding="ascii") as fail:
                if len(seen.readlines()) == int(fail.read()):
                    cmd = [sys.executable, "-S", "-c", "import sys; sys.stderr.write('fatal: injected'); sys.exit(128)"]
        real(self, cmd, *args, **kwargs)
    children.Child.__init__ = start
"""


#: loaded with the one above: counts what the package changes on the local disk (Python announces each change before it is made) and lets one of them fail.
#: *held*: the N-th change is refused, and the same change of the same path ever after.  *full*: from the N-th file opened for writing on, that process and what it starts can write no byte
#: into a file: a real limit of the system, so that a write, a flush or a close fails where it would on a full disk (POSIX only).  A change that could not have been made anyway is not counted.
_DISK_FAILS = """
if at:
    import errno, threading
    MAKES, TAKES = ("os.mkdir", "os.link", "os.symlink"), ("os.rename", "os.remove", "os.rmdir", "os.chmod", "os.utime", "os.truncate")
    WRITES = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
    busy = threading.local()
    def ordinal(name):
        fd = os.open(os.path.join(at, name), os.O_WRONLY | os.O_CREAT | os.O_APPEND)
        try:
            os.write(fd, b"x")
            return os.lseek(fd, 0, os.SEEK_CUR)
        finally:
            os.close(fd)
    def read(name):
        try:
            with open(os.path.join(at, name), encoding="ascii") as file:
                return file.read()
        except OSError:
            return ""
    def die(what):          # the sweep ends every process of the command (World.watch): a power cut, or a closed laptop, asks nobody
        import time
        with open(os.path.join(at, "hit"), "w", encoding="ascii") as file:
            file.write(what)
        time.sleep(120)
        os._exit(137)
    def changes(event, args):
        path = args[1] if event in ("os.link", "os.symlink") else args[0]
        if isinstance(path, int) or not isinstance(path, (str, bytes)):
            return ""
        if os.path.dirname(os.path.abspath(os.fsdecode(path))) == os.path.abspath(at):          # the sweep's own notes
            return ""
        there = os.path.lexists(path)
        relative = isinstance(args[-1], int) and args[-1] != -1 and event != "open"          # to a folder that is open (rmtree)
        if event == "open":
            flags = args[2]
            if not flags & WRITES or os.fsdecode(path) == os.devnull or (flags & os.O_EXCL and there) or not (flags & os.O_CREAT or there):
                return ""
        elif not relative and there != (event in TAKES):
            return ""
        return ascii(event + " " + os.fsdecode(path))
    def hook(event, args):
        if (event != "open" and event not in MAKES and event not in TAKES) or getattr(busy, "now", False):
            return
        busy.now = True
        try:
            what = changes(event, args)
            if not what:
                return
            mode, _, n = read("disk").partition(" ")
            try:
                every, opened = ordinal("changes"), ordinal("opened") if event == "open" else 0
            except OSError:          # the disk is full already
                return
            if mode == "full" and opened == int(n):
                import resource
                with open(os.path.join(at, "hit"), "w", encoding="ascii") as file:
                    file.write(what)
                resource.setrlimit(resource.RLIMIT_FSIZE, (0, resource.getrlimit(resource.RLIMIT_FSIZE)[1]))
            elif mode == "killed" and every == int(n):
                die(what)
            elif mode == "held" and (every == int(n) or what == read("hit")):
                with open(os.path.join(at, "hit"), "w", encoding="ascii") as file:
                    file.write(what)
                number = errno.ENOSPC if event in MAKES or (event == "open" and not os.path.lexists(args[0])) else errno.EACCES
                raise OSError(number, os.strerror(number) + " (injected)", os.fsdecode(args[0]))
        finally:
            busy.now = False
    sys.addaudithook(hook)
    import http.client
    ask, hear = http.client.HTTPConnection.endheaders, http.client.HTTPConnection.getresponse
    def counted(mode, name, line):
        busy.now = True
        try:
            wanted, _, n = read("disk").partition(" ")
            if ordinal(name) == int(n or 0) and wanted == mode:
                die(ascii(line))
        finally:
            busy.now = False
    def endheaders(self, *args, **kwargs):
        self.grs_line = b" ".join(self._buffer[0].split()[:2]).decode("latin-1") if self._buffer else "?"
        counted("unsent", "asked", self.grs_line)
        return ask(self, *args, **kwargs)
    def getresponse(self, *args, **kwargs):
        answer = hear(self, *args, **kwargs)
        counted("unheard", "heard", getattr(self, "grs_line", "?"))
        return answer
    http.client.HTTPConnection.endheaders, http.client.HTTPConnection.getresponse = endheaders, getresponse
    if os.name == "posix":          # on a full disk git is refused, not killed: Python would give the signal of the limit back to what it starts
        import resource, subprocess
        begin = subprocess.Popen.__init__
        def popen(self, *args, **kwargs):
            if resource.getrlimit(resource.RLIMIT_FSIZE)[0] == 0:
                kwargs["restore_signals"] = False
            begin(self, *args, **kwargs)
        subprocess.Popen.__init__ = popen
"""


class World:
    """One stub server and one local folder that can both be put back as they were."""

    def __init__(self) -> None:
        self.stub = SeafileStub().start()
        self.base = pathlib.Path(tempfile.mkdtemp(prefix="grs-sweep-"))
        self.work = self.base / "work"
        self.work.mkdir()
        self.env = make_helper_env(self.base / "bin", self.stub.base_url, ROOT)
        self.env["GIT_REMOTE_SEAFILE_HOME"] = str(self.work / "home")
        # the snapshot tool wants an identity for its vault: this one, whatever configuration the shell points git at
        self.env.pop("GIT_CONFIG_GLOBAL", None)
        (pathlib.Path(self.env["HOME"]) / ".gitconfig").write_text("[user]\n\tname = sweep\n\temail = sweep@example.invalid\n", encoding="utf-8", newline="\n")
        self.git_marks = self.base / "git"
        self.git_marks.mkdir()
        (self.git_marks / "sitecustomize.py").write_text(_GIT_FAILS.replace("ROOT", repr(str(ROOT))) + _DISK_FAILS, encoding="utf-8")
        self.env["GRS_SWEEP_GIT"] = str(self.git_marks)
        for name in [name for name in self.env if name.startswith("COVERAGE_")]:
            del self.env[name]          # its data file is a write of its own, and met the full disk in place of the command
        self.env["PYTHONPATH"] = os.pathsep.join(x for x in (str(self.git_marks), self.env.get("PYTHONPATH", "")) if x)
        self.env["PYTHONDONTWRITEBYTECODE"] = "1"          # a compiled copy is no change of the package's own
        self.fail_git(0)
        self.fail_disk()
        self._kept: "dict[str, Any]" = {}
        self.why = ""          # why the last clone failed
        self.said = ""          # what the last command of a scenario printed

    def ran(self, done: "subprocess.CompletedProcess[Any]") -> int:
        """The exit code of a scenario's command; its words are kept for :func:`undo_advice`."""
        self.said = "".join(part.decode("utf-8", "replace") if isinstance(part, bytes) else part or "" for part in (done.stdout, done.stderr))
        return done.returncode

    def fail_git(self, n: int) -> None:
        """The *n*-th git command from here on fails (0: none)."""
        (self.git_marks / "seen").write_text("", encoding="utf-8")
        (self.git_marks / "fail").write_text(str(n), encoding="ascii")

    def git_commands(self) -> "list[str]":
        return (self.git_marks / "seen").read_text(encoding="utf-8").splitlines()

    def fail_disk(self, mode: str = "", n: int = 0) -> None:
        """The *n*-th change of the local disk from here on fails as *mode* says (none: only counted)."""
        for name in ("changes", "opened", "hit", "asked", "heard"):
            (self.git_marks / name).write_text("", encoding="ascii")
        (self.git_marks / "disk").write_text(f"{mode} {n}" if mode else "", encoding="ascii")

    def disk_changes(self, mode: str) -> int:
        return (self.git_marks / {FULL: "opened", UNSENT: "asked", UNHEARD: "heard"}.get(mode, "changes")).stat().st_size

    def killed_at(self, act: "Callable[[], int]") -> int:
        """*act*, whose processes all end together when one of them writes ``hit``."""
        over, begun = threading.Event(), []          # type: ignore[var-annotated]
        real = subprocess.Popen.__init__

        def begin(proc: Any, *args: Any, **kwargs: Any) -> None:
            real(proc, *args, **kwargs)
            begun.append(proc)

        def watch() -> None:
            while not over.wait(0.01):
                if (self.git_marks / "hit").stat().st_size:
                    time.sleep(0.02)
                    for proc in begun:
                        if proc.returncode is None:
                            _end(proc.pid)
                    return

        thread = threading.Thread(target=watch)
        with unittest.mock.patch.object(subprocess.Popen, "__init__", begin):
            thread.start()
            try:
                return act()
            finally:
                over.set()
                thread.join()

    def committed(self) -> bool:
        """Whether the repository has a log: from then on a change is there or not, and nothing is half done."""
        return any(re.fullmatch(r"/sweep/log/\d+/\d{10}", name) for files in self.stub.files.values() for name in files)

    def keep(self) -> None:
        self._kept = {name: copy.deepcopy(getattr(self.stub, name)) for name in _SERVER_STATE}
        shutil.copytree(self.work, self.base / "kept", symlinks=True)

    def put_back(self) -> None:
        for name, value in self._kept.items():
            held = getattr(self.stub, name)
            held.clear()
            held.update(copy.deepcopy(value))
        self.stub.listing_cache.clear()
        _remove(self.work)
        shutil.copytree(self.base / "kept", self.work, symlinks=True)

    def close(self) -> None:
        self.stub.stop()
        _remove(self.base)


def _end(pid: int) -> None:
    """End a process and everything it started, at once."""
    if os.name == "nt":
        os.system(f"taskkill /F /T /PID {pid} >nul 2>&1")
        return
    parents = {}
    for stat in pathlib.Path("/proc").glob("[0-9]*/stat"):
        with contextlib.suppress(OSError):
            parents[int(stat.parent.name)] = int(stat.read_text(encoding="utf-8", errors="replace").rpartition(")")[2].split()[1])
    family = [pid]
    for one in family:
        family += [child for child, parent in parents.items() if parent == one]
    for one in family:
        with contextlib.suppress(ProcessLookupError):
            os.kill(one, signal.SIGKILL)


def _remove(folder: pathlib.Path) -> None:
    """Delete *folder*.  On Windows a process that has just ended, or a virus scanner, may hold a file or folder a moment longer: then again, for ten seconds."""
    def writable(function: Any, name: str, _exc: Any) -> None:
        os.chmod(name, 0o700)
        function(name)

    for left in range(20, -1, -1):
        try:
            shutil.rmtree(folder, onerror=writable)
            return
        except OSError:
            if not folder.exists():
                return
            if not left:
                raise
            time.sleep(0.5)


def undo_advice(said: str) -> str:
    """The words of an error that tell a person to undo something by hand (not "do not delete ...", nor what the server "refused to rename", nor what to do "if it is the same everywhere", nor a restore "into a new folder", which leaves everything as it is), or ``""``.  Only from the first error on: what a run says before it is not about the failure."""
    at = re.search(r"(?im)^.*\berror\b", said)
    text = re.sub(r"(?i)\bif it is the same everywhere, [^.;(]*|\b(?:(?:do|did|could) not|refused to) [^.;:]*|\brestore (?:from there )?into a new folder\b|partial restore was left in [^\n]*", "", said[at.start():]) if at else ""
    found = re.search(r"(?i)(?<![\w/\\-])(?:restore|move|delete|rename)(?![\w/\\-])[^.;\n]*", text)
    return found.group(0) if found else ""


def says_lost(said: str) -> str:
    """The words that tell a person files of the repository are missing, or ``""``."""
    found = re.search(r"(?i)[^\n]*(?:is not on the server|git-remote-seafile repair)[^\n]*", said)
    return found.group(0) if found else ""


def _raw(said: str) -> str:
    """Of a traceback, the last places of the package and the last line."""
    places = re.findall(r'File "[^"\n]*[\\/]git_remote_seafile[\\/]([^"\n]+)", line (\d+), in (\S+)', said)
    return " < ".join(":".join(place) for place in reversed(places[-4:])) + f": {said.strip().splitlines()[-1][:120]}" if said.strip() else "no word"


def _refs(world: World) -> str:
    """What a new clone would get: every ref, and that its history is whole."""
    into = world.base / "look"
    if into.exists():
        _remove(into)
    done = run_git(["clone", "-q", "--mirror", URL, str(into)], world.base, world.env, check=False)
    if done.returncode != 0:
        world.why = f"exit {done.returncode}: {done.stderr.strip()[-1200:]}"          # apart: two states are the same when neither can be cloned, whatever git says of it
        return UNFINISHED if UNFINISHED in done.stderr else "cannot clone"
    listed = run_git(["for-each-ref", "--format=%(refname) %(objectname)"], into, world.env, check=False)
    whole = run_git(["fsck", "--full", "--no-dangling"], into, world.env, check=False)
    return listed.stdout + ("" if whole.returncode == 0 else "NOT WHOLE")


def _repo_with_one_push(world: World) -> pathlib.Path:
    src = init_repo(world.work / "src", world.env)
    commit_file(src, "a.txt", "one\n", "first", world.env)
    run_git(["remote", "add", "origin", URL], src, world.env)
    run_git(["push", "-q", "origin", "main"], src, world.env)
    return src


def push(world: World) -> "tuple[Callable[[], int], Callable[[], str]]":
    src = _repo_with_one_push(world)
    commit_file(src, "b.txt", "two\n", "second", world.env)
    return lambda: world.ran(run_git(["push", "-q", "origin", "main"], src, world.env, check=False)), lambda: _refs(world)


def new_branch(world: World) -> "tuple[Callable[[], int], Callable[[], str]]":
    src = _repo_with_one_push(world)
    return lambda: world.ran(run_git(["push", "-q", "origin", "main:topic"], src, world.env, check=False)), lambda: _refs(world)


def delete_branch(world: World) -> "tuple[Callable[[], int], Callable[[], str]]":
    src = _repo_with_one_push(world)
    run_git(["push", "-q", "origin", "main:feature/x"], src, world.env)
    return lambda: world.ran(run_git(["push", "-q", "origin", ":feature/x"], src, world.env, check=False)), lambda: _refs(world)


def clone(world: World) -> "tuple[Callable[[], int], Callable[[], str]]":
    _repo_with_one_push(world)
    into = world.work / "into"

    def act() -> int:
        if into.exists():
            _remove(into)
        return world.ran(run_git(["clone", "-q", URL, str(into)], world.work, world.env, check=False))

    def result() -> str:
        if not (into / ".git").exists():
            return "no clone"
        return run_git(["rev-parse", "HEAD"], into, world.env, check=False).stdout + ((into / "a.txt").read_text(encoding="utf-8") if (into / "a.txt").exists() else "no file")

    return act, result


def gc(world: World) -> "tuple[Callable[[], int], Callable[[], str]]":
    src = _repo_with_one_push(world)
    for n in range(3):
        commit_file(src, f"f{n}.txt", f"{n}\n", f"c{n}", world.env)
        run_git(["push", "-q", "origin", "main"], src, world.env)
    return lambda: world.ran(run_helper(["gc", URL], world.work, world.env, check=False)), lambda: _refs(world)


def _client(world: World) -> "tuple[Any, str]":
    client = SeafileClient(server_url=world.stub.base_url, token="e2e-token")
    return client, client.get_repo_id("testlib")


def upgrade(world: World) -> "tuple[Callable[[], int], Callable[[], str]]":
    client, rid = _client(world)
    src = init_repo(world.work / "src", world.env)
    commit_file(src, "a.txt", "one\n", "first", world.env)
    run_git(["remote", "add", "origin", URL], src, world.env)
    format1.push(client, rid, "/sweep", src, world.env, ["refs/heads/main"])
    return lambda: world.ran(run_helper(["upgrade", URL, "--yes"], world.work, world.env, check=False)), lambda: _refs(world)


def repair(world: World) -> "tuple[Callable[[], int], Callable[[], str]]":
    src = _repo_with_one_push(world)
    commit_file(src, "b.txt", "two\n", "second", world.env)
    run_git(["push", "-q", "origin", "main"], src, world.env)
    files = world.stub.files[_client(world)[1]]
    lost = sorted((name for name in files if name.endswith(".pack") and "/pack2/" in name), key=lambda name: len(files[name]))[0]
    del files[lost]          # a packfile the log names is gone; this clone still has its objects
    return lambda: world.ran(run_helper(["repair", URL], src, world.env, check=False)), lambda: _refs(world)


def _tree(folder: pathlib.Path) -> str:
    if not folder.is_dir():
        return "nothing"
    found = []
    for path in sorted(folder.rglob("*")):
        rel = path.relative_to(folder).as_posix()
        if path.is_file() and not rel.startswith((".git/", ".seafile-payload/")):
            found.append(f"{rel} {hashlib.sha256(path.read_bytes()).hexdigest()[:12]}")
    return "\n".join(found)


def _snapshot_tool(world: World, *args: str) -> int:
    done = subprocess.run([sys.executable, str(ROOT / "tools" / "seafile_snapshot.py"), *args], cwd=str(world.work), env=world.env, capture_output=True, stdin=subprocess.DEVNULL, timeout=600)
    return world.ran(done)


def _a_snapshot(world: World) -> "tuple[list[str], pathlib.Path]":
    source = world.work / "tree"
    source.mkdir()
    (source / "note.txt").write_text("a small file\n", encoding="utf-8")
    (source / "big.bin").write_bytes(b"first " * 60_000)
    vault = world.work / "vault.git"
    run_git(["init", "-q", str(vault)], world.work, world.env)
    run_git(["symbolic-ref", "HEAD", "refs/heads/snapshot"], vault, world.env)
    run_git(["config", "snapshot.payload", "100K"], vault, world.env)
    args = [str(source), "--vault", str(vault), "--remote", URL]
    assert _snapshot_tool(world, *args) == 0, "the first snapshot failed"
    return args, source


def _restored(world: World) -> str:
    """What a restore into an empty folder gives now."""
    into = world.base / "restored"
    if into.exists():
        _remove(into)
    return _tree(into) if _snapshot_tool(world, "restore", "--remote", URL, "--into", str(into)) == 0 else "cannot restore"


def snapshot(world: World) -> "tuple[Callable[[], int], Callable[[], str]]":
    args, source = _a_snapshot(world)
    (source / "big.bin").write_bytes(b"second " * 60_000)
    (source / "new.txt").write_text("new\n", encoding="utf-8")
    return lambda: _snapshot_tool(world, *args), lambda: _restored(world)


def restore(world: World) -> "tuple[Callable[[], int], Callable[[], str]]":
    _a_snapshot(world)
    into = world.work / "into"          # not emptied between a failed run and its rerun: the same command again continues

    def act() -> int:
        if f"left in {into} for inspection; delete it before running the restore again" in world.said:
            _remove(into)          # a person who does what the last run said
        return _snapshot_tool(world, "restore", "--remote", URL, "--into", str(into))

    return act, lambda: _tree(into)


#: scenario -> may this be left by a failed run, to be continued by the same command?  A restore leaves part of the files, lfs-setup part of its settings; an upgrade
#: leaves a repository that says so to whoever reads it
MAY_BE_LEFT: "dict[str, Callable[[str], bool]]" = {"restore": lambda got: True, "sfblob_get": lambda got: True, "lfs_setup": lambda got: True, "upgrade": lambda got: got == UNFINISHED}
def _with_doctor(world: World, result: "Callable[[], str]") -> "Callable[[], str]":
    """A result that also holds what ``doctor`` says: a state that a reader calls broken (or healthy) when it is not shows."""
    def both() -> str:
        said = run_helper(["doctor", URL], world.work, world.env, check=False)
        return f"{result()}\n[doctor exit {said.returncode}]"
    return both


def take_in(world: World) -> "tuple[Callable[[], int], Callable[[], str]]":
    """An old client pushes after the upgrade: the next ``upgrade`` takes its work in."""
    client, rid = _client(world)
    src = init_repo(world.work / "src", world.env)
    commit_file(src, "a.txt", "one\n", "first", world.env)
    run_git(["remote", "add", "origin", URL], src, world.env)
    format1.push(client, rid, "/sweep", src, world.env, ["refs/heads/main"])
    assert run_helper(["upgrade", URL, "--yes"], world.work, world.env, check=False).returncode == 0
    run_git(["checkout", "-q", "-b", "late"], src, world.env)
    commit_file(src, "late.txt", "late\n", "late", world.env)
    format1.push(client, rid, "/sweep", src, world.env, ["refs/heads/late"])
    return lambda: world.ran(run_helper(["upgrade", URL, "--yes"], world.work, world.env, check=False)), _with_doctor(world, lambda: _refs(world))


def gc_full(world: World) -> "tuple[Callable[[], int], Callable[[], str]]":
    src = _repo_with_one_push(world)
    for n in range(3):
        commit_file(src, f"f{n}.txt", f"{n}\n", f"c{n}", world.env)
        run_git(["push", "-q", "origin", "main"], src, world.env)
    run_git(["push", "-q", "origin", "main:gone"], src, world.env)
    run_git(["checkout", "-q", "-b", "tmp"], src, world.env)
    commit_file(src, "x.txt", "x\n", "only on gone", world.env)
    run_git(["push", "-q", "-f", "origin", "tmp:gone"], src, world.env)
    run_git(["push", "-q", "origin", ":gone"], src, world.env)
    return lambda: world.ran(run_helper(["gc", URL, "--full"], world.work, world.env, check=False)), _with_doctor(world, lambda: _refs(world))


def _sfblob(world: World, *args: str, who: str = "user") -> "subprocess.CompletedProcess[str]":
    """``sfblob`` as a user of a home inside the folder that is put back (its settings and cache are part of the state)."""
    user = world.work / who
    env = dict(world.env, HOME=str(user), USERPROFILE=str(user), APPDATA=str(user / "appdata"), LOCALAPPDATA=str(user / "localappdata"),
               XDG_CONFIG_HOME=str(user / "config"), XDG_CACHE_HOME=str(user / "cache"), XDG_STATE_HOME=str(user / "state"))
    code = f"import sys; sys.path.insert(0, {str(ROOT)!r}); from git_remote_seafile.blob.overlay_cli import main; sys.exit(main())"
    return subprocess.run([sys.executable, "-c", code, *args], cwd=str(user), env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=600)


def _a_store(world: World) -> pathlib.Path:
    world.stub.faults["listing_ids"] = world.stub.faults["replace_copies"] = 1          # as Seafile answers: a folder's own id, and a numbered copy
    docs = world.work / "user" / "docs"
    docs.mkdir(parents=True)
    (docs / "a.txt").write_text("one\n", encoding="utf-8")
    (docs / "b.txt").write_text("two\n", encoding="utf-8")
    for args in (("init", "seafile://testlib/store"), ("put", "docs")):
        done = _sfblob(world, *args)
        assert done.returncode == 0, done.stdout + done.stderr
    return docs


def _stored(world: World) -> str:
    """What `sfblob get` of everything gives now."""
    into = world.work / "user" / "look"
    if into.exists():
        _remove(into)
    done = _sfblob(world, "get", "/", "-o", str(into))
    return _tree(into) if done.returncode == 0 else "cannot get"


def sfblob_put(world: World) -> "tuple[Callable[[], int], Callable[[], str]]":
    docs = _a_store(world)
    (docs / "a.txt").write_text("changed\n", encoding="utf-8")
    (docs / "c.txt").write_text("three\n", encoding="utf-8")
    return lambda: world.ran(_sfblob(world, "put", "docs")), lambda: _stored(world)


def sfblob_delete(world: World) -> "tuple[Callable[[], int], Callable[[], str]]":
    _a_store(world)
    return lambda: world.ran(_sfblob(world, "delete", "docs/a.txt", "--yes")), lambda: _stored(world)


def sfblob_undo(world: World) -> "tuple[Callable[[], int], Callable[[], str]]":
    _a_store(world)
    assert _sfblob(world, "delete", "docs/a.txt", "--yes").returncode == 0
    return lambda: world.ran(_sfblob(world, "undo", "docs/a.txt")), lambda: _stored(world)


def sfblob_get(world: World) -> "tuple[Callable[[], int], Callable[[], str]]":
    _a_store(world)
    into = world.work / "user" / "into"
    return lambda: world.ran(_sfblob(world, "get", "/", "-o", str(into))), lambda: _tree(into)


def set_head(world: World) -> "tuple[Callable[[], int], Callable[[], str]]":
    src = _repo_with_one_push(world)
    run_git(["push", "-q", "origin", "main:topic"], src, world.env)
    head = lambda: run_git(["ls-remote", "--symref", URL], world.work, world.env, check=False).stdout
    return lambda: world.ran(run_helper(["set-head", URL, "topic"], world.work, world.env, check=False)), _with_doctor(world, head)


def sfblob_init(world: World) -> "tuple[Callable[[], int], Callable[[], str]]":
    world.stub.faults["listing_ids"] = world.stub.faults["replace_copies"] = 1
    (world.work / "user").mkdir()
    return lambda: world.ran(_sfblob(world, "init", "seafile://testlib/store")), lambda: str(_sfblob(world, "ls").returncode)


def sfblob_config(world: World) -> "tuple[Callable[[], int], Callable[[], str]]":
    _a_store(world)
    return lambda: world.ran(_sfblob(world, "config", "wait", "45d")), lambda: _sfblob(world, "config", "wait").stdout


def sfblob_free(world: World) -> "tuple[Callable[[], int], Callable[[], str]]":
    _a_store(world)
    assert _sfblob(world, "delete", "docs/a.txt", "--yes").returncode == 0
    return lambda: world.ran(_sfblob(world, "free")), lambda: _stored(world)


def payload_gc(world: World) -> "tuple[Callable[[], int], Callable[[], str]]":
    args, source = _a_snapshot(world)
    (source / "big.bin").write_bytes(b"second " * 60_000)
    assert _snapshot_tool(world, *args) == 0, "the second snapshot failed"
    report = ["payload", "gc", "--vault", str(world.work / "vault.git"), "--remote", URL, "--payload-keep", "1"]
    collect = [*report, "--payload-delete", "--payload-accept-loss"]

    def state() -> str:
        """The newest snapshot, and what a report counts as stored, in use and unused: an object that was or was not taken out of use."""
        done = subprocess.run([sys.executable, str(ROOT / "tools" / "seafile_snapshot.py"), *report], cwd=str(world.work), env=world.env, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL, timeout=600)
        counts = [line for line in done.stdout.splitlines() if line.split(":")[0].strip() in ("stored", "in use", "unused")]
        return f"{_restored(world)}\n{done.returncode} {counts}"

    return lambda: _snapshot_tool(world, *collect), state


def _whole(repo: pathlib.Path, world: World) -> str:
    """The refs of a repository on this disk, and whether everything they need is there."""
    refs = run_git(["for-each-ref", "--format=%(refname) %(objectname)"], repo, world.env, check=False)
    return refs.stdout + ("" if run_git(["fsck", "--full", "--no-dangling"], repo, world.env, check=False).returncode == 0 else "NOT WHOLE")


def fetch(world: World) -> "tuple[Callable[[], int], Callable[[], str]]":
    """A clone gets what another machine pushed since: a branch that grew and a new one."""
    src = _repo_with_one_push(world)
    into = world.work / "into"
    run_git(["clone", "-q", URL, str(into)], world.work, world.env)
    commit_file(src, "b.txt", "two\n", "second", world.env)
    run_git(["push", "-q", "origin", "main", "main:topic"], src, world.env)
    return lambda: world.ran(run_git(["fetch", "-q", "origin"], into, world.env, check=False)), lambda: _whole(into, world)


def maintain(world: World) -> "tuple[Callable[[], int], Callable[[], str]]":
    args, source = _a_snapshot(world)
    (source / "note.txt").write_text("another\n", encoding="utf-8")
    assert _snapshot_tool(world, *args) == 0, "the second snapshot failed"
    vault = world.work / "vault.git"
    return lambda: _snapshot_tool(world, "maintain", "--full-repack", "--vault", str(vault)), lambda: _whole(vault, world)


def drill(world: World) -> "tuple[Callable[[], int], Callable[[], str]]":
    _a_snapshot(world)
    return lambda: _snapshot_tool(world, "drill", "--remote", URL), lambda: _restored(world)


def lfs_setup(world: World) -> "tuple[Callable[[], int], Callable[[], str]]":
    src = _repo_with_one_push(world)
    return (lambda: world.ran(run_helper(["lfs-setup", URL], src, world.env, check=False)),
            lambda: "\n".join(sorted(run_git(["config", "--local", "--list"], src, world.env, check=False).stdout.splitlines())))


def _transfer(world: World, src: pathlib.Path, way: str, item: "dict[str, Any]") -> "dict[str, Any] | None":
    """One large file through ``lfs-transfer`` as git-lfs asks for it; its last answer (``None``: the agent ended without one)."""
    launcher = pathlib.Path(world.env["PATH"].split(os.pathsep)[0]) / "_grs_launcher.py"
    with subprocess.Popen([sys.executable, str(launcher), "lfs-transfer", URL], cwd=src, env=world.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as agent:
        assert agent.stdin is not None and agent.stdout is not None and agent.stderr is not None
        last: "dict[str, Any] | None" = None
        try:
            for message in ({"event": "init", "operation": way, "remote": "origin", "concurrent": False}, {"event": way, **item}):
                agent.stdin.write(json.dumps(message) + "\n")
                agent.stdin.flush()
                last = None
                while last is None or last.get("event") == "progress":
                    line = agent.stdout.readline()
                    if not line:
                        world.said = agent.stderr.read()
                        return None
                    last = json.loads(line)
                if last.get("error"):
                    break
            if last is not None and last.get("path"):          # git-lfs moves it to its own store before it says goodbye
                os.replace(last["path"], world.work / "got")
            agent.stdin.write(json.dumps({"event": "terminate"}) + "\n")
        except (BrokenPipeError, OSError):
            last = None
        with contextlib.suppress(OSError):
            agent.stdin.close()
        world.said = agent.stderr.read() + str((last or {}).get("error") or "")
        return last


def lfs_download(world: World) -> "tuple[Callable[[], int], Callable[[], str]]":
    src = _repo_with_one_push(world)
    data = b"large " * 5000
    item = {"oid": hashlib.sha256(data).hexdigest(), "size": len(data)}
    (world.work / "big").write_bytes(data)
    sent = _transfer(world, src, "upload", {**item, "path": str(world.work / "big")})
    assert sent is not None and not sent.get("error"), world.said
    got = world.work / "got"

    def act() -> int:
        answer = _transfer(world, src, "download", item)
        return 1 if answer is None or answer.get("error") else 0

    return act, lambda: hashlib.sha256(got.read_bytes()).hexdigest() if got.exists() else "nothing"


def login(world: World) -> "tuple[Callable[[], int], Callable[[], str]]":
    """``login`` into the file, over the login of another server; the person and the server's answer are played."""
    home = world.work / "person"
    home.mkdir()
    (home / ".git-seafile.json").write_text('{"server": "https://old.example", "token": "old", "username": "me"}', encoding="utf-8")
    env = dict(world.env, HOME=str(home), USERPROFILE=str(home))
    code = f"""import sys, types; sys.path.insert(0, {str(ROOT)!r})
from git_remote_seafile import cli, login
answer = types.SimpleNamespace(status_code=200, headers={{}}, text="", json=lambda: {{"token": "a" * 40}})
cli._HANDLERS["login"] = lambda rest: login.run_login(rest, ask_secret=lambda _: "secret", post=lambda *a, **k: answer, interactive=True)
sys.argv[1:] = ["login", "https://new.example", "--user", "me", "--store", "file"]
sys.exit(cli.main())"""
    return (lambda: world.ran(subprocess.run([sys.executable, "-c", code], cwd=str(home), env=env, capture_output=True, stdin=subprocess.DEVNULL, timeout=600)),
            lambda: "\n".join(f"{path.name}: {path.read_text(encoding='utf-8')}" for path in sorted(home.glob(".git-seafile*"))))


def sfblob_root(world: World) -> "tuple[Callable[[], int], Callable[[], str]]":
    docs = _a_store(world)
    return lambda: world.ran(_sfblob(world, "root", "papers", str(docs))), lambda: _tree(docs)


SCENARIOS = {"fetch": fetch, "maintain": maintain, "drill": drill, "lfs_setup": lfs_setup, "lfs_download": lfs_download, "login": login, "sfblob_root": sfblob_root,
             "upgrade": upgrade, "repair": repair, "snapshot": snapshot, "restore": restore, "push": push, "new_branch": new_branch, "delete_branch": delete_branch, "clone": clone, "gc": gc, "take_in": take_in, "gc_full": gc_full,
             "sfblob_put": sfblob_put, "sfblob_delete": sfblob_delete, "sfblob_undo": sfblob_undo, "sfblob_get": sfblob_get,
             "set_head": set_head, "sfblob_init": sfblob_init, "sfblob_config": sfblob_config, "sfblob_free": sfblob_free, "payload_gc": payload_gc}


def sweep(name: str, modes: "tuple[str, ...]" = MODES, every: int = 1, last: "int | None" = None, say: Callable[[str], None] = lambda text: None, first: int = 1) -> "list[str]":
    """Run scenario *name*; the list of violations.  *every*: fail only each n-th request from *first* (one share of a parallel run), *last*: only the last so many (the quick test)."""
    world = World()
    try:
        act, result = SCENARIOS[name](world)
        old = result()
        world.keep()
        world.stub.requests = 0
        world.fail_git(0)
        world.fail_disk()
        if act() != 0:
            return [f"{name}: the clean run failed"]
        whole = not says_lost(world.said)          # a scenario over a damaged repository says so in its clean run too
        counts = {mode: world.disk_changes(mode) for mode in (*DISK, *KILLS)}
        requests, counts[GIT] = world.stub.requests, len(world.git_commands())
        new = result()
        say(f"{name}: {requests} requests, {counts[GIT]} git commands, {counts[HELD]} changes of the disk")
        found: "list[str]" = []
        for mode in modes:
            count, struck, tried = counts.get(mode, requests), 0, 0
            for n in range(first if last is None else max(1, count - last + 1), count + 1, every):
                world.put_back()
                tried += 1
                world.stub.requests, world.stub.sweep_at, world.stub.sweep_mode, world.stub.swept = 0, 0 if mode in counts else n, mode, ""
                world.fail_git(n if mode == GIT else 0)
                world.fail_disk(mode if mode in (*DISK, *KILLS) else "", n)
                world.said = ""
                code = world.killed_at(act) if mode in KILLS else act()
                if mode in KILLS:
                    for folder in ("person", "user"):          # what a later run takes away (git_util.drop_leftovers, W639): a day old, which cannot be played here
                        for path in (world.work / folder).rglob(".*"):
                            if LEFT.fullmatch(path.name):
                                path.unlink()
                if mode == GIT:
                    world.stub.swept = "".join(world.git_commands()[n - 1:n])
                    world.fail_git(0)
                elif mode in (*DISK, *KILLS):
                    world.stub.swept = (world.git_marks / "hit").read_text(encoding="ascii")
                world.fail_disk()
                advice = undo_advice(world.said) if code != 0 and world.committed() else ""
                world.stub.sweep_at = 0
                if not world.stub.swept:
                    continue          # this run made fewer requests
                struck += 1
                if mode in KILLS and name in ("clone", "restore") and code != 0:          # nobody was left to tidy up: git says "already exists", restore says to delete the folder; done, it must work
                    if act() != 0:
                        if name == "restore" and "delete the folder first" not in world.said:
                            found.append(f"{name} [{mode} #{n} {world.stub.swept}]: WEDGED -- and the way out is not said: {world.said[-200:]!r}")
                        _remove(world.work / "into")
                    if act() != 0 and result() != new:
                        found.append(f"{name} [{mode} #{n} {world.stub.swept}]: WEDGED -- a rerun into a new folder does not get there")
                    continue
                got = result()
                where = f"{name} [{mode} #{n} {world.stub.swept}]"
                if code == 0 and got != new:
                    found.append(f"{where}: SILENT -- exit 0 and not the result of a clean run")
                elif got not in (old, new) and not (code != 0 and name in MAY_BE_LEFT and MAY_BE_LEFT[name](got)):
                    found.append(f"{where}: BROKEN -- neither the old nor the new state (exit {code}): {got[:80]!r}")
                if mode == "gone" and whole and code != 0 and says_lost(world.said):
                    found.append(f"{where}: ALARM -- one \"not found\" and a whole repository is said to lack files: {says_lost(world.said)[:200]!r}")
                if mode in DISK and code != 0 and ("Traceback (most recent call last)" in world.said or not world.said.strip()):
                    found.append(f"{where}: RAW -- the person gets {_raw(world.said)}")
                if advice:
                    found.append(f"{where}: MISLEADING -- the log is there and the error says to undo something: {advice[:200]!r}")
                if got != new and (act() != 0 or result() != new):
                    found.append(f"{where}: WEDGED -- a rerun does not get there")
                if found and found[-1].startswith(where):
                    say(found[-1])
            if mode not in ("late", "gone") and struck < tried * 3 // 4:          # what was not made to fail says nothing; ``late`` is for writes only and ``gone`` for reads
                found.append(f"{name} [{mode}]: IDLE -- only {struck} of {tried} failures happened")
        return found
    finally:
        world.close()


#: shares of one scenario and mode, each a job: the longest job no longer decides how long a full run takes
SHARES = 4
HEAVY_SHARES = {"payload_gc": 16, "snapshot": 8, "upgrade": 8}


def _one(job: "tuple[str, str, int, int]") -> "tuple[str, str, int, int, list[str], float]":
    name, mode, share_idx, total_shares = job
    started = time.monotonic()
    return name, mode, share_idx, total_shares, sweep(name, modes=(mode,), every=total_shares, first=share_idx), time.monotonic() - started


def share(text: str) -> "tuple[int, int]":
    """``2/12`` as ``(first job, step)``."""
    number, _, of = text.partition("/")
    if not (number.isdigit() and of.isdigit() and 1 <= int(number) <= int(of)):
        raise argparse.ArgumentTypeError(f"{text!r} is not N/OF, such as 2/12")
    return int(number) - 1, int(of)


def main(argv: "list[str]") -> int:
    """``failure_sweep.py [-j N] [scenario ...]``: each share of a scenario and mode is a process of its own."""
    parser = argparse.ArgumentParser(description=main.__doc__)
    parser.add_argument("-j", type=int, default=24, help="processes at once")
    every = (GIT, *MODES, *(DISK if os.name != "nt" else (HELD,)), *KILLS)
    parser.add_argument("--modes", default=",".join(every), help="ways of failing, with commas (default: all)")
    parser.add_argument("--share", type=share, default=(0, 1), metavar="N/OF", help="only every OF-th job, from the N-th (one runner of several)")
    parser.add_argument("scenarios", nargs="*", choices=[[], *SCENARIOS], metavar="scenario")
    args = parser.parse_args(argv)
    modes = args.modes.split(",")
    if not set(modes) <= set(every):
        parser.error(f"--modes takes {', '.join(every)}")
    jobs = [
        (name, mode, part, HEAVY_SHARES.get(name, SHARES))
        for name in args.scenarios or SCENARIOS
        for mode in modes
        for part in range(1, HEAVY_SHARES.get(name, SHARES) + 1)
    ][args.share[0]::args.share[1]]
    total = 0
    with concurrent.futures.ProcessPoolExecutor(max_workers=args.j) as pool:
        for done in concurrent.futures.as_completed([pool.submit(_one, job) for job in jobs]):
            name, mode, part, total_shares, found, seconds = done.result()          # a job that raised stops the run, loudly
            total += len(found)
            print("\n".join([f"{name} [{mode} {part}/{total_shares}]: {len(found)} violation(s), {seconds:.0f}s", *found]), flush=True)
    print(f"{total} violation(s)")
    return 1 if total else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
