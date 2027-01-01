"""Our recovery advice, followed on a throwaway Seafile server.

``python tools/recovery_drill.py``               every case
``python tools/recovery_drill.py git store-``    the cases whose names start so
``python tools/recovery_drill.py --list``        their names

Each case makes a repository, a snapshot vault or a file store, then deletes or damages one kind of stored file, as somebody may in the web interface.  It runs the commands a person
would run next and holds them to three things:

  1. somebody is told: a command fails or warns, names the file or folder, and says where to get it back (the library's trash or history);
  2. the advice works: the file is restored **with the requests the web interface sends**, the same commands are run again, and they succeed;
  3. nothing was lost: every branch, snapshot and stored file is byte for byte what it was.

A case where the tools get the file back by themselves passes the first point: there is nothing to tell.  With ``repaired`` in its name, ``repair`` is run on a machine that has none of the
data *before* the file is restored, as someone in a hurry would.  The server is the one ``tools/drills.py`` starts; the script makes and deletes its own libraries.
"""
from __future__ import annotations

import json
import os
import random
import re
import shutil
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(1, str(ROOT / "tools"))

import requests  # noqa: E402

import realserver_ci as ci  # noqa: E402
from upgrade_drill import MIN_LARGE, OVERLAY, Program  # noqa: E402

from git_remote_seafile.client import SeafileClient  # noqa: E402

WORKERS = 6
_print = threading.Lock()


@dataclass(frozen=True)
class Case:
    name: str
    kind: str          # git, vault or store
    path: str          # a pattern for the stored path below the repository's folder; the newest name that matches is taken, or the folder itself
    harm: str          # "delete" or "damage"
    which: int = -1          # of the files that match, sorted by name
    repaired: bool = False          # repair runs before the file is restored
    written: bool = False          # somebody pushes, snapshots or puts before the file is restored
    lacking: bool = False          # ... on a machine that does not have the large files any more
    harmless: bool = False          # everything works without it, so nobody needs to be told


def _cases() -> "list[Case]":
    found = []
    for name, path, harms in (
            ("log-newest", r"log/\d+/\d+", "delete damage"), ("log-folder", r"log", "delete"), ("log-shard", r"log/0", "delete"),
            ("pack", r"objects/pack2/[^/]+\.pack", "delete damage"), ("idx", r"objects/pack2/[^/]+\.idx", "delete damage"), ("pack-folder", r"objects/pack2", "delete"),
            ("objects-folder", r"objects", "delete"), ("everything", r"", "delete")):
        found += [Case(f"git-{name}-{harm}", "git", path, harm, which=0 if name in ("pack", "idx") else -1, harmless=name == "idx") for harm in harms.split()]
    found += [Case(f"git-log-older-{harm}", "git", r"log/\d+/\d+", harm, which=-2) for harm in ("delete", "damage")]
    found += [Case(f"git-pack-{harm}-repaired", "git", r"objects/pack2/[^/]+\.pack", harm, which=0, repaired=True) for harm in ("delete", "damage")]
    for name, path, harms in (
            ("large", r"payload2/[^/]+/[^/]+", "delete damage"), ("large-shard", r"payload2/[^/]+", "delete"), ("large-folder", r"payload2", "delete"),
            ("list", r"lists2/[^/]+", "delete damage"), ("list-folder", r"lists2", "delete"), ("log-newest", r"log/\d+/\d+", "delete")):
        found += [Case(f"vault-{name}-{harm}", "vault", path, harm) for harm in harms.split()]
    found += [Case(f"vault-{name}-{harm}-repaired", "vault", path, harm, repaired=True)
              for name, path, harm in (("large", r"payload2/[^/]+/[^/]+", "delete"), ("list", r"lists2/[^/]+", "delete"), ("list", r"lists2/[^/]+", "damage"))]
    for name, path, harms in (
            ("marker", r"\.seafile-store", "delete damage"), ("object", r"blobs/[^/]+/[^/]+", "delete damage"), ("objects-shard", r"blobs/[^/]+", "delete"), ("objects-folder", r"blobs", "delete"),
            ("layer-newest", r"layers/(?:[^/]+/)*[^/]+", "delete damage"), ("layers-folder", r"layers", "delete"), ("record-delete", r"deletes/(?:[^/]+/)*[^/]+", "delete damage"),
            ("setting", r"settings/(?:[^/]+/)*[^/]+", "delete damage"), ("everything", r"", "delete")):
        found += [Case(f"store-{name}-{harm}", "store", path, harm, harmless=harm == "delete" and name in ("record-delete", "setting")) for harm in harms.split()]          # a delete record that is gone only shows the file again, a setting that is gone is the default again
    found += [Case(f"store-layer-older-{harm}", "store", r"layers/(?:[^/]+/)*[^/]+", harm, which=0) for harm in ("delete", "damage")]
    found.append(Case("vault-large-folder-delete-lacking", "vault", r"payload2", "delete", written=True, lacking=True))
    found += [Case(f"{kind}-{name}-delete-written", kind, path, "delete", written=True) for kind, name, path in (
        ("git", "pack-folder", r"objects/pack2"), ("git", "objects-folder", r"objects"), ("vault", "large-folder", r"payload2"), ("vault", "list-folder", r"lists2"), ("vault", "objects-folder", r"objects"),
        ("store", "objects-folder", r"blobs"), ("store", "layers-folder", r"layers"))]
    return found


CASES = _cases()


class Web:
    """What a person can do in the library's web interface, done with the requests its pages send."""

    def __init__(self, server: str, token: str, repo_id: str, said: "list[str]") -> None:
        self.server, self.repo_id, self.said = server, repo_id, said
        self.session = requests.Session()
        self.session.trust_env = False
        self.session.headers["Authorization"] = f"Token {token}"
        self.client = SeafileClient(server_url=server, token=token)

    def ask(self, method: str, path: str, **more: object) -> dict:
        answer = self.session.request(method, f"{self.server}{path}", timeout=120, **more)          # type: ignore[arg-type]
        if answer.status_code != 200:
            raise AssertionError(f"{method} {path.split('?')[0]}: HTTP {answer.status_code} {answer.text[:300]}")
        return answer.json() if answer.text.startswith(("{", "[")) else {}

    def files(self, folder: str) -> "dict[str, int]":
        found: "dict[str, int]" = {}
        queue = [folder]
        while queue:
            at = queue.pop()
            for entry in self.client.list_dir(self.repo_id, at or "/", fresh=True):
                path = f"{at}/{entry['name']}"
                if entry.get("type") == "dir":
                    queue.append(path)
                else:
                    found[path] = int(entry.get("size", 0))
        return found

    def delete(self, path: str, folder: bool) -> None:
        self.ask("DELETE", f"/api/v2.1/repos/{self.repo_id}/{'dir' if folder else 'file'}/?p={quote(path)}")

    def damage(self, path: str, size: int) -> None:
        """An upload over it that stopped half way, which is how a file gets damaged by hand."""
        data = self.client.get_file_bytes(self.repo_id, path) or b""
        assert len(data) == size, f"{path} is listed with {size} bytes and has {len(data)}"
        parent, _, name = path.rpartition("/")
        self.client.upload_file(self.repo_id, parent, name, data[: size // 2], replace=True)

    def undelete(self, path: str) -> None:
        """The trash page: find it (what was deleted as part of a folder is not listed by itself) and press Restore."""
        parent, _, name = path.rpartition("/")
        scan = ""
        for _page in range(50):
            page = self.ask("GET", f"/api/v2.1/repos/{self.repo_id}/trash/?path=/&per_page=100{scan}")
            for item in page.get("data", []):
                if item.get("obj_name") == name and str(item.get("parent_dir", "")).rstrip("/") == parent:
                    self.ask("PUT", f"/api2/repos/{self.repo_id}/{'dir' if item.get('is_dir') else 'file'}/revert/?p={quote(path)}", data={"p": path, "commit_id": item["commit_id"]})
                    return
            if not page.get("more") or not page.get("scan_stat"):
                break
            scan = f"&scan_stat={quote(str(page['scan_stat']))}"
        raise AssertionError(f"the trash does not list {path}")

    def earlier(self, path: str) -> None:
        """The file's history page: Restore on the version before the newest."""
        versions = self.ask("GET", f"/api2/repos/{self.repo_id}/file/history/?p={quote(path)}").get("commits") or []          # the newer route lags by seconds and never lists a .pack or .idx
        self.said.append(f"  the history of {path.rpartition('/')[2]}: " + ", ".join(f"{v.get('rev_file_size')} bytes" for v in versions))
        if len(versions) < 2:
            raise AssertionError(f"the history of {path} lists {len(versions)} version(s)")
        self.ask("POST", f"/api/v2.1/repos/{self.repo_id}/file/?p={quote(path)}", data={"operation": "revert", "commit_id": versions[1]["id"]})

    def newest(self) -> str:
        return str(self.ask("GET", f"/api/v2.1/repos/{self.repo_id}/history/?page=1&per_page=1")["data"][0]["commit_id"])

    def from_the_librarys_history(self, path: str, commit: str) -> None:
        """The library's history, a snapshot of before: Restore on what is missing now, inside a folder that is there again."""
        now = {str(e["name"]) for e in self.client.list_dir(self.repo_id, path, fresh=True)}
        for entry in self.ask("GET", f"/api/v2.1/repos/{self.repo_id}/commits/{commit}/dir/?path={quote(path)}").get("dirent_list", []):
            inner, folder = f"{path}/{entry['name']}", entry["type"] == "dir"
            if entry["name"] not in now:
                self.ask("PUT", f"/api2/repos/{self.repo_id}/{'dir' if folder else 'file'}/revert/?p={quote(inner)}", data={"p": inner, "commit_id": commit})
            elif folder:
                self.from_the_librarys_history(inner, commit)


def _tree(folder: Path) -> "dict[str, bytes]":
    return {p.relative_to(folder).as_posix(): p.read_bytes() for p in folder.rglob("*") if p.is_file() and not {".git", ".seafile-payload", ".sfblob"} & set(p.relative_to(folder).parts)} if folder.exists() else {}


def _named(name: str, text: str) -> bool:
    """A log entry by its number, a layer or an object by the start of its id, anything else as it is called."""
    if name.isdigit():
        return re.search(rf"\b0*{int(name)}\b", text) is not None
    return name in text or (len(name) >= 64 and name[-64:][:12] in text)


class Run:
    """One case in a library of its own, with machines of its own."""

    def __init__(self, case: Case, work: Path, server: str, token: str) -> None:
        self.case, self.work, self.server, self.token = case, work, server, token
        self.said: "list[str]" = []          # the case's log
        self.failed: "list[str]" = []
        self.here = Program(ROOT, work, "here", server, token)          # the machine that has the data
        self.other = Program(ROOT, work, "other", server, token)          # one that has none of it
        self.library = f"recdrill-{case.name}-{int(time.time())}"
        answer = requests.post(f"{server}/api2/repos/", headers={"Authorization": f"Token {token}"}, data={"name": self.library}, timeout=120)
        answer.raise_for_status()
        self.web = Web(server, token, answer.json()["repo_id"], self.said)
        self.base = "/team/work"
        self.url = f"seafile://{self.library}{self.base}"
        self.tries = 0

    def close(self) -> None:
        requests.delete(f"{self.server}/api2/repos/{self.web.repo_id}/", headers={"Authorization": f"Token {self.token}"}, timeout=120)

    def check(self, label: str, ok: bool, detail: str = "") -> None:
        self.said.append(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"\n       {detail[-3000:]}" if not ok and detail else ""))
        if not ok:
            self.failed.append(label)

    # ---- what is stored, and the commands a person runs

    def make(self) -> None:
        rng = random.Random(7)
        self.src = self.work / "src"
        self.src.mkdir()
        p, src = self.here, self.src
        if self.case.kind == "git":
            p.git(src, "init", "-q", ".")
            p.git(src, "remote", "add", "origin", self.url)
            for n in range(3):
                (src / f"f{n}.txt").write_bytes(rng.randbytes(20_000))
                p.git(src, "add", "-A")
                p.git(src, "commit", "-q", "-m", f"c{n}")
                p.git(src, "push", "-q", "origin", "HEAD:refs/heads/main")
            p.git(src, "tag", "v1")
            p.git(src, "push", "-q", "origin", "v1")
            self.seen = self.work / "clone-before"
            self.other.git(self.work, "clone", "-q", self.url, str(self.seen))
            self.tips = p.git(src, "ls-remote", self.url).stdout
            self.want = [_tree(src)]
        elif self.case.kind == "vault":
            self.vault = self.work / "vault.git"
            p.git(self.work, "init", "-q", str(self.vault))
            p.git(self.vault, "symbolic-ref", "HEAD", "refs/heads/snapshot")
            p.git(self.vault, "config", "snapshot.payload", MIN_LARGE)
            self.want = []
            for n in range(2):
                (src / "note.txt").write_bytes(f"small {n}\n".encode())
                (src / f"large{n}.bin").write_bytes(rng.randbytes(300_000))
                time.sleep(1.1)
                p.snapshot(src, "--vault", str(self.vault), "--remote", self.url, str(src))
                self.want.append(_tree(src))
        else:
            self.sf("init", self.url)
            self.sf("root", "work", str(src))
            self.sf("config", "wait", "30d")
            for n in range(3):
                (src / f"m{n}.bin").write_bytes(rng.randbytes(50_000))
                self.sf("put", f"m{n}.bin")
            (src / "gone.bin").write_bytes(b"deleted on purpose")
            self.sf("put", "gone.bin")
            self.sf("delete", "gone.bin", "--yes")
            self.sf("put", "m2.bin")
            (src / "gone.bin").unlink()
            self.want = [_tree(src)]

    def sf(self, *args: str, check: bool = True):  # noqa: ANN201
        return self.here.module(OVERLAY, self.src, *args, check=check)

    def commands(self) -> "list[tuple[str, int, str]]":
        """``(command, exit, what it said)`` for the commands somebody would run, each into new folders."""
        self.tries += 1
        out = []

        def took(label: str, done) -> None:  # noqa: ANN001
            out.append((label, done.returncode, (done.stdout + done.stderr).strip()))

        n = self.tries
        if self.case.kind == "git":
            took("git clone", self.other.git(self.work, "clone", "-q", self.url, str(self.work / f"clone{n}"), check=False))
            took("git fetch", self.other.git(self.seen, "fetch", "-q", "--tags", "origin", check=False))
            took("doctor", self.other.helper(self.work, "doctor", self.url, check=False))
        elif self.case.kind == "vault":
            took("restore", self.other.snapshot(self.work, "restore", "--remote", self.url, "--into", str(self.work / f"back{n}"), check=False))
            took("payload verify", self.here.snapshot(self.work, "payload", "verify", "--vault", str(self.vault), "--remote", self.url, check=False))
            took("doctor", self.other.helper(self.work, "doctor", self.url, check=False))
        else:
            took("status", self.sf("status", "--verify", "--deep", check=False))
            (self.work / f"got{n}").mkdir()
            took("get", self.sf("get", *(f"m{i}.bin" for i in range(3)), "-o", str(self.work / f"got{n}"), check=False))
            took("ls", self.sf("ls", check=False))
        for label, code, text in out:
            self.said.append(f"  $ {label}: exit {code}\n" + "\n".join("      " + line for line in text.splitlines()[:14]))
        return out

    # ---- the case

    def target(self) -> "tuple[str, bool]":
        """The stored path to harm, and whether it is a folder."""
        files = self.web.files(self.base)
        if not self.case.path:
            return self.base, True
        below = {f[len(self.base) + 1:] for f in files}
        hits = sorted(f for f in below if re.fullmatch(self.case.path, f))
        if hits:
            return f"{self.base}/{hits[self.case.which]}", False
        folders = {"/".join(f.split("/")[:n]) for f in below for n in range(1, f.count("/") + 1)}
        hits = sorted(f for f in folders if re.fullmatch(self.case.path, f))
        if not hits:
            raise AssertionError(f"nothing stored matches {self.case.path}: {sorted(below)[:20]}")
        return f"{self.base}/{hits[self.case.which]}", True

    def go(self) -> None:
        self.make()
        good = self.commands()
        self.check("everything works before the harm", all(code == 0 for _l, code, _t in good), str(good))
        path, folder = self.target()
        before = self.web.files(self.base)
        commit = self.web.newest()
        self.said.append(f"  -- {self.case.harm} {path}")
        if self.case.harm == "delete":
            self.web.delete(path, folder)
        else:
            self.web.damage(path, before[path])
        hurt = self.commands()
        told = [text for _label, code, text in hurt if code != 0 or re.search(r"(?i)warning|problem", text)]
        healed = not any(code for _l, code, _t in hurt) and self.web.files(self.base).items() >= before.items()
        if self.case.harmless:
            self.check("everything works without it", not any(code for _l, code, _t in hurt), str(hurt))
        elif not healed:
            name = path.rpartition("/")[2]
            inside = [f.rpartition("/")[2] for f in before if folder and f.startswith(path + "/")]
            self.check("a command says that something is wrong", bool(told), "no command failed or warned")
            self.check("it names what is wrong", any(_named(n, t) for t in told for n in (name, *inside)), "\n".join(told))
            self.check("it says where to get it back", any(re.search(r"(?i)trash|history", t) for t in told), "\n".join(told))
            if self.case.harm == "damage":
                self.check("it says history, for the trash does not hold a damaged file's earlier version", any("history" in t for t in told), "\n".join(told))
        if self.case.repaired:
            empty = self.work / "empty"
            empty.mkdir()
            self.other.git(empty, "init", "-q", ".")
            fixed = self.other.helper(empty, "repair", self.url, check=False)
            self.said.append(f"  $ repair without the data: exit {fixed.returncode}\n" + "\n".join("      " + x for x in (fixed.stdout + fixed.stderr).splitlines()[:14]))
        if self.case.written:
            self.write_again()
        if healed:
            self.said.append("  the tools got it back by themselves")
        else:
            try:
                (self.web.undelete if self.case.harm == "delete" else self.web.earlier)(path)
            except AssertionError as exc:
                self.check("the trash lists it still", self.wrote, str(exc))          # a write that put back all the folder held may make it again; one that was refused may not
                self.said.append(f"  {exc}: from the library's history then")
                self.web.from_the_librarys_history(path, commit)
            back = {f: s for f, s in self.web.files(self.base).items() if f in before}
            self.check("the web interface puts it back where it was", back == before, str({f: (before[f], back.get(f)) for f in before if before[f] != back.get(f)}))
        after = self.commands()
        if self.case.repaired and any(code for _l, code, _t in after):          # the file is back, and the log still says it is out of use: what the messages say next
            fixed = self.other.helper(self.work / "empty", "repair", self.url, check=False)
            self.said.append(f"  $ repair again: exit {fixed.returncode}\n" + "\n".join("      " + x for x in (fixed.stdout + fixed.stderr).splitlines()[:14]))
            after = self.commands()
        for label, code, text in after:
            self.check(f"after the restore, {label} succeeds", code == 0, text)
        self.whole()

    def write_again(self) -> None:
        """Somebody who has not heard of the harm works on."""
        if self.case.lacking:
            for path in self.src.glob("large*.bin"):
                path.unlink()
        (self.src / "meanwhile.bin").write_bytes(random.Random(8).randbytes(200_000))
        if self.case.kind == "git":
            self.here.git(self.src, "add", "-A")
            self.here.git(self.src, "commit", "-q", "-m", "meanwhile")
            done = self.here.git(self.src, "push", "origin", "HEAD:refs/heads/main", check=False)
            if done.returncode == 0:
                self.tips = self.here.git(self.src, "ls-remote", self.url).stdout
                self.want = [_tree(self.src)]
        elif self.case.kind == "vault":
            done = self.here.snapshot(self.src, "--vault", str(self.vault), "--remote", self.url, str(self.src), check=False)
            if done.returncode == 0:
                self.want.append(_tree(self.src))
                back = self.other.snapshot(self.work, "restore", "--remote", self.url, "--into", str(self.work / "meanwhile"), check=False)
                self.check("a snapshot that succeeds can be restored", back.returncode == 0 and _tree(self.work / "meanwhile") == self.want[-1], back.stdout + back.stderr)
        else:
            done = self.sf("put", "meanwhile.bin", check=False)
        self.wrote = done.returncode == 0
        if self.case.lacking:
            self.check("it is refused and says why", not self.wrote and "was deleted, with" in done.stdout + done.stderr, done.stderr[-300:])
        self.said.append(f"  $ a write meanwhile: exit {done.returncode}\n" + "\n".join("      " + x for x in (done.stdout + done.stderr).splitlines()[-30:]))

    def whole(self) -> None:
        n = self.tries
        if self.case.kind == "git":
            self.check("every branch and tag is what it was", self.other.git(self.work, "ls-remote", self.url, check=False).stdout == self.tips)
            self.check("the clone's files are what they were", _tree(self.work / f"clone{n}") == self.want[0])
            fsck = self.other.git(self.work, "-C", f"clone{n}", "fsck", "--full", check=False)
            self.check("git fsck finds every object", fsck.returncode == 0, fsck.stderr)
            (self.src / "later.txt").write_bytes(b"later\n")
            self.here.git(self.src, "add", "-A")
            self.here.git(self.src, "commit", "-q", "-m", "later")
            push = self.here.git(self.src, "push", "origin", "HEAD:refs/heads/main", check=False)
            self.check("a push goes through afterwards", push.returncode == 0, push.stderr)
        elif self.case.kind == "vault":
            self.check("the newest snapshot is what it was", _tree(self.work / f"back{n}") == self.want[-1])
            (self.src / "large9.bin").write_bytes(random.Random(9).randbytes(300_000))
            again = self.here.snapshot(self.src, "--vault", str(self.vault), "--remote", self.url, str(self.src), check=False)
            self.check("a snapshot goes through afterwards", again.returncode == 0, again.stdout + again.stderr)
        else:
            self.check("the stored files are what they were", _tree(self.work / f"got{n}") == self.want[0], str(sorted(_tree(self.work / f"got{n}"))))
            listed = json.loads(self.sf("ls", "--json").stdout)
            self.check("what was deleted on purpose stays deleted", "gone.bin" not in str(listed["entries"]), str(listed["entries"]))
            (self.src / "later.bin").write_bytes(b"later")
            put = self.sf("put", "later.bin", check=False)
            self.check("a put goes through afterwards", put.returncode == 0, put.stdout + put.stderr)


def run_case(case: Case, server: str, token: str) -> "tuple[Case, list[str]]":
    work = Path(tempfile.mkdtemp(prefix=f"grs-recdrill-{case.name}-"))
    started = time.monotonic()
    run = Run(case, work, server, token)
    try:
        run.go()
    except Exception as exc:          # noqa: BLE001 - said and counted; the other cases still run
        run.check("the case ran to its end", False, f"{type(exc).__name__}: {exc}")
    finally:
        run.close()
    with _print:
        print(f"== {case.name}: {'ok' if not run.failed else 'FAILED'} {time.monotonic() - started:.0f}s", flush=True)
        print("\n".join(run.said), flush=True)
    if not run.failed:
        shutil.rmtree(work, ignore_errors=True)
    return case, run.failed


def main(argv: "list[str] | None" = None) -> int:
    words = argv if argv is not None else sys.argv[1:]
    if "--list" in words:
        print("\n".join(c.name for c in CASES))
        return 0
    chosen = [c for c in CASES if not words or c.name.startswith(tuple(words))]
    server = ci._server()
    if not server.startswith(("http://127.", "http://localhost")):
        print("recovery_drill: this makes and deletes libraries, and runs only against a container on this machine", file=sys.stderr)
        return 2
    os.environ.setdefault("NO_PROXY", "127.0.0.1,127.0.0.2,localhost")
    ci.wait_for_admin(time.monotonic() + 60)
    token = ci.auth_token(requests.Session())
    with ThreadPoolExecutor(WORKERS) as pool:
        done = list(pool.map(lambda c: run_case(c, server, token), chosen))
    bad = [f"{case.name}: {'; '.join(failed)}" for case, failed in done if failed]
    print(f"recovery_drill: {len(done)} cases, " + ("ALL OK" if not bad else f"{len(bad)} FAILED\n  " + "\n  ".join(bad)), flush=True)
    return 1 if bad or not done else 0


if __name__ == "__main__":
    sys.exit(main())
