"""Upgrades along every path, on a throwaway Seafile server.

``python tools/upgrade_matrix.py``                 every release of 0.10 and 0.11, then the paths
``python tools/upgrade_matrix.py releases``        a repository made by each of those in turn, upgraded by this tree
``python tools/upgrade_matrix.py every``           all of it, with the releases before 0.10 too: people are asked to go to the last 0.10 first (UPGRADING.md)
``python tools/upgrade_matrix.py releases v0.1.0``  one or a few
``python tools/upgrade_matrix.py paths``           a used-by-many-versions repository, an upgrade killed at every writing request and run again, the way back, ``--no-backup``

``tools/upgrade_drill.py`` goes deep for the last release of the two newest lines; this goes wide.  The server is the one ``tools/drills.py`` starts
(``GRS_CI_SEAFILE_SERVER``); the script makes and deletes its own libraries.  Never point it at a real server.
"""
from __future__ import annotations

import io
import random
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(1, str(ROOT / "tools"))

import requests  # noqa: E402

import realserver_ci as ci  # noqa: E402
import upgrade_drill as drill  # noqa: E402

from git_remote_seafile.git_util import remove_tree  # noqa: E402

#: releases that read an upgraded repository as empty: their write gets through once something removed the lock file (0.7 and 0.8 delete it when they try to push)
LOCK_FILE_ONLY = ("v0.1.", "v0.2.")
#: releases that delete the lock file as clutter when they try to push; the ticket still refuses them
DELETES_LOCK_FILE = ("v0.7.", "v0.8.")
WORKERS = 4
#: releases that were published without a tag, or whose tag a clone may not have fetched
UNTAGGED = {"0.11.0": "7899121", "0.11.1": "544e562", "0.11.2": "9e93bab", "v0.10.25": "a8222d01"}
BRANCHES = ("feature/login", "release/1.0", "งาน/ทดสอบ")
_print = threading.Lock()
#: set by ``main`` from what the server says it is
ON_PRO = False

#: runs the command line, and ends the process at the Nth request that changes something: before it is sent, or after the server answered and before the answer is used
DIE = """
import os, sys, requests
limit, when = int(os.environ["GRS_DIE_AT"]), os.environ["GRS_DIE_WHEN"]
count = [0]
real = requests.Session.request
def request(self, method, url, *a, **k):
    if method.upper() in ("GET", "HEAD"):
        return real(self, method, url, *a, **k)
    count[0] += 1
    if count[0] == limit and when == "before":
        os._exit(99)
    answer = real(self, method, url, *a, **k)
    if count[0] == limit:
        os._exit(99)
    return answer
requests.Session.request = request
import importlib
sys.exit(importlib.import_module(os.environ.get("GRS_DIE_MODULE", "git_remote_seafile.cli")).main())
"""


def releases() -> "list[str]":
    tags = subprocess.run(["git", "-C", str(ROOT), "tag", "--sort=v:refname"], capture_output=True, text=True, check=True).stdout.split()
    return released([*tags, *UNTAGGED])


def released(tags: "list[str]") -> "list[str]":
    """The releases before 0.12 among *tags*, oldest first: a candidate of 0.12 or a tag of another kind is no old version."""
    return sorted({t for t in tags if re.fullmatch(r"v?0\.\d+\.\d+", t) and _numbers(t)[1] < 12}, key=_numbers)


def supported(tags: "list[str]") -> "list[str]":
    """The releases 0.12 is upgraded from."""
    return [t for t in tags if _numbers(t)[1] >= 10]


def _numbers(tag: str) -> "list[int]":
    return [int(n) for n in re.findall(r"\d+", tag)]


def cannot_start_on_pro(tag: str) -> bool:
    """Whether a release cannot push to a new repository on Seafile Pro: before 0.9.23 a file under a missing folder, answered with HTTP 500, stops it (issue 6)."""
    shown = subprocess.run(["git", "-C", str(ROOT), "show", f"{UNTAGGED.get(tag, tag)}:git_remote_seafile/client.py"], capture_output=True, check=True).stdout
    return b"not in (403, 500)" not in shown


def runnable(tags: "list[str]") -> "list[str]":
    """The releases that can make a repository on this server.  On Pro the older ones cannot, so no repository there was made by them; CE runs them all."""
    if not ON_PRO:
        return tags
    left_out = [t for t in tags if cannot_start_on_pro(t)]
    if left_out:
        print(f"note: on Seafile Pro, not run: {len(left_out)} release(s) that cannot push to a new repository there ({left_out[0]} .. {left_out[-1]})", flush=True)
    return [t for t in tags if t not in left_out]


class Case(drill.Drill):
    """One library, one released program that made what is in it, and this tree."""

    def __init__(self, tag: str, work: Path, server: str, token: str) -> None:          # another tag and another library name: the parent is not called
        self.line, self.work, self.server, self.token = tag, work, server, token
        self.failed: "list[str]" = []
        self.passed = 0
        self.lines: "list[str]" = []
        self.notes: "list[str]" = []
        self.new = drill.Program(ROOT, work, "new", server, token)
        self.old = self.program(tag)
        self.library = f"upmx-{''.join(c for c in tag if c.isalnum())}-{int(time.time())}-{uuid.uuid4().hex[:6]}"          # cases of one release start in the same second
        answer = requests.post(f"{server}/api2/repos/", headers={"Authorization": f"Token {token}"}, data={"name": self.library}, timeout=60)
        answer.raise_for_status()
        self.repo_id = answer.json()["repo_id"]
        self.client = drill.SeafileClient(server_url=server, token=token)

    def program(self, tag: str) -> drill.Program:
        name = "".join(c if c.isalnum() else "-" for c in tag)
        tree = self.work / f"tree-{name}"
        if not tree.exists():
            archive = subprocess.run(["git", "-C", str(ROOT), "archive", "--format=tar", UNTAGGED.get(tag, tag)], capture_output=True, check=True).stdout
            with tarfile.open(fileobj=io.BytesIO(archive)) as tf:
                tf.extractall(tree, filter="data")
        return drill.Program(tree, self.work, name, self.server, self.token)

    def check(self, label: str, ok: bool, detail: str = "") -> None:
        if ok:
            self.passed += 1
        else:
            self.failed.append(label)
            self.lines.append(f"  FAIL {self.line}: {label}\n       {detail[-1500:]}")

    def clean(self, refs: "dict[str, str]") -> "dict[str, str]":
        return {name: sha for name, sha in refs.items() if name != "HEAD" and not name.endswith("^{}")}

    def stored(self, path: str) -> "dict[str, str]":
        """Every ref file the old repository holds: what an upgrade must keep, whatever the version that wrote it can list."""
        return {f[len(path) + 1:]: (self.client.get_file_text(self.repo_id, f) or "").strip() for f in self.everything(f"{path}/refs") if "SFConflict" not in f}

    def objects(self, program: drill.Program, repo: Path) -> "set[str]":
        return set(program.git(repo, "rev-list", "--all", "--objects", "--no-object-names").stdout.split())

    def mirror(self, program: drill.Program, url: str, name: str) -> "Path | None":
        target = self.work / name
        done = program.git(self.work, "clone", "-q", "--mirror", url, str(target), check=False)
        self.check(f"{name}: a mirror clone succeeds", done.returncode == 0, done.stderr)
        if done.returncode != 0:
            return None
        fsck = program.git(target, "fsck", "--full", check=False)
        self.check(f"{name}: git fsck finds every object", fsck.returncode == 0, fsck.stdout + fsck.stderr)
        return target

    # ---- a repository made by one release ------------------------------------------------

    def fill(self, path: str = "/team/app") -> None:
        src = self.src = self.source("src")
        rng = random.Random(1)
        url = self.url(path)
        self.old.git(src, "remote", "add", "origin", url)
        for n in range(3):
            self.commit(self.old, src, f"src/file{n}.txt", "".join(f"line {n} {i}\n" for i in range(100)).encode(), f"c{n}")
        self.commit(self.old, src, "asset.bin", rng.randbytes(1 << 20), "binary")
        self.must("push main", self.old_push(src, "main"))          # the one thing every release must manage
        for branch in BRANCHES:
            self.old.git(src, "branch", branch)
            self.attempt(f"push the branch {branch}", self.old_push(src, branch))
        self.old.git(src, "tag", "v1-light")
        self.old.git(src, "tag", "-a", "v1", "-m", "release one")
        self.attempt("push tags", self.old_push(src, "v1", "v1-light"))
        for n in range(2):
            self.commit(self.old, src, f"more{n}.txt", f"more {n}\n".encode(), f"m{n}")
            self.must("push main again", self.old_push(src, "main"))
        self.old.git(src, "branch", "gone")
        self.attempt("push then delete a branch", self.old_push(src, "gone"))
        self.attempt("delete it", self.old_push(src, ":gone"))
        self.attempt("gc", self.old.helper(src, "gc", url, check=False))

    def old_push(self, src: Path, *args: str) -> "subprocess.CompletedProcess[str]":
        """A push by the old version, again after its own lock ran out: the first releases leave one behind when a push fails."""
        for _ in range(3):
            done = self.old.git(src, "push", "-q", *([] if args[0].startswith("seafile://") else ["origin"]), *args, check=False)
            if done.returncode == 0 or "locked" not in done.stderr or "upgraded to format 2" in done.stderr:          # the fence is not its own lock
                break
            self.notes.append(f"  note {self.line}: the old version's push found its own lock still there; waited")
            time.sleep(65)
        return done

    def must(self, what: str, done: "subprocess.CompletedProcess[str]") -> None:
        if done.returncode != 0:
            raise AssertionError(f"the old version could not {what}: {done.stderr[-700:]}")

    def attempt(self, what: str, done: "subprocess.CompletedProcess[str]") -> None:
        if done.returncode != 0:          # the old version's own limit, not the upgrade's: said, and the comparison is with what it did store
            last = (done.stderr.strip().splitlines() or [""])[-1]
            self.notes.append(f"  note {self.line}: the old version could not {what}: {last[:160]}")

    def old_snapshots(self) -> bool:
        tree = self.old.tree / "git_remote_seafile"
        if not (tree / "snapshot_tool.py").exists() and not (tree / "snapshot").is_dir():
            return False
        src = self.backed_up = self.work / "tree-to-back-up"
        (src / "data").mkdir(parents=True)
        rng = random.Random(3)
        self.vault_url, self.vault = self.url("/team/vault"), self.work / "vault.git"
        (src / "note.txt").write_bytes(b"a small file\n")
        (src / "data" / "one.bin").write_bytes(rng.randbytes(300_000))
        common = ["--vault", str(self.vault), "--remote", self.vault_url, "--source", str(src)]
        extra = ["--payload-min-size", drill.MIN_LARGE]
        self.states: "list[dict[str, bytes]]" = []
        for change in (False, True):
            if change:
                time.sleep(1.1)
                (src / "data" / "one.bin").write_bytes(rng.randbytes(350_000))
                (src / "data" / "สอง.bin").write_bytes(rng.randbytes(150_000))
            done = self.old.snapshot(src, *common, *extra, check=False)
            if done.returncode != 0 and extra:
                extra = []          # a release from before large files were handled apart
                done = self.old.snapshot(src, *common, check=False)
            if done.returncode != 0:
                self.attempt("take a snapshot", done)
                return False
            self.states.append({p.relative_to(src).as_posix(): p.read_bytes() for p in src.rglob("*") if p.is_file()})
        return True

    def upgrade_and_compare(self, path: str, url: str) -> bool:
        """Whether there is an upgraded repository to go on with."""
        label = path.rsplit("/", 1)[-1]
        seen = self.clean(self.refs(self.old, url))
        before = self.stored(path)
        was = self.mirror(self.old, url, f"before-{label}")
        self.check(f"{label}: what the old version lists is what is stored, or less", all(before.get(n) == s for n, s in seen.items()), f"listed {seen}\nstored {before}")
        if len(seen) < len(before):
            self.notes.append(f"  note {self.line}: the old version lists {len(seen)} of the {len(before)} refs it stored")
        done = self.new.helper(self.work, "upgrade", url, "--yes", check=False)
        self.check(f"{label}: the upgrade succeeds", done.returncode == 0, done.stdout + done.stderr)
        if done.returncode != 0 or was is None:
            return False
        now = self.clean(self.refs(self.new, url))
        self.check(f"{label}: every branch and tag is what it was", now == before, f"before {before}\nafter {now}")
        after = self.mirror(self.new, url, f"after-{label}")
        if after is None:
            return False
        self.check(f"{label}: every object the old version served is there", self.objects(self.old, was) <= self.objects(self.new, after), "objects are missing")
        doctor = self.new.helper(self.work, "doctor", url, check=False)
        self.check(f"{label}: doctor passes", doctor.returncode == 0, doctor.stdout + doctor.stderr)
        copy = self.clean(self.refs(self.old, url + ".pre-0.12"))
        self.check(f"{label}: the old version reads the backup copy as it was", copy == seen, f"{copy}")
        work = self.work / f"daily-{label}"
        self.new.git(self.work, "clone", "-q", url, str(work))
        if not (work / ".git").is_dir():
            self.check(f"{label}: a clone succeeds", False, "no clone")
            return False
        self.new.git(work, "checkout", "-q", "-B", "after-upgrade", "HEAD", check=False)
        self.commit(self.new, work, "after.txt", b"pushed by the new version\n", "after the upgrade")
        pushed = self.new.git(work, "push", "-q", "origin", "after-upgrade", check=False)
        self.check(f"{label}: the new version pushes", pushed.returncode == 0, pushed.stderr)
        return True

    def old_version_afterwards(self, path: str, url: str) -> None:
        label = path.rsplit("/", 1)[-1]
        listing = self.everything(path)
        expected = self.clean(self.refs(self.new, url))
        late = self.old_push(self.work / f"before-{label}", url, "refs/heads/main:refs/heads/from-old")
        self.check(f"{label}: the old version's push is refused", late.returncode != 0, late.stdout + late.stderr)
        now = self.everything(path)
        if self.line.startswith(DELETES_LOCK_FILE):
            listing.pop(f"{path}/.git-lock.json", None)
            now.pop(f"{path}/.git-lock.json", None)
        changed = {name for name, _size in set(now.items()) ^ set(listing.items())}
        # 0.4.3 and 0.4.4 leave the ticket of the attempt behind; it is nobody's lock once its lease ran out
        self.check(f"{label}: and it changed nothing", all("/.git-lock.d/" in name for name in changed), str(changed))
        if not self.line.startswith(LOCK_FILE_ONLY):
            return
        self.client.delete_entry(self.repo_id, f"{path}/.git-lock.json")          # as after a 0.7 or 0.8 machine tried to push
        late = self.old_push(self.work / f"before-{label}", url, "refs/heads/main:refs/heads/from-old")
        self.check(f"{label}: without the lock file 0.1 and 0.2 write, as documented", late.returncode == 0, late.stderr)
        work = self.work / f"daily-{label}"
        self.commit(self.new, work, "again.txt", b"again\n", "while the old write waits")
        waiting = self.new.git(work, "push", "-q", "origin", "after-upgrade", check=False)
        self.check(f"{label}: a push is refused until the old write is taken in", waiting.returncode != 0 and "upgrade" in waiting.stderr, waiting.stderr)
        taken = self.new.helper(self.work, "upgrade", url, "--yes", check=False)
        self.check(f"{label}: upgrade takes it in", taken.returncode == 0, taken.stdout + taken.stderr)
        after = self.clean(self.refs(self.new, url))
        self.check(f"{label}: nothing that was there is lost or moved", all(after.get(n) == s for n, s in expected.items()), f"before {expected}\nafter {after}")
        self.check(f"{label}: the old write is there under some name", len(after) > len(expected), f"{after}")
        pushed = self.new.git(work, "push", "-q", "origin", "after-upgrade", check=False)
        self.check(f"{label}: and the push goes through", pushed.returncode == 0, pushed.stderr)

    def release(self) -> None:
        self.fill()
        has_vault = self.old_snapshots()
        has_store = self.line.startswith("0.11.")
        if has_store:
            self.fill_store()
        if self.upgrade_and_compare("/team/app", self.url("/team/app")):
            self.old_version_afterwards("/team/app", self.url("/team/app"))
        if has_store:
            self.check_store()
        if not has_vault or not self.upgrade_and_compare("/team/vault", self.vault_url):
            return
        for n, rev in enumerate((None, "history")):
            if rev:
                history = self.new.git(self.work / "after-vault", "log", "--format=%H", "refs/heads/snapshot").stdout.split()
                rev = history[1] if len(history) > 1 else None
                if rev is None:
                    break
            files, said = self.restore(self.new, self.vault_url, rev, f"restored-{n}")
            self.check(f"vault: snapshot {'newest' if n == 0 else 'before it'} restores byte for byte", files == self.states[-1 - n], f"{sorted(files)} vs {sorted(self.states[-1 - n])}\n{said}")
        taken = self.new.snapshot(self.backed_up, str(self.backed_up), "--vault", str(self.vault), "--remote", self.vault_url, check=False)
        self.check("vault: the machine that used the old version snapshots with the new one", taken.returncode == 0, taken.stdout + taken.stderr)

    # ---- paths ------------------------------------------------------------------------------

    def many_versions(self) -> None:
        """One repository that each version of the tool pushed to in turn, as a team that upgraded one machine at a time leaves it."""
        url = self.url("/team/app")
        first = self.old
        src = self.source("src")
        first.git(src, "remote", "add", "origin", url)
        for tag in runnable(["v0.1.0", "v0.3.3", "v0.6.4", "v0.9.27", "v0.10.25", "0.11.3"]):
            program = self.program(tag)
            name = "".join(c for c in tag if c.isalnum())
            self.commit(program, src, f"{name}.txt", f"written with {tag}\n".encode(), tag)
            self.old = program
            for spec in ("main", f"main:refs/heads/by-{name}"):          # one ref a push: 0.1.0 cannot report two
                done = self.old_push(src, spec)
                self.check(f"{tag} pushes {spec} onto what the earlier versions left", done.returncode == 0, done.stderr)
        self.old = self.program("0.11.3")
        self.upgrade_and_compare("/team/app", url)

    def killed_upgrade(self, only_label: "str | None" = None, only_when: "str | None" = None) -> None:
        """An upgrade killed at every request that changes something, before it is sent and after it is done, then run again."""
        kinds: "list[tuple[str, str, dict[str, str]]]" = []
        if only_label in (None, "app"):
            self.fill("/seed/app")
            kinds.append(("app", "/seed", self.clean(self.refs(self.old, self.url("/seed/app")))))
        if only_label in (None, "vault") and self.old_snapshots():
            kinds.append(("vault", "/team", self.clean(self.refs(self.old, self.vault_url))))
        whens = (only_when,) if only_when is not None else ("before", "after")
        for label, parent, before in kinds:
            for when in whens:
                for n in range(1, 200):
                    where = f"/killed/{label}-{when}-{n}"
                    self.client.mkdir_p(self.repo_id, where)
                    self.client.copy_entries(self.repo_id, parent, [label], where)
                    url = self.url(f"{where}/{label}")
                    env = dict(self.new.env, GRS_DIE_AT=str(n), GRS_DIE_WHEN=when)
                    died = subprocess.run([sys.executable, "-c", DIE, "upgrade", url, "--yes"], cwd=self.work, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
                                          stdin=subprocess.DEVNULL, timeout=drill.SECONDS)
                    at = f"{label}: killed {when} request {n}"
                    if died.returncode != 99:
                        self.check(f"{label}: an upgrade with fewer than {n} requests succeeds", died.returncode == 0, died.stdout + died.stderr)
                        self.notes.append(f"  note paths: {label} upgrade makes {n - 1} changing requests; killed {when} each")
                        break
                    seen = self.old.git(self.work, "ls-remote", url, check=False)
                    shown = {name: sha for sha, name in (line.split("\t", 1) for line in seen.stdout.splitlines() if "\t" in line)}
                    self.check(f"{at}: the old version sees all of it or is refused", seen.returncode != 0 or self.clean(shown) == before, f"exit {seen.returncode}: {shown}")
                    done = self.new.helper(self.work, "upgrade", url, "--yes", check=False)
                    if done.returncode != 0 and "unlock" in done.stdout + done.stderr:
                        self.new.helper(self.work, "unlock", url, "--force", check=False)
                        done = self.new.helper(self.work, "upgrade", url, "--yes", check=False)
                    self.check(f"{at}: running it again succeeds", done.returncode == 0, done.stdout + done.stderr)
                    if done.returncode != 0:
                        continue
                    now = self.clean(self.refs(self.new, url))
                    self.check(f"{at}: every branch and tag is there", now == before, f"before {before}\nafter {now}")
                    copy = self.work / f"k-{label}-{when}-{n}"
                    cloned = self.new.git(self.work, "clone", "-q", "--mirror", url, str(copy), check=False)
                    self.check(f"{at}: it clones and fsck passes", cloned.returncode == 0 and self.new.git(copy, "fsck", "--full", check=False).returncode == 0, cloned.stderr)
                    shutil.rmtree(copy, ignore_errors=True)

    def same_machine(self, home: Path) -> None:
        shutil.copytree(self.old.home, home)
        folders = {name: str(home / name) for name in ("APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME")}
        self.new.env.update(folders, HOME=str(home), USERPROFILE=str(home))

    def killed_store(self, only_when: "str | None" = None) -> None:
        """``sfblob upgrade`` of a 0.11 store killed at every request that changes something, then run again."""
        self.fill_store()
        whens = (only_when,) if only_when is not None else ("before", "after")
        for when in whens:
            for n in range(1, 200):
                where = f"/killed/store-{when}-{n}"
                self.client.mkdir_p(self.repo_id, where)
                self.client.copy_entries(self.repo_id, "/team", ["store"], where)
                self.same_machine(self.work / f"home-{when}-{n}")          # one store known at a time, with what the machine that filled it remembers
                self.new.module(drill.OVERLAY, self.work, "init", f"seafile://{self.repo_id}{where}/store")
                env = dict(self.new.env, GRS_DIE_AT=str(n), GRS_DIE_WHEN=when, GRS_DIE_MODULE=drill.OVERLAY)
                died = subprocess.run([sys.executable, "-c", DIE, "upgrade"], cwd=self.work, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
                                      stdin=subprocess.DEVNULL, timeout=drill.SECONDS)
                at = f"store: killed {when} request {n}"
                if died.returncode != 99:
                    self.check(f"store: an upgrade with fewer than {n} requests succeeds", died.returncode == 0, died.stdout + died.stderr)
                    self.notes.append(f"  note paths: the store upgrade makes {n - 1} changing requests; killed {when} each")
                    break
                done = self.new.module(drill.OVERLAY, self.work, "upgrade", check=False)
                self.check(f"{at}: running it again succeeds", done.returncode == 0, done.stdout + done.stderr)
                for m, (ref, data) in enumerate(self.blobs.items()):
                    out = self.work / f"k-{when}-{n}-{m}"
                    got = self.new.module(drill.OVERLAY, self.work, "get", ref, "-o", str(out), check=False)
                    self.check(f"{at}: stored file {m + 1} comes back byte for byte", out.is_file() and out.read_bytes() == data, got.stdout + got.stderr)

    def way_back(self) -> None:
        """What the upgrade's own message says to do, done."""
        self.fill()
        url = self.url("/team/app")
        before = self.clean(self.refs(self.old, url))
        done = self.new.helper(self.work, "upgrade", url, "--yes", check=False)
        self.check("the upgrade succeeds", done.returncode == 0, done.stdout + done.stderr)
        for old_name, new_name in (("app", "app-upgraded"), ("app.pre-0.12", "app")):
            answer = self.client.session.post(f"{self.server}/api2/repos/{self.repo_id}/dir/?p=/team/{old_name}", data={"operation": "rename", "newname": new_name},
                                              headers={"Authorization": f"Token {self.token}"}, timeout=60)
            self.check(f"the web interface's rename of {old_name}", answer.status_code in (200, 301), f"HTTP {answer.status_code}: {answer.text[:200]}")
        now = self.clean(self.refs(self.old, url))
        self.check("the old version sees what it saw", now == before, f"{now}")
        self.commit(self.old, self.src, "back.txt", b"after going back\n", "back")
        pushed = self.old.git(self.src, "push", "-q", "origin", "main", check=False)
        self.check("the old version pushes after going back", pushed.returncode == 0, pushed.stderr)
        again = self.new.helper(self.work, "upgrade", url, "--yes", check=False)
        self.check("and the upgrade can be done again", again.returncode == 0, again.stdout + again.stderr)

    def no_backup(self) -> None:
        self.fill()
        url = self.url("/team/app")
        before = self.clean(self.refs(self.old, url))
        done = self.new.helper(self.work, "upgrade", url, "--no-backup", "--yes", check=False)
        self.check("upgrade --no-backup succeeds", done.returncode == 0, done.stdout + done.stderr)
        names = {e["name"] for e in self.client.list_dir(self.repo_id, "/team", fresh=True)}
        self.check("it made no copy", names == {"app"}, str(names))
        self.check("every branch and tag is there", self.clean(self.refs(self.new, url)) == before)


def run_case(tag: str, name: str, method: str, server: str, token: str, kwargs: "dict[str, str] | None" = None) -> "tuple[str, list[str]]":
    work = Path(tempfile.mkdtemp(prefix="upmx-"))
    case = None
    failed: "list[str]" = []
    try:
        case = Case(tag, work, server, token)
        getattr(case, method)(**(kwargs or {}))
    except Exception as exc:          # noqa: BLE001 - said, counted, and the others still run
        if case is None:
            raise
        case.check(f"{name}: ran to the end", False, f"{type(exc).__name__}: {exc}")
    finally:
        if case is not None:
            case.close()
    failed += [f"{name}: {label}" for label in case.failed]
    with _print:
        for line in case.notes + case.lines:
            print(line, flush=True)
        print(f"{name}: {case.passed} passed, {len(case.failed)} failed", flush=True)
    if case.failed:
        print(f"{name}: its files are kept in {work}", flush=True)
    else:
        remove_tree(work)          # git writes read-only pack files
    return name, failed


def main(argv: "list[str] | None" = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    what = args[:1] or ["releases", "paths"]
    server = ci._server()
    if not server.startswith(("http://127.", "http://localhost")):
        print("upgrade_matrix: this makes and deletes libraries, and runs only against a container on this machine", file=sys.stderr)
        return 2
    ci.wait_for_admin(time.monotonic() + 60)
    token = ci.auth_token(requests.Session())
    global ON_PRO
    ON_PRO = "seafile-pro" in requests.get(f"{server}/api2/server-info/", timeout=60).json()["features"]
    cases: "list[tuple[str, str, str, dict[str, str] | None]]" = []
    if "releases" in what:
        cases += [(tag, tag, "release", None) for tag in runnable(args[1:] or supported(releases()))]
    if "every" in what:
        cases += [(tag, tag, "release", None) for tag in runnable(releases())]
    if "paths" in what or "every" in what:
        cases.append(("v0.10.25", "many versions", "many_versions", None))
        for ver_tag, prefix in (("v0.10.25", "killed upgrade"), ("0.11.3", "killed upgrade of 0.11")):
            for lbl in ("app", "vault"):
                for whn in ("before", "after"):
                    cases.append((ver_tag, f"{prefix} ({lbl} {whn})", "killed_upgrade", {"only_label": lbl, "only_when": whn}))
        for whn in ("before", "after"):
            cases.append(("0.11.3", f"killed store upgrade ({whn})", "killed_store", {"only_when": whn}))
        cases += [("v0.10.25", "way back", "way_back", None), ("v0.10.25", "no backup", "no_backup", None)]
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        results = list(pool.map(lambda c: run_case(c[0], c[1], c[2], server, token, c[3]), cases))
    failed = [f for _name, fs in results for f in fs]
    print(f"upgrade_matrix: {len(results)} cases, " + ("ALL OK" if not failed else f"{len(failed)} FAILED: " + "; ".join(failed)), flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
