"""``upgrade``: a repository made by an earlier version moves to format 2 in place, and what an old client writes afterwards is taken in."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import pathlib
import struct
import subprocess
import sys
import time
import tempfile
import unittest
import unittest.mock
import zlib
from dataclasses import replace
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import format1  # noqa: E402
from e2e_harness import SeafileStub, commit_file, init_repo, make_helper_env, run_git, run_helper  # noqa: E402

from git_remote_seafile import children, client_dirs, doctor2, fence2, gc2, git_util, lists2, payload2, remote2, repair2, repolog, scratch, upgrade2  # noqa: E402
from git_remote_seafile.client import SeafileAPIError, SeafileClient  # noqa: E402
from git_remote_seafile.snapshot import payload_history  # noqa: E402

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
REPO = "/old"
URL = f"seafile://testlib{REPO}"


class UpgradeCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.stub = SeafileStub().start()
        cls._tmp = tempfile.TemporaryDirectory(prefix="grs-upgrade-")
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
        self.tag = self.id().rsplit(".", 1)[-1] + getattr(self, "suffix", "")
        self.src = init_repo(self.work / f"src-{self.tag}", self.env)
        commit_file(self.src, "README.txt", "one\n", "first", self.env)
        run_git(["remote", "add", "origin", URL], self.src, self.env)
        format1.push(self.client, self.rid, REPO, self.src, self.env, ["refs/heads/main"])            # made as an earlier version made it
        run_git(["branch", "side"], self.src, self.env)
        run_git(["tag", "v1"], self.src, self.env)
        commit_file(self.src, "b.txt", "two\n", "second", self.env)
        format1.push(self.client, self.rid, REPO, self.src, self.env, ["refs/heads/main", "refs/heads/side", "refs/tags/v1"])

    def upgrade(self, check=True):
        return run_helper(["upgrade", URL, "--yes"], self.src, self.env, check=check)

    def head(self) -> repolog.Head:
        found = repolog.read_head(self.client, self.rid, REPO)
        assert found is not None
        return found

    def sha(self, rev, repo=None):
        return run_git(["rev-parse", rev], repo or self.src, self.env).stdout.strip()

    def _vault_with(self, present: "list[bytes]", named: "list[bytes]", aside: "list[bytes]" = ()):
        """Old-layout large files on the server, and a commit whose manifest names *named* (a hash with no copy is a lost one)."""
        import hashlib
        import json

        for data in present:
            sha = hashlib.sha256(data).hexdigest()
            self.files[f"{REPO}/payload/objects/{sha[:2]}/{sha}"] = data
        for data in aside:
            sha = hashlib.sha256(data).hexdigest()
            self.files[f"{REPO}/payload/objects/{sha[:2]}/{sha}.gc-0123456789abcdef"] = data
        files = [{"path": f"f{n}.bin", "sha256": hashlib.sha256(d).hexdigest(), "size": len(d), "mode": "100644", "mtime_ns": 1}
                 for n, d in enumerate(named)]
        (self.src / ".seafile-payload").mkdir(exist_ok=True)
        commit_file(self.src, ".seafile-payload/manifest.json", json.dumps({"format": 2, "files": files}), "snap", self.env)
        format1.push(self.client, self.rid, REPO, self.src, self.env, ["refs/heads/main", "refs/heads/side", "refs/tags/v1"])


class AFetchWhileTheRepositoryIsUpgraded(UpgradeCase):
    def test_does_not_say_that_there_are_no_tags(self):
        """W725: ``refs`` was moved away between the branches and the tags, the tags were "none", and `fetch --prune` deleted every one of a mirror, exit 0."""
        from git_remote_seafile import helper as helper_module
        real = helper_module.iter_refs

        def listed(client, repo_id, base, namespace, **options):
            if namespace == "refs/tags" and repolog.read_head(self.client, self.rid, REPO) is None:
                upgrade2.upgrade(self.client, self.rid, REPO, say=lambda text: None, sleep=lambda s: None, no_backup=True)
            return real(client, repo_id, base, namespace, **options)
        here, said = os.getcwd(), io.StringIO()
        self.addCleanup(os.chdir, here)
        os.chdir(self.src)
        with patch.object(helper_module, "iter_refs", listed), contextlib.redirect_stdout(said):
            helper_module.RemoteHelper("origin", URL, self.client).cmd_list()
        os.chdir(here)
        for name in ("refs/heads/main", "refs/heads/side", "refs/tags/v1"):
            self.assertIn(f" {name}\n", said.getvalue())


class ADownloadThatIsNotTheFile(UpgradeCase):
    def test_is_asked_for_again_before_a_packfile_is_called_damaged(self):
        """W727: one sign-in page in the place of an older version's pack, and its branch was recorded as broken."""
        self.upgrade()
        commit_file(self.src, "late.txt", "the only copy\n", "late", self.env)
        before = set(self.files)
        format1.push(self.client, self.rid, REPO, self.src, self.env, ["refs/heads/main"])
        late = next(n for n in set(self.files) - before if n.endswith(".pack"))
        real, pages = SeafileClient.download_file_to, [b"<html>sign in"]

        def download(client, repo_id, path, dest, **options):
            answer = real(client, repo_id, path, dest, **options)
            if path == late and pages:
                body = pathlib.Path(dest).read_bytes()
                pathlib.Path(dest).write_bytes(pages.pop(0).ljust(len(body), b" "))
            return answer
        with patch.object(SeafileClient, "download_file_to", download):
            pages[:] = [b"<html>1", b"<html>2", b"<html>3"]
            with self.assertRaisesRegex(upgrade2.UpgradeError, "arrived with other bytes each time"):
                upgrade2.upgrade(self.client, self.rid, REPO, say=lambda text: None, sleep=lambda s: None)
            pages[:] = [b"<html>sign in"]
            upgrade2.upgrade(self.client, self.rid, REPO, say=lambda text: None, sleep=lambda s: None)
        self.assertEqual(self.head().state.broken, ())
        self.assertIn(self.sha("main"), self.head().state.refs.values())


class LargeFilesStoredDuringTheUpgrade(UpgradeCase):
    """The note of the upgrade review of 2026-12-25: a snapshot run of an older version sends its files before its push is refused, and nobody was told that they stay."""

    def doctor(self) -> str:
        return " | ".join(f"{level} {text}" for level, text in doctor2.check(self.client, self.rid, REPO) or [])

    def test_doctor_counts_them_and_deletes_nothing(self):
        self._vault_with([b"aaaa", b"bbbb"], [b"aaaa", b"bbbb"])
        self.upgrade()
        self.assertNotIn("payload/objects", self.doctor())
        self.files[f"{REPO}/payload/objects/ab/{'ab' * 32}"] = b"sent late"
        before = dict(self.files)
        said = self.doctor()
        self.assertIn("warn 1 large file(s) (9 bytes) in payload/objects were stored by an older version after the upgrade", said)
        self.assertIn("a snapshot that machine has not pushed", said)
        self.assertEqual(self.files, before)

    def test_a_folder_that_cannot_be_looked_at_is_said(self):
        self._vault_with([b"aaaa"], [b"aaaa"])
        self.upgrade()
        with patch.object(doctor2, "_late_large_files", side_effect=SeafileAPIError("HTTP 503")):
            self.assertIn("the old large-file folder could not be looked at (HTTP 503)", self.doctor())


class RepairTypeTests(UpgradeCase):
    def _restore_pack(self, retired):
        self.client.upload_file(self.rid, f"{REPO}/refs/heads", "tree", (self.sha("HEAD^{tree}") + "\n").encode(), replace=True)
        self.upgrade()
        if retired:
            gc2.merge_small(self.client, self.rid, REPO, gc2.Report(), threshold=1, freeze_bytes=10**12, max_pack_bytes=None, say=lambda t: None)
            self.assertTrue(self.head().state.retired)
        for pack in self.head().state.packs:
            del self.files[f"{REPO}/objects/pack2/{pack.name}"]
        done = run_helper(["repair", URL], self.src, self.env, check=False)
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("do not name commits", done.stdout + done.stderr)
        self.assertEqual(self.head().state.broken, ("refs/heads/tree",))

    def test_local_pack_cannot_repair_a_tree_branch(self):
        self._restore_pack(False)

    def test_retired_pack_cannot_repair_a_tree_branch(self):
        self._restore_pack(True)

    def test_repair_preserves_non_commit_branch_diagnosis_until_replaced(self):
        from git_remote_seafile import doctor2, repair2

        run_git(["tag", "-a", "annotated", "-m", "annotation"], self.src, self.env)
        format1.push(self.client, self.rid, REPO, self.src, self.env, ["refs/tags/annotated"])
        for name, rev in [("heads/tree", "HEAD^{tree}"), ("heads/blob", "HEAD:README.txt"),
                          ("heads/tag", "annotated"), ("tags/tree", "HEAD^{tree}")]:
            folder, leaf = name.split("/")
            self.client.upload_file(self.rid, f"{REPO}/refs/{folder}", leaf, (self.sha(rev) + "\n").encode(), replace=True)
        self.upgrade()
        args = self.client, self.rid, REPO
        invalid = ("refs/heads/blob", "refs/heads/tag", "refs/heads/tree")
        self.assertEqual(self.head().state.broken, invalid)
        before = self.head().seq
        for dry in (False, True):
            result = repair2.repair(*args, dry_run=dry)
            self.assertFalse(result.succeeded)
            self.assertIn("do not name commits", result)
            self.assertEqual(self.head().state.broken, invalid)
            self.assertEqual(self.head().seq, before)
            self.assertTrue(any(level == "warn" and "invalid branch targets" in text and "refs/heads/tree" in text for level, text in doctor2.check(*args)))
        run_git(["push", "--force", "origin", *("main:" + n for n in invalid)], self.src, self.env)
        self.assertTrue(repair2.repair(*args).succeeded)
        self.assertFalse(self.head().state.broken)
        run_git(["clone", "--mirror", URL, str(self.work / f"mirror-{self.tag}")], self.src, self.env)


class APackNoEntryNames(UpgradeCase):
    """W736: what a writer that was stopped before its entry had uploaded may be the last whole copy."""

    def setUp(self):
        super().setUp()
        self.files.clear()
        self.stub.listing_cache.clear()
        run_git(["push", "-q", "origin", "main"], self.src, self.env)
        self.addCleanup(os.chdir, os.getcwd())

    def packs(self) -> "set[str]":
        return {n for n in self.files if "/objects/pack2/" in n and n.endswith(".pack")}

    def push(self, name: str, size: int = 10) -> None:
        (self.src / name).write_bytes(os.urandom(size))
        run_git(["add", "."], self.src, self.env)
        run_git(["commit", "-q", "-m", name], self.src, self.env)
        run_git(["push", "-q", "origin", "main"], self.src, self.env)

    def damage(self, path: str) -> None:
        data = self.files[path]
        self.files[path] = data[:40] + bytes([data[40] ^ 255]) + data[41:]
        self.stub.listing_cache.clear()

    def empty_clone(self, name: str) -> pathlib.Path:
        return init_repo(self.work / f"{name}-{self.tag}", self.env)

    def merged(self, **more) -> None:
        gc2.merge_small(self.client, self.rid, REPO, gc2.Report(), threshold=1, freeze_bytes=10**12, **more)

    def a_merge_that_died(self) -> "tuple[str, str]":
        """``(a packfile in use, the merged one that no entry names)``"""
        self.push("b.bin")
        before = self.packs()
        with patch.object(repolog, "commit", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.merged()
        (unnamed,) = self.packs() - before
        self.push("c.bin")
        return sorted(before)[0], unnamed

    def test_repair_finds_it(self):
        used, _unnamed = self.a_merge_that_died()
        self.damage(used)
        os.chdir(self.empty_clone("none"))
        self.assertTrue(repair2.repair(self.client, self.rid, REPO).succeeded)
        self.assertEqual(self.head().state.broken, ())
        run_git(["clone", "--mirror", "-q", URL, str(self.work / f"mirror-{self.tag}")], self.work, self.env)

    def test_gc_keeps_it_while_a_branch_is_broken(self):
        _used, unnamed = self.a_merge_that_died()
        later = time.time() + 100 * 86400
        repolog.commit(self.client, self.rid, REPO, lambda state: replace(state, broken=("refs/heads/main",)), started_from=None)
        self.assertIn("cannot be read to the end", gc2.summary(gc2.gc(self.client, self.rid, REPO, now=later)))
        self.assertIn(unnamed, self.files)
        repolog.commit(self.client, self.rid, REPO, lambda state: replace(state, broken=()), started_from=None)
        gc2.gc(self.client, self.rid, REPO, now=later)
        self.assertNotIn(unnamed, self.files, "one that nothing needs goes")

    def packs_moved_to(self, folder: str) -> None:
        """The pack folder is as a person was told to make it, empty, and what it held is in *folder*."""
        for name in [n for n in self.files if n.startswith(f"{REPO}/objects/pack2/")]:
            self.files[name.replace("/objects/pack2/", f"/{folder}/")] = self.files.pop(name)
        self.files[f"{REPO}/objects/pack2/kept.txt"] = b"the folder is there"
        self.stub.listing_cache.clear()

    def test_packfiles_in_a_folder_that_was_never_moved_to_its_place_are_kept_and_found(self):
        """W746, W747: ``gc`` deleted them while a branch was broken, ``repair`` did not look there, and ``doctor`` said they may be deleted."""
        self.push("b.bin")
        self.push("c.bin")
        later = time.time() + 100 * 86400
        for folder in ("grs-tmp/0-abcd1234/pack2", f"{remote2.PACK_FOLDER} (1)", "objects (1)/pack2", "grs-tmp (1)/0-abcd1234/x/pack2"):
            with self.subTest(folder):
                whole = dict(self.files)
                self.packs_moved_to(folder)
                said = " ".join(text for _level, text in doctor2._leftovers(self.client, self.rid, REPO))
                self.assertIn("Do not delete them yet", said)
                self.assertNotIn("They only take space", said)
                with patch.object(repair2, "_from_retired", return_value=([], [])):          # as a version that did not look there left it
                    os.chdir(self.empty_clone(f"a{len(folder)}"))
                    self.assertFalse(repair2.repair(self.client, self.rid, REPO).succeeded)
                self.assertEqual(self.head().state.broken, ("refs/heads/main",))
                report = gc2.Report()
                gc2._sweep_temporaries(self.client, self.rid, REPO, replace(self.head().state, floor=self.head().top), report, before=lambda: None)
                self.assertEqual(report.swept, 0)
                gc2.gc(self.client, self.rid, REPO, now=later)
                self.assertTrue([n for n in self.files if f"/{folder}/" in n and n.endswith(".pack")])
                told = repair2.repair(self.client, self.rid, REPO)
                self.assertTrue(told.succeeded, told)
                self.assertEqual(self.head().state.broken, ())
                self.files.clear()
                self.files.update(whole)
                self.stub.listing_cache.clear()

    def _swept(self, **changes) -> "gc2.Report":
        report = gc2.Report()
        self.stub.listing_cache.clear()
        gc2._sweep_temporaries(self.client, self.rid, REPO, replace(self.head().state, floor=self.head().top + 1, **changes), report, before=lambda: None)
        return report

    def test_a_large_file_in_a_leftover_is_kept_while_it_may_be_the_last_whole_copy(self):
        """W749: a killed copy leaves it in ``grs-tmp``; the listed one is deleted or damaged; ``gc`` deleted the folder and ``doctor`` said that it only takes space."""
        data = b"the only photo"
        sha = hashlib.sha256(data).hexdigest()
        name = f"{sha}-0-deadbeef"
        listed, folder = f"{REPO}/payload2/{sha[:2]}/{name}", f"{REPO}/grs-tmp/0-abcd1234"
        self.files[listed] = data
        index = payload2.write_index(self.client, self.rid, REPO, self.head().top + 1, [name])
        repolog.commit(self.client, self.rid, REPO, lambda state: replace(state, indexes=state.indexes + (index,)), started_from=None)
        for leaf in (f"{sha}-0-0badcafe", sha, f"{sha}-0-0badcafe (1)", f"{sha}.gc-{'0' * 16}"):          # after the rename, before it, numbered by the server, an old name
            for state in ("deleted", "damaged", "recorded as lost", "not to be listed", "whole"):
                with self.subTest(leaf=leaf[64:], state=state):
                    self.files[listed], self.files[f"{folder}/{leaf}"] = data, data
                    changes = {}
                    if state == "deleted":
                        del self.files[listed]
                    elif state == "damaged":
                        self.files[listed] = b"the only phot\0"
                    elif state == "recorded as lost":
                        changes = {"indexes": (), "lost": (sha,)}
                    self.stub.listing_cache.clear()
                    said = " ".join(text for _level, text, *_ in doctor2._leftovers(self.client, self.rid, REPO))
                    self.assertIn("one may be the last whole copy", said)
                    self.assertNotIn("you may delete", said)
                    if state == "not to be listed":
                        with patch.object(payload2, "read_listing", side_effect=SeafileAPIError("HTTP 503")):
                            report = self._swept()
                    else:
                        report = self._swept(**changes)
                    self.assertEqual((report.swept, f"{folder}/{leaf}" in self.files), (1, False) if state == "whole" else (0, True))
                    self.assertEqual(bool(report.notes), state != "whole", report.notes)
        self.files[f"{folder}/{sha}-0-0badcafe"] = b"cut off"          # damaged itself: nothing to keep
        self.stub.listing_cache.clear()
        del self.files[listed]
        self.assertEqual(self._swept().swept, 1)

    def test_a_large_file_in_a_leftover_stays_after_an_index_was_lost(self):
        """W749: `repair` had rebuilt a damaged index without it, so nothing named the file any more, not even as lost; in ``payload2`` such a copy is never swept."""
        data = b"needed by a snapshot"
        sha = hashlib.sha256(data).hexdigest()
        name = f"{sha}-0-deadbeef"
        self.files[f"{REPO}/payload2/{sha[:2]}/{name}"] = data
        index = payload2.write_index(self.client, self.rid, REPO, self.head().top + 1, [name])
        repolog.commit(self.client, self.rid, REPO, lambda state: replace(state, indexes=state.indexes + (index,)), started_from=None)
        start = self.head().top + 1
        left = f"{REPO}/grs-tmp/{start}-abcd1234/{sha}-{start}-0badcafe"
        self.files[left] = self.files.pop(f"{REPO}/payload2/{sha[:2]}/{name}")
        self.files[f"{REPO}/payload2/{sha[:2]}/keep"] = b""
        self.files[f"{REPO}/lists2/{index.name}"] = b"damaged"
        self.stub.listing_cache.clear()
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.src)
        repair2.repair(self.client, self.rid, REPO)
        self.assertNotIn(sha, self.head().state.lost)
        for n in range(3):
            self.push(f"after{n}.bin")
        for days in (100, 200):
            self.stub.listing_cache.clear()
            gc2.gc(self.client, self.rid, REPO, now=time.time() + days * 86400)
        self.assertGreater(self.head().state.floor, start)
        self.assertIn(left, self.files)

    def test_what_one_listing_does_not_show_is_not_deleted(self):
        """W754: "I do not see this copy" was read as "it may go", and the delete then saw it: restored from the trash meanwhile, or one listing was wrong."""
        data = b"the only photo"
        sha = hashlib.sha256(data).hexdigest()
        name, folder = f"{sha}-0-deadbeef", f"{REPO}/grs-tmp/0-abcd1234"
        index = payload2.write_index(self.client, self.rid, REPO, self.head().top + 1, [name])
        repolog.commit(self.client, self.rid, REPO, lambda state: replace(state, indexes=state.indexes + (index,)), started_from=None)
        left, unnamed = f"{folder}/{sha}-0-0badcafe", f"{REPO}/payload2/{sha[:2]}/{sha}-0-0badcafe"
        entry, look = gc2._LastCopies._entry, gc2.files_left_in
        for path, where in ((left, "own"), (left, "every look"), (left, "restored"), (left, "hash"), (unnamed, "own"), (unnamed, "hash")):
            with self.subTest(path=path[len(REPO):], where=where):
                self.files[path] = data
                shown = {}
                if where == "restored":          # after the look, which saw another file
                    shown, self.files[f"{folder}/cut-off"] = {(folder, "cut-off"): 1}, b"x"
                report = gc2.Report()
                self.stub.listing_cache.clear()
                with unittest.mock.patch.object(gc2._LastCopies, "_entry", lambda c, p, where=where, path=path: None if where == "own" and p == path else entry(c, p)), \
                        unittest.mock.patch.object(gc2, "holds_the_object", (lambda *a, **k: None) if where == "hash" else gc2.holds_the_object), \
                        unittest.mock.patch.object(gc2, "files_left_in", (lambda *a, shown=shown: shown) if where in ("every look", "restored") else look):
                    state = replace(self.head().state, floor=self.head().top + 1)
                    if path == left:
                        gc2._sweep_temporaries(self.client, self.rid, REPO, state, report, before=lambda: None)
                    else:
                        gc2._sweep_large_files(self.client, self.rid, REPO, state, set(), report, before=lambda: None)
                self.assertEqual(self.files.pop(path, None), data)
                self.assertNotIn(f"{folder}/cut-off", self.files)
                self.assertEqual((report.swept, bool(report.notes)), (0, where not in ("every look", "restored")))

    def test_a_leftover_folder_goes_only_when_the_server_calls_it_empty(self):
        """W754: an empty listing, twice, passed for an empty folder."""
        folder = f"{REPO}/grs-tmp/0-abcd1234"
        for hidden in (False, True):
            with self.subTest(hidden=hidden):
                for path in (f"{folder}/a.txt", f"{folder}/in/deep/b.txt"):
                    self.files[path] = b"x"
                self.stub.dirs[self.rid] = {folder, f"{folder}/in", f"{folder}/in/deep"} | (set() if hidden else {f"{folder}/in/bare"})
                self.stub.listing_cache.clear()
                real = SeafileClient.list_dir_checked          # list_dir asks it too
                with patch.object(SeafileClient, "list_dir_checked", lambda c, r, p, real=real, hidden=hidden, **k: [e for e in real(c, r, p, **k) or [] if not hidden or e["name"] != "b.txt"]):
                    report = self._swept()
                self.assertEqual(report.swept, 0 if hidden else 1, report.notes)
                self.assertEqual([p for p in self.files if p.startswith(folder)], [f"{folder}/in/deep/b.txt"] if hidden else [])
                self.assertEqual({d for d in self.stub.dirs[self.rid] if d.startswith(folder)}, {folder, f"{folder}/in", f"{folder}/in/deep"} if hidden else set())

    def test_a_leftover_whose_files_are_all_listed_goes_though_an_index_was_lost(self):
        """W749: a rebuild that was killed left a second copy of every large file, and no `gc` ever took it."""
        data = b"needed by a snapshot"
        sha = hashlib.sha256(data).hexdigest()
        name = f"{sha}-0-deadbeef"
        self.files[f"{REPO}/payload2/{sha[:2]}/{name}"] = data
        index = payload2.write_index(self.client, self.rid, REPO, self.head().top + 1, [name])
        repolog.commit(self.client, self.rid, REPO, lambda state: replace(state, indexes=state.indexes + (index,)), started_from=None)
        left = f"{REPO}/grs-tmp/{self.head().top + 1}-abcd1234/{sha}"
        self.files[left] = data
        self.files[f"{REPO}/lists2/{index.name}"] = b"damaged"
        self.stub.listing_cache.clear()
        os.chdir(self.src)
        repair2.repair(self.client, self.rid, REPO)
        for n in range(3):
            self.push(f"after{n}.bin")
        for days in (100, 200):
            self.stub.listing_cache.clear()
            gc2.gc(self.client, self.rid, REPO, now=time.time() + days * 86400)
        self.assertNotIn(left, self.files)
        self.assertTrue([n for n, body in self.files.items() if "/payload2/" in n and sha in n and body == data])

    def test_a_folder_of_a_persons_own_is_not_called_a_thing_to_delete(self):
        """W750: a name like ``objects (1)`` was enough."""
        self.files[f"{REPO}/objects (1)/scans/vase.stl"] = b"mine"
        self.files[f"{REPO}/grs-tmp (1)/notes.idx"] = b"mine too"
        self.files[f"{REPO}/grs-tmp/0-abcd1234/pack-{'0' * 40}.idx"] = b"of no use alone"
        self.stub.listing_cache.clear()
        said = [text for _level, text, *_ in doctor2._leftovers(self.client, self.rid, REPO)]
        self.assertEqual(len(said), 2, said)
        self.assertRegex(said[0], r"^2 folder.*objects \(1\).*They may be somebody's own")
        self.assertIn("grs-tmp/0-abcd1234. They only take space", said[1])
        self.assertNotIn("objects (1)", said[1])

    def test_doctor_does_not_call_a_numbered_packfile_a_thing_to_delete(self):
        self.packs_moved_to("objects/pack2 (1)")
        for name in [n for n in self.files if n.endswith(".pack")]:
            self.files[f"{name[:-len('.pack')]} (1).pack"] = self.files.pop(name)
        said = " ".join(text for _level, text in doctor2._leftovers(self.client, self.rid, REPO))
        self.assertIn("Do not delete them yet", said)

    def test_a_leftover_folder_that_cannot_be_listed_does_not_stop_a_clone_that_has_everything(self):
        used = min(self.packs())
        self.damage(used)
        os.chdir(self.src)
        with patch.object(repair2, "packs_left_in", side_effect=SeafileAPIError("HTTP 403 no")), patch.object(repair2, "leftover_folders", return_value={"x": True}):
            told = repair2.repair(self.client, self.rid, REPO)
        self.assertTrue(told.succeeded, told)

    def test_a_leftover_too_deep_to_look_into_is_not_called_empty(self):
        self.packs_moved_to("grs-tmp/0-abcd1234/x/x/x/x/x/x")
        self.assertNotIn("They only take space", " ".join(text for _level, text in doctor2._leftovers(self.client, self.rid, REPO)))
        report = gc2.Report()
        gc2._sweep_temporaries(self.client, self.rid, REPO, replace(self.head().state, floor=self.head().top, broken=("refs/heads/main",)), report, before=lambda: None)
        self.assertEqual(report.swept, 0)

    def test_a_leftover_that_cannot_be_listed_does_not_hide_the_next(self):
        self.packs_moved_to("grs-tmp/0-bbbb2222/pack2")
        self.files[f"{REPO}/grs-tmp/0-aaaa1111/x.txt"] = b"x"
        real = repair2.packs_left_in

        def one_refused(client, repo_id, folder):
            if folder.endswith("0-aaaa1111"):
                raise SeafileAPIError("HTTP 403 no")
            return real(client, repo_id, folder)
        os.chdir(self.empty_clone("none"))
        with patch.object(repair2, "packs_left_in", one_refused):
            self.assertTrue(repair2.repair(self.client, self.rid, REPO).succeeded)

    def test_a_clone_without_a_remote_is_not_told_to_fetch(self):
        self.push("b.bin")
        for name in self.packs():
            del self.files[name]
        self.stub.listing_cache.clear()
        self.files[f"{REPO}/objects/pack2/kept.txt"] = b"the folder is there"
        os.chdir(self.empty_clone("alone"))
        told = repair2.repair(self.client, self.rid, REPO)
        self.assertFalse(told.succeeded)
        self.assertNotIn("git fetch", str(told))

    def test_a_clone_that_is_behind_is_told_to_fetch(self):
        """W748: it held exactly what was missing, and was told that it did not."""
        self.push("b.bin")
        behind = self.work / f"behind-{self.tag}"
        run_git(["clone", "-q", URL, str(behind)], self.work, self.env)
        first = self.packs()
        self.push("c.bin")
        for name in first:
            del self.files[name]
        self.stub.listing_cache.clear()
        os.chdir(behind)
        told = repair2.repair(self.client, self.rid, REPO)
        self.assertFalse(told.succeeded)
        self.assertIn("run `git fetch` in it, then run repair again here.", str(told))
        run_git(["fetch", "-q"], behind, self.env)
        told = repair2.repair(self.client, self.rid, REPO)
        self.assertTrue(told.succeeded, told)
        self.assertEqual(self.head().state.broken, ())

    def test_what_repair_takes_from_retired_packs_keeps_to_the_size_limit(self):
        """W738: one packfile of all of it was more than the server took, at every run."""
        for name in ("x", "y", "z"):
            self.push(name, 700_000)
        self.merged(max_pack_bytes=1 << 20)          # the least that git takes
        for pack in self.head().state.packs:
            del self.files[f"{REPO}/objects/pack2/{pack.name}"]
        self.stub.listing_cache.clear()
        os.chdir(self.src)
        before = self.packs()
        self.assertTrue(repair2.repair(self.client, self.rid, REPO, max_pack_bytes=1 << 20).succeeded)
        made = [len(self.files[n]) for n in self.packs() - before]
        self.assertTrue(len(made) > 1 and max(made) <= 1 << 20, made)

    def test_a_branch_that_is_broken_already_does_not_stop_the_repair_of_another(self):
        """W737: a retired packfile that did not come stopped it all, over a branch nobody has."""
        run_git(["checkout", "-q", "--orphan", "old"], self.src, self.env)
        before = self.packs()
        commit_file(self.src, "o.txt", "old\n", "old", self.env)
        run_git(["push", "-q", "origin", "old"], self.src, self.env)
        (gone,) = self.packs() - before
        del self.files[gone]
        self.stub.listing_cache.clear()
        run_git(["checkout", "-q", "main"], self.src, self.env)
        clone = self.empty_clone("main-only")
        run_git(["checkout", "-q", "--orphan", "none"], clone, self.env)
        run_git(["fetch", "-q", str(self.src), "main:main"], clone, self.env)
        os.chdir(clone)
        repair2.repair(self.client, self.rid, REPO)
        self.assertEqual(self.head().state.broken, ("refs/heads/old",))
        self.push("c.bin")
        self.merged()
        run_git(["fetch", "-q", str(self.src), "main:main"], clone, self.env)
        used = {p.name for p in self.head().state.packs}
        self.damage(f"{REPO}/objects/pack2/{min(used)}")
        fetch = upgrade2.fetch_and_verify_pack_pair

        def dropped(client, repo_id, folder, name, *rest):
            return fetch(client, repo_id, folder, name, *rest) if name in used else "the connection was closed"
        with patch.object(upgrade2, "fetch_and_verify_pack_pair", dropped):
            told = str(repair2.repair(self.client, self.rid, REPO))
        self.assertIn("Repaired 1 ref(s)", told)
        self.assertIn("is listed and did not come", told)
        self.assertEqual(self.head().state.broken, ("refs/heads/old",))


class SetAsideByAnOldCleanup(UpgradeCase):
    """0.10's cleanup moved what no ref reached to ``objects/aside/``; a branch brought back afterwards is still whole there."""

    def set_aside(self) -> "list[str]":
        """Move a pack where the old cleanup would have put it."""
        moved = []
        for path in [p for p in list(self.files) if p.startswith(f"{REPO}/objects/pack/") and p.endswith(".pack")]:
            name = path.rsplit("/", 1)[-1]
            for suffix in (".pack", ".idx"):
                old = path[:-5] + suffix
                self.files[f"{REPO}/objects/aside/{name[:-5]}{suffix}"] = self.files.pop(old)
            moved.append(name)
            break
        return moved

    def test_a_branch_that_needs_a_set_aside_pack_is_whole_after_the_upgrade(self):
        moved = self.set_aside()
        done = self.upgrade()
        state = self.head().state
        self.assertEqual(state.broken, ())
        self.assertIn(moved[0], [p.name for p in state.packs])
        self.assertIn(f"{REPO}/objects/pack2/{moved[0]}", self.files)
        self.assertIn("objects/aside", done.stdout)
        self.assertIn("the cleanup of an older version had set aside are taken back", done.stdout + done.stderr)
        clone = self.work / f"clone-{self.tag}"
        run_git(["clone", "-q", URL, str(clone)], self.work, self.env)
        self.assertEqual(self.sha("HEAD", clone), self.sha("main"))


    def test_a_sha256_repository_whose_packs_are_all_set_aside_is_read_as_one(self):
        """W732: with no packfile in objects/pack it was taken for SHA-1, and every good packfile "could not be checked"; moving it away, as told, broke the branch."""
        self.files.clear()
        self.stub.listing_cache.clear()
        src = self.work / f"sha256-{self.tag}"
        src.mkdir()
        run_git(["init", "-q", "-b", "main", "--object-format=sha256", "."], src, self.env)
        for key, value in (("user.email", "e2e@example.com"), ("user.name", "E2E Tester")):
            run_git(["config", key, value], src, self.env)
        commit_file(src, "a.txt", "one\n", "first", self.env)
        format1.push(self.client, self.rid, REPO, src, self.env, ["refs/heads/main"])
        self.set_aside()
        self.stub.listing_cache.clear()
        upgrade2.upgrade(self.client, self.rid, REPO, say=lambda text: None, sleep=lambda s: None)
        self.assertEqual((self.head().state.broken, self.head().state.object_format), ((), "sha256"))


class UpgradeTests(UpgradeCase):
    def test_every_branch_tag_and_pack_moves_and_nothing_is_deleted(self):
        before = dict(self.files)
        done = self.upgrade()
        self.assertIn("Upgraded", done.stdout)
        state = self.head().state
        self.assertEqual(state.refs, {"refs/heads/main": self.sha("main"), "refs/heads/side": self.sha("side"), "refs/tags/v1": self.sha("v1")})
        self.assertEqual(state.head, "refs/heads/main")
        self.assertEqual(len(state.packs), 2)
        self.assertEqual(state.broken, ())
        for path, data in before.items():
            if "/refs/" in path:
                self.assertNotIn(path, self.files, "the ref files moved to the renamed folder")
                moved = path.replace(f"{REPO}/refs/", f"{REPO}/{state.taken_in[0]}/", 1)
                self.assertEqual(self.files[moved], data)
            else:
                self.assertEqual(self.files[path], data, f"{path} was changed")
        for pack in state.packs:
            self.assertIn(f"{REPO}/objects/pack2/{pack.name}", self.files)
            self.assertIn(f"{REPO}/objects/pack/{pack.name}", self.files, "the old copy stays")
        self.assertEqual(len(state.retired), 1)
        names = repolog_list(self.client, self.rid, state)
        self.assertTrue(all(n.startswith(("objects/pack/", "refs.pre2-")) for n in names), names)
        self.assertIn(f"{REPO}/refs/heads/{fence2.MARKER_NAME}", self.files)

    def test_the_repository_clones_and_pushes_in_the_new_format_afterwards(self):
        clone_before = self.work / f"before-{self.tag}"
        run_git(["clone", URL, str(clone_before)], self.work, self.env)
        self.upgrade()
        dst = self.work / f"after-{self.tag}"
        run_git(["clone", URL, str(dst)], self.work, self.env)
        self.assertEqual(self.sha("HEAD", dst), self.sha("main"))
        commit_file(self.src, "c.txt", "three\n", "third", self.env)
        run_git(["push", "origin", "main"], self.src, self.env)
        run_git(["fetch", "origin"], clone_before, self.env)            # a clone made before the upgrade goes on
        self.assertEqual(self.sha("origin/main", clone_before), self.sha("main"))
        self.assertEqual(self.head().seq, 1)

    def test_a_second_upgrade_has_nothing_to_do(self):
        self.upgrade()
        before = dict(self.files)
        done = self.upgrade()
        self.assertIn("already in format 2", done.stdout)
        self.assertEqual(self.files, before)

    def test_it_asks_unless_it_is_told_to_go_on_and_changes_nothing_when_it_cannot_ask(self):
        before = dict(self.files)
        done = run_helper(["upgrade", URL], self.src, self.env, check=False)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("add --yes", done.stderr)
        self.assertEqual(self.files, before)

    def test_a_repository_with_nothing_in_it_has_nothing_to_upgrade(self):
        self.addCleanup(setattr, self.stub, "explicit_dirs", self.stub.explicit_dirs)
        self.stub.explicit_dirs = True          # as Seafile: a folder that was made stays, empty
        self.client.mkdir_p(self.rid, "/empty")
        done = run_helper(["upgrade", "seafile://testlib/empty", "--yes"], self.src, self.env)
        self.assertIn("nothing to upgrade", done.stdout)

    def test_a_folder_that_is_not_there_is_an_error_not_an_empty_repository(self):
        done = run_helper(["upgrade", "seafile://testlib/emtpy", "--yes"], self.src, self.env, check=False)
        self.assertNotEqual(done.returncode, 0, done.stdout)
        self.assertIn("there is no folder /emtpy in this library", done.stderr)

    def test_conflict_copies_stop_it_before_anything_is_written(self):
        self.files[f"{REPO}/refs/heads/main (SFConflict a@b 2026-12-01-00-00-00)"] = b"a" * 40 + b"\n"
        before = dict(self.files)
        done = self.upgrade(check=False)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("conflict copies", done.stderr)
        self.assertEqual(self.files, before)

    def test_a_numbered_copy_of_a_ref_file_is_refused_as_what_it_is_before_anything_is_written(self):
        """Regression audit F1: `refs/heads/main (1)` holds a valid id and was refused as "does not hold a branch or tag the helper can read"."""
        self.files[f"{REPO}/refs/heads/main (1)"] = self.sha("side").encode() + b"\n"
        before = dict(self.files)
        for args in (["--dry-run"], ["--yes"]):
            done = run_helper(["upgrade", URL, *args], self.src, self.env, check=False)
            self.assertNotEqual(done.returncode, 0)
            self.assertIn("copy Seafile numbered", done.stderr)
            self.assertNotIn("does not hold a branch or tag", done.stderr)
            self.assertIn("RUNBOOK.md section 4", done.stderr)
        self.assertEqual(self.files, before)

    def test_a_vaults_large_files_are_copied_inside_the_library_listed_and_the_old_ones_retired(self):
        import hashlib

        self._vault_with([b"aaaa", b"bbbb"], [b"aaaa", b"bbbb"])
        done = self.upgrade()
        self.assertIn("2 large file(s) were copied inside the library", done.stdout)
        state = self.head().state
        self.assertEqual(len(state.indexes), 1)
        self.assertEqual(state.lost, ())
        sha = hashlib.sha256(b"aaaa").hexdigest()
        self.assertEqual(self.files[f"{REPO}/payload2/{sha[:2]}/{sha}"], b"aaaa")
        self.assertEqual(self.files[f"{REPO}/payload/objects/{sha[:2]}/{sha}"], b"aaaa")        # upgrade deletes nothing
        retired = lists2.read_list(self.client, self.rid, REPO, state.retired[0].name, state.retired[0].sha256)
        self.assertIn(f"payload/objects/{sha[:2]}/{sha}", retired)

    def test_one_short_listing_records_no_large_file_as_lost(self):
        """W791: one empty answer for a folder of large files, and the files in it were recorded as lost for good."""
        import hashlib
        self._vault_with([b"aaaa", b"bbbb"], [b"aaaa", b"bbbb"])
        sha = hashlib.sha256(b"aaaa").hexdigest()
        real, before = SeafileClient.list_dir_checked, dict(self.files)
        for folder in ("/payload/objects", f"/payload/objects/{sha[:2]}"):
            for at in (1, 2, 3):
                with self.subTest(folder=folder, at=at):
                    self.files.clear()
                    self.files.update(before)
                    self.stub.dirs[self.rid] = set()
                    self.stub.listing_cache.clear()
                    asked = []

                    def short(client, repo_id, path, *args, at=at, folder=folder, asked=asked, **kwargs):
                        found = real(client, repo_id, path, *args, **kwargs)
                        asked += [path] if path.endswith(folder) else []
                        return [] if path.endswith(folder) and len(asked) == at else found
                    with patch.object(SeafileClient, "list_dir_checked", short):
                        upgrade2.upgrade(self.client, self.rid, REPO, say=lambda text: None, no_backup=True)
                    self.assertGreaterEqual(len(asked), at)
                    self.assertEqual(self.head().state.lost, ())

    def test_a_large_file_a_manifest_names_that_the_old_layout_lacks_is_recorded_as_lost_and_the_upgrade_goes_on(self):
        import hashlib

        self._vault_with([b"aaaa"], [b"aaaa", b"gone"])
        done = self.upgrade()
        self.assertIn("recorded as lost", done.stdout)
        self.assertEqual(self.head().state.lost, (hashlib.sha256(b"gone").hexdigest(),))

    def test_lost_large_files_are_shown_before_anything_is_locked(self):
        self._vault_with([b"aaaa"], [b"aaaa", b"gone"])
        asked: "list[str]" = []
        with self.assertRaises(upgrade2.UpgradeError):
            upgrade2.upgrade(self.client, self.rid, REPO, say=lambda text: None, sleep=lambda s: None, confirm=lambda q: asked.append(q) or False)
        self.assertEqual(len(asked), 1)
        self.assertIn("1 large file(s) that old snapshots name are not in this repository", asked[0])
        self.assertTrue(any(p.startswith(f"{REPO}/refs/") for p in self.files), "nothing was moved")

    def test_a_quota_with_no_room_for_the_copies_starts_nothing_and_one_that_fits_does(self):
        from git_remote_seafile.snapshot import payload_guards
        with patch.object(payload_guards, "_account_quota", lambda client: (90, 100)):
            self.assertIn("the quota has 10 free", upgrade2.quota_short(self.client, 50))
            self.assertIsNone(upgrade2.quota_short(self.client, 5))
        with patch.object(payload_guards, "_account_quota", lambda client: None):
            self.assertIsNone(upgrade2.quota_short(self.client, 10**15))
        need = upgrade2.room_needed(self.client, self.rid, REPO, False)
        only_backup = need - upgrade2.room_needed(self.client, self.rid, REPO, True)
        before = dict(self.files)
        with patch.object(payload_guards, "_account_quota", lambda client: (0, only_backup)):          # the backup alone fits, the pack copies do not
            with self.assertRaisesRegex(upgrade2.UpgradeError, "not started: the upgrade copies"):
                upgrade2.upgrade(self.client, self.rid, REPO, say=lambda t: None, sleep=lambda s: None)
        self.assertEqual(self.files, before)

    def test_a_copy_a_cleanup_had_set_aside_is_taken_in_too_and_counts_as_present(self):
        self._vault_with([], [b"aside"], aside=[b"aside"])
        done = self.upgrade()
        self.assertNotIn("recorded as lost", done.stdout)
        self.assertEqual(self.head().state.lost, ())

    def test_a_vault_with_no_large_files_has_no_index(self):
        self.upgrade()
        self.assertEqual(self.head().state.indexes, ())

    def test_a_ref_that_was_already_missing_its_objects_is_recorded_as_broken_and_the_upgrade_goes_on(self):
        packs = sorted(p for p in self.files if p.startswith(f"{REPO}/objects/pack/") and p.endswith(".pack"))
        newest = packs[-1]
        del self.files[newest]
        del self.files[newest[:-5] + ".idx"]
        done = self.upgrade()
        self.assertIn("recorded as broken", done.stdout)
        self.assertTrue(self.head().state.broken)

    def test_a_branch_that_names_a_tree_is_recorded_as_broken_as_a_push_would_refuse_it(self):
        """Round 12, P5-6: "a branch is a commit" (P1-1) was kept by the push only; ``upgrade`` carried a tree branch into entry 0, and every mirror clone failed on it."""
        tree = self.sha("HEAD^{tree}")
        self.client.upload_file(self.rid, f"{REPO}/refs/heads", "treebranch", (tree + "\n").encode(), replace=True)
        done = self.upgrade()
        self.assertIn("refs/heads/treebranch", self.head().state.broken)
        self.assertNotIn("refs/heads/main", self.head().state.broken)
        self.assertIn("recorded as broken", done.stdout)

    def test_an_upgrade_that_has_no_room_for_the_packs_does_not_start_and_moves_nothing(self):
        """Surviving mutation M5 of the second round: the low-disk guard."""
        said: "list[str]" = []
        with patch.object(upgrade2, "scratch_shortfall", lambda needed: "not enough room"), self.assertRaises(upgrade2.UpgradeError) as caught:
            upgrade2.upgrade(self.client, self.rid, REPO, say=said.append, sleep=lambda s: None)
        self.assertIn("not started: not enough room", str(caught.exception))
        self.assertTrue(any(p.startswith(f"{REPO}/refs/") for p in self.files), "the old refs were not moved")

    def test_a_person_who_says_no_to_broken_refs_leaves_the_repository_as_it_was(self):
        packs = sorted(p for p in self.files if p.startswith(f"{REPO}/objects/pack/") and p.endswith(".pack"))
        del self.files[packs[-1]]
        del self.files[packs[-1][:-5] + ".idx"]
        said: "list[str]" = []
        asked: "list[str]" = []
        with self.assertRaises(upgrade2.UpgradeError):
            upgrade2.upgrade(self.client, self.rid, REPO, say=said.append, sleep=lambda s: None, confirm=lambda q: asked.append(q) or False)
        self.assertEqual(len(asked), 1)
        self.assertTrue(any("already missing objects" in line for line in said))
        self.assertTrue(any(p.startswith(f"{REPO}/refs/") for p in self.files), "nothing was moved: the old refs are still where they were")
        self.assertFalse(any(p.startswith(f"{REPO}/log/") for p in self.files))


class CaseTwinsOfOneSource(UpgradeCase):
    def test_two_names_the_old_repository_already_holds_both_keep_their_names(self):
        main, side = self.sha("main"), self.sha("side")
        key = next(path for path in self.files if path.endswith("refs/heads/main"))
        self.files[key[:-4] + "Main"] = (side + "\n").encode()          # a Linux client can push both
        self.upgrade()
        refs = self.head().state.refs
        self.assertEqual((refs.get("refs/heads/main"), refs.get("refs/heads/Main")), (main, side), refs)
        self.assertEqual([name for name in refs if "from-old-client" in name], [])


class RerunTests(UpgradeCase):
    def test_a_failure_after_the_refs_moved_is_finished_by_running_it_again(self):
        said: "list[str]" = []
        say = said.append
        real = upgrade2._copy_packs
        calls = []

        def fail_once(*args, **kwargs):
            calls.append(1)
            if len(calls) == 1:
                raise upgrade2.UpgradeError("the server refused to copy")
            return real(*args, **kwargs)

        with patch.object(upgrade2, "_copy_packs", fail_once):
            with self.assertRaises(upgrade2.UpgradeError):
                upgrade2.upgrade(self.client, self.rid, REPO, say=say)
            self.assertIsNone(repolog.read_head(self.client, self.rid, REPO), "entry 0 is not written")
            self.assertTrue([n for n in self.stub.files[self.rid] if "/refs.pre2-" in n], "the refs were moved")
            self.assertIn("Upgraded", upgrade2.upgrade(self.client, self.rid, REPO, say=say))
        self.assertEqual(self.head().state.refs["refs/heads/main"], self.sha("main"))
        self.assertEqual([line for line in said if "backup copy" in line and "Warning" in line], [])

    def test_a_failed_copy_of_large_files_is_finished_by_running_it_again_and_copies_only_what_is_missing(self):
        import hashlib
        datas = [f"large file {n}".encode() for n in range(3)]
        self._vault_with(datas, datas)
        say = lambda text: None  # noqa: E731
        real = self.client.copy_entries
        calls: "list[list[str]]" = []

        def copy_then_fail(rid, source, names, target, *a, **kw):
            calls.append(list(names))
            if len(calls) == 2:
                return False                      # the server refuses the second folder's batch
            return real(rid, source, names, target, *a, **kw)

        with patch.object(self.client, "copy_entries", copy_then_fail):
            with self.assertRaises(upgrade2.UpgradeError):
                upgrade2.upgrade(self.client, self.rid, REPO, say=say)
        self.assertIsNone(repolog.read_head(self.client, self.rid, REPO), "entry 0 is not written")
        copied_first = {n for n in self.files if n.startswith(f"{REPO}/payload2/")}
        calls.clear()
        self.assertIn("Upgraded", upgrade2.upgrade(self.client, self.rid, REPO, say=say))
        every = {hashlib.sha256(d).hexdigest() for d in datas}
        self.assertEqual({n.rsplit("/", 1)[1] for n in self.files if n.startswith(f"{REPO}/payload2/") and "/" in n[len(REPO) + 10:]}, every)
        self.assertTrue(copied_first <= {n for n in self.files if n.startswith(f"{REPO}/payload2/")}, "nothing copied before was removed")
        self.assertEqual(self.head().state.lost, ())
        self.assertEqual(len(self.head().state.indexes), 1)

    def _stopped_once_everything_is_copied(self) -> None:
        with patch.object(upgrade2.lists2, "write_lists", side_effect=upgrade2.UpgradeError("stopped")), self.assertRaises(upgrade2.UpgradeError):
            upgrade2.upgrade(self.client, self.rid, REPO, say=lambda text: None)

    def _listed(self) -> "dict[str, bytes]":
        state = self.head().state
        listing = payload2.read_listing(self.client, self.rid, REPO, state.indexes)
        return {sha: self.files[payload2.object_path(REPO, n)] for sha, names in listing.names.items() for n in names}

    def test_a_large_file_mended_since_a_stopped_run_copied_it_is_copied_again(self):
        """W597: the damaged copy had the size, or not, and either way its name.  Listed, it let ``gc`` delete the mended original; at another size every run after it failed."""
        good = b"g" * 1400
        sha = hashlib.sha256(good).hexdigest()
        original = f"{REPO}/payload/objects/{sha[:2]}/{sha}"
        self._vault_with([good, b"another"], [good, b"another"])
        before = self.stub.snapshot()
        for damaged in (b"x" * 1400, b"short"):
            for numbered in (0, 1):          # what the server does with a copy onto a taken name
                with self.subTest(len(damaged), numbered=numbered):
                    self.stub.reset()
                    self.stub.files[self.rid] = self.files = dict(before["files"][self.rid])
                    self.stub.faults["copy_duplicate"] = numbered
                    self.files[original] = damaged
                    self._stopped_once_everything_is_copied()
                    self.files[original] = good
                    self.assertIn("Upgraded", upgrade2.upgrade(self.client, self.rid, REPO, say=lambda text: None))
                    self.assertIn(good, self._copies(sha))
                    self.assertEqual(self._listed()[hashlib.sha256(b"another").hexdigest()], b"another")
                    self.assertEqual(self.head().state.lost, ())

    def _copies(self, sha: str) -> "list[bytes]":
        """The bytes of every copy the log lists of the large file *sha*."""
        return [self.files[payload2.object_path(REPO, n)] for n in payload2.read_listing(self.client, self.rid, REPO, self.head().state.indexes).names[sha]]

    def test_a_large_file_damaged_since_a_stopped_run_copied_it_keeps_the_whole_copy(self):
        """The other way round: the good copy was named by nothing, and ``gc`` deleted it."""
        good = b"g" * 1400
        sha = hashlib.sha256(good).hexdigest()
        self._vault_with([good], [good])
        before = self.stub.snapshot()
        for damaged in (b"x" * 1400, b""):
            with self.subTest(len(damaged)):
                self.stub.reset()
                self.stub.files[self.rid] = self.files = dict(before["files"][self.rid])
                self._stopped_once_everything_is_copied()
                self.files[f"{REPO}/payload/objects/{sha[:2]}/{sha}"] = damaged
                self.assertIn("Upgraded", upgrade2.upgrade(self.client, self.rid, REPO, say=lambda text: None))
                for days in (40, 140, 240, 340):
                    gc2.gc(self.client, self.rid, REPO, now=time.time() + days * 86400)
                self.assertIn(good, self._copies(sha))

    def test_a_copy_that_only_a_stopped_run_left_is_listed(self):
        """W610: only names of the old folder were looked at.  Its large file was called lost, and ``gc`` deleted the copy."""
        good = b"g" * 1400
        sha = hashlib.sha256(good).hexdigest()
        original = f"{REPO}/payload/objects/{sha[:2]}/{sha}"
        self._vault_with([good, b"another"], [good, b"another"])
        before = self.stub.snapshot()
        for runs in ((good, None), (b"x" * 1400, good, b"y" * 1400), (good, b"x" * 1400, good), (b"x" * 1400, good, good)):
            with self.subTest([r and r[:1] for r in runs]):
                self.stub.reset()
                self.stub.files[self.rid] = self.files = dict(before["files"][self.rid])
                for n, data in enumerate(runs):
                    if data is None:
                        del self.files[original]
                    else:
                        self.files[original] = data
                    if n < len(runs) - 1:
                        self._stopped_once_everything_is_copied()
                said: "list[str]" = []
                self.assertIn("Upgraded", upgrade2.upgrade(self.client, self.rid, REPO, say=said.append))
                self.assertEqual([x for x in said if "recorded as lost" in x], [])
                self.assertEqual(self.head().state.lost, ())
                self.assertIn(good, self._copies(sha))
                self.assertEqual(len(self._copies(sha)), len(set(self._copies(sha))), "one name for one file")
                for days in (40, 140, 240, 340):
                    gc2.gc(self.client, self.rid, REPO, now=time.time() + days * 86400)
                self.assertIn(good, self._copies(sha))

    def test_a_damaged_copy_that_only_a_stopped_run_left_is_not_listed(self):
        """The file is lost, and must be said and recorded as that."""
        good = b"g" * 1400
        sha = hashlib.sha256(good).hexdigest()
        self._vault_with([good, b"another"], [good, b"another"])
        before = self.stub.snapshot()
        for others in (True, False):
            for left in (b"", good[:700], b"x" * 1400):
                with self.subTest(len(left), others=others):
                    self.stub.reset()
                    self.stub.files[self.rid] = self.files = dict(before["files"][self.rid])
                    self._stopped_once_everything_is_copied()
                    for name in [n for n in self.files if n.startswith(f"{REPO}/payload/objects/") and (sha in n or not others)]:
                        del self.files[name]
                    if not others:
                        for name in [n for n in self.files if n.startswith(f"{REPO}/payload2/") and sha not in n]:
                            del self.files[name]
                    self.files[f"{REPO}/payload2/{sha[:2]}/{sha}"] = left
                    said: "list[str]" = []
                    self.assertIn("Upgraded", upgrade2.upgrade(self.client, self.rid, REPO, say=said.append))
                    self.assertEqual(len([x for x in said if "recorded as lost" in x]), 1)
                    self.assertIn(sha, self.head().state.lost)
                    self.assertEqual("another" in str(self._listed()), others)

    def test_a_copy_a_stopped_run_left_that_is_not_found_once_is_not_lost(self):
        """W632: one "not found" for a listed file, and the whole file was recorded as lost for good."""
        good = b"g" * 1400
        sha = hashlib.sha256(good).hexdigest()
        self._vault_with([good, b"another"], [good, b"another"])
        self._stopped_once_everything_is_copied()
        del self.files[f"{REPO}/payload/objects/{sha[:2]}/{sha}"]
        before, real = self.stub.snapshot(), SeafileClient.download_file_to
        for times in (1, 99):
            left = [times]

            def answer(client, repo_id, path, *a, left=left, **k):
                if path.endswith(sha) and left[0]:
                    left[0] -= 1
                    return False
                return real(client, repo_id, path, *a, **k)

            with self.subTest(times), patch.object(SeafileClient, "download_file_to", answer):
                self.stub.reset()
                self.stub.files[self.rid] = self.files = dict(before["files"][self.rid])
                if times == 1:
                    self.assertIn("Upgraded", upgrade2.upgrade(self.client, self.rid, REPO, say=lambda text: None))
                    self.assertEqual(self.head().state.lost, ())
                    self.assertIn(good, self._copies(sha))
                else:
                    with self.assertRaisesRegex(upgrade2.UpgradeError, "nothing has been lost, run the upgrade again"):
                        upgrade2.upgrade(self.client, self.rid, REPO, say=lambda text: None)

    def test_all_that_is_left_of_the_large_files_can_be_what_a_stopped_run_copied(self):
        good = b"g" * 1400
        self._vault_with([good], [good])
        self._stopped_once_everything_is_copied()
        for name in [n for n in self.files if n.startswith(f"{REPO}/payload/")]:
            del self.files[name]
        self.assertIn("Upgraded", upgrade2.upgrade(self.client, self.rid, REPO, say=lambda text: None))
        self.assertEqual(self._listed(), {hashlib.sha256(good).hexdigest(): good})

    def test_a_packfile_that_only_a_stopped_run_left_is_taken(self):
        """W610: the refusal said to move the damaged one away, and then the branch was recorded as broken beside its whole packfile."""
        self._pack_left_by_a_stopped_run(also=False)

    def test_a_damaged_packfile_that_a_stopped_run_left_is_said_and_left_out(self):
        self._pack_left_by_a_stopped_run(also=True)

    def _pack_left_by_a_stopped_run(self, *, also: bool) -> None:
        self._stopped_once_everything_is_copied()
        copies = sorted(n for n in self.files if "/objects/pack2/" in n and n.endswith(".pack"))
        self.assertGreater(len(copies), 1)
        pack = copies[0].replace("/pack2/", "/pack/")
        self.files[pack] = b"x" * len(self.files[pack])
        refused = self.upgrade(check=False)
        self.assertIn("move it out of the folder", refused.stdout + refused.stderr)
        del self.files[pack], self.files[f"{pack[:-5]}.idx"]
        if also:          # one that is no use is said and left out
            self.files[f"{REPO}/objects/pack2/pack-{'e' * 40}.pack"] = b"no pack"
            self.files[f"{REPO}/objects/pack2/pack-{'e' * 40}.idx"] = b"no index"
            self.files[f"{REPO}/objects/pack2/pack-{'d' * 40}.pack"] = b""
            self.files[f"{REPO}/objects/pack2/pack-{'c' * 40} (1).pack"] = b"numbered by the server"
        done = self.upgrade(check=False)
        self.assertIn("Upgraded", done.stdout + done.stderr)
        self.assertNotIn("recorded as broken, and", done.stdout + done.stderr)
        self.assertEqual(self.head().state.broken, ())
        self._packs_are_what_the_log_says()
        clone = self.work / f"left-{self.tag}"
        run_git(["clone", URL, str(clone)], self.work, self.env)
        run_git(["fsck", "--full"], clone, self.env)

    def test_the_room_counts_a_packfile_whose_copy_is_not_the_originals(self):
        everything = upgrade2.room_needed(self.client, self.rid, REPO, True)
        self._stopped_once_everything_is_copied()
        self.assertEqual(upgrade2.room_needed(self.client, self.rid, REPO, True), 0)
        for name in [n for n in self.files if "/objects/pack2/" in n]:
            self.files[name] = b"x" * len(self.files[name])
        self.assertEqual(upgrade2.room_needed(self.client, self.rid, REPO, True), everything)

    def test_the_new_copy_of_a_large_file_is_asked_for_before_the_first_entry(self):
        """A library put back in between can take the copy away again; the entry must not name it."""
        good = b"g" * 1400
        sha = hashlib.sha256(good).hexdigest()
        original = f"{REPO}/payload/objects/{sha[:2]}/{sha}"
        self._vault_with([good], [good])
        self.files[original] = b"x" * 1400
        self._stopped_once_everything_is_copied()
        self.files[original] = good
        real = upgrade2.repolog.commit

        def commit(*args, **kw):
            for name in [n for n in self.files if "/payload2/" in n and self.files[n] == good]:
                del self.files[name]
            return real(*args, **kw)
        with patch.object(upgrade2.repolog, "commit", commit), self.assertRaises(Exception):          # noqa: B017 - whatever its kind
            upgrade2.upgrade(self.client, self.rid, REPO, say=lambda text: None)
        self.assertIsNone(repolog.read_head(self.client, self.rid, REPO))

    def _also_aside(self, pack: str, data: bytes) -> None:
        """*data* in ``objects/aside`` under the name of the packfile *pack*, and a branch whose objects are nowhere, so that the set-aside packs are looked at."""
        leaf = pack.rsplit("/", 1)[1]
        self.files[f"{REPO}/objects/aside/{leaf}"] = data
        self.files[f"{REPO}/objects/aside/{leaf[:-5]}.idx"] = self.files[f"{pack[:-5]}.idx"]
        self.files[f"{REPO}/refs/heads/gone"] = b"1" * 40 + b"\n"

    def _packs_are_what_the_log_says(self) -> None:
        for pack in self.head().state.packs:
            self.assertEqual(hashlib.sha256(self.files[f"{REPO}/objects/pack2/{pack.name}"]).hexdigest(), pack.sha256)

    def test_a_damaged_set_aside_pack_does_not_take_the_place_of_the_whole_one(self):
        """W609."""
        pack = min(p for p in self.files if p.startswith(f"{REPO}/objects/pack/") and p.endswith(".pack"))
        data = self.files[pack]
        before = self.stub.snapshot()
        for bad in (data[:-30] + bytes([data[-30] ^ 1]) + data[-29:], data[:-5]):
            with self.subTest(len(bad)):
                self.stub.reset()
                self.stub.files[self.rid] = self.files = dict(before["files"][self.rid])
                self._also_aside(pack, bad)
                self.assertIn("Upgraded", self.upgrade(check=False).stdout)
                self._packs_are_what_the_log_says()

    def test_a_set_aside_pack_that_only_the_folder_beside_it_holds_is_taken(self):
        packs = sorted(p for p in self.files if p.startswith(f"{REPO}/objects/pack/") and p.endswith(".pack"))
        self._also_aside(packs[0], self.files[packs[0]])
        del self.files[packs[0]], self.files[f"{packs[0][:-5]}.idx"]
        self._stopped_once_everything_is_copied()
        copy = f"{REPO}/objects/pack2/{packs[0].rsplit('/', 1)[1]}"
        self.files[copy] = b"x" * len(self.files[copy])          # that copy is damaged: the new one is what the log must name
        self.assertIn("Upgraded", self.upgrade(check=False).stdout)
        self._packs_are_what_the_log_says()

    def test_a_push_of_an_older_version_whose_pack_is_also_set_aside_is_taken_in(self):
        """W609: a traceback at every run, and nobody could push."""
        self.upgrade()
        before = {p for p in self.files if "/objects/pack/" in p}
        commit_file(self.src, "late", "late\n", "late", self.env)
        format1.push(self.client, self.rid, REPO, self.src, self.env, ["refs/heads/main"])
        pack = next(p for p in self.files if "/objects/pack/" in p and p not in before and p.endswith(".pack"))
        self._also_aside(pack, self.files[pack])
        done = run_helper(["upgrade", URL, "--yes"], self.src, self.env, check=False)
        self.assertIn("Taken in", done.stdout + done.stderr)
        self.assertNotIn("Traceback", done.stderr)
        self._packs_are_what_the_log_says()
        self.assertEqual(run_git(["push", "origin", "main:refs/heads/new"], self.src, self.env, check=False).returncode, 0)

    def test_a_damaged_set_aside_pack_does_not_stop_a_take_in(self):
        """W610: nobody could push until it was moved away, for a branch that was broken in any case."""
        self.upgrade()
        self.files[f"{REPO}/refs/heads/gone"] = b"1" * 40 + b"\n"
        self.files[f"{REPO}/objects/aside/pack-{'d' * 40}.pack"] = b""
        for suffix in ("pack", "idx"):
            self.files[f"{REPO}/objects/aside/pack-{'e' * 40}.{suffix}"] = b"no pack"
        done = self.upgrade(check=False)
        self.assertIn("Taken in", done.stdout + done.stderr)
        self.assertIn("It is left where it is", done.stdout + done.stderr)
        commit_file(self.src, "late", "late\n", "late", self.env)
        self.assertEqual(run_git(["push", "origin", "main"], self.src, self.env, check=False).returncode, 0)

    def test_a_packfile_that_is_not_the_originals_copy_is_copied_again(self):
        """The same cause in ``objects/pack2``: the log then named a pack by the hash of the original and held other bytes."""
        self._stopped_once_everything_is_copied()
        copies = sorted(n for n in self.files if "/objects/pack2/" in n and n.endswith(".pack"))
        self.files[copies[0]] = b"x" * len(self.files[copies[0]])
        self.assertIn("Upgraded", self.upgrade().stdout)
        for pack in self.head().state.packs:
            self.assertEqual(hashlib.sha256(self.files[f"{REPO}/objects/pack2/{pack.name}"]).hexdigest(), pack.sha256)
        clone = self.work / f"clone-{self.tag}"
        run_git(["clone", URL, str(clone)], self.work, self.env)
        run_git(["fsck", "--full"], clone, self.env)

    def test_two_upgrades_leave_one_log_and_the_second_says_so(self):
        say = lambda text: None  # noqa: E731
        first = upgrade2.upgrade(self.client, self.rid, REPO, say=say)
        second = upgrade2.upgrade(self.client, self.rid, REPO, say=say)
        self.assertIn("Upgraded", first)
        self.assertIn("already in format 2", second)
        self.assertEqual(self.head().seq, 0)


class HalfDoneUpgradeTests(UpgradeCase):
    def test_a_fetch_from_an_upgrade_that_stopped_after_the_rename_says_so(self):
        def stop(*a, **k):
            raise upgrade2.UpgradeError("stopped here")

        with patch.object(upgrade2, "_copy_packs", stop), self.assertRaises(upgrade2.UpgradeError):
            upgrade2.upgrade(self.client, self.rid, REPO, say=lambda text: None, sleep=lambda s: None)
        done = run_git(["ls-remote", "origin"], self.src, self.env, check=False)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("started and did not finish", done.stderr)


class TakeInTests(UpgradeCase):
    def test_what_an_old_client_wrote_after_the_upgrade_is_kept_under_a_side_name_and_pushing_goes_on(self):
        self.upgrade()
        side = self.sha("side")
        self.files[f"{REPO}/refs/heads/late"] = side.encode() + b"\n"                      # an old push after the upgrade
        commit_file(self.src, "c.txt", "three\n", "third", self.env)
        refused = run_git(["push", "origin", "main"], self.src, self.env, check=False)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("run 'git-remote-seafile upgrade", refused.stderr)
        done = self.upgrade()
        self.assertIn("Taken in", done.stdout)
        self.assertEqual(self.head().state.refs["refs/heads/late-from-old-client"], side)
        run_git(["push", "origin", "main"], self.src, self.env)
        self.assertEqual(self.head().state.refs["refs/heads/main"], self.sha("main"))

    def test_what_an_older_version_writes_while_it_is_taken_in_is_not_retired_unread(self):
        """The folder goes to the retired list as a whole: a ref that changed after it was read would go with it."""
        self.upgrade()
        self.files[f"{REPO}/refs/heads/late"] = self.sha("side").encode() + b"\n"
        real, seq = repolog.commit, self.head().seq

        def commit(*args, **kw):
            late = next(k for k in self.files if "/refs.pre2-" in k and k.endswith("/heads/late"))
            self.files[late] = self.sha("main").encode() + b"\n"
            return real(*args, **kw)

        with patch.object(repolog, "commit", commit), self.assertRaises(upgrade2.UpgradeError) as caught:
            upgrade2.upgrade(self.client, self.rid, REPO, say=lambda text: None)
        self.assertIn("changed during upgrade. The old refs are kept", str(caught.exception))
        self.assertEqual(self.head().seq, seq, "nothing was written")

    def test_a_value_that_is_the_branch_already_gets_no_side_name(self):
        self.upgrade()
        self.files[f"{REPO}/refs/heads/main"] = self.sha("main").encode() + b"\n"
        text = upgrade2.upgrade(self.client, self.rid, REPO, say=lambda text: None)
        self.assertIn("Taken in: 0 value(s) an older version wrote, kept as nothing new. The log is at entry", text)
        self.assertEqual([n for n in self.head().state.refs if "from-old-client" in n], [])

    def test_a_take_in_that_has_no_room_for_the_packs_it_would_copy_does_not_start(self):
        self.upgrade()
        self.files[f"{REPO}/refs/heads/late"] = self.sha("side").encode() + b"\n"
        # an old client also wrote a pack after the upgrade: the take-in would copy it, and the disk is checked first
        pack = next(k for k in list(self.files) if k.startswith(f"{REPO}/objects/pack2/") and k.endswith(".pack"))
        self.files[f"{REPO}/objects/pack/pack-{'a' * 40}.pack"] = self.files[pack]
        self.files[f"{REPO}/objects/pack/pack-{'a' * 40}.idx"] = self.files[pack[:-5] + ".idx"]
        with patch.object(upgrade2, "scratch_shortfall", lambda needed: "not enough room"), self.assertRaises(upgrade2.UpgradeError) as caught:
            upgrade2.upgrade(self.client, self.rid, REPO, say=lambda text: None, sleep=lambda s: None)
        self.assertIn("not started: not enough room", str(caught.exception))

    def test_what_the_take_in_took_is_retired_so_gc_removes_it_after_a_month(self):
        self.upgrade()
        self.files[f"{REPO}/refs/heads/late"] = self.sha("side").encode() + b"\n"
        self.upgrade()
        head = self.head()
        removed = [r for r in head.state.retired if r.kind == "removed" and r.since == head.seq]
        self.assertEqual(len(removed), 1, "one list, written in the take-in's own entry")
        body = lists2.read_list(self.client, self.rid, REPO, removed[0].name, removed[0].sha256)
        self.assertTrue(any(n.startswith("refs.pre2-") for n in body), body)


class ALibraryPutBackDuringATakeIn(UpgradeCase):
    def test_repair_lists_the_large_file_whose_only_list_went(self):
        """W599: the entry landed and named an index that the restore had taken; ``repair`` listed again what ``payload2`` held, which was not this file, and ``upgrade`` had nothing to do."""
        self._vault_with([b"first"], [b"first"])
        self.upgrade()
        late, sha = b"stored by the old client", hashlib.sha256(b"stored by the old client").hexdigest()
        self.files[f"{REPO}/payload/objects/{sha[:2]}/{sha}"] = late
        first = hashlib.sha256(b"first").hexdigest()
        self.files[f"{REPO}/payload/objects/{first[:2]}/{first}"] = b"FIRST"          # taken over by the upgrade, so on its way out: never listed again
        before = set(self.files)
        files = [{"path": "late.bin", "sha256": sha, "size": len(late), "mode": "100644", "mtime_ns": 1}]
        commit_file(self.src, ".seafile-payload/manifest.json", json.dumps({"format": 2, "files": files}), "late snap", self.env)
        packs = {p for p in self.files if "/objects/pack/" in p}
        format1.push(self.client, self.rid, REPO, self.src, self.env, ["refs/heads/main"])
        self.assertTrue({p for p in self.files if "/objects/pack/" in p} - packs, "setup: an old client pushed")
        real = repolog._new_list_not_there

        def put_back(*args, **kw):          # the last look before the entry is sent
            found = real(*args, **kw)
            for name in [n for n in self.files if n not in before and ("/payload2/" in n or f"/{lists2.FOLDER}/" in n)]:
                del self.files[name]
            return found

        with patch.object(repolog, "_new_list_not_there", put_back):
            try:
                upgrade2.upgrade(self.client, self.rid, REPO, say=lambda text: None, sleep=lambda s: None)
            except upgrade2.UpgradeError:
                pass
        self.assertTrue([i for i in self.head().state.indexes if not any(n.endswith(i.name) for n in self.files)], "setup: the log names an index that is not there")
        repair2.repair(self.client, self.rid, REPO)
        listed = payload2.read_listing(self.client, self.rid, REPO, self.head().state.indexes).names
        self.assertEqual({h: {self.files[payload2.object_path(REPO, n)] for n in names} for h, names in listed.items()}, {sha: {late}, first: {b"first"}})
        self.assertNotIn(sha, self.head().state.lost)


class DamagedPacks(UpgradeCase):
    """W355: a pack that cannot be indexed ended the run in a traceback that did not name it, and after the upgrade blocked every push."""

    def damaged_copy(self) -> "tuple[str, bytes]":
        pack = next(k for k in sorted(self.files) if k.startswith(f"{REPO}/objects/") and k.endswith(".pack"))
        data = bytearray(self.files[pack])
        data[len(data) // 2] ^= 0xFF
        return pack, bytes(data)

    def test_the_upgrade_names_the_damaged_pack(self):
        pack, data = self.damaged_copy()
        self.files[pack] = data
        self.files.pop(pack[:-5] + ".idx", None)
        done = self.upgrade(check=False)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn(pack.rsplit("/", 1)[-1], done.stdout + done.stderr)
        self.assertNotIn("Traceback", done.stderr)

    def test_a_take_in_goes_on_past_a_new_pack_that_is_damaged_and_keeps_it(self):
        self.upgrade()
        _, data = self.damaged_copy()
        late = f"{REPO}/objects/pack/pack-{'d' * 40}.pack"
        self.files[late] = data
        self.files[f"{REPO}/refs/heads/late"] = self.sha("side").encode() + b"\n"
        done = self.upgrade(check=False)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn(f"pack-{'d' * 40}.pack", done.stdout + done.stderr)
        self.assertIn(late, self.files)
        head = self.head()
        self.assertIn("refs/heads/late-from-old-client", head.state.refs)
        retired = [n for r in head.state.retired for n in lists2.read_list(self.client, self.rid, REPO, r.name, r.sha256)]
        self.assertNotIn(f"objects/pack/pack-{'d' * 40}.pack", retired, "what was not taken in is not for gc to delete")
        commit_file(self.src, "c.txt", "three\n", "third", self.env)
        run_git(["push", "origin", "main"], self.src, self.env)


class APackThatGitCouldNotCheck(UpgradeCase):
    """W714: git had no time or no memory, and the take-in called the pack damaged, recorded the branch as broken for good, and no command looked at the pack again."""

    def an_older_push(self) -> str:
        self.upgrade()
        commit_file(self.src, "late.txt", "the only copy\n", "late", self.env)
        before = set(self.files)
        format1.push(self.client, self.rid, REPO, self.src, self.env, ["refs/heads/main"])
        return next(n for n in set(self.files) - before if n.endswith(".pack"))

    def elsewhere(self) -> pathlib.Path:
        other = init_repo(self.work / f"other-{self.tag}", self.env)
        commit_file(other, "z.txt", "z\n", "another history", self.env)
        return other

    def test_stops_the_take_in(self):
        late = self.an_older_push()
        before, real = self.head().seq, children.run

        def slow(args, kwargs):
            raise subprocess.TimeoutExpired(args, 300)

        def ended(code, words):
            def answer(args, kwargs):
                if kwargs.get("check"):
                    raise subprocess.CalledProcessError(code, args, b"", words)
                return subprocess.CompletedProcess(args, code, b"", words)
            return answer
        for how in (slow, ended(128, b"fatal: Out of memory, malloc failed"), ended(-9, b""), ended(1, b"fatal: something new")):
            def run(args, how=how, **kwargs):
                if {"verify-pack", "index-pack"} & set(args) and any(late.rsplit("/", 1)[1][:-5] in str(a) for a in args):
                    return how(args, kwargs)
                return real(args, **kwargs)
            with patch.object(children, "run", run), self.assertRaisesRegex(upgrade2.UpgradeError, "does not mean it is damaged"):
                upgrade2.upgrade(self.client, self.rid, REPO, say=lambda text: None, sleep=lambda s: None)
            self.assertEqual(self.head().seq, before)
        self.upgrade()
        self.assertEqual(self.head().state.broken, ())

    def test_a_damaged_header_that_claims_more_than_the_memory_is_damage(self):
        """Git says "Out of memory" of it on every computer: the file's own checksum is asked first."""
        late = self.an_older_push()
        good = self.files[late]
        self.files[late] = good[:12] + bytes([0x90]) + b"\xff" * 5 + b"\x0f" + good[19:]          # a commit of 2^45 bytes
        self.files.pop(late[:-5] + ".idx", None)
        self.stub.listing_cache.clear()
        said: "list[str]" = []
        upgrade2.upgrade(self.client, self.rid, REPO, say=said.append, sleep=lambda s: None)
        self.assertIn("damaged", " ".join(said))

    def test_one_that_git_cannot_read_and_that_sums_up_has_a_way_out(self):
        late = self.an_older_push()
        raw = b"PACK" + struct.pack(">II", 2, 1) + bytes([0x75]) + b"\x11" * 20 + zlib.compress(b"hello")          # a delta whose base is nowhere
        self.files[late] = raw + hashlib.sha1(raw).digest()
        self.files.pop(late[:-5] + ".idx", None)
        self.stub.listing_cache.clear()
        with self.assertRaisesRegex(upgrade2.UpgradeError, "If every computer says this of it, move it out"):
            upgrade2.upgrade(self.client, self.rid, REPO, say=lambda text: None, sleep=lambda s: None)

    def test_repair_records_no_branch_as_broken_when_git_was_stopped(self):
        """Over an older packfile that may hold what is missing, or in the clone that has everything."""
        late = self.an_older_push()
        good = self.files[late]
        self.files[late] = good[:40] + bytes([good[40] ^ 255]) + good[41:]
        self.files.pop(late[:-5] + ".idx", None)
        self.stub.listing_cache.clear()
        upgrade2.upgrade(self.client, self.rid, REPO, say=lambda text: None, sleep=lambda s: None)
        self.files[late] = good
        self.stub.listing_cache.clear()
        before, real, here = self.head().seq, children.run, os.getcwd()

        def run(args, **kwargs):
            if {"verify-pack", "index-pack"} & set(args) and any(late.rsplit("/", 1)[1][:-5] in str(a) for a in args):
                raise subprocess.TimeoutExpired(args, 300)
            return real(args, **kwargs)
        self.addCleanup(os.chdir, here)
        os.chdir(self.elsewhere())
        with patch.object(children, "run", run), self.assertRaisesRegex(upgrade2.UpgradeError, "stopped over a packfile that may hold"):
            repair2.repair(self.client, self.rid, REPO)
        # W733: neither is a download that failed, or room that was not there
        fetch, answers = upgrade2.fetch_and_verify_pack_pair, iter([None])

        def dropped(client, repo_id, folder, name, *rest):
            return "the connection was closed" if name == late.rsplit("/", 1)[1] else fetch(client, repo_id, folder, name, *rest)
        with patch.object(upgrade2, "fetch_and_verify_pack_pair", dropped), self.assertRaisesRegex(upgrade2.UpgradeError, f"is listed and did not come .{late.strip('/')}.*move it to another folder"):
            repair2.repair(self.client, self.rid, REPO)
        seen: "list[str]" = []

        def dropped_later(client, repo_id, folder, name, *rest):          # a packfile in use, at its second download: that one is not to be moved away
            seen.append(name)
            return "the connection was closed" if seen.count(name) > 1 else fetch(client, repo_id, folder, name, *rest)
        with patch.object(upgrade2, "fetch_and_verify_pack_pair", dropped_later), self.assertRaisesRegex(upgrade2.UpgradeError, "did not come whole when it was read again$"):
            repair2.repair(self.client, self.rid, REPO)
        seen.clear()

        def another_page(client, repo_id, folder, name, size, idx, local, *rest):          # the same wrong bytes each time: "damaged"
            seen.append(name)
            if seen.count(name) > 1:
                (local / name).write_bytes(b"please sign in")
                raise RuntimeError("not a packfile")
            return fetch(client, repo_id, folder, name, size, idx, local, *rest)
        said: "list[str]" = []
        with patch.object(upgrade2, "fetch_and_verify_pack_pair", another_page), self.assertRaisesRegex(upgrade2.UpgradeError, "did not come whole when it was read again$"):
            repair2.repair(self.client, self.rid, REPO, say=said.append)
        self.assertNotIn("move it out", " ".join(said))
        self.assertEqual(self.head().seq, before)
        with patch.object(scratch, "scratch_shortfall", lambda needed, where=None, read_back=0: next(answers, "no room")), self.assertRaisesRegex(upgrade2.UpgradeError, "there was no room"):
            repair2.repair(self.client, self.rid, REPO)
        self.assertEqual(self.head().seq, before)
        os.chdir(self.src)
        for question in ("rev-list", "cat-file"):          # the type of a branch's object too: main was called no commit, and to be deleted

            def no_memory(args, question=question, **kwargs):
                if question in args and "-C" not in args:          # in this clone
                    return subprocess.CompletedProcess(args, 128, b"", b"fatal: Out of memory, malloc failed")
                return run(args, **kwargs)
            with patch.object(children, "run", no_memory), self.assertRaisesRegex(git_util.GitStopped, "was stopped before it had an answer"):
                repair2.repair(self.client, self.rid, REPO)
            self.assertEqual(self.head().seq, before)
        os.chdir(here)

    def test_repair_records_no_branch_as_broken_over_a_list_it_could_not_read(self):
        """W733: a list of retired packfiles that did not come for a moment, in a clone without the history."""
        self.upgrade()
        gc2.merge_small(self.client, self.rid, REPO, gc2.Report(), threshold=1, freeze_bytes=10**12)
        for name in [n for n in self.files if n.startswith(f"{REPO}/objects/pack/pack-") or n.endswith(self.head().state.packs[0].name)]:
            del self.files[name]
        self.stub.listing_cache.clear()
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.elsewhere())
        real = repair2._from_retired

        def unread(*args):
            with patch.object(lists2, "read_list", side_effect=SeafileAPIError("HTTP 503")):
                return real(*args)
        retired = {n: self.files.pop(n) for n in list(self.files) if n.startswith(f"{REPO}/objects/pack2/")}
        self.assertTrue(retired)
        self.files[f"{REPO}/objects/pack2/kept.txt"] = b"the folder is there"
        self.stub.listing_cache.clear()
        with patch.object(repair2, "_from_retired", unread), self.assertRaisesRegex(upgrade2.UpgradeError, "a list of the packfiles taken out of use earlier could not be read"):
            repair2.repair(self.client, self.rid, REPO)
        self.assertEqual(self.head().state.broken, ())
        self.files.update(retired)
        self.stub.listing_cache.clear()
        with patch.object(repair2, "_from_retired", unread):          # the packfile itself is in the folder: found there, without the list (W736)
            told = repair2.repair(self.client, self.rid, REPO)
        self.assertTrue(told.succeeded, told)
        self.assertEqual(self.head().state.broken, ())
        self.stub.listing_cache.clear()
        again = repair2.repair(self.client, self.rid, REPO)          # reads everything the log names afresh
        self.assertTrue(again.succeeded, again)
        self.assertNotIn("Took the missing objects", str(again))

    def test_an_upgrade_that_git_was_stopped_in_says_how_the_lock_out_is_lifted(self):
        """W720: it was a traceback, and the older clients stayed locked out without a word."""
        self._vault_with([b"first"], [b"first"])
        with patch.object(repolog, "commit", side_effect=git_util.GitStopped("git rev-list was stopped")), self.assertRaises(upgrade2.UpgradeError) as caught:
            upgrade2.upgrade(self.client, self.rid, REPO, say=lambda text: None, sleep=lambda s: None)
        self.assertRegex(str(caught.exception), "(?s)git rev-list was stopped.*older")

    def test_the_large_files_that_came_with_a_broken_branch_are_kept_and_doctor_names_them(self):
        """W719, open: what a broken value needs is not known, and the large files that came with it are in no index, also once `repair` has made it whole.  Nothing deletes them, and doctor says so."""
        self._vault_with([b"first"], [b"first"])
        self.upgrade()
        there = b"stored by the old client"
        names = [hashlib.sha256(there).hexdigest()]
        name = f"{REPO}/payload/objects/{names[0][:2]}/{names[0]}"
        self.files[f"{REPO}/payload/objects/{names[0][:2]}/{names[0]}"] = there
        files = [{"path": "f.bin", "sha256": names[0], "size": len(there), "mode": "100644", "mtime_ns": 1}]
        commit_file(self.src, ".seafile-payload/manifest.json", json.dumps({"format": 2, "files": files}), "late snapshot", self.env)
        before = set(self.files)
        format1.push(self.client, self.rid, REPO, self.src, self.env, ["refs/heads/main"])
        late = next(n for n in set(self.files) - before if n.endswith(".pack"))
        good = self.files[late]
        self.files[late] = good[:40] + bytes([good[40] ^ 255]) + good[41:]
        self.files.pop(late[:-5] + ".idx", None)
        self.stub.listing_cache.clear()
        upgrade2.upgrade(self.client, self.rid, REPO, say=lambda text: None, sleep=lambda s: None)
        state = self.head().state
        self.assertTrue(state.broken)
        self.files[late] = good
        self.stub.listing_cache.clear()
        done = run_helper(["repair", URL], self.elsewhere(), self.env, check=False)
        self.assertEqual((done.returncode, self.head().state.broken), (0, ()), done.stdout + done.stderr)
        self.assertEqual(self.files[name], there)
        said = " | ".join(text for _level, text in doctor2.check(self.client, self.rid, REPO) or [])
        self.assertIn("1 large file(s) (24 bytes) in payload/objects were stored by an older version after the upgrade", said)

    def test_a_walk_that_was_ended_calls_no_branch_broken(self):
        self.an_older_push()
        before, real = self.head().seq, children.run

        def run(args, **kwargs):
            if "rev-list" in args:
                return subprocess.CompletedProcess(args, 128, "", "fatal: Out of memory, realloc failed")
            return real(args, **kwargs)
        with patch.object(children, "run", run), self.assertRaisesRegex(RuntimeError, "Out of memory"):
            upgrade2.upgrade(self.client, self.rid, REPO, say=lambda text: None, sleep=lambda s: None)
        self.assertEqual(self.head().seq, before)

    def test_one_that_is_damaged_and_restored_as_told_is_found_by_repair(self):
        """W716: what a take-in had left out was in no list, and ``repair`` said that nobody has it."""
        late = self.an_older_push()
        good = self.files[late]
        self.files[late] = good[:40] + bytes([good[40] ^ 255]) + good[41:]
        self.files.pop(late[:-5] + ".idx", None)
        self.stub.listing_cache.clear()
        said: "list[str]" = []
        upgrade2.upgrade(self.client, self.rid, REPO, say=said.append, sleep=lambda s: None)
        self.assertIn("restored from the library's history, run 'git-remote-seafile repair <url>'", " ".join(said))
        self.assertTrue(self.head().state.broken)
        self.files[late] = good
        self.stub.listing_cache.clear()
        done = run_helper(["repair", URL], self.elsewhere(), self.env, check=False)
        self.assertEqual((done.returncode, self.head().state.broken), (0, ()), done.stdout + done.stderr)

    def test_what_an_older_cleanup_had_set_aside_is_found_by_repair(self):
        for name in [n for n in self.files if n.startswith(f"{REPO}/objects/pack/pack-") and "da39a3" not in n]:
            self.files[name.replace("objects/pack/", "objects/aside/")] = self.files.pop(name)
        self.stub.listing_cache.clear()
        self.upgrade()
        for pack in self.head().state.packs:
            del self.files[f"{REPO}/objects/pack2/{pack.name}"]
        self.files[f"{REPO}/objects/pack2/keep.txt"] = b""
        self.stub.listing_cache.clear()
        done = run_helper(["repair", URL], self.elsewhere(), self.env, check=False)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def test_a_damaged_replaced_pack_hides_no_original(self):
        self.upgrade()
        gc2.merge_small(self.client, self.rid, REPO, gc2.Report(), threshold=1, freeze_bytes=10**12)
        del self.files[f"{REPO}/objects/pack2/{self.head().state.packs[0].name}"]
        old = next(n for n in sorted(self.files) if n.startswith(f"{REPO}/objects/pack2/") and n.endswith(".pack"))
        self.files[old] = self.files[old][:40] + bytes([self.files[old][40] ^ 255]) + self.files[old][41:]
        self.stub.listing_cache.clear()
        done = run_helper(["repair", URL], self.elsewhere(), self.env, check=False)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)


class ATakeInAfterGcMergedTheOldPacksAway(UpgradeCase):
    """The old packs stay in ``objects/pack`` for a month; a take-in copied every one the log no longer had under its old name (W167)."""

    def upgraded_then_merged(self) -> "tuple[str, set[str]]":
        run_git(["checkout", "-q", "-b", "only"], self.src, self.env)
        commit_file(self.src, "only.txt", "only on this branch\n", "only", self.env)
        format1.push(self.client, self.rid, REPO, self.src, self.env, ["refs/heads/only"])
        only = self.sha("only")
        run_git(["checkout", "-q", "main"], self.src, self.env)
        self.upgrade()
        run_git(["push", "-q", "origin", ":only"], self.src, self.env)
        first = {p.name for p in self.head().state.packs}
        run_helper(["gc", URL, "--full"], self.src, self.env)
        for name in first - {p.name for p in self.head().state.packs}:          # as `gc` does a day later
            for stored in (name, name[:-5] + ".idx"):
                self.files.pop(f"{REPO}/objects/pack2/{stored}", None)
        return only, first

    def upgraded_then_merged_within_the_hold(self) -> "tuple[str, set[str]]":
        """As above, but ``gc`` has not yet deleted the retired copies: they are still in ``objects/pack2``, named by no entry."""
        run_git(["checkout", "-q", "-b", "only"], self.src, self.env)
        commit_file(self.src, "only.txt", "only on this branch\n", "only", self.env)
        format1.push(self.client, self.rid, REPO, self.src, self.env, ["refs/heads/only"])
        only = self.sha("only")
        run_git(["checkout", "-q", "main"], self.src, self.env)
        self.upgrade()
        run_git(["push", "-q", "origin", ":only"], self.src, self.env)
        first = {p.name for p in self.head().state.packs}
        run_helper(["gc", URL, "--full"], self.src, self.env)
        return only, first

    def copied_back(self, first: "set[str]") -> "list[str]":
        return sorted(n for n in first if f"{REPO}/objects/pack2/{n}" in self.files)

    def test_a_value_the_log_still_holds_copies_no_old_pack(self):
        _only, first = self.upgraded_then_merged()
        self.files[f"{REPO}/refs/heads/late"] = self.sha("side").encode() + b"\n"
        before = {n for n in self.files if n.startswith(f"{REPO}/objects/pack2/")}
        packs = self.head().state.packs
        self.assertEqual(self.upgrade().stdout.count("Taken in"), 1)
        self.assertEqual(self.copied_back(first), [])
        self.assertEqual({n for n in self.files if n.startswith(f"{REPO}/objects/pack2/")}, before, "a value the log holds copies nothing at all (round 10 review, F6)")
        self.assertEqual(self.head().state.packs, packs)
        self.assertNotIn("refs/heads/late-from-old-client", self.head().state.broken)

    def test_a_value_only_an_old_pack_holds_brings_the_packs_back(self):
        only, first = self.upgraded_then_merged()
        self.files[f"{REPO}/refs/heads/late"] = only.encode() + b"\n"
        self.upgrade()
        self.assertEqual(self.copied_back(first), [], "no name is used again (round 10, R10-1)")
        stems = tuple(n[:-5] + "-" for n in first)
        self.assertTrue([p for p in self.head().state.packs if p.name.startswith(stems)], "the packs came back under fresh names")
        self.assertEqual(self.head().state.refs["refs/heads/late-from-old-client"], only)
        self.assertNotIn("refs/heads/late-from-old-client", self.head().state.broken)

    def test_a_value_only_a_retired_copy_still_in_the_hold_holds_is_not_called_broken(self):
        """Round 10, R10-1 (5A): the merged-away copy is still in ``objects/pack2`` for a day, but the log no longer names it."""
        only, first = self.upgraded_then_merged_within_the_hold()
        self.files[f"{REPO}/refs/heads/late"] = only.encode() + b"\n"
        self.upgrade()
        self.assertEqual(self.head().state.refs["refs/heads/late-from-old-client"], only)
        self.assertNotIn("refs/heads/late-from-old-client", self.head().state.broken)

    def test_the_forget_that_follows_never_deletes_a_pack_a_take_in_added(self):
        """Round 10, R10-1 (5B): the copy that came back under the old name was deleted by the ``gc`` that had retired that name."""
        only, first = self.upgraded_then_merged_within_the_hold()
        self.files[f"{REPO}/refs/heads/late"] = only.encode() + b"\n"
        self.upgrade()
        live = [p.name for p in self.head().state.packs]
        self.assertTrue(set(live) & {n for n in first} == set(), "a live pack carries a retired name")
        later = time.time() + 40 * 86400
        gc2.gc(self.client, self.rid, REPO, now=later)
        gone = [n for n in live if f"{REPO}/objects/pack2/{n}" not in self.files]
        self.assertEqual(gone, [], "a live pack was deleted")
        self.assertEqual([n for n in first if f"{REPO}/objects/pack2/{n}" in self.files], [], "the retired packs are the ones that go")


class ATakeInOfALargeFileThatWasOutOfUse(UpgradeCase):
    """W710: a cleanup had taken it out of use, an older version then wrote a branch that names it, and it was recorded as lost and deleted with its month."""

    def setUp(self):
        super().setUp()
        self.data = b"precious"
        self._vault_with([self.data], [self.data])
        self.snap = self.sha("HEAD")
        self.upgrade()
        head = self.head()
        self.names = [n for ns in payload2.read_listing(self.client, self.rid, REPO, head.state.indexes).names.values() for n in ns]
        out = lists2.write_lists(self.client, self.rid, REPO, "removed", head.top + 1, [f"payload2/{n[:2]}/{n}" for n in self.names])
        before = self.sha("HEAD~1")
        repolog.commit(self.client, self.rid, REPO, lambda state, seq: replace(state, refs={n: before if v == self.snap else v for n, v in state.refs.items()}, indexes=(),
                       retired=state.retired + lists2.retired(out, "removed", seq)), started_from=repolog.start_of(head))          # what `payload gc` writes when no branch names it
        for name in [n for n in self.files if n.startswith(f"{REPO}/payload/objects/")]:          # forgotten a month after the upgrade
            del self.files[name]
        self.files[f"{REPO}/refs/heads/keep"] = f"{self.snap}\n".encode()

    def test_it_is_copied_back_into_use(self):
        done = run_helper(["upgrade", URL, "--yes"], self.src, self.env)
        self.assertNotIn("recorded as lost", done.stdout + done.stderr)
        state = self.head().state
        self.assertEqual((state.refs["refs/heads/keep-from-old-client"], state.lost), (self.snap, ()))
        listed = [n for ns in payload2.read_listing(self.client, self.rid, REPO, state.indexes).names.values() for n in ns]
        self.assertEqual([self.files[f"{REPO}/payload2/{n[:2]}/{n}"] for n in listed], [self.data])
        self.assertFalse(set(listed) & set(self.names), "under a new name: a delete of the old one may be on its way")
        gc2.gc(self.client, self.rid, REPO, now=time.time() + 31 * 86400)
        self.assertEqual(self.files[f"{REPO}/payload2/{listed[0][:2]}/{listed[0]}"], self.data)

    def _copies(self) -> "list[str]":
        return [name for name, data in self.files.items() if name.startswith(f"{REPO}/payload2/") and data == self.data]

    def test_a_retired_list_that_is_gone_just_now_makes_nothing_lost(self):
        """W715: the list came back from the trash, and gc deleted the only copy with its month."""
        name = next(r.name for r in self.head().state.retired if r.kind == "removed" and any(n.startswith("payload2/") for n in lists2.read_list(self.client, self.rid, REPO, r.name, r.sha256)))
        kept = self.files.pop(f"{REPO}/lists2/{name}")
        self.stub.listing_cache.clear()
        done = run_helper(["upgrade", URL, "--yes"], self.src, self.env, check=False)
        self.assertNotIn("recorded as lost", done.stdout + done.stderr)
        self.assertEqual(self.head().state.lost, ())
        self.files[f"{REPO}/lists2/{name}"] = kept
        self.stub.listing_cache.clear()
        gc2.gc(self.client, self.rid, REPO, now=time.time() + 31 * 86400)
        self.assertTrue(self._copies())

    def test_gc_deletes_no_whole_copy_of_what_the_log_records_as_lost(self):
        with patch.object(upgrade2, "_out_of_use", return_value={}):          # as a version before W710 did
            upgrade2.upgrade(self.client, self.rid, REPO, say=lambda text: None, sleep=lambda s: None)
        self.assertEqual(len(self.head().state.lost), 1)
        report = gc2.gc(self.client, self.rid, REPO, now=time.time() + 31 * 86400)
        self.assertTrue(self._copies())
        self.assertIn("the log records it as lost", " ".join(report.notes))
        for name in self._copies():
            self.files[name] = b"damaged!"
        gc2.gc(self.client, self.rid, REPO, now=time.time() + 62 * 86400)
        self.assertFalse([n for n in self.files if n.startswith(f"{REPO}/payload2/") and self.files[n] == b"damaged!"], "a damaged one is no copy of it")

    def test_a_damaged_copy_is_not_taken_for_the_file(self):
        for name in self._copies():
            self.files[name] = b"damaged!"
        self.upgrade()
        self.assertEqual(len(self.head().state.lost), 1)

    def test_a_folder_that_cannot_be_asked_for_records_nothing_as_lost(self):
        real = upgrade2.holds_the_object

        def unread(client, repo_id, path, sha, **kwargs):
            if "/payload2/" in path:
                raise SeafileAPIError("injected")
            return real(client, repo_id, path, sha, **kwargs)
        before = self.head().seq
        with patch.object(upgrade2, "holds_the_object", unread), self.assertRaisesRegex(upgrade2.UpgradeError, "nothing was recorded as lost"):
            upgrade2.upgrade(self.client, self.rid, REPO, say=lambda text: None)
        self.assertEqual(self.head().seq, before)


class TakeInGuards(UpgradeCase):
    """Round 4: what a take-in asks before it locks anything, and what it never guesses."""

    def old_push(self) -> None:
        self.upgrade()
        self.files[f"{REPO}/refs/heads/late"] = self.sha("side").encode() + b"\n"

    def take_in(self) -> str:
        return upgrade2.upgrade(self.client, self.rid, REPO, say=lambda t: None, sleep=lambda s: None)

    def refs_untouched(self) -> None:
        self.assertIn(f"{REPO}/refs/heads/late", self.files)
        self.assertFalse([p for p in self.files if p.startswith(f"{REPO}/refs.pre2-") and p.endswith("/late")])

    def test_a_take_in_writes_nothing_if_a_cleanup_replaced_the_indexes_meanwhile(self):
        """W380: the take-in counted on large files the indexes named, and a cleanup had since taken them out of use."""
        from dataclasses import replace
        self._vault_with([b"aaaa"], [b"aaaa"])
        self.old_push()
        self.assertTrue(self.head().state.indexes)
        real = lists2.write_lists

        def cleanup_meanwhile(*args, **kwargs):
            written = real(*args, **kwargs)
            repolog.commit(self.client, self.rid, REPO, lambda state: replace(state, indexes=()), started_from=None)
            return written

        with patch.object(upgrade2.lists2, "write_lists", cleanup_meanwhile), self.assertRaisesRegex(upgrade2.UpgradeError, "replaced its indexes"):
            self.take_in()
        self.assertNotIn("refs/heads/late", self.head().state.refs)

    def test_a_large_file_another_machine_uploads_meanwhile_is_not_recorded_as_lost(self):
        """W516: the take-in had looked for it before, and wrote what it had found then."""
        import hashlib
        from dataclasses import replace
        from git_remote_seafile import payload2
        sha = hashlib.sha256(b"zzzz").hexdigest()
        self._vault_with([], [b"zzzz"])
        self.upgrade()
        self.files[f"{REPO}/refs/heads/late"] = self.sha("main").encode() + b"\n"
        real = lists2.write_lists

        def uploaded_meanwhile(*args, **kwargs):
            written = real(*args, **kwargs)
            name = f"{sha}-{self.head().top + 1}-deadbeef"
            self.client.mkdir_p(self.rid, f"{REPO}/payload2/{sha[:2]}")
            self.client.upload_file(self.rid, f"{REPO}/payload2/{sha[:2]}", name, b"zzzz", replace=False)
            index = payload2.write_index(self.client, self.rid, REPO, self.head().top + 1, [name])
            repolog.commit(self.client, self.rid, REPO, lambda state: replace(state, indexes=state.indexes + (index,), lost=()), started_from=None)
            return written

        with patch.object(upgrade2.lists2, "write_lists", uploaded_meanwhile):
            text = self.take_in()
        self.assertIn("Taken in: ", text)
        self.assertEqual(self.head().state.lost, ())
        self.assertNotIn("recorded as lost", text)

    def all_gone(self, folder: bool) -> None:
        """W517: with none of them left the upgrade recorded nothing, and every push of a new branch was refused with advice nobody could follow."""
        import hashlib
        gone = hashlib.sha256(b"zzzz").hexdigest()
        self._vault_with([], [b"zzzz"])
        if folder:
            self.client.mkdir_p(self.rid, f"{REPO}/payload/objects")
        said: "list[str]" = []
        text = upgrade2.upgrade(self.client, self.rid, REPO, say=said.append, sleep=lambda s: None, check_only=True)
        self.assertIn("1 large file(s) that old snapshots name are not in this repository", " ".join([text, *said]))
        self.upgrade()
        self.assertEqual(self.head().state.lost, (gone,))

    def test_large_files_that_are_all_gone_are_announced_and_recorded_as_lost(self):
        self.all_gone(folder=False)

    def test_the_same_when_their_folder_is_there_and_empty(self):
        self.all_gone(folder=True)

    def test_a_list_of_large_files_in_an_old_commit_that_makes_no_sense_stops_no_upgrade(self):
        """Nobody can mend an old commit: the upgrade says so before the lock, and records what the lists it can read name (review of W517)."""
        import hashlib
        (self.src / ".seafile-payload").mkdir()
        for name, text in (("conflict", "<<<<<<< ours\n"), ("not-a-list", "{}")):
            commit_file(self.src, ".seafile-payload/manifest.json", text, name, self.env)
        self._vault_with([], [b"zzzz"])
        said: "list[str]" = []
        try:
            text = upgrade2.upgrade(self.client, self.rid, REPO, say=said.append, sleep=lambda s: None, check_only=True)
        except upgrade2.UpgradeError as exc:
            self.fail(f"stopped by an old commit: {exc}")
        self.assertIn("2 list(s) of large files in old commits cannot be read", " ".join([text, *said]))
        self.upgrade()
        self.assertEqual(self.head().state.lost, (hashlib.sha256(b"zzzz").hexdigest(),))

    def test_a_copy_inside_the_library_is_checked_in_every_state(self):
        """``_copy_and_check``: the packs and the large files of an upgrade go through it."""
        source, target, wanted = "old/place", "new/place", {"a": 3, "b": 4}
        for already in ({}, {"a": b"aaa"}, {"a": b"aaa", "b": b"bbbb"}):
            for fails in ("", "refused", "drops one", "stores one short"):
                with self.subTest(already=sorted(already), fails=fails):
                    for path in [p for p in self.files if p.startswith((f"{REPO}/old/", f"{REPO}/new/"))]:
                        del self.files[path]
                    self.files.update({f"{REPO}/{source}/a": b"aaa", f"{REPO}/{source}/b": b"bbbb"})
                    self.files.update({f"{REPO}/{target}/{n}": data for n, data in already.items()})
                    real, asked = self.client.copy_entries, []

                    def copy(repo_id, src, names, dst):
                        asked.extend(names)          # noqa: B023
                        if fails == "refused":          # noqa: B023
                            raise SeafileAPIError("no")
                        real(repo_id, src, [n for n in names if not (fails == "drops one" and n == "b")], dst)          # noqa: B023
                        if fails == "stores one short" and "b" in names:          # noqa: B023
                            self.files[f"{REPO}/{target}/b"] = b"b"

                    with patch.object(self.client, "copy_entries", copy):
                        if fails and "b" not in already:
                            with self.assertRaisesRegex(upgrade2.UpgradeError, "run the upgrade again"):
                                upgrade2._copy_and_check(self.client, self.rid, REPO, source, target, wanted, "large file")
                        else:
                            upgrade2._copy_and_check(self.client, self.rid, REPO, source, target, wanted, "large file")
                            self.assertEqual((self.files[f"{REPO}/{target}/a"], self.files[f"{REPO}/{target}/b"]), (b"aaa", b"bbbb"))
                    self.assertEqual(asked, sorted(set(wanted) - set(already)), "what is there is not copied again")

    def test_every_pack_a_take_in_copies_lands_beside_an_index_of_the_same_stem(self):
        """Round 11 mutation M4 survived: a pack and its index copied under different fresh stems left a pack git cannot use."""
        self.old_push()
        pack = next(k for k in list(self.files) if k.startswith(f"{REPO}/objects/pack2/") and k.endswith(".pack"))
        self.files[f"{REPO}/objects/pack/pack-{'c' * 40}.pack"] = self.files[pack]
        self.files[f"{REPO}/objects/pack/pack-{'c' * 40}.idx"] = self.files[pack[:-5] + ".idx"]
        self.take_in()
        copied = [k for k in self.files if k.startswith(f"{REPO}/objects/pack2/") and k.endswith(".pack")]
        self.assertGreater(len(copied), 1)
        for name in copied:
            self.assertIn(name[:-5] + ".idx", self.files, name)

    def test_a_gc_that_takes_a_pack_out_of_the_log_while_the_take_in_walks_stops_it_before_it_writes(self):
        """Round 11, Opus O7: the walk judges which values are whole against the packs the log named at its start; a side ref must not be recorded on that judgement once one is gone."""
        from dataclasses import replace
        self.old_push()
        real = lists2.write_lists

        def after_a_gc(*args, **kwargs):
            repolog.commit(self.client, self.rid, REPO, lambda state: replace(state, packs=state.packs[1:]), started_from=None)
            return real(*args, **kwargs)

        with patch.object(lists2, "write_lists", after_a_gc), self.assertRaises(upgrade2.UpgradeError) as caught:
            self.take_in()
        self.assertIn("run the command again", str(caught.exception))
        self.assertNotIn("refs/heads/late-from-old-client", self.head().state.refs)

    def test_the_quota_is_asked_before_the_lock_like_the_upgrade_does(self):
        """Round 11, Opus O5: the take-in copies packs inside the library too; on a full one it stopped after the lock and the rename of refs/."""
        from git_remote_seafile.snapshot import payload_guards
        self.old_push()
        pack = next(k for k in list(self.files) if k.startswith(f"{REPO}/objects/pack2/") and k.endswith(".pack"))
        self.files[f"{REPO}/objects/pack/pack-{'b' * 40}.pack"] = self.files[pack]
        self.files[f"{REPO}/objects/pack/pack-{'b' * 40}.idx"] = self.files[pack[:-5] + ".idx"]
        with patch.object(payload_guards, "_account_quota", lambda client: (90, 100)), self.assertRaises(upgrade2.UpgradeError) as caught:
            self.take_in()
        self.assertIn("not started", str(caught.exception))
        self.assertIn("quota", str(caught.exception))
        self.refs_untouched()

    def test_a_name_that_is_no_pack_is_refused_before_the_lock_even_with_allow_low_disk(self):
        """Round 11, Opus O6: the listing of objects/pack ran only when the disk was checked, so the refusal came after the lock and the rename."""
        self.old_push()
        self.files[f"{REPO}/objects/pack/notapack.pack"] = b"x"
        with self.assertRaises(upgrade2.UpgradeError) as caught:
            upgrade2.upgrade(self.client, self.rid, REPO, say=lambda t: None, sleep=lambda s: None, allow_low_disk=True)
        self.assertIn("is not a name this tool writes", str(caught.exception))
        self.refs_untouched()

    def test_the_disk_is_asked_before_the_lock_even_with_no_new_pack(self):
        self.old_push()
        with patch.object(upgrade2, "scratch_shortfall", lambda needed: "not enough room"), self.assertRaises(upgrade2.UpgradeError):
            self.take_in()
        self.refs_untouched()

    def test_a_file_that_is_no_ref_stops_it_before_the_lock(self):
        self.old_push()
        self.files[f"{REPO}/refs/heads/not-a-ref"] = b"hello\n"
        with self.assertRaises(upgrade2.UpgradeError):
            self.take_in()
        self.refs_untouched()

    def test_it_refuses_a_repository_a_newer_version_writes(self):
        self.old_push()
        with patch.object(repolog, "WRITE_SUPPORTED", 0), self.assertRaises(repolog.NewerFormat):
            self.take_in()
        self.refs_untouched()

    def test_a_large_file_folder_that_cannot_be_listed_records_nothing_as_lost(self):
        from git_remote_seafile.client import SeafileAPIError
        self.old_push()
        real = self.client.list_dir_checked

        def fails(repo_id, path, *a, **k):
            if path.endswith("/payload/objects"):
                raise SeafileAPIError("HTTP 502")
            return real(repo_id, path, *a, **k)

        before = self.head().seq
        with patch.object(self.client, "list_dir_checked", fails), self.assertRaises(upgrade2.UpgradeError) as caught:
            self.take_in()
        self.assertIn("nothing was recorded as lost", str(caught.exception))
        self.assertEqual(self.head().seq, before)


class _AFolderAnsweredMissingOnce(UpgradeCase):
    """W370: every folder listing of a whole upgrade is answered "not found" in turn.  The upgrade stops, or ends as if nothing had happened.

    One upgrade for each listing is too long for one worker on a busy machine (W459), so the listings are shared out among subclasses."""

    SHARE, SHARES = 0, 4

    def outcome(self):
        state = self.head().state
        listed = payload2.read_listing(self.client, self.rid, REPO, state.indexes).hashes() if state.indexes else set()
        return sorted(state.refs.items()), len(state.packs), state.lost, sorted(listed)

    def run_with_a_missed_listing(self, miss: int):
        """``(how many listings there were, the path answered "not found", whether it ran to the end)``."""
        self.tearDown()
        self.suffix = f"-{miss}"          # a source repository of its own
        self.setUp()
        self._vault_with([b"aaaa", b"bbbb"], [b"aaaa", b"bbbb"])
        real = client_dirs._DirectoryMixin.list_dir_listing
        count, missed = [0], [""]

        def once(client, repo_id, path="/", *, fresh=False):
            listing = real(client, repo_id, path, fresh=fresh)
            if listing is not None:
                if count[0] == miss:
                    missed[0] = path
                    listing = None
                count[0] += 1
            return listing

        with patch.object(client_dirs._DirectoryMixin, "list_dir_listing", once):
            try:
                upgrade2.upgrade(self.client, self.rid, REPO, say=lambda text: None)
            except (upgrade2.UpgradeError, SeafileAPIError):
                return count[0], missed[0], False
        return count[0], missed[0], True

    def check_every_listing_of_this_share(self):
        total, _, done = self.run_with_a_missed_listing(-1)
        self.assertTrue(done)
        sound = self.outcome()[1:]
        self.assertEqual(sound[1], ())
        wrong = []
        for miss in range(self.SHARE, total, self.SHARES):
            _, path, done = self.run_with_a_missed_listing(miss)
            if done and self.outcome()[1:] != sound:
                wrong.append((miss, path, self.outcome()[1:]))
        self.assertEqual(wrong, [])


class AFolderAnsweredMissingOnceFirstShare(_AFolderAnsweredMissingOnce):
    SHARE = 0

    def test_no_listing_answered_missing_changes_what_the_upgrade_makes(self):
        self.check_every_listing_of_this_share()


class AFolderAnsweredMissingOnceSecondShare(_AFolderAnsweredMissingOnce):
    SHARE = 1

    def test_no_listing_answered_missing_changes_what_the_upgrade_makes(self):
        self.check_every_listing_of_this_share()


class AFolderAnsweredMissingOnceThirdShare(_AFolderAnsweredMissingOnce):
    SHARE = 2

    def test_no_listing_answered_missing_changes_what_the_upgrade_makes(self):
        self.check_every_listing_of_this_share()


class AFolderAnsweredMissingOnceFourthShare(_AFolderAnsweredMissingOnce):
    SHARE = 3

    def test_no_listing_answered_missing_changes_what_the_upgrade_makes(self):
        self.check_every_listing_of_this_share()


class UsersDefaultObjectFormatTests(UpgradeCase):
    """W371: ``init.defaultObjectFormat=sha256`` in the user's settings made every pack of a sha1 repository look damaged."""

    def test_upgrade_gc_and_repair_do_not_call_a_sound_pack_damaged(self):
        self.everything_with("[init]\n\tdefaultObjectFormat = sha256\n")

    def test_they_run_where_git_opens_a_bare_repository_only_by_name(self):
        """``safe.bareRepository=explicit`` (W561): their scratch repository is a bare one."""
        try:
            self.everything_with("[safe]\n\tbareRepository = explicit\n")
        except RuntimeError as exc:
            self.fail(str(exc))

    def everything_with(self, settings: str) -> None:
        config = self.work / f"gitconfig-{self.tag}"
        config.write_text(settings + "[user]\n\tname = t\n\temail = t@example.invalid\n", encoding="utf-8")
        with patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(config), "GIT_CONFIG_NOSYSTEM": "1"}):
            upgrade2.upgrade(self.client, self.rid, REPO, say=lambda text: None)
            self.assertEqual((self.head().state.object_format, self.head().state.broken), ("sha1", ()))
            run_git(["switch", "-q", "-c", "gone"], self.src, self.env)          # something for `gc --full` to remove, or it never builds its proof
            commit_file(self.src, "gone.txt", "gone\n", "gone", self.env)
            run_git(["push", "-q", "origin", "gone"], self.src, self.env)
            run_git(["push", "-q", "origin", ":gone"], self.src, self.env)
            for run in (lambda rep: gc2.merge_small(self.client, self.rid, REPO, rep, threshold=1, freeze_bytes=10**12, max_pack_bytes=None, say=lambda text: None),
                        lambda rep: gc2.full(self.client, self.rid, REPO, rep)):
                report = gc2.Report()
                run(report)
                self.assertNotIn("damaged", str(report))
            self.assertIn("nothing to repair", repair2.repair(self.client, self.rid, REPO))
            history = payload_history._scratch_history_repo(tempfile.mkdtemp(dir=self.work), self.src)          # payload gc's, filled from a sha1 repository
            self.assertEqual(run_git(["--git-dir", str(history), "rev-parse", "--show-object-format"], self.work, self.env).stdout.strip(), "sha1")


class InFlightTests(UpgradeCase):
    def _old_push_just_before_the_move(self, branch: str) -> str:
        """Upgrade while an older version pushes a new commit to *branch* right before the refs are moved; the commit."""
        real, new = upgrade2._rename_refs, []

        def then_an_old_push(*args, **kwargs):
            if not new:
                run_git(["checkout", "-q", "-B", branch], self.src, self.env)
                commit_file(self.src, "late.txt", "late\n", "late", self.env)
                new.append(self.sha(branch))
                format1.push(self.client, self.rid, REPO, self.src, self.env, [f"refs/heads/{branch}"])
            return real(*args, **kwargs)

        with patch.object(upgrade2, "_rename_refs", then_an_old_push):
            try:
                upgrade2.upgrade(self.client, self.rid, REPO, say=lambda text: None)
            finally:
                self.late = new[0]
        return new[0]

    def _late_commit_is_whole(self, branch: str) -> None:
        state = self.head().state
        self.assertEqual((state.refs[f"refs/heads/{branch}"], state.broken), (self.late, ()))
        dst = self.work / f"clone-{self.tag}"
        run_git(["clone", "-b", branch, URL, str(dst)], self.work, self.env)
        self.assertEqual((dst / "late.txt").read_text(), "late\n")

    def test_a_branch_pushed_just_before_the_refs_are_moved_brings_its_pack_along(self):
        self._old_push_just_before_the_move("late")
        self._late_commit_is_whole("late")

    def test_a_branch_moved_just_before_the_refs_are_moved_stops_the_upgrade_and_the_next_run_takes_it(self):
        with self.assertRaisesRegex(upgrade2.UpgradeError, "Nothing was written to the log. Run the upgrade again"):
            self._old_push_just_before_the_move("main")
        self.assertIsNone(repolog.read_head(self.client, self.rid, REPO))
        upgrade2.upgrade(self.client, self.rid, REPO, say=lambda text: None)
        self._late_commit_is_whole("main")

    def test_packs_whose_every_ref_went_meanwhile_are_not_upgraded_to_nothing(self):
        with patch.object(upgrade2, "_after_move", return_value=[]), self.assertRaisesRegex(upgrade2.UpgradeError, "has packfiles and no branch or tag"):
            upgrade2.upgrade(self.client, self.rid, REPO, say=lambda text: None)
        self.assertIsNone(repolog.read_head(self.client, self.rid, REPO))

    def test_an_old_clients_write_that_lands_while_the_upgrade_copies_is_taken_in_afterwards_and_nothing_is_lost(self):
        """Concurrency (audit of 2026-12-12): an old client's push lands in the new `refs/` between the upgrade's rename and entry 0."""
        side = self.sha("side")
        fired = []

        def fire():
            fired.append(1)
            self.files[f"{REPO}/refs/heads/late"] = side.encode() + b"\n"          # an old client's push lands

        def hook(path):
            return "objects/pack2" in path and "upload-link" not in path and not fired and any(p.startswith(f"{REPO}/refs.pre2-") for p in self.files)          # while it copies, after the rename

        self.stub.get_hooks.append((hook, fire))
        self.upgrade()
        self.assertTrue(fired, "the old client wrote while the upgrade was copying")
        self.assertEqual(self.head().seq, 0)
        self.assertNotIn("refs/heads/late", self.head().state.refs, "an old write is never taken for a ref of the log by itself")
        commit_file(self.src, "c.txt", "three\n", "third", self.env)
        refused = run_git(["push", "origin", "main"], self.src, self.env, check=False)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("run 'git-remote-seafile upgrade", refused.stderr)
        again = self.upgrade()
        self.assertIn("Taken in", again.stdout)
        self.assertEqual(self.head().state.refs["refs/heads/late-from-old-client"], side)
        run_git(["push", "origin", "main"], self.src, self.env)
        self.assertEqual(self.head().state.refs["refs/heads/main"], self.sha("main"))


class TheRenameOfRefs(UpgradeCase):
    """Round 12 (P2-3, P2-4, P2-5): the three things that can happen at the one step that cannot be undone."""

    def test_a_refused_rename_does_not_tell_the_person_that_the_branches_moved(self):
        from unittest.mock import patch
        from git_remote_seafile import upgrade2
        from git_remote_seafile.client import SeafileAPIError
        with patch.object(self.client, "rename_dir", side_effect=SeafileAPIError("refused")), self.assertRaises(upgrade2.UpgradeError) as caught:
            upgrade2.upgrade(self.client, self.rid, REPO, say=lambda t: None, no_backup=True)
        said = str(caught.exception)
        self.assertNotIn("were moved", said)
        self.assertNotIn("restore the branches", said)
        self.assertIn("delete", said, "the way out is the ticket: nothing moved")

    def test_a_listing_that_answers_not_found_once_does_not_drop_the_tags(self):
        from unittest.mock import patch
        from git_remote_seafile import upgrade2
        real = self.client.list_dir_checked
        fired: list[str] = []

        def sometimes_gone(rid, path="/", **kw):
            if "refs.pre2-" in path and path.endswith("/tags") and not fired:
                fired.append(path)
                return None
            return real(rid, path, **kw)

        with patch.object(self.client, "list_dir_checked", sometimes_gone), self.assertRaises(upgrade2.UpgradeError) as caught:
            upgrade2.upgrade(self.client, self.rid, REPO, say=lambda t: None, no_backup=True)
        self.assertTrue(fired)
        self.assertIn("could not be read", str(caught.exception))
        self.assertIsNone(repolog.read_head(self.client, self.rid, REPO), "entry 0 was not written on less than was read")
        upgrade2.upgrade(self.client, self.rid, REPO, say=lambda t: None, no_backup=True)          # the rerun finishes, with the tag
        self.assertIn("refs/tags/v1", self.head().state.refs)

    def test_a_read_after_the_rename_that_holds_less_than_the_survey_read_is_not_written(self):
        from unittest.mock import patch
        from git_remote_seafile import upgrade2
        real = self.client.list_dir_checked
        fired: list[str] = []

        def empty_once(rid, path="/", **kw):
            if "refs.pre2-" in path and path.endswith("/tags") and not fired:
                fired.append(path)
                return []          # an answer that looks like an empty folder
            return real(rid, path, **kw)

        with patch.object(self.client, "list_dir_checked", empty_once), self.assertRaises(upgrade2.UpgradeError) as caught:
            upgrade2.upgrade(self.client, self.rid, REPO, say=lambda t: None, no_backup=True)
        self.assertIn("survey read", str(caught.exception))
        self.assertIsNone(repolog.read_head(self.client, self.rid, REPO))

    def test_a_rename_that_landed_inside_another_machines_window_is_not_called_a_repository_without_branches(self):
        from unittest.mock import patch
        from git_remote_seafile import upgrade2
        real = upgrade2._rename_refs
        other: list[str] = []

        def after_another_machine_did_it(client, repo_id, base, facts=None, overtaken=None):
            if not other:          # machine B's whole upgrade runs, then A's rename finds nothing to move
                other.append("started")
                upgrade2.upgrade(client, repo_id, base, say=lambda t: None, sleep=lambda s: None, no_backup=True)
            return real(client, repo_id, base, facts, overtaken)

        with patch.object(upgrade2, "_rename_refs", after_another_machine_did_it):
            said = upgrade2.upgrade(self.client, self.rid, REPO, say=lambda t: None, sleep=lambda s: None, no_backup=True)
        self.assertIn("Another machine finished the upgrade first", said)
        self.assertIn("refs/heads/main", self.head().state.refs)

    def test_a_rename_the_server_refused_because_another_machine_moved_refs_first_does_not_tell_this_one_to_lift_the_ticket(self):
        """Round 12, P5-4 (V2): B's rename landed first, A's answered 404, and A said "delete the ticket" while B was in the middle of its upgrade."""
        from unittest.mock import patch
        from git_remote_seafile import upgrade2
        from git_remote_seafile.client import SeafileAPIError
        real = self.client.rename_dir
        done: list[str] = []

        def b_moved_it_first(repo_id, path, new_name):
            if not done:
                done.append("b")
                real(repo_id, path, "refs.pre2-bbbbbbbb")          # the other machine's rename, and its own ticket's window is still open
            raise SeafileAPIError("404 not found")

        with patch.object(self.client, "rename_dir", b_moved_it_first), self.assertRaises(upgrade2.UpgradeError) as caught:
            upgrade2.upgrade(self.client, self.rid, REPO, say=lambda t: None, sleep=lambda s: None, no_backup=True)
        said = str(caught.exception)
        self.assertIn("another machine is upgrading this repository now", said)
        self.assertNotIn("delete", said, "the ticket is the other machine's")


def repolog_list(client, rid, state):
    from git_remote_seafile import lists2

    out = []
    for item in state.retired:
        out += lists2.read_list(client, rid, REPO, item.name, item.sha256)
    return out



class DeadEndTests(UpgradeCase):
    """States an upgrade or a first push can leave behind: the command the message advises must get out of them (round 4, F1 and F6)."""

    def test_a_vault_with_a_broken_branch_upgrades(self):
        self._vault_with([b"aaaa"], [b"aaaa"])
        newest = sorted(p for p in self.files if p.startswith(f"{REPO}/objects/pack/") and p.endswith(".pack"))[-1]
        del self.files[newest]
        del self.files[newest[:-5] + ".idx"]
        said = upgrade2.upgrade(self.client, self.rid, REPO, say=lambda t: None, sleep=lambda s: None, confirm=lambda q: True)
        self.assertIn("recorded as broken", said)
        self.assertTrue(self.head().state.broken)

    def test_a_damaged_first_entry_blocks_repeating_an_upgrade(self):
        self.upgrade()
        entry = repolog.entry_path(REPO, 0)
        valid = self.files[entry]
        self.files[entry] = b"damaged"
        snapshot = self.files.copy()
        from git_remote_seafile import upgrade2
        with self.assertRaisesRegex(upgrade2.UpgradeError, "unreadable final log"):
            upgrade2.describe(self.client, self.rid, REPO)
        listing = run_git(["ls-remote", "origin"], self.src, self.env, check=False)
        self.assertIn("unreadable final log", listing.stderr)
        again = self.upgrade(check=False)
        self.assertNotEqual(again.returncode, 0)
        self.assertIn("unreadable final log", again.stderr + again.stdout)
        self.assertEqual(self.files, snapshot)
        self.files[entry] = valid
        self.assertEqual(run_git(["ls-remote", "origin"], self.src, self.env, check=False).returncode, 0)
        self.assertIn("refs/heads/main", self.head().state.refs)

    def test_doctor_reports_the_damaged_log_until_verified_restore(self):
        from git_remote_seafile import doctor2
        self.upgrade()
        entry = repolog.entry_path(REPO, 0)
        valid = self.files[entry]
        self.files[entry] = b"damaged"
        said = doctor2.check(self.client, self.rid, REPO)
        self.assertTrue(any(level == "FAIL" and "unreadable final log" in text for level, text in said), said)
        self.files[entry] = valid
        self.assertFalse([t for level, t in doctor2.check(self.client, self.rid, REPO) if level == "FAIL"])

    def test_first_push_damage_is_not_hidden_by_a_fresh_writer(self):
        url = "seafile://testlib/brand-new"
        run_git(["push", url, "main"], self.src, self.env)
        entry = repolog.entry_path("/brand-new", 0)
        self.files[entry] = b"damaged"
        from git_remote_seafile import remote2
        from types import SimpleNamespace
        from unittest.mock import patch

        helper = SimpleNamespace(client=self.client, repo_id=self.rid, repo_path="/brand-new")
        with patch.object(remote2, "_clone_dir", return_value=None), patch.dict("os.environ", SEAFILE_STRICT_REFS="0"):
            with self.assertRaisesRegex(repolog.LogDamaged, "unreadable final log"):
                remote2.read_log(helper)
        fresh = init_repo(self.work / "fresh-after-damage", self.env)
        commit_file(fresh, "later.txt", "later", "later", self.env)
        before = self.files.copy()
        result = run_git(["push", url, "main"], fresh, self.env, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unreadable final log", result.stderr)
        self.assertEqual(self.files, before)

    def test_a_vault_with_more_names_than_one_list_file_holds_upgrades(self):
        """Every list file is split (round 4, F2): a model of the 64 MiB wall at a small scale."""
        from unittest.mock import patch

        from git_remote_seafile import lists2, payload2
        blobs = [bytes([i]) * 9 for i in range(120)]
        self._vault_with(blobs, blobs[:1])
        with patch.object(lists2, "MAX_LIST_BYTES", 4096), patch.object(lists2, "MAX_NAMES_PER_LIST", 30), patch.object(payload2, "MAX_NAMES_PER_INDEX", 30):
            upgrade2.upgrade(self.client, self.rid, REPO, say=lambda t: None, sleep=lambda s: None, confirm=lambda q: True)
            state = self.head().state
            self.assertEqual(len(payload2.read_listing(self.client, self.rid, REPO, state.indexes).hashes()), 120)
            self.assertGreater(len([r for r in state.retired]), 3)
        self.assertTrue(all(len(v) <= 4096 for p, v in self.files.items() if p.startswith(f"{REPO}/lists2/")))



class TheRecordOfTheLastCleanupComesAlong(UpgradeCase):
    """0.10 kept what its cleanup saw in ``payload/gc-seen.json``; the upgrade carries it into the log (found by the carry-over check, 2026-12-13)."""

    def test_the_tips_move_into_the_head(self):
        import json
        self._vault_with([b"aaaa"], [b"aaaa"])
        self.files[f"{REPO}/payload/gc-seen.json"] = json.dumps({"refs/heads/gone": "a" * 40, "refs/heads/main": self.sha("main")}).encode()
        self.upgrade()
        self.assertEqual(lists2.read_seen(self.client, self.rid, REPO, self.head().state.seen), {"refs/heads/gone": "a" * 40, "refs/heads/main": self.sha("main")})

    def test_a_record_that_downloads_empty_does_not_stop_the_upgrade_half_way(self):
        """Round 6: listed and unreadable, it stopped the upgrade after the lock, on every run."""
        self._vault_with([b"aaaa"], [b"aaaa"])
        self.files[f"{REPO}/payload/gc-seen.json"] = b""
        checked = run_helper(["upgrade", URL, "--dry-run"], self.src, self.env, check=False)
        self.assertIn("gc-seen.json", checked.stdout + checked.stderr)
        done = self.upgrade(check=False)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertTrue([r for r in self.head().state.retired if r.kind == "damaged"])

    def test_a_record_with_a_line_that_is_no_ref_is_not_partly_taken(self):
        import json
        self._vault_with([b"aaaa"], [b"aaaa"])
        self.files[f"{REPO}/payload/gc-seen.json"] = json.dumps({"refs/heads/main": self.sha("main"), "not a ref": "x"}).encode()
        for not_a_record in (b"[1]", b"{", b'{"refs/heads/main": 5}'):
            with patch.object(upgrade2, "read_listed_text", return_value=not_a_record.decode()):
                self.assertEqual(upgrade2._old_cleanup_record(self.client, self.rid, REPO), ({}, True))
        self.upgrade()
        self.assertIsNone(self.head().state.seen)
        self.assertTrue([r for r in self.head().state.retired if r.kind == "damaged"])

    def test_a_record_that_cannot_be_read_is_not_taken_for_none(self):
        self._vault_with([b"aaaa"], [b"aaaa"])
        self.files[f"{REPO}/payload/gc-seen.json"] = b"{ torn"
        done = self.upgrade()
        self.assertIn("gc-seen.json cannot be read", done.stdout + done.stderr)
        self.assertIsNone(self.head().state.seen)
        self.assertTrue([r for r in self.head().state.retired if r.kind == "damaged"])



class TheWayBack(UpgradeCase):
    """An upgrade cannot be undone by this tool, so the folder is copied inside the library before anything of it changes (the maintainer, 2026-12-13)."""

    COPY = f"{REPO}.pre-0.12"

    def copied(self) -> "dict[str, bytes]":
        return {p[len(self.COPY):]: v for p, v in self.files.items() if p.startswith(self.COPY + "/") and not p.endswith("/UPGRADE-BACKUP.txt")}

    def original(self) -> "dict[str, bytes]":
        return {p[len(REPO):]: v for p, v in self.files.items() if p.startswith(REPO + "/")}

    def run_upgrade(self, *args: str, keep_days=-1):
        self.stub.faults["keep_days"] = keep_days
        self.addCleanup(self.stub.faults.pop, "keep_days", None)
        return run_helper(["upgrade", URL, "--yes", *args], self.src, self.env, check=False)

    def test_the_copy_is_the_repository_as_it_was_and_is_named_before_anything_changes(self):
        before = self.original()
        done = self.run_upgrade()
        said = done.stdout + done.stderr
        self.assertEqual(done.returncode, 0, said)
        self.assertEqual(self.copied(), before)
        self.assertIn(f"{self.COPY}/UPGRADE-BACKUP.txt", self.files)
        self.assertLess(said.index("To go back"), said.index("Copying the packfiles"))

    def test_no_history_does_not_stop_it_because_the_copy_is_the_way_back(self):
        done = self.run_upgrade(keep_days=0)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertNotIn("keeps no history", done.stdout + done.stderr)

    def test_no_backup_makes_none_and_says_what_is_left(self):
        done = self.run_upgrade("--no-backup", keep_days=0)
        said = done.stdout + done.stderr
        self.assertEqual(done.returncode, 0, said)
        self.assertIn("no copy is made", said)
        self.assertIn("keeps no history", said)
        self.assertEqual(self.copied(), {})

    def test_a_quota_too_small_for_the_copy_stops_before_anything(self):
        from unittest.mock import patch

        from git_remote_seafile.snapshot import payload_guards
        before = dict(self.files)
        with patch.object(payload_guards, "_account_quota", lambda client: (90, 100)), self.assertRaises(upgrade2.UpgradeError) as caught:
            upgrade2.upgrade(self.client, self.rid, REPO, say=lambda t: None, sleep=lambda s: None)
        self.assertIn("--no-backup", str(caught.exception))
        self.assertEqual(self.files, before)

    def test_a_copy_that_does_not_match_stops_before_the_original_is_touched(self):
        from unittest.mock import patch
        real = self.client.copy_entries

        def drops_one(repo_id, src, names, dst):
            return real(repo_id, src, [n for n in names if n != "HEAD"], dst)

        with patch.object(self.client, "copy_entries", drops_one), self.assertRaises(upgrade2.UpgradeError) as caught:
            upgrade2.upgrade(self.client, self.rid, REPO, say=lambda t: None, sleep=lambda s: None)
        self.assertIn("nothing of the repository was changed", str(caught.exception))
        self.assertIn(f"{REPO}/refs/heads/main", self.files)
        self.assertNotIn(f"{self.COPY}/UPGRADE-BACKUP.txt", self.files, "a copy that did not check is never marked as one to go back to")

    def test_an_earlier_copy_is_left_and_a_new_name_is_used(self):
        self.files[f"{self.COPY}/something"] = b"kept"
        done = self.run_upgrade()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(self.files[f"{self.COPY}/something"], b"kept")
        self.assertIn(f"{REPO}.pre-0.12-2/UPGRADE-BACKUP.txt", self.files)

    def test_a_run_again_counts_only_what_is_still_to_be_copied(self):
        from unittest.mock import patch

        asked: "list[int]" = []
        packs = {p: len(v) for p, v in self.files.items() if p.startswith(f"{REPO}/objects/pack/")}
        for path in list(packs)[:2]:          # as a stopped run leaves them: already in pack2
            self.files[path.replace("/objects/pack/", "/objects/pack2/")] = self.files[path]
        with patch.object(upgrade2, "quota_short", lambda client, needed: asked.append(needed) or None):
            upgrade2.upgrade(self.client, self.rid, REPO, say=lambda t: None, sleep=lambda s: None, check_only=True, no_backup=True)
        self.assertEqual(asked, [sum(packs.values()) - sum(list(packs.values())[:2])])

    def test_a_dry_run_says_the_size_and_changes_nothing(self):
        before = dict(self.files)
        done = run_helper(["upgrade", URL, "--dry-run"], self.src, self.env, check=False)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("a backup copy of", done.stdout)
        self.assertEqual(self.files, before)


if __name__ == "__main__":
    unittest.main()
