"""Real upgrades from 0.10 and 0.11, on a throwaway Seafile server.

``python tools/upgrade_drill.py``            0.10.23 and 0.11.3, in turn
``python tools/upgrade_drill.py 0.10``       one of them

The released programs are taken out of this repository's history and run as they are: they fill a new library with synthetic data (branches, tags, several packs, LFS files, a snapshot
vault with large files and a cleanup behind it, and for 0.11 an ``sfblob`` store).  Then this tree upgrades the library and everything is compared with what was there before: every
ref, every file, every snapshot and stored byte; the old program must be refused without changing anything, and the backup copy must still work with it.

The server is the one ``tools/drills.py`` starts (``GRS_CI_SEAFILE_SERVER``); the script makes and deletes its own libraries.  Never point it at a real server.
"""
from __future__ import annotations

import io
import os
import random
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(1, str(ROOT / "tools"))

import requests  # noqa: E402

import realserver_ci as ci  # noqa: E402

from git_remote_seafile import repolog  # noqa: E402
from git_remote_seafile.client import SeafileClient  # noqa: E402

#: the last release of each line
OLD = {"0.10": "a8222d01", "0.11": "dd80fa7"}
SECONDS = 600
MIN_LARGE = "100000"
OVERLAY = "git_remote_seafile.blob.overlay_cli"


class Program:
    """One version of the tools, run from its own source tree with its own home folder: a machine that has that version installed."""

    def __init__(self, tree: Path, work: Path, tag: str, server: str, token: str) -> None:
        self.tree, self.home = tree, work / f"home-{tag}"
        self.bin = work / f"bin-{tag}"
        self.home.mkdir(parents=True, exist_ok=True)
        self.bin.mkdir(parents=True, exist_ok=True)
        launcher = self.bin / "_launch.py"
        launcher.write_text(f"import sys\nsys.path.insert(0, {str(tree)!r})\nfrom git_remote_seafile.cli import main\nsys.exit(main())\n", encoding="utf-8")
        shim = self.bin / "git-remote-seafile"
        shim.write_text(f"#!/bin/sh\nexec '{Path(sys.executable).as_posix()}' '{launcher.as_posix()}' \"$@\"\n", encoding="utf-8", newline="\n")
        os.chmod(shim, 0o755)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("SEAFILE_", "GRS_", "GIT_")) and k.lower() not in ("http_proxy", "https_proxy", "all_proxy")}
        folders = {name: str(self.home / name) for name in ("APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME")}
        for folder in folders.values():
            os.makedirs(folder, exist_ok=True)
        env.update(folders, HOME=str(self.home), USERPROFILE=str(self.home), SEAFILE_SERVER=server, SEAFILE_TOKEN=token, PYTHONPATH=str(tree), PYTHONIOENCODING="utf-8",
                   GIT_CONFIG_GLOBAL=str(self.home / "gitconfig"), GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0", NO_PROXY="127.0.0.1,127.0.0.2,localhost",
                   PATH=str(self.bin) + os.pathsep + os.environ.get("PATH", ""))
        self.env = env
        for key, value in (("user.name", "Drill"), ("user.email", "drill@example.invalid"), ("core.autocrlf", "false"), ("init.defaultBranch", "main"), ("protocol.seafile.allow", "always")):
            subprocess.run(["git", "config", "--global", key, value], env=env, check=True)

    def run(self, argv: "list[str]", cwd: Path, check: bool = True) -> "subprocess.CompletedProcess[str]":
        done = subprocess.run(argv, cwd=cwd, env=self.env, capture_output=True, text=True, encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL, timeout=SECONDS)
        if check and done.returncode != 0:
            raise AssertionError(f"{' '.join(argv[-8:])}: exit {done.returncode}\n{done.stdout[-1500:]}\n{done.stderr[-1500:]}")
        return done

    def git(self, cwd: Path, *args: str, check: bool = True) -> "subprocess.CompletedProcess[str]":
        return self.run(["git", *args], cwd, check)

    def module(self, module: str, cwd: Path, *args: str, check: bool = True) -> "subprocess.CompletedProcess[str]":
        return self.run([sys.executable, "-c", f"import sys; from {module} import main; sys.exit(main())", *args], cwd, check)

    def helper(self, cwd: Path, *args: str, check: bool = True) -> "subprocess.CompletedProcess[str]":
        return self.module("git_remote_seafile.cli", cwd, *args, check=check)

    def snapshot(self, cwd: Path, *args: str, check: bool = True) -> "subprocess.CompletedProcess[str]":
        old_single_file = (self.tree / "git_remote_seafile" / "snapshot_tool.py").exists()
        return self.module("git_remote_seafile.snapshot_tool" if old_single_file else "git_remote_seafile.snapshot.cli", cwd, *args, check=check)


class Drill:
    def __init__(self, line: str, work: Path, server: str, token: str) -> None:
        self.line, self.work, self.server, self.token = line, work, server, token
        self.failed: "list[str]" = []
        self.passed = 0
        tree = work / "old-tree"
        archive = subprocess.run(["git", "-C", str(ROOT), "archive", "--format=tar", OLD[line]], capture_output=True, check=True).stdout
        with tarfile.open(fileobj=io.BytesIO(archive)) as tf:
            tf.extractall(tree, filter="data")
        self.old = Program(tree, work, "old", server, token)
        self.new = Program(ROOT, work, "new", server, token)
        self.library = f"updrill-{line.replace('.', '')}-{int(time.time())}"
        answer = requests.post(f"{server}/api2/repos/", headers={"Authorization": f"Token {token}"}, data={"name": self.library}, timeout=60)
        answer.raise_for_status()
        self.repo_id = answer.json()["repo_id"]
        self.client = SeafileClient(server_url=server, token=token)

    def close(self) -> None:
        requests.delete(f"{self.server}/api2/repos/{self.repo_id}/", headers={"Authorization": f"Token {self.token}"}, timeout=120)

    def url(self, path: str = "") -> str:
        return f"seafile://{self.library}{path}"

    def check(self, label: str, ok: bool, detail: str = "") -> None:
        if ok:
            self.passed += 1
            print(f"  ok   {self.line}: {label}", flush=True)
        else:
            self.failed.append(label)
            print(f"  FAIL {self.line}: {label}\n       {detail[-1500:]}", flush=True)

    def everything(self, folder: str = "") -> "dict[str, int]":
        """``{path: size}`` of every file in the library under *folder*: what "nothing changed" means."""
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

    def refs(self, program: Program, url: str) -> "dict[str, str]":
        out = program.git(self.work, "ls-remote", url).stdout
        return {name: sha for sha, name in (line.split("\t", 1) for line in out.splitlines() if "\t" in line)}

    # ---- what the old version leaves behind -----------------------------------------------

    def source(self, name: str) -> Path:
        path = self.work / name
        path.mkdir(parents=True)
        self.old.git(path, "init", "-q", ".")
        return path

    def commit(self, program: Program, repo: Path, name: str, data: bytes, message: str) -> None:
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_bytes(data)
        program.git(repo, "add", "-A")
        program.git(repo, "commit", "-q", "-m", message)

    def fill_app(self) -> None:
        """Branches (nested and not ASCII), tags, a binary file, several pushes, a cleanup, and a branch brought back after it."""
        src = self.app = self.source("app")
        rng = random.Random(1)
        url = self.app_url = self.url("/team/app")
        self.old.git(src, "remote", "add", "origin", url)
        for n in range(6):
            self.commit(self.old, src, f"src/file{n}.txt", "".join(f"line {n} {i}\n" for i in range(200)).encode(), f"c{n}")
        self.commit(self.old, src, "asset.bin", rng.randbytes(3 << 20), "binary")
        self.old.git(src, "push", "-q", "origin", "main")
        self.old.git(src, "branch", "feature/login")
        self.old.git(src, "branch", "release/1.0")
        self.old.git(src, "branch", "งาน/ทดสอบ")
        self.old.git(src, "tag", "v1-light")
        self.old.git(src, "tag", "-a", "v1", "-m", "release one")
        self.old.git(src, "push", "-q", "origin", "feature/login", "release/1.0", "งาน/ทดสอบ", "v1", "v1-light")
        for n in range(3):
            self.commit(self.old, src, f"more{n}.txt", f"more {n}\n".encode(), f"m{n}")
            self.old.git(src, "push", "-q", "origin", "main")
        self.old.git(src, "checkout", "-q", "-b", "gone")
        self.commit(self.old, src, "gone.txt", b"a branch that is deleted and comes back\n", "gone")
        self.old.git(src, "push", "-q", "origin", "gone")
        tip = self.old.git(src, "rev-parse", "gone").stdout.strip()
        self.old.git(src, "checkout", "-q", "main")
        self.old.git(src, "push", "-q", "origin", ":gone")
        cleanup = self.old.helper(src, "gc", url, "--prune", check=False)
        self.set_aside = cleanup.returncode == 0 and any("/objects/aside/" in p for p in self.everything("/team/app"))
        if self.set_aside:          # the branch comes back, as from the library's trash: its objects are only in objects/aside
            self.client.upload_file(self.repo_id, "/team/app/refs/heads", "gone", (tip + "\n").encode(), replace=False)
        if self.line == "0.10":          # an empty folder a killed push could leave; 0.11 itself cannot read past one
            self.client.mkdir_p(self.repo_id, "/team/app/refs/heads/solo (1)")

    def fill_lfs(self) -> None:
        src = self.lfs = self.source("lfs")
        url = self.lfs_url = self.url("/team/assets")
        self.old.git(src, "lfs", "install", "--local")
        self.old.git(src, "remote", "add", "origin", url)
        self.old.helper(src, "lfs-setup", url)
        self.old.git(src, "lfs", "track", "*.big")
        self.lfs_bytes = random.Random(2).randbytes(2 << 20)
        self.commit(self.old, src, "model.big", self.lfs_bytes, "a large file")
        self.old.git(src, "push", "-q", "origin", "main")

    def fill_vault(self) -> None:
        """Snapshots with large files: some change, one goes, and the old cleanup takes what nothing needs."""
        src = self.work / "tree-to-back-up"
        src.mkdir()
        rng = random.Random(3)
        url = self.vault_url = self.url("/team/vault")
        self.vault = self.work / "vault.git"
        common = ("--vault", str(self.vault), "--remote", url, "--payload-min-size", MIN_LARGE)
        (src / "note.txt").write_bytes(b"a small file\n")
        (src / "data").mkdir()
        (src / "data" / "one.bin").write_bytes(rng.randbytes(400_000))
        (src / "data" / "สอง.bin").write_bytes(rng.randbytes(300_000))
        self.states: "list[dict[str, bytes]]" = []
        for change in (None, "edit", "delete"):
            if change == "edit":
                (src / "data" / "one.bin").write_bytes(rng.randbytes(500_000))
                (src / "note.txt").write_bytes(b"a small file, changed\n")
            if change == "delete":
                (src / "data" / "สอง.bin").unlink()
                (src / "data" / "three.bin").write_bytes(rng.randbytes(200_000))
            time.sleep(1.1)
            self.old.snapshot(src, *common, "--source", str(src))
            self.states.append({p.relative_to(src).as_posix(): p.read_bytes() for p in src.rglob("*") if p.is_file()})
        self.backed_up = src
        cleaned = self.old.snapshot(src, "--vault", str(self.vault), "--remote", url, "--payload-gc", "--payload-delete", "--payload-keep", "2", "--payload-accept-loss", check=False)
        self.cleaned = cleaned.returncode == 0 and any("gc-seen.json" in p for p in self.everything("/team/vault"))
        self.check("vault: the old version's large-file cleanup ran, so there is a record to carry across", self.cleaned, f"exit {cleaned.returncode}\n{cleaned.stdout[-700:]}\n{cleaned.stderr[-700:]}")
        self.kept = self.states[1:] if self.cleaned else self.states

    def fill_store(self) -> None:
        self.store_url = f"seafile://{self.repo_id}/team/store"
        self.old.module("git_remote_seafile.blob.cli", self.work, "init", self.store_url)
        rng = random.Random(4)
        self.blobs: "dict[str, bytes]" = {}
        for name in ("model.pt", "clip.bin"):
            data = rng.randbytes(700_000)
            (self.work / name).write_bytes(data)
            done = self.old.module("git_remote_seafile.blob.cli", self.work, "put", str(self.work / name))
            ref = next(w for w in done.stdout.split() if w.startswith("sha256:"))
            self.blobs[ref] = data

    # ---- the upgrade and what must still be true ---------------------------------------------

    def upgrade(self) -> None:
        self.before_refs = {url: self.refs(self.old, url) for url in (self.app_url, self.lfs_url, self.vault_url)}
        listing = self.everything()
        dry = self.new.helper(self.work, "upgrade", self.url(), "--all", "--dry-run", check=False)
        self.check("the dry run of the whole library succeeds", dry.returncode == 0, dry.stdout + dry.stderr)
        self.check("the dry run changes nothing", self.everything() == listing, "the listing differs")
        self.check("the dry run shows the three repositories", all(f"{u}: old format" in dry.stdout for u in (self.app_url, self.lfs_url, self.vault_url)), dry.stdout)
        done = self.new.helper(self.work, "upgrade", self.url(), "--all", "--yes", check=False)
        self.check("the upgrade of the whole library succeeds", done.returncode == 0 and "3 of 3 converted." in done.stdout, done.stdout + done.stderr)
        again = self.new.helper(self.work, "upgrade", self.url(), "--all", "--yes", check=False)
        self.check("a second run finds them converted", again.returncode == 0 and again.stdout.count("already converted") == 3, again.stdout + again.stderr)

    def clone(self, program: Program, url: str, name: str) -> Path:
        target = self.work / name
        program.git(self.work, "clone", "-q", url, str(target))
        return target

    def check_repository(self, label: str, url: str, expected: "dict[str, str]") -> "Path | None":
        now = self.refs(self.new, url)
        wanted = {n: s for n, s in expected.items() if n != "HEAD"}
        self.check(f"{label}: every branch and tag is what it was", {n: s for n, s in now.items() if n != "HEAD"} == wanted, f"before {wanted}\nafter {now}")
        copy = self.work / f"mirror-{label}"
        done = self.new.git(self.work, "clone", "-q", "--mirror", url, str(copy), check=False)
        self.check(f"{label}: a mirror clone succeeds", done.returncode == 0, done.stderr)
        if done.returncode != 0:
            return None
        fsck = self.new.git(copy, "fsck", "--full", check=False)
        self.check(f"{label}: git fsck finds every object", fsck.returncode == 0, fsck.stdout + fsck.stderr)
        doctor = self.new.helper(self.work, "doctor", url, check=False)
        self.check(f"{label}: doctor passes", doctor.returncode == 0, doctor.stdout + doctor.stderr)
        return copy

    def check_app(self) -> None:
        expected = self.before_refs[self.app_url]
        if self.set_aside:
            self.check("app: the branch brought back after the old cleanup is listed", "refs/heads/gone" in expected, str(expected))
        if self.check_repository("app", self.app_url, expected) is None:
            return
        clone = self.clone(self.new, self.app_url, "app-new")
        self.check("app: the files are byte for byte", (clone / "asset.bin").read_bytes() == (self.app / "asset.bin").read_bytes(), "asset.bin differs")
        self.commit(self.new, clone, "after.txt", b"pushed by the new version\n", "after the upgrade")
        pushed = self.new.git(clone, "push", "-q", "origin", "main", check=False)
        self.check("app: the new version pushes", pushed.returncode == 0, pushed.stderr)
        listing = self.everything("/team/app")
        refused = self.old.git(self.app, "push", "origin", "main:refs/heads/from-old", check=False)
        self.check("app: the old version's push is refused", refused.returncode != 0, refused.stdout + refused.stderr)
        old_clone = self.old.git(self.work, "clone", "-q", self.app_url, str(self.work / "app-old-refused"), check=False)
        self.check("app: the old version's clone fails rather than showing less", old_clone.returncode != 0, old_clone.stdout + old_clone.stderr)
        self.check("app: the old version changed nothing", self.everything("/team/app") == listing, str(set(self.everything('/team/app').items()) ^ set(listing.items())))
        for args in ([], ["--full"]):
            done = self.new.helper(self.work, "gc", self.app_url, *args, check=False)
            self.check(f"app: gc {' '.join(args)} succeeds", done.returncode == 0, done.stdout + done.stderr)
        after = self.clone(self.new, self.app_url, "app-after-gc")
        self.check("app: a clone after gc has the new commit", (after / "after.txt").exists(), "after.txt is missing")

    def check_lfs(self) -> None:
        if self.check_repository("assets", self.lfs_url, self.before_refs[self.lfs_url]) is None:
            return
        target = self.work / "assets-new"
        self.new.git(self.work, "lfs", "install")
        self.new.env["GIT_LFS_SKIP_SMUDGE"] = "1"
        self.new.git(self.work, "clone", "-q", self.lfs_url, str(target))
        del self.new.env["GIT_LFS_SKIP_SMUDGE"]
        self.new.helper(target, "lfs-setup", self.lfs_url)
        pulled = self.new.git(target, "lfs", "pull", check=False)
        self.check("assets: the LFS file comes back byte for byte", pulled.returncode == 0 and (target / "model.big").read_bytes() == self.lfs_bytes, pulled.stderr)

    def restore(self, program: Program, remote: str, rev: "str | None", name: str) -> "tuple[dict[str, bytes], str]":
        into = self.work / name
        args = ["restore", "--remote", remote, "--into", str(into)] + (["--ref", rev] if rev else [])
        done = program.snapshot(self.work, *args, check=False)
        files = {p.relative_to(into).as_posix(): p.read_bytes() for p in into.rglob("*") if p.is_file() and ".git" not in p.parts and ".seafile-payload" not in p.parts} if into.exists() else {}
        return files, f"exit {done.returncode}\n{done.stdout[-800:]}\n{done.stderr[-800:]}"

    def check_vault(self) -> None:
        if self.check_repository("vault", self.vault_url, self.before_refs[self.vault_url]) is None:
            return
        files, said = self.restore(self.new, self.vault_url, None, "restored-newest")
        head = repolog.read_head(self.client, self.repo_id, "/team/vault")
        if self.cleaned:
            self.check("vault: the record of the old cleanup is in the log", head is not None and head.state.seen is not None, str(head and head.state.seen))
        self.check("vault: the newest snapshot restores byte for byte", files == self.states[-1], f"{sorted(files)} vs {sorted(self.states[-1])}\n{said}")
        history = self.new.git(self.work / "mirror-vault", "log", "--format=%H", "refs/heads/snapshot").stdout.split()
        if len(self.kept) > 1 and len(history) > 1:
            files, said = self.restore(self.new, self.vault_url, history[1], "restored-older")
            self.check("vault: the snapshot before it restores byte for byte", files == self.kept[-2], f"{sorted(files)} vs {sorted(self.kept[-2])}\n{said}")
        (self.backed_up / "note.txt").write_bytes(b"after the upgrade\n")
        (self.backed_up / "data" / "four.bin").write_bytes(random.Random(5).randbytes(250_000))
        taken = self.new.snapshot(self.backed_up, str(self.backed_up), "--vault", str(self.vault), "--remote", self.vault_url, check=False)
        self.check("vault: the machine that used the old version snapshots with the new one", taken.returncode == 0, taken.stdout + taken.stderr)
        files, said = self.restore(self.new, self.vault_url, None, "restored-after")
        now = {p.relative_to(self.backed_up).as_posix(): p.read_bytes() for p in self.backed_up.rglob("*") if p.is_file()}
        self.check("vault: that snapshot restores byte for byte", files == now, f"{sorted(files)} vs {sorted(now)}\n{said}")
        report = self.new.snapshot(self.work, "payload", "gc", "--vault", str(self.vault), "--remote", self.vault_url, check=False)
        self.check("vault: a cleanup report runs", report.returncode == 0, report.stdout + report.stderr)
        verify = self.new.snapshot(self.work, "payload", "verify", "--vault", str(self.vault), "--remote", self.vault_url, check=False)
        self.check("vault: every large file verifies", verify.returncode == 0, verify.stdout + verify.stderr)

    def check_copies(self) -> None:
        """The copies the upgrade made are what the old version left, and it still works with them."""
        for path, url in (("/team/app", self.app_url), ("/team/assets", self.lfs_url), ("/team/vault", self.vault_url)):
            label = path.rsplit("/", 1)[-1]
            done = self.old.git(self.work, "ls-remote", url + ".pre-0.12", check=False)
            got = {name: sha for sha, name in (line.split("\t", 1) for line in done.stdout.splitlines() if "\t" in line)}
            self.check(f"{label}: the old version reads the backup copy as it was", done.returncode == 0 and got == self.before_refs[url], done.stderr + str(got))
        clone = self.work / "app-from-copy"
        done = self.old.git(self.work, "clone", "-q", "--single-branch", "--branch", "main", self.app_url + ".pre-0.12", str(clone), check=False)          # 'gone' needs objects/aside, as before
        self.check("app: the old version clones the backup copy", done.returncode == 0, done.stderr)

    def check_store(self) -> None:
        upgraded_url = self.store_url
        self.new.env.update({k: self.old.env[k] for k in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME")})          # the same machine
        self.new.module(OVERLAY, self.work, "init", upgraded_url)
        dry = self.new.module(OVERLAY, self.work, "upgrade", "--dry-run", check=False)
        self.check("store: the dry run succeeds", dry.returncode == 0, dry.stdout + dry.stderr)
        done = self.new.module(OVERLAY, self.work, "upgrade", check=False)
        self.check("store: the upgrade succeeds", done.returncode == 0, done.stdout + done.stderr)
        if done.returncode != 0:
            return
        listed = self.new.module(OVERLAY, self.work, "ls", "--json", check=False)
        self.check("store: ls succeeds", listed.returncode == 0, listed.stdout + listed.stderr)
        for n, (ref, data) in enumerate(self.blobs.items()):
            out = self.work / f"got-{n}"
            got = self.new.module(OVERLAY, self.work, "get", ref, "-o", str(out), check=False)
            self.check(f"store: stored file {n + 1} comes back byte for byte", out.is_file() and out.read_bytes() == data, got.stdout + got.stderr)
        listing = self.everything("/team/store")
        (self.work / "late.bin").write_bytes(b"written by the old version after the upgrade\n")
        late = self.old.module("git_remote_seafile.blob.cli", self.work, "put", str(self.work / "late.bin"), check=False)
        self.check("store: the old version's put is refused", late.returncode != 0, late.stdout + late.stderr)
        self.check("store: the old version changed nothing", self.everything("/team/store") == listing, "the listing differs")
        self.old.module("git_remote_seafile.blob.cli", self.work, "init", upgraded_url + ".pre-0.12", check=False)
        first = next(iter(self.blobs))
        back = self.work / "from-copy"
        got = self.old.module("git_remote_seafile.blob.cli", self.work, "get", first, "-o", str(back), check=False)
        self.check("store: the old version reads the backup copy", back.is_file() and back.read_bytes() == self.blobs[first], got.stdout + got.stderr)

    def go(self) -> None:
        with_store = self.line == "0.11"
        for name, step in (("fill the app repository", self.fill_app), ("fill the LFS repository", self.fill_lfs), ("fill the snapshot vault", self.fill_vault),
                           *((("fill the sfblob store", self.fill_store),) if with_store else ())):
            print(f"{self.line}: {name} with {OLD[self.line]}", flush=True)
            step()
        print(f"{self.line}: made: set-aside objects {self.set_aside}, old large-file cleanup {self.cleaned}", flush=True)
        self.upgrade()
        for step in (self.check_app, self.check_lfs, self.check_vault, self.check_copies, *((self.check_store,) if with_store else ())):
            try:
                step()
            except Exception as exc:          # noqa: BLE001 - one part that breaks must not hide the others
                self.check(f"{step.__name__} ran to the end", False, f"{type(exc).__name__}: {exc}")


def main(argv: "list[str] | None" = None) -> int:
    lines = (argv if argv is not None else sys.argv[1:]) or list(OLD)
    server = ci._server()
    if not server.startswith(("http://127.", "http://localhost")):
        print("upgrade_drill: this makes and deletes libraries, and runs only against a container on this machine", file=sys.stderr)
        return 2
    ci.wait_for_admin(time.monotonic() + 60)
    token = ci.auth_token(requests.Session())
    failed: "list[str]" = []
    for line in lines:
        work = Path(tempfile.mkdtemp(prefix=f"grs-updrill-{line}-"))
        drill = Drill(line, work, server, token)
        try:
            drill.go()
        except Exception as exc:          # noqa: BLE001 - said, counted, and the other line still runs
            drill.check("the drill ran to the end", False, f"{type(exc).__name__}: {exc}")
        finally:
            drill.close()
        failed += [f"{line}: {label}" for label in drill.failed]
        print(f"{line}: {drill.passed} passed, {len(drill.failed)} failed", flush=True)
        if not drill.failed:
            shutil.rmtree(work, ignore_errors=True)
        else:
            print(f"{line}: its files are kept in {work}", flush=True)
    print("upgrade_drill: " + ("ALL OK" if not failed else "FAILED: " + "; ".join(failed)), flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
