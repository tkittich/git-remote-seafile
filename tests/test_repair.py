"""test_repair.py - Tests for the broken-ref repair command (RUNBOOK 3.2, automated).

The stub serves real pack bytes, so the second repair run genuinely
downloads, indexes and enumerates what the first run uploaded -- the "clean"
verdict on the third run is earned by the same machinery a real server would
run, not by the stub agreeing with itself.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from git_remote_seafile.config import RemoteConfig
from git_remote_seafile.client import SeafileAPIError
from git_remote_seafile.repair import _int_size, repair_remote

_REPO = "/git-repo"


def _git(clone: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(clone), *args], check=True, capture_output=True)


def _history(td: Path, name: str = "clone") -> tuple[Path, str]:
    """A real one-commit clone; returns (path, tip sha)."""
    clone = td / name
    clone.mkdir()
    _git(clone, "init", "-q")
    _git(clone, "symbolic-ref", "HEAD", "refs/heads/main")
    (clone / "a.txt").write_text("repair me\n", encoding="utf-8")
    _git(clone, "add", "a.txt")
    _git(clone, "-c", "user.email=repair@example.com", "-c", "user.name=Repair",
         "commit", "-q", "-m", "one")
    sha = subprocess.run(
        ["git", "-C", str(clone), "rev-parse", "HEAD"],
        check=True, capture_output=True, text=True,
    ).stdout.strip()
    return clone, sha


class _StubClient:
    """Stateful stand-in for the Seafile API across repair's calls.

    ``pack_files`` maps names to real bytes, so a second run's scratch
    repository can index what the first run uploaded.
    """

    def __init__(self, refs: dict[str, str], pack_files: dict[str, bytes] | None = None):
        self.token = "token-r"
        self.refs = dict(refs)
        self.pack_files: dict[str, bytes] = dict(pack_files or {})
        self.uploaded: list[str] = []

    def list_dir(self, repo_id: str, path: str):
        p = "/" + str(path).strip("/")
        if p.endswith("/objects/pack"):
            return [
                {"name": n, "type": "file", "size": len(b)}
                for n, b in sorted(self.pack_files.items())
            ]
        if p.endswith("/refs/heads"):
            return [{"name": n, "type": "file", "size": 41} for n in sorted(self.refs)]
        return []

    def get_file_text(self, repo_id: str, path: str):
        p = "/" + str(path).strip("/")
        for name, sha in self.refs.items():
            if p == f"{_REPO}/refs/heads/{name}":
                return sha
        return None

    def upload_file(self, repo_id, dir_path, name, src_path, replace=True, progress_callback=None):
        self.pack_files[name] = Path(src_path).read_bytes()
        self.uploaded.append(name)

    def download_file_to(self, repo_id, path, dest, progress_callback=None, max_bytes=None):
        name = str(path).rstrip("/").rsplit("/", 1)[-1]
        data = self.pack_files.get(name)
        if data is None:
            return False
        Path(dest).write_bytes(data)
        return True


class _StubLock:
    def __init__(self, *args, **kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def maybe_renew(self, _interval):
        pass


_CFG = RemoteConfig(lock_timeout=15, lock_lease=60, lock_settle=0, auto_gc=False, gc_threshold=20)


def _repair(client, clone: Path, **kwargs):
    kwargs.setdefault("config", _CFG)
    kwargs.setdefault("verbose", False)
    kwargs.setdefault("local_repo", clone)
    with patch("git_remote_seafile.repair.RemoteLock", _StubLock):
        return repair_remote(client, "repo1", _REPO, **kwargs)


class TestRepair(unittest.TestCase):
    def test_a_dry_run_takes_no_lock_and_writes_nothing(self):
        """An account that may only read can still ask: writing the lock is a write."""
        with tempfile.TemporaryDirectory() as td:
            clone, sha = _history(Path(td))
            client = _StubClient({"main": sha})
            refused = MagicMock(side_effect=AssertionError("a dry run took the lock"))
            with patch("git_remote_seafile.repair.RemoteLock", refused):
                res = repair_remote(client, "repo1", _REPO, dry_run=True, config=_CFG, verbose=False,
                                    local_repo=clone)
            self.assertEqual(res["status"], "broken")
            self.assertEqual(client.uploaded, [])

    def test_a_disk_too_small_for_the_packs_is_a_refusal_before_any_download(self):
        """Triage T15: repair downloads every pack under the lock."""
        with tempfile.TemporaryDirectory() as td:
            clone, sha = _history(Path(td))
            client = _StubClient({"main": sha})
            client.pack_files["pack-" + "a" * 40 + ".pack"] = b"x" * 1000
            client.download_file_to = MagicMock(side_effect=AssertionError("downloaded"))
            tiny = MagicMock(free=10, total=10, used=0)
            with patch("git_remote_seafile.gc.shutil.disk_usage", return_value=tiny):
                res = _repair(client, clone)
            self.assertEqual(res["status"], "error")
            self.assertIn("Repair not started", res["message"])
            self.assertIn("--allow-low-disk", res["message"])
            self.assertEqual(client.uploaded, [])

    def test_broken_ref_is_repaired_and_then_the_remote_is_clean(self):
        """The full arc: broken -> dry-run -> repaired -> clean.

        The third run is the proof that matters: the coverage verdict comes
        from indexing the bytes the repair uploaded, so "clean" cannot be
        the stub agreeing with itself.
        """
        with tempfile.TemporaryDirectory() as td:
            clone, sha = _history(Path(td))
            client = _StubClient({"main": sha})

            res = _repair(client, clone, dry_run=True)
            self.assertEqual(res["status"], "broken")
            self.assertEqual(res["broken_refs"], [("refs/heads/main", sha)])
            self.assertEqual(client.uploaded, [], "a dry run uploads nothing")

            res = _repair(client, clone)
            self.assertEqual(res["status"], "ok")
            self.assertEqual(res["repaired"], ["refs/heads/main"])
            self.assertTrue(client.uploaded, "the repair uploaded packfiles")
            self.assertTrue(
                all(n in client.pack_files for n in client.uploaded),
                "the uploaded bytes are on the stub remote",
            )

            res = _repair(client, clone)
            self.assertEqual(res["status"], "clean", res)

    def test_a_clone_in_a_folder_outside_ascii_is_repaired(self):
        """Review r63: git's UTF-8 path was decoded with the machine's code page."""
        from git_remote_seafile import git_util
        asked: list[dict] = []
        real = git_util.subprocess.run

        def watch(*args, **kwargs):
            if kwargs.get("text"):
                asked.append(kwargs)
            return real(*args, **kwargs)

        with tempfile.TemporaryDirectory() as td:
            # The UTF-8 name as this filesystem encoding spells it, so it can be made under LC_ALL=C too.
            clone, sha = _history(Path(td), os.fsdecode("caf\u00e9 \u0e07\u0e32\u0e19".encode("utf-8")))
            with patch.object(git_util.subprocess, "run", watch):
                self.assertEqual(_repair(_StubClient({"main": sha}), clone)["status"], "ok")
        self.assertTrue(asked)
        self.assertEqual({k.get("encoding") for k in asked}, {"utf-8"})

    def test_the_pack_is_written_inside_the_clone(self):
        """Review r61: git cannot rename a pack across file systems, so a repository on E: with TEMP
        on C: could never be repaired.  A second volume cannot be had in CI: the place is checked."""
        from git_remote_seafile import repair as module
        written: list[Path] = []
        real = module.run_git_checked

        def watch(args, *a, **kw):
            if "pack-objects" in args:
                written.append(Path(args[-1]).resolve())
            return real(args, *a, **kw)

        with tempfile.TemporaryDirectory() as td:
            clone, sha = _history(Path(td))
            with patch.object(module, "run_git_checked", watch):
                self.assertEqual(_repair(_StubClient({"main": sha}), clone)["status"], "ok")
            self.assertTrue(written)
            self.assertTrue((clone / ".git").resolve() in written[0].parents, written[0])
            self.assertEqual(list((clone / ".git").glob("grs-repair-*")), [], "nothing is left behind")

    def test_a_lost_base_pack_under_a_surviving_tip_is_repaired(self):
        """Review 06cc623 (gemini B1): with the base pack lost and the tip's incremental
        pack still there, the tip *object* was present, so repair said "nothing to
        repair" while every clone failed on the ancestors.  The history is walked."""
        with tempfile.TemporaryDirectory() as td:
            clone, base = _history(Path(td))
            (clone / "b.txt").write_text("second\n", encoding="utf-8")
            _git(clone, "add", "b.txt")
            _git(clone, "-c", "user.email=repair@example.com", "-c", "user.name=Repair",
                 "commit", "-q", "-m", "two")
            tip = subprocess.run(["git", "-C", str(clone), "rev-parse", "HEAD"],
                                 check=True, capture_output=True, text=True).stdout.strip()
            objects = subprocess.run(
                ["git", "-C", str(clone), "rev-list", "--objects", tip, "--not", base],
                check=True, capture_output=True, text=True).stdout
            out = Path(td) / "incremental"
            out.mkdir()
            subprocess.run(["git", "-C", str(clone), "pack-objects", "-q", str(out / "pack")],
                           input="".join(line.split(" ")[0] + "\n" for line in objects.splitlines()),
                           check=True, capture_output=True, text=True)
            client = _StubClient({"main": tip},
                                 {p.name: p.read_bytes() for p in out.glob("pack-*")})

            res = _repair(client, clone, dry_run=True)
            self.assertEqual(res["status"], "broken", res)
            self.assertEqual(res["broken_refs"], [("refs/heads/main", tip)])
            self.assertEqual(_repair(client, clone)["status"], "ok")
            self.assertEqual(_repair(client, clone)["status"], "clean")

    def test_a_shallow_clone_is_refused_and_uploads_nothing(self):
        """fable-B1 / gemini-4-hydrogen-2-B2: from a depth-1 clone the pack held the tip
        without its parents, verified, and the run said "repaired" with the ref still broken."""
        with tempfile.TemporaryDirectory() as td:
            full, _base = _history(Path(td), "full")
            (full / "b.txt").write_text("second\n", encoding="utf-8")
            _git(full, "add", "b.txt")
            _git(full, "-c", "user.email=repair@example.com", "-c", "user.name=Repair",
                 "commit", "-q", "-m", "two")
            tip = subprocess.run(["git", "-C", str(full), "rev-parse", "HEAD"],
                                 check=True, capture_output=True, text=True).stdout.strip()
            shallow = Path(td) / "shallow"
            subprocess.run(["git", "clone", "-q", "--depth", "1", full.as_uri(), str(shallow)],
                           check=True, capture_output=True)
            client = _StubClient({"main": tip})

            res = _repair(client, shallow)
            self.assertEqual(res["status"], "error", res)
            self.assertIn("shallow", res["message"])
            self.assertIn("git fetch --unshallow", res["message"])
            self.assertEqual(client.uploaded, [])
            # a dry run still reports what is broken, from any clone
            self.assertEqual(_repair(client, shallow, dry_run=True)["status"], "broken")

    def test_a_listed_but_unreadable_pack_is_named_with_a_way_forward(self):
        """fable-B2: a pack cut short under its name stopped repair with git's raw text, which
        named neither the pack nor what to do."""
        with tempfile.TemporaryDirectory() as td:
            clone, sha = _history(Path(td))
            out = Path(td) / "full"
            out.mkdir()
            subprocess.run(["git", "-C", str(clone), "pack-objects", "-q", str(out / "pack")],
                           input=f"{sha}\n", check=True, capture_output=True, text=True)
            pack = next(out.glob("pack-*.pack"))
            client = _StubClient({"main": sha}, {pack.name: pack.read_bytes()[:20]})
            res = _repair(client, clone)
        self.assertEqual(res["status"], "error", res)
        self.assertIn(pack.name, res["message"])
        self.assertIn("RUNBOOK section 4", res["message"])
        self.assertEqual(client.uploaded, [])

    def test_a_ref_this_clone_has_nothing_for_is_said_not_handed_to_pack_objects(self):
        """fable-B2, second message: an empty object list made pack-objects fail with "expected
        object ID, got garbage"."""
        with tempfile.TemporaryDirectory() as td:
            clone, sha = _history(Path(td))
            client = _StubClient({"main": sha})
            self.assertEqual(_repair(client, clone)["status"], "ok")      # the remote now holds it
            with patch("git_remote_seafile.repair._incomplete_histories",
                       return_value=[("refs/heads/main", sha)]):
                res = _repair(client, clone)
        self.assertEqual(res["status"], "error", res)
        self.assertEqual(res["unrepaired"][0][0], "refs/heads/main")
        self.assertIn("holds nothing the remote lacks", res["unrepaired"][0][1])

    def test_a_healthy_remote_is_clean_without_uploading(self):
        with tempfile.TemporaryDirectory() as td:
            clone, sha = _history(Path(td))
            client = _StubClient({"main": sha})

            # First repair the remote, so it starts healthy.
            self.assertEqual(_repair(client, clone)["status"], "ok")
            uploaded = list(client.uploaded)

            client.uploaded.clear()
            res = _repair(client, clone)
            self.assertEqual(res["status"], "clean")
            self.assertEqual(client.uploaded, [], "a clean remote is not written to")
            del uploaded

    def test_a_clone_without_the_objects_leaves_the_ref_unrepaired(self):
        """Recovery runs from a clone that holds the objects; say so when it does not."""
        with tempfile.TemporaryDirectory() as td:
            _history(Path(td), "holder")  # exists to show the objects live somewhere
            sha = subprocess.run(
                ["git", "-C", str(Path(td) / "holder"), "rev-parse", "HEAD"],
                check=True, capture_output=True, text=True,
            ).stdout.strip()
            empty = Path(td) / "empty"
            empty.mkdir()
            _git(empty, "init", "-q")
            client = _StubClient({"main": sha})

            res = _repair(client, empty, local_repo=empty)
            self.assertEqual(res["status"], "error")
            self.assertEqual(res["repaired"], [])
            self.assertEqual(len(res["unrepaired"]), 1)
            self.assertEqual(res["unrepaired"][0][0], "refs/heads/main")
            self.assertIn("cannot enumerate", res["unrepaired"][0][1])
            self.assertEqual(client.uploaded, [], "nothing was uploaded from a clone that has nothing")

    def test_a_listed_pack_name_that_is_a_path_is_never_downloaded(self):
        """A name like ``..\\..\\evil.pack`` becomes a local path on Windows.

        Found by a real-server run: repair wrote the planted file outside its
        scratch directory because, unlike gc and fetch, it never validated the
        name it took from the listing.
        """
        with tempfile.TemporaryDirectory() as td:
            clone, sha = _history(Path(td))
            client = _StubClient({"main": sha})
            hostile = ["..\\..\\evil.pack", "../evil.pack", "pack-x\n.pack"]
            for name in hostile:
                client.pack_files[name] = b"not a pack"
            requested: list[str] = []
            real_download = client.download_file_to

            def spy(repo_id, path, dest, progress_callback=None, max_bytes=None):
                requested.append(str(path))
                return real_download(repo_id, path, dest, progress_callback, max_bytes)

            client.download_file_to = spy
            with patch("sys.stderr") as err:
                res = _repair(client, clone, dry_run=True)
            self.assertEqual(res["status"], "broken")
            self.assertEqual(requested, [], "no hostile name reached a download")
            written = "".join(c.args[0] for c in err.write.call_args_list)
            self.assertIn("invalid name", written)
            self.assertIn("ignoring pack file", written)

    def test_a_ref_that_is_listed_but_unreadable_is_an_error_not_a_clean_bill(self):
        """Skipping it with a warning let ``--dry-run`` say "clean" over the very
        ref that was broken; the tips are read the way ``gc`` reads its mirror."""
        with tempfile.TemporaryDirectory() as td:
            clone, sha = _history(Path(td))
            client = _StubClient({"main": sha, "damaged": ""})
            with self.assertRaises(SeafileAPIError) as ctx:
                _repair(client, clone, dry_run=True)
            self.assertIn("refs/heads/damaged", str(ctx.exception))
            self.assertIn("could not be read", str(ctx.exception))

    def test_the_pack_listing_is_taken_under_the_lock(self):
        """A listing taken before the lock can be reshaped by a compaction that
        finishes while we wait; the docstring promises the lock throughout."""
        with tempfile.TemporaryDirectory() as td:
            clone, sha = _history(Path(td))
            client = _StubClient({"main": sha})
            events: list[str] = []
            real_list = client.list_dir

            def spy(repo_id, path):
                if str(path).endswith("/objects/pack"):
                    events.append("list packs")
                return real_list(repo_id, path)

            class Lock(_StubLock):
                def __enter__(self):
                    events.append("lock")
                    return self

            client.list_dir = spy
            with patch("git_remote_seafile.repair.RemoteLock", Lock):
                repair_remote(client, "repo1", _REPO, config=_CFG, verbose=False,
                              local_repo=clone)
            self.assertEqual(events[0], "lock", events)
            self.assertIn("list packs", events)

    def test_a_transient_empty_pack_listing_is_asked_again_once(self):
        """200-with-empty for a directory that holds packs made every ref look
        broken, and a real run would re-upload the whole history."""
        with tempfile.TemporaryDirectory() as td:
            clone, sha = _history(Path(td))
            client = _StubClient({"main": sha})
            self.assertEqual(_repair(client, clone)["status"], "ok")  # packs now exist
            real_list = client.list_dir
            answers = {"empty_first": True}

            def flaky(repo_id, path):
                if str(path).endswith("/objects/pack") and answers["empty_first"]:
                    answers["empty_first"] = False
                    return []
                return real_list(repo_id, path)

            client.list_dir = flaky
            with patch("sys.stderr") as err:
                res = _repair(client, clone, dry_run=True)
            self.assertEqual(res["status"], "clean", res)
            self.assertNotIn("lists no packfiles", "".join(c.args[0] for c in err.write.call_args_list))

    def test_a_remote_that_really_lists_no_packs_is_repaired_and_says_so(self):
        with tempfile.TemporaryDirectory() as td:
            clone, sha = _history(Path(td))
            client = _StubClient({"main": sha})
            with patch("sys.stderr") as err:
                res = _repair(client, clone, dry_run=True)
            self.assertEqual(res["status"], "broken")
            self.assertIn("lists no packfiles at all", "".join(c.args[0] for c in err.write.call_args_list))

    def test_the_read_back_is_capped_at_the_size_that_was_uploaded(self):
        """A body longer than the pack just sent is not that pack; it must not be
        streamed to disk to find out (a hostile or broken server)."""
        with tempfile.TemporaryDirectory() as td:
            clone, sha = _history(Path(td))
            client = _StubClient({"main": sha})
            caps: dict[str, object] = {}
            real = client.download_file_to

            def spy(repo_id, path, dest, progress_callback=None, max_bytes=None):
                if Path(dest).name.startswith("verify-"):
                    caps[Path(dest).name] = (max_bytes, client.pack_files[str(path).rsplit("/", 1)[-1]])
                return real(repo_id, path, dest, progress_callback, max_bytes)

            client.download_file_to = spy
            self.assertEqual(_repair(client, clone)["status"], "ok")
            self.assertTrue(caps, "the repair read its upload back")
            for name, (cap, data) in caps.items():
                self.assertEqual(cap, len(data), name)

    def test_reading_the_tips_renews_the_lease(self):
        """Under the lock, a repository with thousands of tags takes minutes."""
        from git_remote_seafile.repair import _read_tips

        client = _StubClient({"main": "a" * 40, "dev": "b" * 40})
        renewed: list[int] = []
        tips = _read_tips(client, "repo1", _REPO, renew=lambda: renewed.append(1))
        self.assertEqual(len(tips), 2)
        self.assertGreaterEqual(len(renewed), 1)

    def test_a_listed_size_that_is_not_a_number_counts_as_zero(self):
        for raw, want in (("12", 12), (7, 7), ("abc", 0), (None, 0), (True, 0), (3.5, 0)):
            self.assertEqual(_int_size({"size": raw}), want, raw)
        self.assertEqual(_int_size({}), 0)

    def test_an_upload_that_lands_nothing_is_reported_not_silent(self):
        """An upload the listing cannot confirm fails the repair out loud.

        The manual procedure's trap is a repair that looks done and is not
        ("Everything up-to-date"); the automated one must fail rather than
        claim a ref it did not restore.
        """
        with tempfile.TemporaryDirectory() as td:
            clone, sha = _history(Path(td))
            client = _StubClient({"main": sha})

            def lying_upload(repo_id, dir_path, name, src_path, replace=True, progress_callback=None):
                client.uploaded.append(name)  # recorded, but nothing stored

            client.upload_file = lying_upload
            with patch("git_remote_seafile.repair.RemoteLock", _StubLock):
                with self.assertRaises(RuntimeError) as ctx:
                    repair_remote(
                        client, "repo1", _REPO,
                        config=_CFG, verbose=False, local_repo=clone,
                    )
            self.assertIn("could not be verified on the remote", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
