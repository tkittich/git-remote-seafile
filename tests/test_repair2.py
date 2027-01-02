"""``repair`` on a repository in format 2: it adds from a clone, never deletes, and says what it cannot do."""

from __future__ import annotations

import os
import pathlib
import re
import subprocess
import sys
import tempfile
import time
import unittest
from dataclasses import replace
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import format1  # noqa: E402
from e2e_harness import SeafileStub, commit_file, init_repo, make_helper_env, run_git, run_helper  # noqa: E402

from git_remote_seafile import doctor2, gc2, lists2, payload2, repair2, repolog, upgrade2  # noqa: E402
from git_remote_seafile.client import SeafileAPIError, SeafileClient  # noqa: E402

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
REPO = "/rep"
URL = f"seafile://testlib{REPO}"


class Repair2Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.stub = SeafileStub().start()
        cls._tmp = tempfile.TemporaryDirectory(prefix="grs-repair2-")
        cls.work = pathlib.Path(cls._tmp.name)
        cls.env = make_helper_env(cls.work / "bin", cls.stub.base_url, REPO_ROOT)

    @classmethod
    def tearDownClass(cls):
        cls.stub.stop()
        cls._tmp.cleanup()

    def setUp(self):
        self.stub.reset()
        self.client = SeafileClient(server_url=self.stub.base_url, token="e2e-token")
        self.rid = self.client.get_repo_id("testlib")
        self.files = self.stub.files.setdefault(self.rid, {})
        self.tag = self.id().rsplit(".", 1)[-1]
        self.src = init_repo(self.work / f"src-{self.tag}", self.env)
        commit_file(self.src, "a.txt", "one\n", "first", self.env)
        run_git(["remote", "add", "origin", URL], self.src, self.env)
        format1.push(self.client, self.rid, REPO, self.src, self.env, ["refs/heads/main"])
        commit_file(self.src, "b.txt", "two\n", "second", self.env)
        format1.push(self.client, self.rid, REPO, self.src, self.env, ["refs/heads/main"])
        upgrade2.upgrade(self.client, self.rid, REPO, say=lambda text: None)

    def repair(self, *extra, cwd=None, check=True):
        return run_helper(["repair", URL, *extra], cwd or self.src, self.env, check=check)

    def head(self):
        found = repolog.read_head(self.client, self.rid, REPO)
        assert found is not None
        return found

    def test_a_lost_pack_is_taken_back_from_retired_ones_without_any_clone(self):
        """Opus round 2, A8: what the log has retired but not yet forgotten still holds the objects; they are packed again under a new name."""
        report = gc2.Report()
        gc2.merge_small(self.client, self.rid, REPO, report, threshold=1, freeze_bytes=10**12, max_pack_bytes=None, say=lambda t: None)
        self.assertEqual(len(self.head().state.packs), 1, "merged into one; the two old ones are retired")
        lost = self.lose_the_newest_pack()
        outside = self.work / f"outside-{self.tag}"
        outside.mkdir()
        done = self.repair(cwd=outside)
        self.assertIn("Repaired 1 ref(s)", done.stdout)
        self.assertIn("Took the missing objects of 1 ref(s) from packfiles that were no longer in use.", done.stdout + done.stderr)
        self.assertNotIn(lost, {p.name for p in self.head().state.packs})
        dst = self.work / f"clone-{self.tag}"
        run_git(["clone", URL, str(dst)], self.work, self.env)
        self.assertEqual(run_git(["rev-parse", "HEAD"], dst, self.env).stdout.strip(), run_git(["rev-parse", "main"], self.src, self.env).stdout.strip())

    def _originals(self) -> "list[str]":
        return sorted(name for name, data in self.files.items() if name.startswith(f"{REPO}/objects/pack/") and name.endswith(".pack") and "da39a3" not in name and data)

    def _elsewhere(self) -> pathlib.Path:
        other = init_repo(self.work / f"other-{self.tag}", self.env)
        commit_file(other, "z.txt", "z\n", "another history", self.env)
        return other

    def _taken_back_in(self, folder):
        self.assertEqual(len(self._originals()), 2)
        for pack in self.head().state.packs:
            del self.files[f"{REPO}/objects/pack2/{pack.name}"]
        self.files[f"{REPO}/objects/pack2/keep.txt"] = b""          # the folder itself is there
        done = self.repair(cwd=folder)
        self.assertIn("Took the missing objects of 1 ref(s) from packfiles that were no longer in use.", done.stdout + done.stderr)
        self.assertEqual(self.head().state.broken, ())
        dst = self.work / f"clone-{self.tag}"
        run_git(["clone", URL, str(dst)], self.work, self.env)
        self.assertTrue((dst / "a.txt").exists() and (dst / "b.txt").exists())

    def test_a_lost_pack_is_taken_back_from_what_the_upgrade_replaced(self):
        """W709: the originals are kept for a month in the older layout's folder, and repair said that nobody had the objects."""
        self._taken_back_in(self._elsewhere())

    def test_a_lost_pack_is_taken_back_from_a_list_that_gc_had_begun_to_forget(self):
        repolog.commit(self.client, self.rid, REPO, lambda state, seq: replace(state, retired=tuple(replace(r, kind="deleting") for r in state.retired)),
                       started_from=repolog.start_of(self.head()))
        self._taken_back_in(self.src.parent)

    def test_no_packfile_is_forgotten_while_a_branch_is_broken(self):
        for pack in self.head().state.packs:
            del self.files[f"{REPO}/objects/pack2/{pack.name}"]
        self.files[f"{REPO}/objects/pack2/keep.txt"] = b""
        gone, kept = self._originals()
        del self.files[gone]
        self.repair(cwd=self._elsewhere(), check=False)
        self.assertEqual(self.head().state.broken, ("refs/heads/main",))
        later = time.time() + 31 * 86400
        report = gc2.gc(self.client, self.rid, REPO, now=later)
        self.assertIn(kept, self.files)
        self.assertIn("run `repair`, in a clone that has the history, or delete the branch", gc2.summary(report))
        repolog.commit(self.client, self.rid, REPO, lambda state, seq: replace(state, retired=tuple(replace(r, kind="deleting") if r.kind == "removed" else r for r in state.retired)),
                       started_from=repolog.start_of(self.head()))
        gc2.gc(self.client, self.rid, REPO, now=later)          # one that an earlier gc had begun to forget
        self.assertIn(kept, self.files)
        self.repair()          # the way out
        self.assertEqual(self.head().state.broken, ())
        gc2.gc(self.client, self.rid, REPO, now=later)
        self.assertNotIn(kept, self.files)

    def test_a_branch_recorded_as_broken_while_gc_deletes_stops_it(self):
        """Its lists were judged before."""
        originals = self._originals()
        real = gc2._delete_batches

        def broken_meanwhile(*args, **kwargs):
            repolog.commit(self.client, self.rid, REPO, lambda state, seq: replace(state, broken=("refs/heads/main",)), started_from=repolog.start_of(self.head()))
            return real(*args, **kwargs)
        with patch.object(gc2, "_delete_batches", broken_meanwhile), self.assertRaisesRegex(repolog.LogError, "recorded as broken while this ran"):
            gc2.gc(self.client, self.rid, REPO, now=time.time() + 31 * 86400)
        self.assertEqual(self._originals(), originals)
        report = gc2.gc(self.client, self.rid, REPO, now=time.time() + 31 * 86400)          # the lists are marked by now
        self.assertIn("are kept while refs/heads/main cannot be read", gc2.summary(report))
        self.assertEqual(self._originals(), originals)

    def test_a_dry_run_says_every_damage_it_found_not_only_the_last(self):
        """Round 10, R10-11: the note of the index replaced the note of the retired lists."""
        from dataclasses import replace
        from git_remote_seafile import payload2
        from git_remote_seafile.repair2 import repair
        head = self.head()
        index = payload2.write_index(self.client, self.rid, REPO, head.top + 1, [])
        repolog.commit(self.client, self.rid, REPO, lambda s: replace(s, indexes=(index,)), started_from=repolog.start_of(head))
        head = self.head()
        self.files[f"{REPO}/lists2/{head.state.retired[0].name}"] = b"bad"
        self.files[f"{REPO}/lists2/{head.state.indexes[0].name}"] = b"bad"
        told = repair(self.client, self.rid, REPO, dry_run=True)
        self.assertIn("retired list", str(told))
        self.assertIn("index", str(told))

    def test_an_object_listed_without_a_size_stops_the_index_rebuild(self):
        """Round 10 review, F6 (R10-11): an object left out of the rebuilt index is one ``gc`` takes for named by nothing; a listing with no size is an error, not a skip."""
        from dataclasses import replace
        from git_remote_seafile import payload2
        name = "ab" + "0" * 62 + "-0-abcd1234"
        self.files[f"{REPO}/{payload2.FOLDER}/ab/{name}"] = b"large"
        head = self.head()
        index = payload2.write_index(self.client, self.rid, REPO, head.top + 1, [])
        repolog.commit(self.client, self.rid, REPO, lambda s: replace(s, indexes=(index,)), started_from=repolog.start_of(head))
        self.files[f"{REPO}/lists2/{self.head().state.indexes[0].name}"] = b"bad"
        real = self.client.list_dir_checked

        def without_sizes(repo_id, path, *a, **k):
            found = real(repo_id, path, *a, **k)
            return found if found is None or "/payload2/" not in path else [{k2: v for k2, v in e.items() if k2 != "size" or e.get("type") == "dir"} if isinstance(e, dict) else e for e in found]

        before = dict(self.files)
        with patch.object(self.client, "list_dir_checked", without_sizes), self.assertRaisesRegex(SeafileAPIError, "without a size"):
            repair2.repair(self.client, self.rid, REPO)
        self.assertEqual(self.files, before, "nothing was written")

    def test_only_repair_in_a_clone_that_has_the_objects_brings_a_lost_pack_back(self):
        """RUNBOOK section 3 said to push the branch again: git answers "Everything up-to-date" and sends nothing (walk-through of 2026-12-25, finding 4)."""
        self.lose_the_newest_pack()
        before = self.head()
        told = run_git(["push", "origin", "main"], self.src, self.env, check=False)          # since 2026-12-26 it refuses, and says repair, instead of "up to date"
        self.assertNotEqual(told.returncode, 0)
        self.assertIn("git-remote-seafile repair", told.stderr)
        self.assertEqual(self.head(), before, "a push sent nothing")
        lacking = init_repo(self.work / f"lacking-{self.tag}", self.env)
        told = self.repair(cwd=lacking, check=False)
        self.assertNotEqual(told.returncode, 0)
        self.assertIn("Run repair in a clone that has them", told.stdout)
        self.assertEqual(self.repair().returncode, 0, "after a run in a clone that lacked them")
        run_git(["clone", URL, str(self.work / f"mended-{self.tag}")], self.work, self.env)
        page = (REPO_ROOT / "RUNBOOK.md").read_text(encoding="utf-8")
        section = page.split("## 3. Damaged or Missing Packs", 1)[1].split("\n## ", 1)[0]
        self.assertIn("inside a clone that has the objects", section)
        self.assertNotIn("then push the branch again", section)

    def test_a_history_with_a_name_that_is_not_utf8_is_repaired(self):
        """W824: ``repair`` read the names behind the ids of ``rev-list --objects`` as UTF-8, and ended in a traceback in every clone."""
        blob = run_git(["hash-object", "-w", "README.md"], self.src, self.env).stdout.strip() if (self.src / "README.md").exists() else run_git(["rev-parse", "HEAD:" + run_git(["ls-files"], self.src, self.env).stdout.splitlines()[0]], self.src, self.env).stdout.strip()
        tree = subprocess.run(["git", "mktree", "-z"], cwd=self.src, env=self.env, input=b"100644 blob " + blob.encode() + b"\tn\xe9.txt\0", capture_output=True, check=True).stdout.decode().strip()
        folder = subprocess.run(["git", "mktree", "-z"], cwd=self.src, env=self.env, input=b"040000 tree " + tree.encode() + b"\td\xe9\0", capture_output=True, check=True).stdout.decode().strip()
        commit = run_git(["commit-tree", folder, "-p", "HEAD", "-m", "latin"], self.src, self.env).stdout.strip()
        run_git(["push", "origin", f"{commit}:refs/heads/latin"], self.src, self.env)
        self.lose_the_newest_pack()
        self.assertEqual(self.repair().returncode, 0)
        run_git(["fetch", URL, "refs/heads/latin"], init_repo(self.work / f"again-{self.tag}", self.env), self.env)

    def forget_the_originals(self) -> None:
        """What a ``gc`` a month after the upgrade does: until then they are a source of objects (W709)."""
        for name in self._originals():
            del self.files[name]

    def lose_the_newest_pack(self) -> str:
        self.forget_the_originals()
        pack = self.head().state.packs[-1].name
        del self.files[f"{REPO}/objects/pack2/{pack}"]
        return pack

    def damaged_index_over(self, *objects):
        """An index naming *objects* (``name -> bytes``, files of ``payload2``), then lost: the list file is gone."""
        from dataclasses import replace
        from git_remote_seafile import payload2
        for name, data in objects:
            self.client.mkdir_p(self.rid, f"{REPO}/payload2/{name[:2]}")
            self.client.upload_file(self.rid, f"{REPO}/payload2/{name[:2]}", name, data, replace=False)
        head = self.head()
        listed = payload2.write_index(self.client, self.rid, REPO, head.top + 1, [n for n, _ in objects])
        repolog.commit(self.client, self.rid, REPO, lambda state: replace(state, indexes=state.indexes + (listed,)), started_from=None)
        del self.files[f"{REPO}/lists2/{listed.name}"]
        return listed

    def folder_that_cannot_be_read(self, folder):
        """The server answers 404 for *folder* though its parent lists it (a lagging server, or moved in the web interface a moment ago)."""
        plain, checked = self.client.list_dir, self.client.list_dir_checked
        at = lambda path: path.rstrip("/") == f"{REPO}/{folder}"
        return (patch.object(self.client, "list_dir", lambda r, p, *a, **k: [] if at(p) else plain(r, p, *a, **k)),
                patch.object(self.client, "list_dir_checked", lambda r, p, *a, **k: None if at(p) else checked(r, p, *a, **k)))

    def test_an_index_is_not_rebuilt_without_a_folder_that_cannot_be_read(self):
        """W363: the rebuilt index left the folder's files out, and the next ``gc`` deleted them as named by nothing."""
        self.damaged_index_over((f"{'ab' * 32}-1-deadbeef", b"aaaa"), (f"{'cd' * 32}-1-cafebabe", b"bbbbbb"))
        for folder in ("payload2/ab", "payload2"):
            with self.subTest(folder):
                before = dict(self.files)
                plain, checked = self.folder_that_cannot_be_read(folder)
                with plain, checked, self.assertRaisesRegex(upgrade2.UpgradeError, "could not be read"):
                    repair2.repair(self.client, self.rid, REPO)
                self.assertEqual(self.files, before, "nothing was written")

    def test_an_index_is_not_rebuilt_from_copies_that_a_restore_of_the_library_took(self):
        """W702: the library was put back while the files were copied; the new index named only what was gone, and ``repair`` said it was done."""
        self.damaged_index_over((f"{'ab' * 32}-1-deadbeef", b"aaaa"))
        before, was = dict(self.files), self.head().seq
        real = payload2.write_indexes

        def write(*args, **kwargs):
            self.files.clear()
            self.files.update(before)
            return real(*args, **kwargs)
        with patch.object(payload2, "write_indexes", write), self.assertRaisesRegex(payload2.PayloadNotListed, "is not on the server .a library restore.*run again"):
            repair2.repair(self.client, self.rid, REPO, say=lambda text: None)
        self.assertEqual(self.head().seq, was)
        repair2.repair(self.client, self.rid, REPO, say=lambda text: None)
        listed = payload2.read_listing(self.client, self.rid, REPO, self.head().state.indexes).names["ab" * 32]
        self.assertTrue(all(payload2.object_path(REPO, name) in self.files for name in listed), listed)

    def test_a_large_file_the_rebuilt_index_lists_is_no_longer_recorded_as_lost(self):
        """W516"""
        from dataclasses import replace
        self.damaged_index_over((f"{'ab' * 32}-1-deadbeef", b"aaaa"))
        repolog.commit(self.client, self.rid, REPO, lambda state: replace(state, lost=("ab" * 32, "cd" * 32)), started_from=None)
        repair2.repair(self.client, self.rid, REPO)
        self.assertEqual(self.head().state.lost, ("cd" * 32,))

    def test_a_rebuilt_index_tells_gc_to_sweep_nothing_older_than_itself(self):
        """W363: a folder moved away altogether looks like one that was never there, so what the rebuild did not see is kept."""
        from git_remote_seafile import gc2
        self.damaged_index_over((f"{'ab' * 32}-1-deadbeef", b"aaaa"))
        top = self.head().top
        repair2.repair(self.client, self.rid, REPO)
        self.assertGreater(gc2._unread_before(self.client, self.rid, REPO, self.head().state), top)

    def test_repair_looks_again_if_a_cleanup_took_a_pack_it_counted_on(self):
        """W364: only the damaged packs were looked for in the parent, and a ``gc --full`` in between had moved the older history aside."""
        from dataclasses import replace
        self.lose_the_newest_pack()
        real, cleaned = lists2.write_lists, []

        def cleanup_meanwhile(*args, **kwargs):
            written = real(*args, **kwargs)
            if cleaned:
                return written
            head = self.head()
            cleaned.append(head.state.packs[0].name)
            repolog.commit(self.client, self.rid, REPO, lambda s: replace(s, packs=s.packs[1:]), started_from=repolog.start_of(head))
            return written

        with patch.object(repair2.lists2, "write_lists", cleanup_meanwhile), patch("os.getcwd", return_value=str(self.src)):
            before = os.environ.get("GIT_DIR")
            os.environ["GIT_DIR"] = str(self.src / ".git")
            try:
                self.assertTrue(repair2.repair(self.client, self.rid, REPO).succeeded)
            finally:
                if before is None:
                    del os.environ["GIT_DIR"]
                else:
                    os.environ["GIT_DIR"] = before
        self.assertTrue(cleaned)
        dst = self.work / f"clone-{self.tag}"
        run_git(["clone", URL, str(dst)], self.work, self.env)          # with the history that went aside
        self.assertEqual(run_git(["rev-parse", "HEAD"], dst, self.env).stdout, run_git(["rev-parse", "main"], self.src, self.env).stdout)

    def test_a_missing_pack_or_list_folder_is_not_everything_lost(self):
        """W378."""
        self.damaged_index_over((f"{'ab' * 32}-1-deadbeef", b"aaaa"))
        for folder in ("objects/pack2", "lists2"):
            with self.subTest(folder):
                before = dict(self.files)
                plain, checked = self.folder_that_cannot_be_read(folder)
                with plain, checked, self.assertRaisesRegex(upgrade2.UpgradeError, "could not be read"):
                    repair2.repair(self.client, self.rid, REPO)
                self.assertEqual(self.files, before, "nothing was written")

    def lose_the_folder(self, folder: str) -> None:
        for name in [n for n in self.files if n.startswith(f"{REPO}/{folder}/")]:
            del self.files[name]
        self.stub.listing_cache.clear()

    def test_a_pack_folder_that_is_gone_is_written_again_from_a_clone_that_has_everything(self):
        """W490: a first push that a library restore overtook says to run repair, and repair refused for the missing folder."""
        self.stub.explicit_dirs = True          # as on a real server, a folder made empty is there
        self.addCleanup(setattr, self.stub, "explicit_dirs", False)
        self.lose_the_folder("objects/pack2")
        self.stub.dirs[self.rid] = {d for d in self.stub.dirs.get(self.rid, set()) if "objects/pack2" not in d}
        before = dict(self.files), set(self.stub.dirs[self.rid])
        told = self.repair("--dry-run", check=False)
        self.assertEqual((self.files, self.stub.dirs[self.rid]), before, "a dry run writes nothing, no folder either")
        self.assertIn("Run it again without --dry-run", told.stdout)
        self.assertEqual(self.repair().returncode, 0)
        dst = self.work / f"clone-{self.tag}"
        run_git(["clone", URL, str(dst)], self.work, self.env)
        self.assertEqual(run_git(["rev-parse", "HEAD"], dst, self.env).stdout, run_git(["rev-parse", "main"], self.src, self.env).stdout)
        run_git(["fsck", "--full"], dst, self.env)

    def test_a_pack_folder_that_is_gone_is_not_recorded_as_lost_by_a_clone_that_lacks_something(self):
        """W378 stays: the folder may come back from the trash, so nothing is written and no branch is called broken."""
        self.lose_the_folder("objects/pack2")
        shallow = self.work / f"shallow-{self.tag}"
        run_git(["clone", "-q", "--depth", "1", self.src.as_uri(), str(shallow)], self.work, self.env)
        lacking = init_repo(self.work / f"lacking-{self.tag}", self.env)
        outside = self.work / f"outside-{self.tag}"
        outside.mkdir()
        before = dict(self.files)
        for where in (shallow, lacking, outside):
            for extra in ((), ("--dry-run",)):
                with self.subTest(where=where.name, extra=extra):
                    told = self.repair(*extra, cwd=where, check=False)
                    self.assertNotEqual(told.returncode, 0)
                    self.assertIn("this one lacks refs/heads/main", told.stdout + told.stderr)
                    self.assertEqual(self.files, before, "nothing was written")

    def test_a_refusal_for_a_missing_folder_has_written_nothing(self):
        """The fence was put back first, and then the refusal said that nothing was changed (W490)."""
        self.lose_the_folder("lists2")
        del self.files[f"{REPO}/.git-lock.json"]
        before = dict(self.files)
        told = self.repair(check=False)
        self.assertNotEqual(told.returncode, 0)
        self.assertIn("nothing was changed", told.stdout + told.stderr)
        self.assertEqual(self.files, before)

    def test_a_missing_list_folder_and_large_file_folder_are_named_together(self):
        """One at a time, the person restored a folder and was then sent back for the next one."""
        self.damaged_index_over((f"{'ab' * 32}-1-deadbeef", b"aaaa"))
        for folder in ("lists2", "payload2"):
            self.lose_the_folder(folder)
            self.stub.dirs[self.rid] = {d for d in self.stub.dirs.get(self.rid, set()) if folder not in d}
        with self.assertRaisesRegex(repair2.FolderGone, "/lists2 and .*/payload2"):
            repair2.repair(self.client, self.rid, REPO)

    def take_the_pack_folder(self) -> "dict[str, bytes]":
        """The pack folder deleted by hand, as on a real server (a folder made empty is there); returns what was in it."""
        self.stub.explicit_dirs = True
        self.addCleanup(setattr, self.stub, "explicit_dirs", False)
        saved = {n: b for n, b in self.files.items() if n.startswith(f"{REPO}/objects/pack2/")}
        self.lose_the_folder("objects/pack2")
        self.stub.dirs[self.rid] = {d for d in self.stub.dirs.get(self.rid, set()) if "objects/pack2" not in d}
        return saved

    def nothing_was_recorded_as_lost(self, saved: "dict[str, bytes]", packs: "tuple[repolog.Pack, ...]") -> None:
        """Another clone, which lacks the history, is still refused; and once the folder is back the repository is whole."""
        self.assertIsNone(self.client.list_dir_checked(self.rid, f"{REPO}/objects/pack2", fresh=True), "an empty folder there would be taken for every pack lost")
        self.assertEqual([d for d in self.stub.dirs.get(self.rid, set()) if "pack2-repair" in d], [], "this run's own folder is taken away")
        told = self.repair(cwd=init_repo(self.work / f"lacking-{self.tag}", self.env), check=False)
        self.assertIn("this one lacks refs/heads/main", told.stdout + told.stderr)
        self.assertEqual((self.head().state.packs, self.head().state.broken), (packs, ()))
        self.files.update(saved)
        self.stub.listing_cache.clear()
        dst = self.work / f"clone-{self.tag}"
        run_git(["clone", "-q", URL, str(dst)], self.work, self.env)
        run_git(["fsck", "--full"], dst, self.env)

    def test_a_repair_that_dies_before_it_has_the_packs_leaves_no_empty_folder(self):
        """Review of W490: the folder was made first, a corrupt object stopped the run, and the next clone recorded every branch as lost."""
        packs = self.head().state.packs
        saved = self.take_the_pack_folder()
        blob = run_git(["rev-parse", "main:b.txt"], self.src, self.env).stdout.strip()
        loose = self.src / ".git" / "objects" / blob[:2] / blob[2:]
        os.chmod(loose, 0o666)
        loose.write_bytes(b"junk")
        self.assertNotEqual(self.repair(check=False).returncode, 0)
        self.nothing_was_recorded_as_lost(saved, packs)

    def in_the_clone(self):
        """``repair`` run in this process, in the clone that has everything."""
        with patch.dict(os.environ, {"GIT_DIR": str(self.src / ".git")}):
            return repair2.repair(self.client, self.rid, REPO)

    def test_an_upload_that_fails_leaves_no_folder_either(self):
        packs = self.head().state.packs
        saved = self.take_the_pack_folder()
        real = SeafileClient.upload_file

        def upload(client, repo_id, folder, name, *a, **k):
            if name.endswith(".pack"):
                raise SeafileAPIError("Out of quota")
            return real(client, repo_id, folder, name, *a, **k)

        with patch.object(SeafileClient, "upload_file", upload), self.assertRaisesRegex(SeafileAPIError, "Out of quota"):
            self.in_the_clone()
        self.nothing_was_recorded_as_lost(saved, packs)

    def test_a_folder_that_comes_back_while_repair_uploads_is_taken_as_it_is(self):
        packs = self.head().state.packs
        saved = self.take_the_pack_folder()
        real = repair2.push2.upload_pack

        def upload(*a, **k):
            self.files.update(saved)          # taken back from the trash just now
            self.stub.listing_cache.clear()
            return real(*a, **k)

        with patch.object(repair2.push2, "upload_pack", upload):
            self.assertIn("nothing to repair", self.in_the_clone())
        self.assertEqual(self.head().state.packs, packs)

    def test_a_lost_answer_to_the_move_is_settled_by_the_listing(self):
        self.take_the_pack_folder()
        real = SeafileClient.move_entries

        def lost(client, *a, **k):
            real(client, *a, **k)
            raise SeafileAPIError("timed out")

        with patch.object(SeafileClient, "move_entries", lost):
            self.assertTrue(self.in_the_clone().succeeded)
        self.take_the_pack_folder()
        with patch.object(SeafileClient, "move_entries", side_effect=SeafileAPIError("refused")), self.assertRaisesRegex(repair2.CannotTell, "did not arrive.*refused"):
            self.in_the_clone()
        self.assertEqual([n for n in self.files if "/grs-tmp/" in n], [], "this run's own folder is taken away")
        self.assertEqual(self.head().state.broken, ())

    def test_a_file_that_is_not_ours_in_the_folder_does_not_hide_that_the_packs_arrived(self):
        self.take_the_pack_folder()
        real = SeafileClient.move_entries

        def beside(client, *a, **k):
            real(client, *a, **k)
            self.files[f"{REPO}/objects/pack2/notes.txt"] = b"mine"
            self.stub.listing_cache.clear()

        with patch.object(SeafileClient, "move_entries", beside):
            self.assertTrue(self.in_the_clone().succeeded)

    def test_a_folder_that_comes_back_at_the_move_leaves_no_numbered_folder(self):
        """W507: the server answers 200 and stores ``pack2 (1)`` (measured on CE 13.0.29)."""
        packs = self.head().state.packs
        saved = self.take_the_pack_folder()
        real, there = SeafileClient.move_entries, []

        def late(client, *a, **k):
            self.files.update(saved)
            self.stub.listing_cache.clear()
            real(client, *a, **k)
            there.extend(n for n in self.files if "/objects/pack2 (1)/" in n)

        with patch.object(SeafileClient, "move_entries", late), self.assertRaisesRegex(repair2.CannotTell, "a folder of that name came back"):
            self.in_the_clone()
        self.assertTrue(there, "setup: the server numbered the folder")
        self.assertEqual([n for n in self.files if "pack2 (1)" in n or "/grs-tmp/" in n], [])
        self.assertEqual({n: self.files.get(n) for n in saved}, saved)
        self.assertIn("nothing to repair", self.in_the_clone())
        self.assertEqual(self.head().state.packs, packs)

    def test_a_killed_repair_leaves_a_folder_that_doctor_names(self):
        self.take_the_pack_folder()
        with patch.object(SeafileClient, "move_entries", side_effect=KeyboardInterrupt), patch.object(SeafileClient, "remove_leftover"), self.assertRaises(KeyboardInterrupt):
            self.in_the_clone()
        left = [n for n in self.files if "/grs-tmp/" in n]
        self.assertTrue(left, "setup: the run was killed before it could clean up")
        self.assertTrue(self.in_the_clone().succeeded)
        said = [text for level, text in doctor2.check(self.client, self.rid, REPO) if level == "warn" and "/grs-tmp/" in text]
        self.assertEqual(len(said), 1, said)

    def test_a_clone_without_the_history_of_a_broken_branch_does_not_stand_in_for_the_folder(self):
        """Review of W490: a branch recorded as broken was not asked for, so with every branch broken any folder would do, and the good pack was taken out of use."""
        self.lose_the_newest_pack()
        lacking = init_repo(self.work / f"lacking-{self.tag}", self.env)
        self.repair(cwd=lacking, check=False)
        state = self.head().state
        self.assertTrue(state.broken and state.packs, "one pack is lost for good and one is left")
        self.take_the_pack_folder()
        self.assertIn("could not be read", self.repair(cwd=lacking, check=False).stderr)
        self.assertEqual(self.head().state, state)

    def test_a_repair_stopped_after_the_rename_does_not_let_another_clone_record_the_loss(self):
        """Second review of W490: the folder was there again, with packs no entry names, and a clone that lacks the history took every named pack for lost."""
        packs = self.head().state.packs
        saved = self.take_the_pack_folder()
        with patch.object(lists2, "write_lists", side_effect=SeafileAPIError("connection lost")), self.assertRaisesRegex(SeafileAPIError, "connection lost"):
            self.in_the_clone()
        told = self.repair(cwd=init_repo(self.work / f"lacking-{self.tag}", self.env), check=False)
        self.assertIn("none of the packfiles the log names", told.stdout + told.stderr)
        self.assertEqual((self.head().state.packs, self.head().state.broken), (packs, ()))
        self.assertTrue(self.in_the_clone().succeeded, "a clone that has everything goes on from there")
        self.assertEqual(self.head().state.broken, ())
        self.files.update(saved)

    def test_a_pack_that_comes_back_after_it_was_recorded_as_lost_is_used_again(self):
        """Second review: a clone that lacks the history recorded the branch as broken, and bringing the file back from the trash changed nothing."""
        self.forget_the_originals()
        name = self.head().state.packs[-1].name
        saved = {k: self.files.pop(k) for k in list(self.files) if k.startswith(f"{REPO}/objects/pack2/{name[:-5]}")}
        self.stub.listing_cache.clear()
        lacking = init_repo(self.work / f"lacking-{self.tag}", self.env)
        self.repair(cwd=lacking, check=False)
        self.assertTrue(self.head().state.broken)
        self.files.update(saved)
        self.stub.listing_cache.clear()
        self.repair(cwd=lacking)
        self.assertEqual(self.head().state.broken, ())
        dst = self.work / f"clone-{self.tag}"
        run_git(["clone", "-q", URL, str(dst)], self.work, self.env)
        run_git(["fsck", "--full"], dst, self.env)

    def test_no_branch_is_recorded_as_broken_over_a_list_of_damaged_packs_that_did_not_come(self):
        """The packs are found without their list since W736; that the list was not read must still stop the repair, as for the other kinds (W733)."""
        self.lose_the_newest_pack()
        self.repair()          # in the clone that has everything
        damaged = {r.name for r in self.head().state.retired if r.kind == "damaged"}
        self.assertTrue(damaged)
        self.assertEqual(self.head().state.broken, ())
        self.lose_the_newest_pack()
        self.stub.listing_cache.clear()
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(init_repo(self.work / f"lacking-{self.tag}", self.env))
        real, read = repair2._from_retired, lists2.read_list

        def not_now(client, repo_id, base, name, sha256):
            if name in damaged:
                raise SeafileAPIError("HTTP 503")
            return read(client, repo_id, base, name, sha256)

        def unread(*args):
            with patch.object(lists2, "read_list", not_now):
                return real(*args)
        with patch.object(repair2, "_from_retired", unread), self.assertRaisesRegex(upgrade2.UpgradeError, "a list of the packfiles taken out of use earlier could not be read"):
            repair2.repair(self.client, self.rid, REPO)
        self.assertEqual(self.head().state.broken, ())

    def test_a_damaged_pack_that_was_kept_hides_no_other(self):
        """Third review: the packs set aside earlier were added in one go with the sound ones, so a damaged one, or the room it takes, kept those from being used."""
        self.forget_the_originals()
        name = self.head().state.packs[-1].name
        saved = {k: self.files.pop(k) for k in list(self.files) if k.startswith(f"{REPO}/objects/pack2/{name[:-5]}")}
        self.stub.listing_cache.clear()
        lacking = init_repo(self.work / f"lacking-{self.tag}", self.env)
        self.repair(cwd=lacking, check=False)
        self.files.update(saved)
        bad = "pack-" + "0" * 40 + "-1-deadbeef.pack"          # sorts first
        self.files[f"{REPO}/objects/pack2/{bad}"] = b"not a pack at all"
        self.stub.listing_cache.clear()
        from dataclasses import replace
        listed = lists2.write_list(self.client, self.rid, REPO, "damaged", self.head().top + 1, [f"objects/pack2/{bad}"])
        repolog.commit(self.client, self.rid, REPO, lambda state: replace(state, retired=state.retired + (repolog.Retired(listed[0], listed[1], "damaged", 99),)), started_from=None)
        self.assertIn("passed over", self.repair(cwd=lacking).stdout)
        self.assertEqual(self.head().state.broken, ())

    def test_every_missing_folder_is_named_at_once_to_a_clone_that_lacks_something(self):
        self.lose_the_folder("lists2")
        self.take_the_pack_folder()
        told = self.repair(cwd=init_repo(self.work / f"lacking-{self.tag}", self.env), check=False)
        self.assertIn(f"{REPO}/objects/pack2 and {REPO}/lists2", told.stdout + told.stderr)

    def test_a_missing_large_file_folder_is_said_before_anything_is_written(self):
        """It was asked for only by the rebuild, after the fence and the retired lists had been written, and the refusal said that nothing was changed."""
        self.damaged_index_over((f"{'ab' * 32}-1-deadbeef", b"aaaa"))
        self.lose_the_folder("payload2")
        self.stub.dirs[self.rid] = {d for d in self.stub.dirs.get(self.rid, set()) if "payload2" not in d}
        self.files.pop(f"{REPO}/.git-lock.json")
        before = dict(self.files)
        with self.assertRaisesRegex(upgrade2.UpgradeError, "payload2 could not be read"):
            repair2.repair(self.client, self.rid, REPO)
        self.assertEqual(self.files, before)
        self.assertIn("payload2 could not be read", repair2.repair(self.client, self.rid, REPO, dry_run=True), "a dry run says it beside the rest")

    def test_the_same_wrong_page_twice_is_not_a_damaged_pack_or_list(self):
        """W495: the command that records the damage asked only whether two downloads were both wrong, and never at what size the file is listed."""
        page = b"<html>please sign in</html>"
        pack, listed = self.head().state.packs[0].name, self.head().state.retired[0].name
        real_file, real_bytes = SeafileClient.download_file_to, SeafileClient.get_file_bytes

        def to_disk(client, repo_id, path, dest, *a, **k):
            if not path.endswith(pack):
                return real_file(client, repo_id, path, dest, *a, **k)
            pathlib.Path(dest).write_bytes(page)
            return True

        def to_memory(client, repo_id, path, *a, **k):
            return page if path.endswith(listed) else real_bytes(client, repo_id, path, *a, **k)

        before = dict(self.files)
        for what, fake in (("download_file_to", to_disk), ("get_file_bytes", to_memory)):
            with self.subTest(what), patch.object(SeafileClient, what, fake), self.assertRaisesRegex(repair2.CannotTell, "run (repair|the command) again"):
                self.in_the_clone()
            self.assertEqual(self.files, before)

    def test_a_pack_cut_short_on_the_server_is_damaged(self):
        """The other side of it: the folder lists the short size too, so the file is what it is, and repair has a way on."""
        for size in (40, 0):
            with self.subTest(size=size):
                pack = self.head().state.packs[-1].name
                self.files[f"{REPO}/objects/pack2/{pack}"] = self.files[f"{REPO}/objects/pack2/{pack}"][:size]
                self.stub.listing_cache.clear()
                told = self.in_the_clone()
                self.assertIn("1 damaged packfile(s) were taken out of use and are kept", told)

    def test_copies_a_killed_rebuild_left_are_not_copied_again(self):
        """W379."""
        from git_remote_seafile import payload2
        a = "ab" * 32
        self.damaged_index_over((f"{a}-1-deadbeef", b"aaaa"), (f"{a}-9-0badc0de", b"aaaa"))
        self.repair()
        self.assertEqual(len(payload2.read_listing(self.client, self.rid, REPO, self.head().state.indexes).names[a]), 1)

    def test_an_old_large_file_on_its_way_out_is_not_listed_again(self):
        """W599 takes in what only the old folder holds; what a list there has retired is what a cleanup or the upgrade is done with."""
        from dataclasses import replace
        from git_remote_seafile import lists2, payload2
        a, b = "ab" * 32, "cd" * 32
        self.damaged_index_over((f"{b}-1-cafebabe", b"bbbb"))
        self.client.mkdir_p(self.rid, f"{REPO}/payload/objects/ab")
        self.client.upload_file(self.rid, f"{REPO}/payload/objects/ab", a, b"aaaa", replace=False)
        retired = lists2.retired(lists2.write_lists(self.client, self.rid, REPO, "retired", 0, [f"payload/objects/ab/{a}"]), "removed", 0)
        repolog.commit(self.client, self.rid, REPO, lambda state: replace(state, retired=state.retired + retired), started_from=None)
        self.repair()
        self.assertEqual(sorted(payload2.read_listing(self.client, self.rid, REPO, self.head().state.indexes).names), [b])

    def test_two_copies_of_one_name_and_size_with_different_contents_are_both_listed(self):
        """W608: one is damaged.  The one left out of the index was swept a month later, and it could be the whole one."""
        from git_remote_seafile import payload2
        a = "ab" * 32
        self.damaged_index_over((f"{a}-1-deadbeef", b"aaaa"), (f"{a}-9-0badc0de", b"aaxa"))
        self.repair()
        names = payload2.read_listing(self.client, self.rid, REPO, self.head().state.indexes).names[a]
        self.assertEqual({self.files[payload2.object_path(REPO, name)] for name in names}, {b"aaaa", b"aaxa"})

    def test_an_index_is_rebuilt_over_copies_under_new_names_and_the_old_objects_are_untouched(self):
        """Second review round A3: a repair never names a file that exists but that no entry names (its delete may be on its way)."""
        from git_remote_seafile import payload2
        a, b = "ab" * 32, "cd" * 32
        old = [(f"{a}-1-deadbeef", b"aaaa"), (f"{b}-1-cafebabe", b"bbbbbb")]
        self.damaged_index_over(*old)
        done = self.repair()
        self.assertIn("large-file index", done.stdout)
        state = self.head().state
        listing = payload2.read_listing(self.client, self.rid, REPO, state.indexes)
        self.assertEqual(sorted(listing.names), [a, b])
        for sha, size in ((a, 4), (b, 6)):
            (name,) = listing.names[sha]
            self.assertNotIn(name, [n for n, _ in old], "a fresh name, never the one that was there")
            self.assertEqual(len(self.files[f"{REPO}/payload2/{sha[:2]}/{name}"]), size)
            self.assertGreaterEqual(payload2.parse_name(name)[1], 1)
        for name, data in old:
            self.assertEqual(self.files[f"{REPO}/payload2/{name[:2]}/{name}"], data, "the old object was not touched")
        self.assertFalse([p for p in self.files if "/grs-tmp/" in p], "the run's staging folder holds nothing")
        self.assertTrue([r for r in state.retired if r.kind == "damaged"])

    def test_one_short_listing_leaves_nothing_out_of_a_rebuilt_index(self):
        """W791: one empty answer, and an object was named nowhere: `doctor` and the next `repair` said nothing."""
        from git_remote_seafile import payload2
        from git_remote_seafile.client import SeafileClient
        a, b = "ab" * 32, "cd" * 32
        real, before = SeafileClient.list_dir_checked, dict(self.files)
        for folder in (f"/{payload2.FOLDER}", f"/{payload2.FOLDER}/ab"):
            for at in (1, 2):
                with self.subTest(folder=folder, at=at):
                    self.files.clear()
                    self.files.update(before)
                    self.damaged_index_over((f"{a}-1-deadbeef", b"aaaa"), (f"{b}-1-cafebabe", b"bbbbbb"))
                    head, asked = self.head(), []

                    def short(client, repo_id, path, *args, at=at, folder=folder, asked=asked, **kwargs):
                        found = real(client, repo_id, path, *args, **kwargs)
                        asked += [path] if path.endswith(folder) else []
                        return [] if path.endswith(folder) and len(asked) == at else found
                    with unittest.mock.patch.object(SeafileClient, "list_dir_checked", short):
                        state = repair2._rebuild_indexes(self.client, self.rid, REPO, head, list(head.state.indexes)).state
                    self.assertGreaterEqual(len(asked), at)
                    self.assertEqual(sorted(payload2.read_listing(self.client, self.rid, REPO, state.indexes).names), [a, b])

    def test_an_object_the_upgrade_took_in_is_listed_again_though_the_old_copy_has_the_same_last_part(self):
        """Round 12, P2-1: the upgrade retires ``payload/objects/ab/<sha>`` and the live copy is ``payload2/ab/<sha>``: one last part, two files.  A rebuild that compared last parts listed none."""
        from dataclasses import replace
        from git_remote_seafile import lists2, payload2
        a = "ab" * 32
        self.damaged_index_over((a, b"aaaa"))
        retired = lists2.retired(lists2.write_lists(self.client, self.rid, REPO, "retired", 0, [f"payload/objects/{a[:2]}/{a}"]), "removed", 0)
        repolog.commit(self.client, self.rid, REPO, lambda state: replace(state, retired=state.retired + retired), started_from=None)
        done = self.repair()
        listing = payload2.read_listing(self.client, self.rid, REPO, self.head().state.indexes)
        self.assertEqual(sorted(listing.names), [a], "the live copy is listed again")
        self.assertIn("1 large-file object(s) are listed again", done.stdout)

    def test_a_retired_payload2_object_is_still_left_out_of_a_rebuild(self):
        """What a retired list names by its whole path (``payload2/ab/<name>``) is on its way out and is not listed again."""
        from dataclasses import replace
        from git_remote_seafile import lists2, payload2
        a, b = "ab" * 32, "cd" * 32
        old = [(f"{a}-1-deadbeef", b"aaaa"), (f"{b}-1-cafebabe", b"bbbbbb")]
        self.damaged_index_over(*old)
        retired = lists2.retired(lists2.write_lists(self.client, self.rid, REPO, "retired", 0, [f"payload2/{a[:2]}/{old[0][0]}"]), "removed", 0)
        repolog.commit(self.client, self.rid, REPO, lambda state: replace(state, retired=state.retired + retired), started_from=None)
        self.repair()
        listing = payload2.read_listing(self.client, self.rid, REPO, self.head().state.indexes)
        self.assertEqual(sorted(listing.names), [b])

    def test_a_rebuild_that_does_not_fit_the_quota_copies_nothing(self):
        """Round 12, P2-9: the take-in asks the quota before it copies (round 11, O5); the rebuild copied every object and a rerun on a full library piled up copies."""
        from unittest.mock import patch
        from git_remote_seafile import quota
        a, b = "ab" * 32, "cd" * 32
        self.damaged_index_over((f"{a}-1-deadbeef", b"aaaa"), (f"{b}-1-cafebabe", b"bbbbbb"))
        before = dict(self.files)
        with patch.object(quota, "account_quota", lambda client: (95, 100)), self.assertRaises(repair2.UpgradeError) as caught:
            repair2.repair(self.client, self.rid, REPO)
        self.assertIn("quota", str(caught.exception))
        self.assertEqual(self.files, before, "nothing was copied or written")

    def test_an_object_that_cannot_be_copied_stops_the_rebuild(self):
        from git_remote_seafile import repair2
        from git_remote_seafile.upgrade2 import UpgradeError
        a = "ab" * 32
        self.damaged_index_over((f"{a}-1-deadbeef", b"aaaa"))
        before = self.head().state.indexes
        with patch.object(SeafileClient, "copy_entries", lambda *args, **kw: False), self.assertRaisesRegex(UpgradeError, "the index was not rebuilt"):
            repair2.repair(self.client, self.rid, REPO)
        self.assertEqual(self.head().state.indexes, before)

    def test_a_list_that_is_listed_and_does_not_download_is_not_damage(self):
        from git_remote_seafile import payload2, repair2
        from dataclasses import replace
        name = f"{'ab' * 32}-1-deadbeef"
        self.client.mkdir_p(self.rid, f"{REPO}/payload2/ab")          # the object is there, so a rebuild that took the list for damaged would go through
        self.client.upload_file(self.rid, f"{REPO}/payload2/ab", name, b"aaaa", replace=False)
        listed = payload2.write_index(self.client, self.rid, REPO, self.head().top + 1, [name])
        repolog.commit(self.client, self.rid, REPO, lambda state: replace(state, indexes=state.indexes + (listed,)), started_from=None)
        self.stub.faults["raw_404_on"] = listed.name
        with self.assertRaisesRegex(repair2.CannotTell, "is listed but could not be read"):
            repair2.repair(self.client, self.rid, REPO)
        self.assertEqual(self.head().state.indexes[-1].name, listed.name, "nothing was rebuilt")

    def test_a_rebuild_beside_an_unread_retired_list_looks_again_or_stops(self):
        """What such a list names may be on its way out: adopting it unread would bring a file into use that a cleanup is about to delete."""
        from git_remote_seafile import repair2
        self._merged()
        before = dict(self.files)
        for forgotten, answer in ((True, repair2._Moved), (False, repair2.UpgradeError)):
            with self.subTest(forgotten=forgotten), patch.object(repair2.lists2, "read_list", side_effect=SeafileAPIError("HTTP 503")), \
                    patch.object(repair2, "_no_longer_named", return_value=forgotten), self.assertRaises(answer):
                repair2._rebuild_indexes(self.client, self.rid, REPO, self.head(), [])
        self.assertEqual(self.files, before)

    def test_a_retired_list_that_is_gone_stops_gc_until_repair_sets_it_aside(self):
        """Review of the classes D, I, N, T (W156): every ``gc`` refused for good, and ``repair`` said there was nothing to repair."""
        from git_remote_seafile import gc2, repair2
        self._merged()
        self.stub.dirs.setdefault(self.rid, set()).add(f"{REPO}/lists2")          # a server keeps a folder whose last file goes
        for item in self.head().state.retired:
            del self.files[f"{REPO}/lists2/{item.name}"]
        stopped = gc2.gc(self.client, self.rid, REPO)
        self.assertRegex("".join(stopped.notes), "a retired list could not be read, .*is missing or is not the one the log records.*git-remote-seafile repair <url>")
        kept = dict(self.files)
        said = repair2.repair(self.client, self.rid, REPO, dry_run=True)
        self.assertIn("retired list(s) cannot be read", said)
        self.assertEqual(self.files, kept, "a dry run changes nothing")
        said = repair2.repair(self.client, self.rid, REPO)
        self.assertIn("could not be read and were set aside", said)
        self.assertEqual([r.kind for r in self.head().state.retired], ["damaged"])
        after = gc2.gc(self.client, self.rid, REPO)
        self.assertFalse(any("could not be read" in note for note in (after.notes or [])), after.notes)
        import time
        swept = gc2.Report()
        repolog.commit(self.client, self.rid, REPO, lambda state: state, started_from=None)          # an entry to raise the floor over
        gc2.sweep(self.client, self.rid, REPO, swept, now=time.time() + 400 * gc2.DAY)
        self.assertTrue(any("are never swept" in line for line in (swept.waiting or [])), f"a guard that leaves orphans is said (round 9): {swept}")

    def test_a_merge_that_meets_a_newer_repository_stops_and_says_it(self):
        """Round 9 (Opus): gc's ``except RuntimeError`` turned every log refusal into a Note and went on."""
        from git_remote_seafile import gc2

        def refuses(*args, **kwargs):
            raise repolog.NewerFormat("a newer writer")

        with patch.object(repolog, "commit", refuses), self.assertRaises(repolog.NewerFormat):
            gc2.merge_small(self.client, self.rid, REPO, gc2.Report(), threshold=1, freeze_bytes=10**12, max_pack_bytes=None, say=lambda t: None)

    def test_a_retired_list_that_cannot_be_read_is_said(self):
        from git_remote_seafile import repair2
        from git_remote_seafile.client import SeafileAPIError
        self._merged()
        self.lose_the_newest_pack()
        said: "list[str]" = []
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.src)

        def refuses(*args, **kwargs):
            raise SeafileAPIError("HTTP 500")          # the files are fine (the set-aside check passes them); only this read fails

        with patch.object(repair2.lists2, "read_list", refuses):
            repair2.repair(self.client, self.rid, REPO, say=said.append)
        self.assertTrue(any("a retired list could not be read" in line for line in said), said)

    def test_a_name_a_retired_list_still_names_is_not_copied(self):
        from git_remote_seafile import payload2
        a = "ab" * 32
        name = f"{a}-1-deadbeef"
        self.damaged_index_over((name, b"aaaa"))
        from dataclasses import replace
        listed = lists2.write_list(self.client, self.rid, REPO, "removed", self.head().top + 1, [f"payload2/{a[:2]}/{name}"])
        repolog.commit(self.client, self.rid, REPO, lambda state: replace(state, retired=state.retired + (repolog.Retired(listed[0], listed[1], "removed", 99),)), started_from=None)
        self.repair()
        self.assertEqual(payload2.read_listing(self.client, self.rid, REPO, self.head().state.indexes).names, {})

    def _merged(self) -> None:
        from git_remote_seafile import gc2
        gc2.merge_small(self.client, self.rid, REPO, gc2.Report(), threshold=1, freeze_bytes=10**12, max_pack_bytes=None, say=lambda t: None)

    def _repair_refused_outside_a_clone(self) -> None:
        outside = self.work / f"outside-{self.tag}"
        outside.mkdir()
        entries = {k for k in self.files if "/log/" in k}
        done = self.repair(cwd=outside, check=False)
        self.assertNotEqual(done.returncode, 0, done.stdout)
        self.assertEqual({k for k in self.files if "/log/" in k}, entries, "nothing was written to the log")

    def test_a_list_that_is_being_deleted_is_a_source_while_its_packs_are_there(self):
        """What it holds is read, checked and packed again under a new name, so the delete that is on its way takes nothing from it."""
        self._merged()
        repolog.commit(self.client, self.rid, REPO, lambda s: replace(s, retired=tuple(replace(r, kind="deleting") for r in s.retired)), started_from=None)
        self.lose_the_newest_pack()
        outside = self.work / f"outside-{self.tag}"
        outside.mkdir()
        self.assertIn("Took the missing objects of 1 ref(s)", self.repair(cwd=outside).stdout)
        self.assertEqual(self.head().state.broken, ())

    def test_retired_packs_that_do_not_fit_on_disk_are_not_downloaded(self):
        from unittest.mock import patch

        from git_remote_seafile import repair2, scratch
        self._merged()
        self.lose_the_newest_pack()
        answers = iter([None, "it needs more room"])
        said: "list[str]" = []
        self.addCleanup(os.chdir, os.getcwd())          # in process, repair asks git about the current folder: this test's clone, never the checkout (shallow on one CI leg)
        os.chdir(self.src)
        with patch.object(scratch, "scratch_shortfall", lambda needed, where=None: next(answers, "it needs more room")):
            before, named = len(self.stub.log), {p.name for p in self.head().state.packs}
            repair2.repair(self.client, self.rid, REPO, say=said.append)
        fetched = {m.group(0) for _verb, path in self.stub.log[before:] for m in [re.search(r"pack-[0-9a-f-]+\.pack", path)] if m and "/dir/" not in path}
        self.assertLessEqual(fetched, named | {p.name for p in self.head().state.packs}, "a retired pack was downloaded")
        self.assertTrue(any("retired packfiles are not looked through" in line for line in said), said)

    def test_only_the_largest_retired_packs_are_left_out_when_the_disk_is_small(self):
        from git_remote_seafile import repair2, scratch
        looked: "list[str]" = []
        with unittest.mock.patch.object(scratch, "scratch_shortfall", lambda needed, where=None: "no room" if needed >= scratch.scratch_needed(1000, read_back=0) else None), \
                unittest.mock.patch.object(upgrade2._Walk, "add", lambda walk, folder, packs, idx: looked.extend(packs)):
            with tempfile.TemporaryDirectory() as tmp:
                said: "list[str]" = []
                repair2._walk_of_retired(self.client, self.rid, "/f", self.head().state, {}, {"small": 10, "huge": 5000}, {}, pathlib.Path(tmp), [], repair2._Run(), said.append)
        self.assertEqual((looked, len(said)), (["small"], 1), said)
        self.assertIn("1 of the 2 retired packfiles are not looked through", said[0])

    def test_retired_packs_that_do_not_make_a_branch_whole_repair_nothing(self):
        self._merged()
        commit_file(self.src, "c.txt", "three\n", "third", self.env)          # in no retired pack
        run_git(["push", "origin", "main"], self.src, self.env)
        self.lose_the_newest_pack()
        self._repair_refused_outside_a_clone()

    def test_a_ref_someone_pushed_while_repair_looked_stays_recorded_as_broken(self):
        from dataclasses import replace
        from unittest.mock import patch

        from git_remote_seafile import repair2
        repolog.commit(self.client, self.rid, REPO, lambda s: replace(s, broken=("refs/heads/main",)), started_from=None)
        older = run_git(["rev-parse", "main~1"], self.src, self.env).stdout.strip()
        real = repair2.Walk.incomplete

        def push_meanwhile(walk, refs):
            repolog.commit(self.client, self.rid, REPO, lambda s: replace(s, refs={**s.refs, "refs/heads/main": older}), started_from=None)
            return real(walk, refs)

        with patch.object(repair2.Walk, "incomplete", push_meanwhile):
            repair2.repair(self.client, self.rid, REPO)
        self.assertEqual(self.head().state.broken, ("refs/heads/main",), "what was not looked at is not cleared")

    def test_an_index_that_the_server_fails_to_give_is_not_damage(self):
        from unittest.mock import patch

        from git_remote_seafile import repair2
        from git_remote_seafile.client import SeafileAPIError
        listed = self.damaged_index_over((f"{'ab' * 32}-1-deadbeef", b"aaaa"))
        real = SeafileClient.get_file_bytes
        before = dict(self.files)

        def bad_gateway(client, repo_id, path, *a, **k):
            if path.endswith(listed.name):
                raise SeafileAPIError("HTTP 502")
            return real(client, repo_id, path, *a, **k)

        with patch.object(SeafileClient, "get_file_bytes", bad_gateway), self.assertRaises(repair2.CannotTell):
            repair2.repair(self.client, self.rid, REPO)
        self.assertEqual(self.files, before, "nothing was changed")

    def test_a_healthy_repository_has_nothing_to_repair_and_nothing_changes(self):
        before = dict(self.files)
        done = self.repair()
        self.assertIn("nothing to repair", done.stdout)
        self.assertEqual(self.files, before)

    def test_a_lost_pack_is_replaced_from_the_clone_and_the_old_name_is_kept_as_damaged(self):
        lost = self.lose_the_newest_pack()
        done = self.repair()
        self.assertIn("Repaired", done.stdout)
        state = self.head().state
        self.assertNotIn(lost, [p.name for p in state.packs])
        damaged = [r for r in state.retired if r.kind == "damaged"]
        self.assertEqual(len(damaged), 1)
        self.assertIn(f"objects/pack2/{lost}", lists2.read_list(self.client, self.rid, REPO, damaged[0].name, damaged[0].sha256))
        dst = self.work / f"clone-{self.tag}"
        run_git(["clone", URL, str(dst)], self.work, self.env)
        self.assertEqual(run_git(["rev-parse", "HEAD"], dst, self.env).stdout.strip(), run_git(["rev-parse", "main"], self.src, self.env).stdout.strip())
        run_git(["fsck", "--connectivity-only"], dst, self.env)

    def test_it_deletes_nothing(self):
        self.lose_the_newest_pack()
        before = set(self.files)
        self.repair()
        self.assertEqual(before - set(self.files), set(), "nothing was removed")

    def test_a_dry_run_changes_nothing_and_says_what_is_wrong(self):
        self.lose_the_newest_pack()
        before = dict(self.files)
        done = self.repair("--dry-run", check=False)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("missing or damaged", done.stdout)
        self.assertEqual(self.files, before)

    def test_a_shallow_clone_is_refused_and_uploads_nothing(self):
        """fable-B1 / gemini-4-hydrogen-2-B2: from a depth-1 clone the pack held the tip without its parents, verified, and the run said
        "repaired" with the ref still broken."""
        self.lose_the_newest_pack()
        shallow = self.work / f"shallow-{self.tag}"
        subprocess.run(["git", "clone", "-q", "--depth", "1", self.src.as_uri(), str(shallow)], check=True, capture_output=True)
        run_git(["remote", "add", "seafile", URL], shallow, self.env)
        before = dict(self.files)
        done = self.repair(cwd=shallow, check=False)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("shallow", done.stderr)
        self.assertEqual(self.files, before, "nothing was uploaded")

    def test_a_pack_with_other_bytes_of_the_right_length_is_damaged_too(self):
        pack = self.head().state.packs[-1].name
        path = f"{REPO}/objects/pack2/{pack}"
        self.files[path] = b"x" * len(self.files[path])
        self.repair()
        self.assertNotIn(pack, [p.name for p in self.head().state.packs])

    def test_a_clone_that_lacks_the_objects_says_which_refs_stay_broken(self):
        self.lose_the_newest_pack()
        other = init_repo(self.work / f"empty-{self.tag}", self.env)
        done = self.repair(cwd=other, check=False)
        self.assertIn("Not repaired", done.stdout)
        self.assertEqual(done.returncode, 1, "a branch that still cannot be read is not a success")
        self.assertTrue(self.head().state.broken)

    def test_r01_repair_uploads_pack_even_if_scandir_fails_on_staging(self):
        self.lose_the_newest_pack()
        real_glob = pathlib.Path.glob

        def broken_glob(self_path, pattern):
            if "grs-repair-" in str(self_path):
                raise PermissionError(13, "denied")
            return real_glob(self_path, pattern)

        with patch.object(pathlib.Path, "glob", broken_glob):
            self.in_the_clone()
        self.assertEqual(self.head().state.broken, ())
        dst = self.work / f"clone-r01-{self.tag}"
        run_git(["clone", URL, str(dst)], self.work, self.env)
        self.assertEqual(run_git(["rev-parse", "HEAD"], dst, self.env).stdout.strip(), run_git(["rev-parse", "main"], self.src, self.env).stdout.strip())

    def test_it_needs_a_repository_in_format_2(self):
        done = run_helper(["repair", "seafile://testlib/nothing-here"], self.src, self.env, check=False)
        self.assertNotEqual(done.returncode, 0)

    def test_one_failed_download_of_a_good_pack_changes_nothing(self):
        from git_remote_seafile import repair2
        head = self.head()
        before = dict(self.files)
        self.stub.faults["download_502"] = 1
        real = SeafileClient.download_file_to

        def flaky(self_, *a, **k):
            if not getattr(flaky, "done", False):
                flaky.done = True                                                  # type: ignore[attr-defined]
                raise repair2.SeafileAPIError("HTTP 502")
            return real(self_, *a, **k)

        SeafileClient.download_file_to = flaky                                     # type: ignore[method-assign]
        try:
            with self.assertRaises(repair2.CannotTell):
                repair2.repair(self.client, self.rid, REPO)
        finally:
            SeafileClient.download_file_to = real                                  # type: ignore[method-assign]
        self.assertEqual(self.head().seq, head.seq, "no entry was written")
        self.assertEqual(self.files, before)

    def test_a_pack_that_is_really_gone_is_absent_and_replaced_as_before(self):
        self.lose_the_newest_pack()
        done = self.repair()
        self.assertIn("Repaired", done.stdout)

    def test_unreadable_aside_folder_does_not_abort_repair_when_clone_has_history(self):
        from git_remote_seafile import repair2, upgrade2
        self.lose_the_newest_pack()
        real_packs = upgrade2._packs

        def flaky_packs(client, rid, folder, say):
            if folder.endswith(upgrade2.ASIDE):
                raise repair2.SeafileAPIError("HTTP 500")
            return real_packs(client, rid, folder, say)

        with unittest.mock.patch.object(upgrade2, "_packs", side_effect=flaky_packs):
            done = self.repair()
        self.assertIn("Repaired", done.stdout)


if __name__ == "__main__":
    unittest.main()
