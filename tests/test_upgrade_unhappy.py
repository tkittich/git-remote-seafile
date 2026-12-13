"""``upgrade`` where things are not as usual: git's own folders in the library, a second machine, a tight quota, a run again, very many refs (a bug hunt before 0.12)."""

from __future__ import annotations

import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import format1  # noqa: E402
from e2e_harness import commit_file, init_repo, run_git, run_helper  # noqa: E402
from test_upgrade2 import REPO, URL, UpgradeCase  # noqa: E402

from git_remote_seafile import backup, fence2, repolog, upgrade2, upgrade_all  # noqa: E402
from git_remote_seafile.snapshot import payload_guards  # noqa: E402


class Unhappy(UpgradeCase):
    def go(self, **options) -> str:
        return upgrade2.upgrade(self.client, self.rid, REPO, say=self.said.append, sleep=lambda s: None, **options)

    def setUp(self):
        super().setUp()
        self.said: "list[str]" = []

    def run_all(self, start: str = "", **options) -> "tuple[int, str]":
        said: "list[str]" = []
        failed = upgrade_all.run(self.client, self.rid, "seafile://testlib", start, say=said.append, confirm=None, **options)
        return failed, "\n".join(said)


class AGitFolderCopiedIntoTheLibrary(Unhappy):
    """A synced working copy's ``.git`` and a bare repository look like the old layout; converting one would ruin it."""

    def put_in_library(self, folder: pathlib.Path, at: str) -> None:
        for path in folder.rglob("*"):
            if path.is_file():
                self.files[f"{at}/{path.relative_to(folder).as_posix()}"] = path.read_bytes()

    def working_copy(self) -> pathlib.Path:
        copy = init_repo(self.work / f"wc-{self.tag}", self.env)
        commit_file(copy, "a.txt", "a\n", "first", self.env)
        run_git(["gc", "-q"], copy, self.env)
        commit_file(copy, "b.txt", "b\n", "second", self.env)
        return copy

    def test_the_whole_library_run_leaves_it_alone_and_says_why(self):
        copy = self.working_copy()
        self.put_in_library(copy / ".git", "/work/proj/.git")
        bare = self.work / f"bare-{self.tag}.git"
        run_git(["clone", "-q", "--bare", str(copy), str(bare)], self.work, self.env)
        run_git(["gc", "-q"], bare, self.env)
        run_git(["update-ref", "refs/heads/loose", "HEAD"], bare, self.env)
        self.put_in_library(bare, "/work/bare.git")
        mine = {p: v for p, v in self.files.items() if p.startswith("/work/")}
        failed, said = self.run_all()
        self.assertEqual(failed, 0, said)
        self.assertEqual({p: v for p, v in self.files.items() if p.startswith("/work/")}, mine)
        self.assertIn("/work/proj/.git: left alone, a git folder copied into the library", said)
        self.assertIn("/work/bare.git: left alone, a git folder copied into the library", said)
        self.assertIn("1 of 1 converted.", said)

    def test_a_single_upgrade_refuses_it_too(self):
        self.files[f"{REPO}/config"] = b"[core]\n\tbare = true\n"
        before = dict(self.files)
        done = run_helper(["upgrade", URL, "--yes"], self.src, self.env, check=False)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("is a git folder copied into the library (it holds git's config file", done.stderr)
        self.assertEqual(self.files, before)


class TheLibraryItselfAsARepository(Unhappy):
    def test_it_does_not_hide_the_others(self):
        src = init_repo(self.work / f"root-{self.tag}", self.env)
        commit_file(src, "r.txt", "r\n", "root", self.env)
        format1.push(self.client, self.rid, "", src, self.env, ["refs/heads/main"])
        self.assertEqual(sorted(upgrade_all.find(self.client, self.rid).repositories), ["", REPO])


class ManyRefs(Unhappy):
    def test_a_thousand_tags_do_not_overflow_a_command_line(self):
        count = 1000
        script = "".join(f"commit refs/heads/main\nmark :{n + 1}\ncommitter A <a@example.invalid> {1700000000 + n} +0000\ndata 3\nc{n % 10}\n"
                         + (f"from :{n}\n" if n else "from refs/heads/main^0\n") + f"reset refs/tags/t{n}\nfrom :{n + 1}\n\n" for n in range(count))
        subprocess.run(["git", "-C", str(self.src), "fast-import", "--quiet"], input=script.encode(), env=self.env, check=True)
        format1.push(self.client, self.rid, REPO, self.src, self.env, ["refs/heads/main"])
        listed = run_git(["for-each-ref", "--format=%(objectname) %(refname)", "refs/tags/"], self.src, self.env).stdout
        for line in listed.splitlines():
            sha, ref = line.split(" ", 1)
            self.files[f"{REPO}/{ref}"] = (sha + "\n").encode()
        self.assertIn("Ready to upgrade", self.go(check_only=True))


class ASecondMachine(Unhappy):
    def test_it_makes_no_copy_of_what_the_first_already_converted(self):
        real = fence2.put_ticket
        ran: "list[str]" = []

        def put(client, repo_id, base):
            if not ran:
                ran.append("first")
                upgrade2.upgrade(self.client, self.rid, REPO, say=lambda t: None, sleep=lambda s: None)
            return real(client, repo_id, base)

        with patch.object(fence2, "put_ticket", put):
            done = self.go()
        self.assertIn("Another machine finished the upgrade first", done)
        self.assertEqual([path for path, _complete in backup.copies(self.client, self.rid, REPO)], ["/old.pre-0.12"])

    def test_one_that_finishes_while_this_one_copies_leaves_no_copy_named_as_the_way_back(self):
        real = self.client.copy_entries
        ran: "list[str]" = []

        def copy_entries(repo_id, folder, names, target):
            if ".pre-0.12" in target and not ran:
                ran.append("first")
                with patch.object(self.client, "copy_entries", real):
                    upgrade2.upgrade(self.client, self.rid, REPO, say=lambda t: None, sleep=lambda s: None)
            return real(repo_id, folder, names, target)

        with patch.object(self.client, "copy_entries", copy_entries):
            done = self.go()
        self.assertIn("Another machine finished the upgrade first", done)
        way_back = backup.existing(self.client, self.rid, REPO)
        self.assertTrue(way_back)
        self.assertFalse([p for p in self.files if p.startswith(f"{way_back}/log/") or p.startswith(f"{way_back}/refs.pre2-")], "a copy of the converted folder is named as the way back")


class RoomForTheCopies(Unhappy):
    def test_the_whole_library_total_counts_the_pack_copies_too(self):
        failed, said = self.run_all(dry_run=True)
        need = upgrade2.room_needed(self.client, self.rid, REPO, False)
        self.assertIn(f"The upgrades copy {need:,} bytes inside the library in all.", said)
        self.assertGreater(need, backup.total(backup.tree(self.client, self.rid, REPO, (".git-lock.d",))))

    def test_a_run_again_is_not_asked_for_a_copy_it_will_not_make(self):
        with patch.object(upgrade2, "_copy_packs", side_effect=upgrade2.UpgradeError("the server refused to copy the packs")), self.assertRaises(upgrade2.UpgradeError):
            self.go()
        packs = sum(len(v) for p, v in self.files.items() if p.startswith(f"{REPO}/objects/pack/"))
        with patch.object(payload_guards, "_account_quota", lambda client: (0, packs + 50)):
            self.assertIn("Upgraded", self.go())


class SetAsidePacks(Unhappy):
    def set_aside(self, tip: str, *without: str) -> str:
        """A pack of what *tip* has beyond *without*, where 0.10's cleanup put such packs."""
        objects = run_git(["rev-list", "--objects", tip, *(f"^{w}" for w in without)], self.src, self.env).stdout
        with tempfile.TemporaryDirectory() as tmp:
            stem = subprocess.run(["git", "-C", str(self.src), "pack-objects", f"{tmp}/p"], input=objects.encode(), capture_output=True, env=self.env,
                                  check=True).stdout.decode().strip()
            for suffix in (".pack", ".idx"):
                self.files[f"{REPO}/objects/aside/pack-aside1234-{stem}{suffix}"] = pathlib.Path(f"{tmp}/p-{stem}{suffix}").read_bytes()
        return f"pack-aside1234-{stem}.pack"

    def test_a_branch_brought_back_while_the_lock_is_taken_keeps_its_set_aside_pack(self):
        run_git(["checkout", "-q", "-b", "gone"], self.src, self.env)
        commit_file(self.src, "g.txt", "g\n", "gone work", self.env)
        gone = self.sha("gone")
        run_git(["checkout", "-q", "main"], self.src, self.env)
        name = self.set_aside("gone", "main", "side")
        self.files[f"{REPO}/refs/heads/broken"] = b"1" * 40 + b"\n"
        real = upgrade2._wait_for_old_clients

        def wait(client, repo_id, base, say, sleep):
            self.files[f"{REPO}/refs/heads/revived"] = (gone + "\n").encode()
            return real(client, repo_id, base, say, sleep)

        with patch.object(upgrade2, "_wait_for_old_clients", wait):
            self.go()
        state = self.head().state
        self.assertNotIn("refs/heads/revived", state.broken)
        self.assertIn(name, [p.name for p in state.packs])

    def test_allow_low_disk_goes_for_the_set_aside_packs_too(self):
        for path in [p for p in list(self.files) if p.startswith(f"{REPO}/objects/pack/") and p.endswith(".pack")][:1]:
            for suffix in (".pack", ".idx"):
                old = path[:-5] + suffix
                self.files[f"{REPO}/objects/aside/{old.rsplit('/', 1)[-1]}"] = self.files.pop(old)
        with patch.object(upgrade2, "scratch_shortfall", return_value="too little room"):
            self.assertIn("Ready to upgrade", self.go(allow_low_disk=True, check_only=True))


class TwoMachinesAtAStore(unittest.TestCase):
    def test_a_copy_of_a_store_another_machine_just_upgraded_is_not_marked_complete(self):
        import argparse

        from git_remote_seafile.blob import cli_setup
        from git_remote_seafile.blob.store import StoreError

        answers = iter([True])

        class Store:
            locked, client, repo_id, root = False, None, "r", "/s"

            def locked_now(self) -> bool:
                return next(answers)

        def copy(client, repo_id, folder, *, say, confirm, **options):
            confirm()
            raise AssertionError("marked complete")

        with patch.object(backup, "existing", return_value=None), patch.object(backup, "copy", copy), self.assertRaisesRegex(StoreError, "another machine upgraded this store while it"):
            cli_setup._keep_a_way_back(argparse.Namespace(line=print), argparse.Namespace(no_backup=False, dry_run=False), Store())


class CopiesAStoppedRunLeft(Unhappy):
    def test_a_partial_copy_is_named_by_the_next_run_and_by_doctor(self):
        real = self.client.upload_file

        def stop_at_the_marker(repo_id, folder, name, data, replace=False, **options):
            if name == backup.DONE_FILE:
                raise KeyboardInterrupt
            return real(repo_id, folder, name, data, replace=replace, **options)

        with patch.object(self.client, "upload_file", stop_at_the_marker), self.assertRaises(KeyboardInterrupt):
            self.go()
        self.go()
        self.assertIn("A partial copy from an earlier run is at 'old.pre-0.12'", "\n".join(self.said))
        done = run_helper(["doctor", URL], self.src, self.env, check=False)
        self.assertIn("a partial copy that a stopped upgrade left is at 'old.pre-0.12'", done.stdout)
        self.assertIn("the copy from before the upgrade is still at 'old.pre-0.12-2'", done.stdout)
        self.assertIn("bytes of the quota): delete it when you are satisfied.", done.stdout)


class TheRepositoryIsStillThere(Unhappy):
    def test_the_head_after_an_upgrade_in_an_odd_folder(self):
        base = "/My Projects/โปรเจกต์ x"
        src = init_repo(self.work / f"t-{self.tag}", self.env)
        commit_file(src, "t.txt", "t\n", "t", self.env)
        format1.push(self.client, self.rid, base, src, self.env, ["refs/heads/main"])
        failed, said = self.run_all(start="/My Projects")
        self.assertEqual(failed, 0, said)
        self.assertIsNotNone(repolog.read_head(self.client, self.rid, base))


if __name__ == "__main__":
    unittest.main()
