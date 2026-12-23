"""Damaged and awkward states, each played through the commands a person would type.

Two checks read them.  ``test_ways_out`` asks that every state can be left again by following the advice the commands print;
``tools/behaviour_diff.py`` plays them on an older tree and on this one and asks that every difference was meant.  Both exist
because a new guard is tested for what it refuses and rarely for what it then makes impossible (W303, W306), and a fix is
tested for its report and not for what worked before it (W304).

A scenario is a list of ``(step, exit code)``.  Only exit codes are kept: message text changes on purpose, an outcome should not.
The product code is whatever ``git_remote_seafile`` resolves to, so that the same file drives two trees.
"""

from __future__ import annotations

import pathlib
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_overlay_cli import ADDRESS, _Cli  # noqa: E402

#: every advice the commands may print, and what a person who follows it types
ADVICE = (
    ("status --repair", ("status", "--repair", "--yes")),
    ("--accept-revert", ("status", "--accept-revert", "--yes")),
)
FOLDERS = ("layers", "deletes", "settings")
KINDS = ("cut", "lost", "stranger")


class StoreScenario(_Cli):
    """One sfblob store: two layers (the second names the first as its parent) and one delete record."""

    steps: "list[tuple[str, int]]"

    def build(self) -> None:
        self.steps = []
        self.ok("init", ADDRESS)
        self.write("docs/a", b"one")
        self.write("docs/b", b"bee")
        self.ok("put", "docs")
        self.write("docs/a", b"two")
        self.ok("put", "docs")
        self.ok("delete", "docs/b", "--yes")

    def records(self, folder: str) -> "list[str]":
        files = self.stub.files[self.rid]
        return sorted(path for path in files if f"/{folder}/" in path)

    def damage(self, folder: str, kind: str, which: int) -> bool:
        """Damage the oldest (0) or newest (-1) record of *folder*; False when the store has none."""
        found = self.records(folder)
        if not found:
            return False
        path = found[which]
        files = self.stub.files[self.rid]
        if kind == "cut":
            files[path] = files[path][:-1]
        elif kind == "lost":
            del files[path]
        else:
            path = path.rsplit("/", 1)[0] + "/desktop.ini"
            files[path] = b"[x]\n"
        self.stub.touch(self.rid, path)
        return True

    def step(self, label: str, *argv: str) -> "tuple[int, str]":
        code, out, err = self.sf(*argv)
        self.steps.append((label, code))
        return code, out + err

    def follow_advice(self) -> None:
        """Do what the printed advice says, each once, until nothing new is advised."""
        done: "set[str]" = set()
        _code, said = self.step("status", "status")
        while True:
            todo = [(mark, argv) for mark, argv in ADVICE if mark in said and mark not in done]
            if not todo:
                return
            mark, argv = todo[0]
            done.add(mark)
            _code, said = self.step(mark, *argv)

    def ordinary_work(self) -> None:
        """What a person does next: none of it touches the damaged record's own files."""
        self.write("new/c", b"see")
        self.step("put", "put", "new")
        self.step("ls", "ls")
        self.step("delete", "delete", "new/c", "--yes")


def store_cases() -> "list[tuple[str, str, int]]":
    return [(folder, kind, which) for folder in FOLDERS for kind in KINDS for which in (0, -1)
            if not (which == -1 and (folder != "layers" or kind == "stranger"))]


def case_name(folder: str, kind: str, which: int) -> str:
    return f"{folder}_{kind}_{'newest' if which == -1 else 'oldest'}"


def play_store(folder: str, kind: str, which: int) -> "list[tuple[str, int]] | None":
    """The steps of one case in a fresh store; None when there is nothing of that kind to damage."""

    class One(StoreScenario):
        def runTest(self) -> None:
            pass

    with tempfile.TemporaryDirectory():
        case = One()
        One.setUpClass()
        try:
            case.setUp()
            try:
                case.build()
                if not case.damage(folder, kind, which):
                    return None
                case.follow_advice()
                case.ordinary_work()
                return case.steps
            finally:
                case.doCleanups()
                case.tearDown()
        finally:
            One.tearDownClass()
            One.doClassCleanups()


# ---- git repositories, through the real helper of the tree under test ----------------------------------------------------------------------------------------

REPO = "/r"
URL = "seafile://testlib/r"


class _Git:
    """One library on the stub and one writer; every command is the helper of *tree*."""

    def __init__(self, stub, work: pathlib.Path, tree: pathlib.Path) -> None:
        from e2e_harness import init_repo, make_helper_env
        self.stub, self.work = stub, work
        self.env = make_helper_env(work / "bin", stub.base_url, tree)
        self.tree = tree
        self.steps: "list[tuple[str, int]]" = []
        self.src = init_repo(work / "src", self.env)

    def client(self):
        from git_remote_seafile.client import SeafileClient
        client = SeafileClient(server_url=self.stub.base_url, token="e2e-token")
        return client, client.get_repo_id("testlib")

    def commit(self, repo: pathlib.Path, name: str) -> None:
        from e2e_harness import commit_file
        commit_file(repo, name, name + "\n", name, self.env)

    def git(self, repo: pathlib.Path, label: str, *argv: str) -> int:
        from e2e_harness import run_git
        code = run_git(list(argv), repo, self.env, check=False).returncode
        self.steps.append((label, code))
        return code

    def helper(self, repo: pathlib.Path, label: str, *argv: str) -> "tuple[int, str]":
        from e2e_harness import run_helper
        done = run_helper(list(argv), repo, self.env, check=False)
        self.steps.append((label, done.returncode))
        return done.returncode, done.stdout + done.stderr

    def clone_of(self, name: str) -> pathlib.Path:
        from e2e_harness import init_repo, run_git
        repo = init_repo(self.work / name, self.env)
        self.commit(repo, "own-" + name)
        run_git(["remote", "add", "origin", URL], repo, self.env)
        return repo

    def push_first(self) -> None:
        from e2e_harness import run_git
        run_git(["remote", "add", "origin", URL], self.src, self.env)
        self.commit(self.src, "a")
        run_git(["push", "-q", "origin", "main"], self.src, self.env)

    def linked(self, repo: pathlib.Path) -> pathlib.Path:
        from e2e_harness import run_git
        path = self.work / (repo.name + "-linked")
        run_git(["worktree", "add", str(path), "--detach"], repo, self.env)
        return path


def upgrade_case_twins(g: _Git) -> None:
    import format1
    from e2e_harness import run_git
    client, rid = g.client()
    run_git(["remote", "add", "origin", URL], g.src, g.env)
    g.commit(g.src, "a")
    format1.push(client, rid, REPO, g.src, g.env, ["refs/heads/main"])
    files = g.stub.files[rid]
    main = next(path for path in files if path.endswith("refs/heads/main"))
    files[main[:-4] + "Main"] = files[main]
    g.helper(g.src, "upgrade", "upgrade", URL, "--yes")
    g.git(g.work, "clone", "clone", URL, "copy")
    g.commit(g.src, "b")
    g.git(g.src, "push main", "push", "origin", "main")


def fetch_in_linked_worktree(g: _Git) -> None:
    g.push_first()
    clone = g.clone_of("clone")
    g.git(g.linked(clone), "fetch in linked", "fetch", "origin")


def restore_then_accept_rollback(g: _Git) -> None:
    import copy
    from e2e_harness import run_git
    g.push_first()
    clone = g.clone_of("clone")
    linked = g.linked(clone)
    saved = copy.deepcopy(dict(g.stub.files))
    g.commit(g.src, "b")
    run_git(["push", "-q", "origin", "main"], g.src, g.env)
    g.git(clone, "fetch", "fetch", "origin")
    for rid, files in saved.items():
        g.stub.files[rid].clear()
        g.stub.files[rid].update(files)
    g.git(clone, "fetch after restore", "fetch", "origin")
    g.helper(clone, "accept rollback", "doctor", URL, "--accept-rollback")
    g.git(clone, "fetch after accept", "fetch", "origin")
    g.git(linked, "fetch in linked", "fetch", "origin")


def damaged_last_entry(g: _Git) -> None:
    from e2e_harness import run_git
    g.push_first()
    g.commit(g.src, "b")
    run_git(["push", "-q", "origin", "main"], g.src, g.env)
    client, rid = g.client()
    files = g.stub.files[rid]
    last = max(path for path in files if f"{REPO}/log/" in path)
    files[last] = files[last][:-1]
    g.stub.touch(rid, last)
    g.git(g.work, "clone", "clone", URL, "copy")
    g.commit(g.src, "c")
    g.git(g.src, "push", "push", "origin", "main")


GIT_CASES = {f.__name__: f for f in (upgrade_case_twins, fetch_in_linked_worktree, restore_then_accept_rollback, damaged_last_entry)}


def play_git(name: str, tree: pathlib.Path) -> "list[tuple[str, int]]":
    from e2e_harness import SeafileStub
    stub = SeafileStub().start()
    try:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as work:
            g = _Git(stub, pathlib.Path(work), tree)
            GIT_CASES[name](g)
            return g.steps
    finally:
        stub.stop()
