"""Every way of getting files back gives the original ones: the same names, the same kind of entry and the same bytes (PLAN "Added for 0.12", item 10).

One tree of awkward entries goes through snapshot restore, payload restore, ``sfblob get``, and a clone after ``upgrade`` and after ``repair``.  What comes back is compared entry by entry with what
the disk held: an ordinary file, an executable one (POSIX), a symbolic link with its target (where this machine can make one), an empty folder.  Where a way does not keep a kind, the test says so
in the expected tree, so that nothing else can go missing under that name.

Content and names over random trees are ``test_roundtrip_property``, ``test_restore_property`` and ``test_payload_property``'s; they do not compare the execute bit, links as links or folders.
"""

from __future__ import annotations

import hashlib
import os
import pathlib
import random
import stat
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import format1  # noqa: E402
from _helpers import FS_HOLDS_NON_ASCII  # noqa: E402
from e2e_harness import SeafileStub, init_repo, make_helper_env, run_git, run_helper  # noqa: E402
from test_overlay_cli import ADDRESS, _Cli  # noqa: E402
from test_roundtrip_property import identity_file  # noqa: E402
from test_snapshot_payload import _PayloadFixture  # noqa: E402
from test_snapshot_tool import _SnapshotFixture, _git  # noqa: E402

from git_remote_seafile import repolog  # noqa: E402
from git_remote_seafile.client import SeafileClient  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parents[1]
POSIX = os.name != "nt"


def _can_link() -> bool:
    with tempfile.TemporaryDirectory() as tmp:
        try:
            os.symlink("nowhere", os.path.join(tmp, "link"))
        except (OSError, NotImplementedError):
            return False
    return True


CAN_LINK = _can_link()


def entries(root: pathlib.Path) -> "dict[str, tuple]":
    """What is under *root*: ``path -> (kind, ...)``.  Git's and the payload's own folders are not the person's."""
    found: "dict[str, tuple]" = {}
    for folder, dirs, names in os.walk(root):
        dirs[:] = [d for d in dirs if d not in (".git", ".seafile-payload")]
        for name in [*dirs, *names]:
            path = pathlib.Path(folder, name)
            rel = path.relative_to(root).as_posix()
            mode = os.lstat(path).st_mode
            if stat.S_ISLNK(mode):
                found[rel] = ("link", os.readlink(path).replace(os.sep, "/"))
            elif stat.S_ISDIR(mode):
                if not os.listdir(path):
                    found[rel] = ("empty folder",)
            elif stat.S_ISREG(mode):
                data = path.read_bytes()
                found[rel] = ("executable" if POSIX and mode & stat.S_IXUSR else "file", len(data), hashlib.sha256(data).hexdigest())
            else:
                found[rel] = ("something else", mode)
    return found


def make_tree(root: pathlib.Path, big: int = 0) -> "dict[str, tuple]":
    """The awkward tree; with *big*, files of that size too (the payload's).  Returns what the disk holds."""
    rng = random.Random(7)
    files = {
        "text.txt": b"one\ntwo\n", "dos.txt": b"one\r\ntwo\r\n", "mixed.txt": b"a\r\nb\nc\r", "all-bytes.bin": bytes(range(256)), "empty": b"", "no-newline": b"end",
        ".hidden": b"h", "-dash": b"d", "sp ace/nested/deep.txt": b"deep\n", "run.sh": b"#!/bin/sh\n",
    }
    if FS_HOLDS_NON_ASCII:
        files["caf\u00e9/\u00df.txt"] = b"non-ascii"
    if big:
        files["big/model.bin"] = rng.randbytes(big)
        files["big/tool.bin"] = rng.randbytes(big + 1)
    for rel, data in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(data)
    if POSIX:
        for rel in ("run.sh", "big/tool.bin"):
            if rel in files:
                os.chmod(root / rel, 0o755)
    if CAN_LINK:
        os.symlink("text.txt", root / "link-file")
        os.symlink("sp ace", root / "link-folder", target_is_directory=True)
        os.symlink("gone", root / "link-dangling")
        os.symlink(os.path.join("..", "..", "text.txt"), root / "sp ace" / "nested" / "link-up")
        if big:
            os.symlink(os.path.join("big", "model.bin"), root / "link-big")
    (root / "kept-empty").mkdir()
    return entries(root)


def without(tree: "dict[str, tuple]", kind: str) -> "dict[str, tuple]":
    return {rel: entry for rel, entry in tree.items() if entry[0] != kind}


def git_config(folder: pathlib.Path) -> pathlib.Path:
    """A global config of the test's own; links are checked out as links where the machine can make them (Git for Windows says no by default)."""
    path = identity_file(folder)
    with path.open("a", encoding="utf-8", newline="\n") as out:
        out.write("[core]\n\tautocrlf = false\n" + ("\tsymlinks = true\n" if CAN_LINK else ""))
    return path


class _Compare(unittest.TestCase):
    def assertSameTree(self, got: pathlib.Path, wanted: "dict[str, tuple]") -> None:
        self.maxDiff = None
        self.assertEqual(entries(got), wanted)


class TheComparisonSeesADifference(unittest.TestCase):
    def test_each_kind_of_change_shows(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            tree = make_tree(root)
            (root / "dos.txt").write_bytes(b"one\ntwo\n")
            (root / "kept-empty").rmdir()
            (root / "extra").write_bytes(b"")
            changed = entries(root)
            self.assertNotEqual(changed["dos.txt"], tree["dos.txt"])
            self.assertEqual(set(tree) - set(changed), {"kept-empty"})
            self.assertEqual(set(changed) - set(tree), {"extra"})
            if CAN_LINK:
                (root / "link-file").unlink()
                (root / "link-file").write_bytes(b"one\ntwo\n")          # the target's bytes, but no longer a link
                self.assertNotEqual(entries(root)["link-file"], tree["link-file"])
            if POSIX:
                os.chmod(root / "run.sh", 0o644)
                self.assertNotEqual(entries(root)["run.sh"], tree["run.sh"])


class SnapshotRestore(_SnapshotFixture, _Compare):
    def test_the_restored_tree_is_the_source_tree(self):
        patcher = patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(git_config(self.tmp)), "GIT_CONFIG_NOSYSTEM": "1"})
        patcher.start()
        self.addCleanup(patcher.stop)
        source = self.tmp / "tree"
        source.mkdir()
        wanted = make_tree(source)
        remote = self.tmp / "tree.git"
        _git(self.tmp, "init", "-q", "--bare", str(remote))
        rc, out, err = self.run_tool("--source", source, "--vault", self.tmp / "tree-vault", "--remote", remote)
        self.assertEqual(rc, 0, out + err)
        rc, out, err = self.run_tool("restore", "--remote", remote, "--into", self.restored)
        self.assertEqual(rc, 0, out + err)
        self.assertSameTree(self.restored, without(wanted, "empty folder"))          # git holds no folders: SNAPSHOT.md


class PayloadRestore(_PayloadFixture, _Compare):
    def test_the_restored_tree_is_the_source_tree_with_large_files_in_the_payload(self):
        own = {"GIT_CONFIG_GLOBAL": str(git_config(self.case)), "GIT_CONFIG_NOSYSTEM": "1"}
        self.env = {**self.env, **own}
        self.src = self.case / "tree"
        self.src.mkdir()
        wanted = make_tree(self.src, big=4000)
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        stored = [p for files in self.stub.files.values() for p in files if p.startswith(self.objects + "/")]
        self.assertEqual(len(stored), 2, f"the two large files were to go to the payload, or this is the plain restore again: {stored}")
        rc, out, err, into = self.restore("restored")
        self.assertEqual(rc, 0, out + err)
        self.assertSameTree(into, without(wanted, "empty folder"))


class SfblobGet(_Cli, _Compare):
    def setUp(self) -> None:
        super().setUp()
        self.ok("init", ADDRESS)
        (self.home / "tree").mkdir()
        self.tree = make_tree(self.home / "tree", big=4000)

    def test_get_elsewhere_gives_the_files_and_empty_folders_and_no_links(self):
        self.ok("put", "tree")
        out = self.elsewhere / "out"
        self.ok("get", "tree/", "-o", str(out))
        self.assertSameTree(out, without(self.tree, "link"))          # put skips links and says so (test_overlay_cli)

    def test_get_back_to_where_it_came_from(self):
        self.ok("put", "tree")
        (self.home / "tree").rename(self.home / "gone")
        self.ok("get", "tree")
        self.assertSameTree(self.home / "tree", without(self.tree, "link"))


class _Cloned(_Compare):
    """A repository an earlier version made, with the awkward tree on two branches and a tag; holds no tests."""

    REPO = "/fid"
    URL = "seafile://testlib/fid"

    def setUp(self) -> None:
        self.stub = SeafileStub().start()
        self.addCleanup(self.stub.stop)
        tmp = tempfile.TemporaryDirectory(prefix="grs-fid-", ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.work = pathlib.Path(os.path.realpath(tmp.name))
        self.env = make_helper_env(self.work / "bin", self.stub.base_url, ROOT)
        self.env["GIT_CONFIG_GLOBAL"] = str(git_config(self.work))
        self.env["GIT_CONFIG_NOSYSTEM"] = "1"
        self.client = SeafileClient(server_url=self.stub.base_url, token="e2e-token")
        self.rid = self.client.get_repo_id("testlib")
        self.src = init_repo(self.work / "src", self.env)
        self.wanted = {"v1": self.commit(make_tree(self.src))}
        self.git("tag", "v1")
        self.git("remote", "add", "origin", self.URL)
        self.push_old("refs/heads/main", "refs/tags/v1")
        self.git("checkout", "-q", "-b", "side")
        (self.src / "side.bin").write_bytes(os.urandom(2000))
        self.wanted["side"] = self.commit(entries(self.src))
        self.git("checkout", "-q", "main")
        (self.src / "text.txt").write_bytes(b"one\ntwo\nthree\n")
        (self.src / "sp ace" / "nested" / "deep.txt").unlink()
        (self.src / "sp ace" / "nested" / "new.txt").write_bytes(b"new\n")
        self.wanted["main"] = self.commit(entries(self.src))
        self.push_old("refs/heads/main", "refs/heads/side", "refs/tags/v1")

    def git(self, *args: str, cwd: "pathlib.Path | None" = None) -> str:
        return run_git(list(args), cwd or self.src, self.env).stdout.strip()

    def commit(self, tree: "dict[str, tuple]") -> "dict[str, tuple]":
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "tree")
        return without(tree, "empty folder")

    def push_old(self, *names: str) -> None:
        format1.push(self.client, self.rid, self.REPO, self.src, self.env, list(names))

    def upgrade(self) -> None:
        run_helper(["upgrade", self.URL, "--yes"], self.src, self.env)

    def check_a_fresh_clone(self) -> None:
        clone = self.work / "clone"
        self.git("clone", "-q", self.URL, str(clone), cwd=self.work)
        for name in ("main", "side", "v1"):
            with self.subTest(ref=name):
                self.git("checkout", "-q", name, cwd=clone)
                self.assertSameTree(clone, self.wanted[name])


class CloneAfterUpgrade(_Cloned):
    def test_every_branch_and_tag_checks_out_as_it_was_committed(self):
        self.upgrade()
        self.check_a_fresh_clone()


class CloneAfterRepair(_Cloned):
    def test_every_branch_and_tag_checks_out_as_it_was_committed_once_lost_packs_are_back(self):
        self.upgrade()
        head = repolog.read_head(self.client, self.rid, self.REPO)
        assert head is not None and head.state.packs
        files = self.stub.files[self.rid]
        for pack in head.state.packs:
            del files[f"{self.REPO}/objects/pack2/{pack.name}"]
        broken = run_git(["clone", "-q", self.URL, str(self.work / "broken")], self.work, self.env, check=False)
        self.assertNotEqual(broken.returncode, 0, "the damage is no damage, so the repair would be shown to do nothing")
        run_helper(["repair", self.URL], self.src, self.env)
        self.check_a_fresh_clone()


if __name__ == "__main__":
    unittest.main()
