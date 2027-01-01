"""A library restore that overtakes a first push or a first snapshot, and large files that are lost with their index: following the printed advice ends in a repository that can be restored.

The repository goes back to nothing while the command runs, so the entry it then writes names files that are gone, and their folders with them.
"""

from __future__ import annotations

import hashlib
import pathlib
import sys
import time
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import format1  # noqa: E402
import two_writer_sweep as sweep  # noqa: E402
from e2e_harness import commit_file, init_repo, run_git, run_helper  # noqa: E402

from git_remote_seafile import doctor2, gc2, payload2  # noqa: E402
from git_remote_seafile.client import SeafileClient  # noqa: E402
from git_remote_seafile.lfs import LFSTransferAgent  # noqa: E402


class AFirstCommandOvertakenByARestore(unittest.TestCase):
    """W490: the push and the snapshot say to run repair, and repair refused for the folders that had gone."""

    def overtaken(self, pair: str) -> None:
        ran, found = sweep.run_pair(pair, only=lambda request: f"/upload-link/?p={sweep.REPO}/log/" in request)
        self.assertGreater(ran, 0, "setup: no point was run")
        self.assertEqual(found, [])

    def test_a_push(self):
        self.overtaken("first/put_back")

    def test_a_snapshot_with_a_large_file(self):
        self.overtaken("first_snapshot/put_back")


class ARepositoryInsideAnother(unittest.TestCase):
    def test_is_not_begun_in_a_folder_the_outer_one_keeps_its_files_in(self):
        """W669: one in ``refs`` stopped every push to the outer one, and the advice was to remove the inner one's files."""
        w = sweep.World()
        self.addCleanup(w.close)
        src = init_repo(w.work / "src", w.env)
        commit_file(src, "a.txt", "a", "one", w.env)
        run_git(["push", sweep.URL, "main"], src, w.env)
        before = dict(w.files)
        for inside in ("refs", "refs/heads/x", "objects/pack2", "log/0", "grs-tmp/0-x"):
            with self.subTest(inside):
                done = run_git(["push", f"{sweep.URL}/{inside}", "main"], src, w.env, check=False)
                self.assertNotEqual(done.returncode, 0)
                self.assertIn("is inside the repository at", done.stderr)
                self.assertEqual(w.files, before)
        data = w.work / "data"
        data.mkdir()
        (data / "big.bin").write_bytes(b"x" * 300_000)
        vault = w.work / "data-vault"
        run_git(["init", "-q", str(vault)], w.work, w.env)
        run_git(["symbolic-ref", "HEAD", "refs/heads/snapshot"], vault, w.env)
        run_git(["config", "snapshot.payload", "100000"], vault, w.env)
        for args in ((), ("--dry-run",)):
            snapped = w.snapshot_tool(str(data), "--vault", str(vault), "--remote", f"{sweep.URL}/refs/vault", *args, who="src")
            self.assertNotEqual(snapped.returncode, 0)
            self.assertIn("is inside the repository at", snapped.stdout + snapped.stderr)
        agent, said = LFSTransferAgent(w.client, w.rid, f"{sweep.REPO}/refs/inner"), []
        agent._send_json = said.append
        agent.handle_upload({"event": "upload", "oid": hashlib.sha256(b"x" * 300_000).hexdigest(), "size": 300_000, "path": str(data / "big.bin")})
        self.assertIn("is inside the repository at", said[-1]["error"]["message"])
        self.assertEqual(w.files, before)          # the large files go up before the push that is refused: they stopped the outer one as well
        w.files[f"{sweep.REPO}/store/.seafile-store"] = b"{}"
        for inside in ("pending", "layers/0", "staging/" + "ab" * 32, "blobs/ab"):          # W767: a store reads, counts or empties these by itself
            with self.subTest(inside):
                done = run_git(["push", f"{sweep.URL}/store/{inside}", "main"], src, w.env, check=False)
                self.assertNotEqual(done.returncode, 0)
                self.assertIn("is inside the sfblob store at", done.stderr)
        run_git(["push", f"{sweep.URL}/other", "main"], src, w.env)          # beside its files, as before
        run_git(["push", f"{sweep.URL}/pending/x", "main"], src, w.env)          # the name alone is no reason
        run_git(["push", sweep.URL, "main:second"], src, w.env)

    def test_format2_without_refs_blocks_taken_here_and_refuse_another(self):
        """W826: a format-2 repository has ``log/`` and no ``refs/`` folder; ``taken_here`` and ``fence2.refuse_another`` must still see it."""
        from git_remote_seafile import doctor2, fence2
        w = sweep.World()
        self.addCleanup(w.close)
        w.files["/myrepo/log/000/0000000001"] = b"{}"
        w.files["/myrepo/objects/pack2/pack-1.pack"] = b"PACK"
        w.files["/myrepo/lists2/list-1"] = b"{}"
        w.files["/myrepo/payload2/ab/cd"] = b"x"
        w.files["/myrepo/grs-tmp/0-x"] = b""
        w.files["/myrepo/refs.pre2-1/heads/main"] = b"0" * 40
        w.files["/myproject/log/2026/a.txt"] = b"plain log dir"
        for sub in ("/myrepo/log", "/myrepo/log/000", "/myrepo/objects", "/myrepo/objects/pack2", "/myrepo/lists2", "/myrepo/payload2", "/myrepo/grs-tmp", "/myrepo/refs.pre2-1"):
            with self.subTest(sub=sub):
                self.assertIn("is inside the repository at /myrepo", doctor2.taken_here(w.client, w.rid, sub) or "")
        self.assertIsNone(doctor2.taken_here(w.client, w.rid, "/myproject/log/2026"))
        with self.assertRaises(fence2.HoldsAnother):
            fence2.refuse_another(w.client, w.rid, w.client.list_dir(w.rid, "/myrepo", fresh=True), "/myrepo")


class ARepositoryThatIsAlreadyInsideAnother(unittest.TestCase):
    """From before W669, or moved there: another repository or a store in a folder that the outer one keeps for its own files."""

    def setUp(self) -> None:
        self.w = w = sweep.World()
        self.addCleanup(w.close)
        self.src = init_repo(w.base / "src", w.env)
        commit_file(self.src, "a.txt", "a", "one", w.env)
        run_git(["push", sweep.URL, "main"], self.src, w.env)
        run_git(["push", f"{sweep.URL}-inner", "main"], self.src, w.env)
        run_git(["push", sweep.URL, "main:other"], self.src, w.env)          # a later entry, so that what started at entry 0 comes below the floor
        self.client = SeafileClient(server_url=w.stub.base_url, token="e2e-token")
        self.rid = self.client.get_repo_id("testlib")

    def put(self, place: str, *, store: bool = False) -> "dict[str, bytes]":
        files = self.w.files
        inner = {".seafile-store": b"{}"} if store else {k[len(sweep.REPO) + 6:]: v for k, v in files.items() if k.startswith(f"{sweep.REPO}-inner/")}
        added = {f"{sweep.REPO}/{place}{rest if store is False else '/' + rest}": data for rest, data in inner.items()}
        files.update(added)
        self.w.stub.listing_cache.clear()
        return added

    def test_a_cleanup_does_not_delete_it_with_the_old_branches(self):
        """W674: the folder of an upgrade's old branches goes whole."""
        added = self.put("refs.pre2-0-abcd/x")
        report = gc2.Report()
        self.assertFalse(gc2._delete(self.client, self.rid, f"{sweep.REPO}/refs.pre2-0-abcd/", report, before=lambda: None))
        self.assertIn("Remove none of its files", " ".join(report.notes))
        self.assertLessEqual(added.items(), self.w.files.items())

    def test_a_cleanup_does_not_delete_it_with_the_folder(self):
        """W674: judged by the name of the folder alone; the clone of it was then empty, with exit 0."""
        for place, store in (("grs-tmp/0-work", False), ("grs-tmp/0-deep/er/x", False), ("grs-tmp/0-store", True)):
            with self.subTest(place):
                added = self.put(place, store=store)
                said = [text for _level, text in doctor2.check(self.client, self.rid, sweep.REPO)]
                self.assertTrue(any("is another repository or sfblob store" in text for text in said), said)
                self.assertFalse(any("you may delete them" in text for text in said), said)
                for days in (0, 100, 200):
                    report = gc2.gc(self.client, self.rid, sweep.REPO, now=time.time() + days * 86400)
                self.assertTrue(any("was not deleted" in note and "Remove none of its files" in note for note in report.notes or []), report.notes)
                self.assertLessEqual(added.items(), self.w.files.items())
                for name in added:
                    del self.w.files[name]

    def test_branches_with_the_names_of_its_folders_are_no_repository(self):
        """Review of W669: ``upgrade`` of a 0.10 repository with ``fix/refs/a`` and ``fix/objects/x`` said to move their folder away."""
        w = self.w
        names = ["refs/heads/main", "refs/heads/fix/refs/a", "refs/heads/fix/objects/x"]
        for name in names[1:]:
            run_git(["branch", name[11:]], self.src, w.env)
        format1.push(self.client, self.rid, "/old", self.src, w.env, names)
        done = run_helper(["upgrade", "seafile://testlib/old", "--yes", "--no-backup"], self.src, w.env, check=False)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertTrue(any(name.startswith("/old/refs.pre2-") for name in w.files))
        commit_file(self.src, "c.txt", "c", "three", w.env)
        run_git(["push", "seafile://testlib/old", "main"], self.src, w.env)
        for days in (0, 100, 200):
            gc2.gc(self.client, self.rid, "/old", now=time.time() + days * 86400)
        self.assertFalse([name for name in w.files if name.startswith("/old/refs.pre2-")])

    def test_what_a_dead_writer_left_is_still_deleted(self):
        self.w.files[f"{sweep.REPO}/grs-tmp/0-abcd/{'a' * 64}"] = b"x"
        self.w.stub.listing_cache.clear()
        for days in (0, 100, 200):
            gc2.gc(self.client, self.rid, sweep.REPO, now=time.time() + days * 86400)
        self.assertFalse(any("/0-abcd/" in name for name in self.w.files))

    def test_one_among_the_branches_is_named_as_what_it_is(self):
        """W669: "an older version wrote into this repository"; ``upgrade`` then named its files, one after another, to be removed."""
        added = self.put("refs/inner")
        before = dict(self.w.files)
        commit_file(self.src, "b.txt", "b", "two", self.w.env)
        for done in (run_git(["push", sweep.URL, "main"], self.src, self.w.env, check=False), run_helper(["upgrade", sweep.URL, "--yes"], self.src, self.w.env, check=False),
                     run_helper(["gc", sweep.URL], self.src, self.w.env, check=False), run_helper(["doctor", sweep.URL], self.src, self.w.env, check=False)):
            with self.subTest(done.args):
                self.assertNotEqual(done.returncode, 0)
                said = done.stdout + done.stderr
                self.assertIn("refs/inner is another repository or sfblob store", said)
                self.assertNotIn("Traceback", said)
                self.assertNotIn("an older version", said)
                self.assertNotIn("fix or remove it", said)
        self.assertLessEqual({k: v for k, v in before.items() if ".git-lock" not in k}.items(), self.w.files.items())
        for name, data in added.items():          # what is advised: moved away, both work
            self.w.files[name.replace("/refs/inner/", "-moved/")] = self.w.files.pop(name) or data
        for folder in [f for f in self.w.stub.dirs.get(self.rid, set()) if "/refs/inner" in f]:
            self.w.stub.dirs[self.rid].discard(folder)
        self.w.stub.listing_cache.clear()
        run_git(["push", sweep.URL, "main"], self.src, self.w.env)


class ALargeFileLostWithItsIndex(unittest.TestCase):
    def test_the_next_snapshot_stores_and_lists_it_again_though_nothing_changed(self):
        """W493: the snapshot uploaded it, listed it nowhere and said ok, each time; a restore failed."""
        w = sweep.World()
        self.addCleanup(w.close)
        sweep.new_vault(w)
        self.assertEqual(sweep.SNAP_A.run(w).returncode, 0)
        for name in [n for n in w.files if "/payload2/" in n or "/lists2/index" in n]:
            del w.files[name]
        w.stub.listing_cache.clear()
        mended = w.cli("repair", sweep.URL, who="a/vault.git")
        self.assertEqual(mended.returncode, 0, mended.stdout + mended.stderr)
        self.assertNotEqual(sweep._restore(w).returncode, 0, "setup: the large file is gone")
        again = sweep.SNAP_A.run(w)
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertIn("nothing to push", again.stdout, "setup: a push would have listed it")
        restored = sweep._restore(w)
        self.assertEqual(restored.returncode, 0, restored.stdout + restored.stderr)
        stored = [n for n in w.files if "/payload2/" in n]
        self.assertEqual(sweep.SNAP_A.run(w).returncode, 0)
        self.assertEqual([n for n in w.files if "/payload2/" in n], stored, "the run after it uploads nothing")
        self.assertEqual(len(payload2.read_listing(w.client, w.rid, sweep.REPO, w.head().state.indexes).names), 1)


if __name__ == "__main__":
    unittest.main()
