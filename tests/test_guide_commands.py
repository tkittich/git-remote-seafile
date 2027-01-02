"""The commands the user guides tell a person to run, run against the stub server (PLAN "Added for 0.12", item 10).

The commands are read from the guides themselves, so a changed guide is run again as it now reads.  Every fenced shell block of a guide is one sequence: it runs in order in one ``bash``, with its
own home folder, git config and stub server state, after the preparation ``SETUPS`` names for it (by default: a project at ``~/code/myproject`` already pushed to ``origin``).  Every command must
exit 0.  What cannot run is in ``CANNOT_RUN`` with the reason, what ends with another status on purpose is in ``EXPECTED_EXIT``, and a command the guide has wrong is in ``GUIDE_BUGS``; each list
is keyed by the command as the guide writes it, and an entry no guide holds any more fails.

Placeholders are replaced before a command runs (``PLACEHOLDERS``): the example server, token, libraries and paths.  Nothing else of a command is changed, except what ``ADDED`` lists.
``SFBLOB_GUIDE.md``'s daily commands are run by ``test_sfblob_guide``; its ``sfblob upgrade`` block, which that test skips, is run here.  Commands quoted in running text are not run.
"""

from __future__ import annotations

import os
import pathlib
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import format1  # noqa: E402
from _helpers import find_bash, repository_documents  # noqa: E402
from e2e_harness import SeafileStub, make_helper_env  # noqa: E402

from git_remote_seafile import cli  # noqa: E402
from git_remote_seafile.blob import cache as blob_cache  # noqa: E402
from git_remote_seafile.blob import pins, refs  # noqa: E402
from git_remote_seafile.blob import store as blob_store  # noqa: E402
from git_remote_seafile.client import SeafileClient  # noqa: E402

BASH = find_bash()
GUIDES = ("README.md", "USER_GUIDE.md", "SNAPSHOT_GUIDE.md", "UPGRADING.md", "RUNBOOK.md", "AUTOMATION.md", "SECURITY.md", "SFBLOB_GUIDE.md")
#: documents with shell blocks that are not guides to the product's users
NOT_GUIDES = {
    "AGENTS.md": "for coding agents: the gates",
    "CONTRIBUTING.md": "for developers: the gates, real servers, releases",
    "ALTERNATIVES.md": "a comparison with other tools: shows their commands",
    "DESIGN.md": "specification",
    "SNAPSHOT.md": "specification",
}
SHELL_TAGS = {"", "bash", "sh", "shell", "console", "powershell", "cron", "ini"}
#: in an untagged block only a line that starts with one of these is a command (the rest is a diagram or output)
PROGRAMS = {"git", "git-remote-seafile", "git-seafile-snapshot", "sfblob", "sfsnap", "pip", "pipx", "uv", "python"}


def blocks(text: str) -> "list[tuple[str, list[str]]]":
    """``(tag, commands)`` of every fenced block that holds commands."""
    found: "list[tuple[str, list[str]]]" = []
    tag: "str | None" = None
    lines: "list[str]" = []
    for line in text.splitlines():
        stripped = line.strip()
        if tag is None:
            if stripped.startswith("```"):
                tag, lines = stripped[3:].strip().lower(), []
            continue
        if not stripped.startswith("```"):
            lines.append(stripped)
            continue
        if tag in SHELL_TAGS:
            commands = _commands(tag, lines)
            if commands:
                found.append((tag, commands))
        tag = None
    return found


def _commands(tag: str, lines: "list[str]") -> "list[str]":
    joined: "list[str]" = []
    held = ""
    for line in lines:
        if line.endswith("\\"):
            held += line[:-1].rstrip() + " "
            continue
        joined.append(held + (line.lstrip() if held else line))
        held = ""
    commands = []
    for line in joined:
        if not line or line.startswith("#"):
            continue
        if tag == "ini":
            if not line.startswith("ExecStart="):
                continue
            line = line.partition("=")[2]
        elif tag == "cron":
            line = line.split(None, 5)[5]          # the five schedule fields
        line = re.sub(r"\s+#(?!\S).*$|\s{2,}#.*$", "", line).strip()
        if tag == "" and line.split()[0] not in PROGRAMS:
            continue
        commands.append(line)
    return commands


def guide_blocks(guide: str) -> "list[list[str]]":
    found = [commands for _tag, commands in blocks((ROOT / guide).read_text(encoding="utf-8"))]
    if guide == "SFBLOB_GUIDE.md":          # the rest is test_sfblob_guide's, which skips these
        found = [c for c in found if any(line.startswith("sfblob upgrade") for line in c)]
    return found


_INSTALL = "installs from the network and changes this machine's installed programs"
_WINDOWS = "PowerShell: moves a folder of the person's, or registers a scheduled task on this machine"
_SYSTEMD = "needs a systemd user session and enables a timer on this machine"
CANNOT_RUN: "dict[tuple[str, str], str]" = {
    ("SECURITY.md", "sha256sum --check SHA256SUMS"): "checks the files of a downloaded release, which the test has not; macOS spells it another way",
    ("SECURITY.md", "gh attestation verify git_remote_seafile-<version>-py3-none-any.whl --repo tkittich/git-remote-seafile"): "asks GitHub about a downloaded release",
    ("README.md", "uv tool install git+https://github.com/tkittich/git-remote-seafile.git"): _INSTALL,
    ("USER_GUIDE.md", "uv tool install git+https://github.com/tkittich/git-remote-seafile.git"): _INSTALL,
    ("USER_GUIDE.md", "pipx install git+https://github.com/tkittich/git-remote-seafile.git"): _INSTALL,
    ("USER_GUIDE.md", "git clone https://github.com/tkittich/git-remote-seafile.git"): _INSTALL,
    ("USER_GUIDE.md", "cd git-remote-seafile"): "the checkout the clone above would have made",
    ("USER_GUIDE.md", "pip install -e ."): _INSTALL,
    ("USER_GUIDE.md", "uv tool install --force git+https://github.com/tkittich/git-remote-seafile.git"): _INSTALL,
    ("USER_GUIDE.md", "cd /path/to/your/checkout"): "the person's own checkout",
    ("USER_GUIDE.md", "git pull"): "updates the person's own checkout of this program",
    ("USER_GUIDE.md", "git-remote-seafile login https://seafile.example.com --user you@example.com"): "asks for a password on a terminal",
    ("USER_GUIDE.md", r'Move-Item "C:\path\to\synced-folder\myproject" "C:\code\myproject"'): _WINDOWS,
    ("UPGRADING.md", "uv tool install --force git+https://github.com/tkittich/git-remote-seafile.git@v0.13.0"): _INSTALL,
    ("UPGRADING.md", "pipx install --force git+https://github.com/tkittich/git-remote-seafile.git@v0.13.0"): _INSTALL,
    ("UPGRADING.md", "uv tool install --force git+https://github.com/tkittich/git-remote-seafile.git@v0.10.25"): _INSTALL,
    ("UPGRADING.md", "pipx install --force git+https://github.com/tkittich/git-remote-seafile.git@v0.10.25"): _INSTALL,
    ("UPGRADING.md", "cd /path/to/your/checkout && git pull && pip install -e ."): _INSTALL,
    ("SNAPSHOT_GUIDE.md", "git --git-dir=<vault>/.git --work-tree=<source> …"): "not a whole command: it shows the shape of the ones the tool runs",
    ("SNAPSHOT_GUIDE.md", "systemctl --user daemon-reload"): _SYSTEMD,
    ("SNAPSHOT_GUIDE.md", "systemctl --user enable --now snapshot-myproject.timer"): _SYSTEMD,
    ("SNAPSHOT_GUIDE.md", "systemctl --user status snapshot-myproject.service"): _SYSTEMD,
    ("SNAPSHOT_GUIDE.md", "journalctl --user -u snapshot-myproject.service"): _SYSTEMD,
    ("SNAPSHOT_GUIDE.md", '$run     = \'/c "cd /d "C:\\code\\myproject" && "%USERPROFILE%\\.local\\bin\\git-seafile-snapshot.exe" --exit-warnings >> "%USERPROFILE%\\snapshot-myproject.log" 2>&1"\''): _WINDOWS,
    ("SNAPSHOT_GUIDE.md", 'env -i HOME="$HOME" PATH=/usr/bin:/bin /bin/sh -c \'cd "$HOME/code/myproject" && "$HOME/.local/bin/git-seafile-snapshot" --exit-warnings\''):
        "needs the tool installed under this home; test_snapshot_schedule runs the cron recipe with an empty environment",
    ("SNAPSHOT_GUIDE.md", "$action  = New-ScheduledTaskAction -Execute cmd.exe -Argument $run"): _WINDOWS,
    ("SNAPSHOT_GUIDE.md", "$trigger = New-ScheduledTaskTrigger -Daily -At 2:30am"): _WINDOWS,
    ("SNAPSHOT_GUIDE.md", "$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -RunOnlyIfNetworkAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero)"): _WINDOWS,
    ("SNAPSHOT_GUIDE.md", "Register-ScheduledTask -TaskName 'Seafile snapshot myproject' -Action $action -Trigger $trigger -Settings $settings"): _WINDOWS,
}
#: (guide, command) -> (the status it ends with, why that is right)
EXPECTED_EXIT = {
    ("RUNBOOK.md", "git config --global --get seafile.gittimeout"): (1, "the guide says it: exits 1 when unset"),
}
#: commands a guide has wrong: they must go on failing until the guide is fixed, and then leave this list
GUIDE_BUGS: "dict[tuple[str, str], str]" = {}
ADDED = {("README.md", "sfblob delete photos/2019"): "--yes",
         ("UPGRADING.md", "git-remote-seafile upgrade seafile://<library> --all"): "--yes",
         ("UPGRADING.md", "git-remote-seafile upgrade seafile://<library>/<path>"): "--yes"}
#: (guide, first command of the block) -> what must be there before the block runs (default: "published")
SETUPS = {
    ("README.md", "uv tool install git+https://github.com/tkittich/git-remote-seafile.git"): "new",
    ("README.md", "sfblob init seafile://data/blobs"): "files",
    ("SECURITY.md", "chmod 600 ~/.git-seafile.json"): "login-file",
    ("USER_GUIDE.md", "git remote add github git@github.com:username/myproject.git"): "github",
    ("USER_GUIDE.md", "git remote set-url --add --push origin git@github.com:username/myproject.git"): "github",
    ("USER_GUIDE.md", "mv ~/Seafile/code/myproject ~/code/myproject"): "synced",
    ("USER_GUIDE.md", "git remote add origin seafile://Documents/seafile-git/myproject"): "new",
    ("USER_GUIDE.md", "export SEAFILE_SERVER=\"https://corp.example.com/seafile\""): "new",
    ("USER_GUIDE.md", "git remote add origin seafile://seafile-api.corp.example.com/code/myproject"): "new",
    ("USER_GUIDE.md", "cd C:/code/myproject"): "new",
    ("USER_GUIDE.md", "git pull origin main"): "branches",
    ("USER_GUIDE.md", "git pull --rebase origin main"): "behind",
    ("USER_GUIDE.md", "git config lfs.customtransfer.seafile.path git-remote-seafile"): "lfs-new",
    ("USER_GUIDE.md", "GIT_LFS_SKIP_SMUDGE=1 git clone seafile://code/myproject"): "lfs-pushed",
    ("USER_GUIDE.md", "git add large_model.bin"): "lfs-model",
    ("USER_GUIDE.md", r'git-remote-seafile desktop-url "C:\path\to\synced-library\myproject"'): "desktop",
    ("SNAPSHOT_GUIDE.md", "git seafile-snapshot restore --remote seafile://backups/myproject --into ~/restored"): "backups",
    ("SNAPSHOT_GUIDE.md", "git seafile-snapshot C:/code/flood --default-excludes"): "flood",
    ("UPGRADING.md", "git-remote-seafile upgrade seafile://<library> --all --dry-run"): "old",
    ("UPGRADING.md", "git-remote-seafile upgrade seafile://<library> --all"): "old",
    ("UPGRADING.md", "git-remote-seafile upgrade seafile://<library>/<path>"): "old",
    ("UPGRADING.md", "sfblob init seafile://<library>/<store>"): "old-store",
    ("SFBLOB_GUIDE.md", "sfblob upgrade --dry-run"): "old-store-set-up",
}
#: (guide, command) -> removed before the command runs: the examples of one block are alternatives that name the same destination
EMPTIED = {("SNAPSHOT_GUIDE.md", c): "restored" for c in (
    "git seafile-snapshot restore --remote seafile://backups/myproject --into ~/restored --ref snapshot~3",
    "git seafile-snapshot restore --remote seafile://backups/myproject --into ~/restored --verify")}
#: a tool a block needs that a machine may not have
NEEDS = {"git lfs": "git-lfs", " jq ": "jq"}


def placeholders(command: str, server: str) -> str:
    """The guide's example names, as this test has them.  Libraries become folders of the stub's one library."""
    command = command.replace("seafile://<library>/<path>", "seafile://code/myproject").replace("seafile://<library>/<folder>", "seafile://data/blobs")
    command = command.replace("seafile://<library>/<store>", "seafile://data/blobs").replace("seafile://<library>", "seafile://code")
    command = re.sub(r"seafile://(?:seafile\.example\.com|seafile-api\.corp\.example\.com)/", f"seafile://{server}/testlib/", command)
    command = re.sub(r"seafile://(code|Documents|backups|data)\b", r"seafile://testlib/\1", command)
    for old, new in (
        ("https://seafile.example.com", server), ("https://corp.example.com/seafile", server), ("d82f8a19234857bf9e349204958671bc9842", "e2e-token"), ("<your token>", "e2e-token"),
        ("C:/code/", "$HOME/code/"), ("C:/restore/", "$HOME/restore/"), ("D:/restored", "$HOME/restored-flood"), (r"C:\path\to\synced-library\myproject", "$HOME/Seafile/Documents/myproject"),
        ("git@github.com:username/myproject.git", "$HOME/github.git"), ("tools/seafile_doctor.py", f"'{(ROOT / 'tools' / 'seafile_doctor.py').as_posix()}'"), ("%h/", "$HOME/"),
        ("-- <path>", "-- README.txt"),
    ):
        command = command.replace(old, new)
    return command


class _Sequence:
    """One block's world: a home folder of its own and the stub emptied."""

    def __init__(self, test: unittest.TestCase, stub: SeafileStub):
        self.stub = stub
        stub.faults.update(listing_ids=1, replace_copies=1, history_settable=1)          # what a real server does
        tmp = tempfile.TemporaryDirectory(prefix="grs-guide-", ignore_cleanup_errors=True)
        test.addCleanup(tmp.cleanup)
        work = pathlib.Path(os.path.realpath(tmp.name))
        self.env = make_helper_env(work / "bin", stub.base_url, ROOT)
        self.home = work / "home"
        for name, value in (("APPDATA", "appdata"), ("LOCALAPPDATA", "localappdata"), ("XDG_CONFIG_HOME", ".config"), ("XDG_CACHE_HOME", ".cache"), ("XDG_DATA_HOME", ".share"), ("XDG_STATE_HOME", ".state")):
            self.env[name] = str(self.home / value)
        for name in [k for k in self.env if k.startswith("SEAFILE_") and k not in ("SEAFILE_SERVER", "SEAFILE_TOKEN", "SEAFILE_TEST_LOCK_SETTLE")]:
            del self.env[name]
        self.env["GIT_CONFIG_GLOBAL"] = str(self.home / ".gitconfig")
        self.env["GIT_CONFIG_NOSYSTEM"] = "1"
        self.env["PYTHONPATH"] = str(ROOT)
        (self.home / ".gitconfig").write_bytes(b"[user]\n\tname = Guide\n\temail = guide@example.com\n[init]\n\tdefaultBranch = main\n[core]\n\tautocrlf = false\n")
        local = self.home / ".local" / "bin"
        local.mkdir(parents=True)
        for name, module in (("git-seafile-snapshot", "git_remote_seafile.snapshot.cli"), ("sfblob", "git_remote_seafile.blob.overlay_cli"), ("python", None)):
            start = f'"{pathlib.Path(sys.executable).as_posix()}"' + (f" -m {module}" if module else "")
            for folder in (work / "bin", local):
                (folder / name).write_bytes(f'#!/bin/sh\nexec {start} "$@"\n'.encode())
                (folder / name).chmod(0o755)
        self.project = self.home / "code" / "myproject"
        self.elsewhere = self.home / "elsewhere"
        self.elsewhere.mkdir()
        self.cwd = self.project

    def bash(self, script: str, cwd: pathlib.Path) -> "subprocess.CompletedProcess":
        path = self.home / ".sequence.sh"
        path.write_bytes(script.encode("utf-8"))
        assert BASH
        return subprocess.run([BASH, path.as_posix()], cwd=str(cwd), env=self.env, stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300)

    def sh(self, *lines: str, cwd: "pathlib.Path | None" = None) -> None:
        done = self.bash("set -e\n" + "\n".join(lines) + "\n", cwd or self.project)
        if done.returncode:
            raise AssertionError(f"the preparation failed ({lines}):\n{done.stdout}\n{done.stderr}")

    def make_project(self, path: pathlib.Path) -> None:
        for name, data in (("README.txt", b"the project\n"), ("src/app.py", b"print('app')\n"), (".gitignore", b"*.log\n"), ("run.log", b"ignored, and in a snapshot\n")):
            (path / name).parent.mkdir(parents=True, exist_ok=True)
            (path / name).write_bytes(data)
        self.sh("git init -q .", "git add .gitignore README.txt src", "git commit -qm first", cwd=path)

    # -- the preparations SETUPS names --------------------------------------
    def new(self) -> None:
        self.make_project(self.project)

    def published(self) -> None:
        self.new()
        self.sh("git remote add origin seafile://testlib/code/myproject", "git push -q -u origin main")

    def files(self) -> None:
        self.cwd = self.home
        for name, data in (("photos/2019/b.jpg", b"b"), ("photos/a.jpg", b"a"), ("notes.txt", b"notes\n")):
            (self.home / name).parent.mkdir(parents=True, exist_ok=True)
            (self.home / name).write_bytes(data)

    def _client_of(self, library: pathlib.Path) -> None:
        """The state of a desktop client that syncs *library*, as ``seafile_doctor`` and ``desktop-url`` read it."""
        library.mkdir(parents=True, exist_ok=True)
        data = self.home / "seafile-data"
        data.mkdir()
        (self.home / "ccnet" / "logs").mkdir(parents=True)
        (self.home / "ccnet" / "seafile.ini").write_text(str(data), encoding="utf-8")
        (self.home / "ccnet" / "logs" / "seafile.log").write_bytes(b"")
        con = sqlite3.connect(data / "repo.db")
        con.execute("create table RepoProperty (repo_id text, key text, value text)")
        con.execute("create table FileSyncError (repo_name text, path text, err_id integer, timestamp integer)")
        for key, value in (("worktree", str(library)), ("username", "guide@example.com"), ("server-url", self.stub.base_url)):
            con.execute("insert into RepoProperty values (?,?,?)", ("testlib-id", key, value))
        con.commit()
        con.close()

    def desktop(self) -> None:
        self.published()
        self._client_of(self.home / "Seafile" / "Documents")
        (self.home / "Seafile" / "Documents" / "myproject").mkdir()

    def synced(self) -> None:
        self._client_of(self.home / "Seafile" / "code")
        self.make_project(self.home / "Seafile" / "code" / "myproject")
        (self.home / "code").mkdir()
        self.cwd = self.home

    def login_file(self) -> None:
        self.new()
        (self.home / ".git-seafile.json").write_bytes(b"{}\n")

    def github(self) -> None:
        """The other remote of the guide, as a bare repository here."""
        self.published()
        self.sh('git init -q --bare "$HOME/github.git"')

    def branches(self) -> None:
        self.published()
        self.sh("git branch feature-branch", "git push -q origin main:old-branch")

    def behind(self) -> None:
        self.published()
        self.sh("git commit -q --allow-empty -m theirs", "git push -q origin main", "git reset -q --hard HEAD~1", "echo mine > mine.txt", "git add mine.txt", "git commit -qm mine")

    def lfs_new(self) -> None:
        self.published()
        self.sh("git lfs install")
        (self.project / "weights.bin").write_bytes(b"weights " * 100)

    def lfs_model(self) -> None:
        self.lfs_new()
        self.sh("git-remote-seafile lfs-setup", "git lfs track '*.bin'", "git add .gitattributes", "git commit -qm lfs")
        (self.project / "large_model.bin").write_bytes(b"model " * 1000)

    def lfs_pushed(self) -> None:
        self.lfs_model()
        self.sh("git add large_model.bin weights.bin", "git commit -qm model", "git push -q origin main")
        self.cwd = self.elsewhere

    def backups(self) -> None:
        self.new()
        for number in range(4):
            (self.project / "counter.txt").write_bytes(b"%d\n" % number)
            self.sh("git seafile-snapshot --remote seafile://testlib/backups/myproject")

    def flood(self) -> None:
        self.published()
        flood = self.home / "code" / "flood"
        self.make_project(flood)
        (flood / "model.bin").write_bytes(os.urandom(5 * 1024 * 1024))          # past the automatic payload size, and does not compress
        self.sh("git remote add origin seafile://testlib/code/flood", cwd=flood)

    def old(self) -> None:
        self.new()
        client = SeafileClient(server_url=self.stub.base_url, token="e2e-token")
        format1.push(client, client.get_repo_id("testlib"), "/code/myproject", self.project, self.env, ["refs/heads/main"])
        self.sh("git remote add origin seafile://testlib/code/myproject")

    def old_store(self) -> None:
        """A store as 0.11 left it (``test_overlay_migrate``): objects, a pin, no lock in the marker."""
        self.cwd = self.home
        client = SeafileClient(server_url=self.stub.base_url, token="e2e-token")
        rid = client.get_repo_id("testlib")
        store = blob_store.Store(client, rid, "/data/blobs", blob_cache.Cache(self.home / "old-cache"))
        store.check_root(create=True)
        (self.home / "kept.txt").write_bytes(b"kept since 0.11\n")
        ref = store.put(self.home / "kept.txt").ref
        pins.write(store, "keep", [refs.parse(f"sha256:{ref.hex}")])
        (self.home / "blobs.txt").write_bytes(f"docs/kept.txt\t16\tsha256:{ref.hex}\n".encode())

    def old_store_set_up(self) -> None:
        self.old_store()
        self.sh("sfblob init seafile://testlib/data/blobs", cwd=self.home)


class _RunsGuides(unittest.TestCase):
    """The stub and the running of a guide's blocks; holds no tests (one class a guide, so that the parallel runner can run them at once)."""

    @classmethod
    def setUpClass(cls):
        cls.stub = SeafileStub().start()
        cls.addClassCleanup(cls.stub.stop)

    def run_guide(self, guide: str) -> None:
        self.run_guide_slice(guide, 0, 1)

    def run_guide_slice(self, guide: str, part: int, parts: int) -> None:
        if BASH is None:
            self.skipTest("no bash on this machine")
        found = guide_blocks(guide)
        self.assertTrue(found, f"{guide} has no commands: the reading of it is broken, or it is no guide")
        for commands in found[part::parts]:
            with self.subTest(block=commands[0]):
                self.run_block(guide, commands)

    def run_block(self, guide: str, commands: "list[str]") -> None:
        todo = [c for c in commands if (guide, c) not in CANNOT_RUN]
        if not todo:
            return
        setup = SETUPS.get((guide, commands[0]), "published")
        missing = [tool for mark, tool in NEEDS.items() if (any(mark in f" {c} " for c in todo) or (tool == "git-lfs" and setup.startswith("lfs"))) and shutil.which(tool) is None]
        if missing:
            self.assertFalse(os.environ.get("GITHUB_ACTIONS"), f"{missing[0]} is missing on a CI runner: the guide's commands would not be run")
            self.skipTest(f"no {missing[0]} on this machine")
        self.stub.reset()
        seq = _Sequence(self, self.stub)
        getattr(seq, setup.replace("-", "_"))()
        script = []
        for number, command in enumerate(todo):
            if (guide, command) in EMPTIED:
                script.append(f'rm -rf "$HOME/{EMPTIED[guide, command]}"')
            added = ADDED.get((guide, command))
            script.append(placeholders(command, self.stub.base_url) + (f" {added}" if added else ""))
            script.append(f"printf '\\n@@status {number} %d\\n' $?")
        done = seq.bash("set -o pipefail\nexec 2>&1\n" + "\n".join(script) + "\n", seq.cwd)
        ended = {int(n): int(status) for n, status in re.findall(r"^@@status (\d+) (\d+)$", done.stdout, re.MULTILINE)}
        for number, command in enumerate(todo):
            said = f"{guide}: `{command}`\n{done.stdout[-4000:]}{done.stderr[-2000:]}"
            self.assertIn(number, ended, f"the sequence ended before this command\n{said}")
            if (guide, command) in GUIDE_BUGS:
                self.assertNotEqual(ended[number], 0, f"this command works now: take it out of GUIDE_BUGS\n{said}")
                continue
            self.assertEqual(ended[number], EXPECTED_EXIT.get((guide, command), (0, ""))[0], said)


class Readme(_RunsGuides):
    def test_readme(self):
        self.run_guide("README.md")


class UserGuide(_RunsGuides):
    def test_user_guide_part1(self):
        self.run_guide_slice("USER_GUIDE.md", 0, 4)

    def test_user_guide_part2(self):
        self.run_guide_slice("USER_GUIDE.md", 1, 4)

    def test_user_guide_part3(self):
        self.run_guide_slice("USER_GUIDE.md", 2, 4)

    def test_user_guide_part4(self):
        self.run_guide_slice("USER_GUIDE.md", 3, 4)


class SnapshotGuide(_RunsGuides):
    def test_snapshot_guide_part1(self):
        self.run_guide_slice("SNAPSHOT_GUIDE.md", 0, 3)

    def test_snapshot_guide_part2(self):
        self.run_guide_slice("SNAPSHOT_GUIDE.md", 1, 3)

    def test_snapshot_guide_part3(self):
        self.run_guide_slice("SNAPSHOT_GUIDE.md", 2, 3)


class Upgrading(_RunsGuides):
    def test_upgrading(self):
        self.run_guide("UPGRADING.md")


class Runbook(_RunsGuides):
    def test_runbook(self):
        self.run_guide("RUNBOOK.md")


class Automation(_RunsGuides):
    def test_automation(self):
        self.run_guide("AUTOMATION.md")


class Security(_RunsGuides):
    def test_security(self):
        self.run_guide("SECURITY.md")


class SfblobGuideUpgrade(_RunsGuides):
    def test_sfblob_guide_upgrade(self):
        self.run_guide("SFBLOB_GUIDE.md")


class TheCheckOfTheCheck(_RunsGuides):
    def test_a_command_that_fails_is_reported(self):
        """The check of the check: a guide with an option that does not exist, and one whose command is not there, fail."""
        for broken in ("git-remote-seafile doctor --no-such-option", "git-remote-seafile no-such-command", "sfblob no-such-verb"):
            with self.subTest(broken=broken), self.assertRaises(AssertionError):
                if BASH is None:
                    self.skipTest("no bash on this machine")
                self.run_block("README.md", ["git status", broken])

    def test_a_mistyped_command_followed_by_an_address_is_refused(self):
        """A product bug this test found: ``_main`` took any word that is no subcommand, followed by anything, for git's call ``git-remote-seafile <remote> <url>``; with no request on
        stdin the helper ended 0 and said nothing (a person at a terminal saw it wait)."""
        if BASH is None:
            self.fail("no bash on this machine")
        self.stub.reset()
        seq = _Sequence(self, self.stub)
        done = seq.bash("git-remote-seafile repiar seafile://testlib/code/myproject\n", seq.home)
        self.assertNotEqual(done.returncode, 0)


def top_documents() -> "list[pathlib.Path]":
    """The documents at the top of the repository (``repository_documents``: a note a person left beside them is not one)."""
    return [p for p in repository_documents(ROOT) if p.parent == ROOT]


class TheListsMatchTheGuides(unittest.TestCase):
    def test_every_listed_command_is_still_in_its_guide(self):
        held = {guide: guide_blocks(guide) for guide in GUIDES}
        commands = {(guide, c) for guide, found in held.items() for block in found for c in block}
        for name, table in (("CANNOT_RUN", CANNOT_RUN), ("EXPECTED_EXIT", EXPECTED_EXIT), ("GUIDE_BUGS", GUIDE_BUGS), ("ADDED", ADDED), ("EMPTIED", EMPTIED)):
            self.assertEqual(sorted(set(table) - commands), [], f"{name} names a command no guide has: take the row out, or write it as the guide now does")
        first = {(guide, block[0]) for guide, found in held.items() for block in found}
        self.assertEqual(sorted(set(SETUPS) - first), [], "SETUPS names a block no guide has")

    def test_every_document_with_shell_blocks_is_a_guide_or_said_not_to_be(self):
        unlisted = [p.name for p in top_documents() if p.name not in GUIDES and p.name not in NOT_GUIDES
                    and any(tag in ("bash", "sh", "shell", "console", "powershell") for tag, _ in blocks(p.read_text(encoding="utf-8")))]
        self.assertEqual(unlisted, [], "add it to GUIDES, so that its commands run, or to NOT_GUIDES with the reason")

    def test_every_subcommand_is_one(self):
        """Running cannot tell (see ``test_a_mistyped_command_followed_by_an_address_is_refused``), so the word is looked up."""
        words = {word for guide in GUIDES for block in guide_blocks(guide) for line in block for word in re.findall(r"(?:^|[;&|] *)git-remote-seafile +([a-z][a-z-]*)", line)}
        self.assertGreater(len(words), 5)
        self.assertEqual(sorted(words - set(cli._HANDLERS)), [])

    def test_the_reading_of_a_block(self):
        text = "```bash\n# no\ngit status   # said\ngit push \\\n    origin main\n```\n```cron\n# x\n30 2 * * *  cd a && b >> log 2>&1\n```\n```\n[Local Disk]\nsfblob ls\n```\n```json\n{}\n```\n"
        self.assertEqual([c for _, c in blocks(text)], [["git status", "git push origin main"], ["cd a && b >> log 2>&1"], ["sfblob ls"]])


if __name__ == "__main__":
    unittest.main()
