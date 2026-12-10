"""``gc --prune``: unreachable objects are set aside first and dropped by a later run (design draft 2, r56).

The one rule: an object leaves the repository only if it was in an aside pack at least the grace period
old, is in no ``objects/pack`` pack of that run, and no ref read after the listing reaches it.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_harness import REPO_ID, SeafileStub, commit_file, init_repo, make_helper_env, run_git  # noqa: E402

from git_remote_seafile import prune  # noqa: E402
from git_remote_seafile.client import SeafileClient  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
REPO = "/prunerepo"
URL = "seafile://testlib/prunerepo"
DAY = 86400
RECORD = f"{REPO}/objects/aside/pruned-refs.json"


class _Fixture(unittest.TestCase):
    def setUp(self):
        self.stub = SeafileStub().start()
        self.addCleanup(self.stub.stop)
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.work = Path(scratch.name)
        self.env = make_helper_env(self.work / "bin", self.stub.base_url, ROOT)
        self.src = init_repo(self.work / "src", self.env)
        run_git(["remote", "add", "origin", URL], self.src, self.env)
        self.main = self.commit("keep.txt", "main\n")
        self.push("main")
        run_git(["checkout", "-q", "-b", "doomed"], self.src, self.env)
        self.secret = self.commit("secret.txt", "a password\n")
        self.push("doomed")
        run_git(["checkout", "-q", "main"], self.src, self.env)

    # -- helpers ----------------------------------------------------------------
    def commit(self, name: str, text: str) -> str:
        commit_file(self.src, name, text, f"add {name}", self.env)
        return run_git(["rev-parse", "HEAD"], self.src, self.env).stdout.strip()

    def push(self, *spec: str) -> None:
        run_git(["push", "-q", "origin", *spec], self.src, self.env)

    def prune(self, **extra):
        client = SeafileClient(server_url=self.stub.base_url, token="e2e-token")
        out = io.StringIO()
        with contextlib.redirect_stderr(out):
            result = prune.prune_repository(client, REPO_ID, REPO, allow_low_disk=True, **extra)
        result["said"] = out.getvalue()
        return result

    def packs(self, folder: str = "pack") -> "list[str]":
        prefix = f"{REPO}/objects/{folder}/"
        return sorted(k[len(prefix):] for k in self.stub.files[REPO_ID] if k.startswith(prefix) and k.endswith(".pack"))

    def age(self, days: float) -> None:
        """Everything set aside so far looks *days* old, and was found that long ago."""
        for key in list(self.stub.files[REPO_ID]):
            if key.startswith(f"{REPO}/objects/aside/"):
                self.stub.mtimes[(REPO_ID, key)] = int(time.time() - days * DAY)
        record = self.record()
        if record.get("seen"):
            record["seen"] = {n: time.time() - days * DAY for n in record["seen"]}
            self.stub.files[REPO_ID][RECORD] = json.dumps(record).encode()

    def record(self) -> dict:
        try:
            return json.loads(self.stub.files[REPO_ID].get(RECORD, b"{}"))
        except ValueError:
            return {}

    def clone(self, name: str):
        proc = run_git(["clone", "-q", URL, str(self.work / name)], self.work, self.env, check=False)
        return proc, self.work / name

    def has(self, repo: Path, oid: str) -> bool:
        return run_git(["cat-file", "-e", oid], repo, self.env, check=False).returncode == 0

    def stored(self, oid: str) -> "set[str]":
        """Which folders hold *oid*, asked of git for every pack on the server."""
        found = set()
        for folder in ("pack", "aside"):
            for name in self.packs(folder):
                idx = self.stub.files[REPO_ID][f"{REPO}/objects/{folder}/{name[:-5]}.idx"]
                path = self.work / "probe.idx"
                path.write_bytes(idx)
                listed = subprocess.run(["git", "show-index"], input=path.read_bytes(), cwd=self.src,
                                        env=self.env, capture_output=True, check=True).stdout
                if oid.encode() in listed:
                    found.add(folder)
        return found


class PruneTests(_Fixture):
    def test_a_deleted_branch_is_set_aside_by_one_run_and_dropped_by_a_later_one(self):
        self.push(":doomed")
        first = self.prune()
        self.assertEqual(first["status"], "ok", first)
        self.assertGreater(first["set_aside"], 0)
        self.assertEqual(first["dropped"], 0)
        self.assertEqual(self.stored(self.secret), {"aside"})
        proc, clone = self.clone("after-one")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(self.has(clone, self.secret), "a fresh clone no longer receives it")

        early = self.prune()
        self.assertEqual((early["status"], early["dropped"]), ("ok", 0), early)
        self.assertEqual(self.stored(self.secret), {"aside"})

        self.age(8)
        last = self.prune()
        self.assertEqual(last["status"], "ok", last)
        self.assertGreater(last["dropped"], 0)
        self.assertEqual(self.stored(self.secret), set())
        proc, clone = self.clone("after-two")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(self.has(clone, self.main))

    def test_nothing_to_prune_writes_no_pack(self):
        before = self.packs()
        result = self.prune()
        self.assertEqual((result["status"], result["set_aside"], result["dropped"]), ("ok", 0, 0), result)
        self.assertEqual(self.packs(), before)
        self.assertEqual(self.packs("aside"), [])

    def test_a_branch_no_clone_has_comes_back_from_the_set_aside_pack(self):
        """The recovery USER_GUIDE section 10.1 gives."""
        self.push(":doomed")
        self.assertEqual(self.prune()["status"], "ok")
        proc, clone = self.clone("rescuer")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        for key, data in self.stub.files[REPO_ID].items():
            if key.startswith(f"{REPO}/objects/aside/") and key.endswith((".pack", ".idx")):
                (clone / ".git" / "objects" / "pack" / key.rsplit("/", 1)[1]).write_bytes(data)
        run_git(["branch", "back", self.secret], clone, self.env)
        run_git(["push", "-q", "origin", "back"], clone, self.env)
        proc, again = self.clone("after-recovery")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(self.has(again, self.secret))

    def test_a_restored_ref_is_rescued_by_the_next_run_whatever_the_age(self):
        self.push(":doomed")
        self.assertEqual(self.prune()["status"], "ok")
        self.age(30)
        # Restored by hand, as the web interface would: the objects are only in objects/aside.
        self.stub.files[REPO_ID][f"{REPO}/refs/heads/doomed"] = (self.secret + "\n").encode()
        broken, _ = self.clone("broken")
        self.assertNotEqual(broken.returncode, 0)
        result = self.prune()
        self.assertEqual(result["status"], "ok", result)
        self.assertGreater(result["rescued"], 0)
        self.assertEqual(result["dropped"], 0)
        proc, clone = self.clone("healed")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.stored(self.secret), {"pack"})

    def test_pushing_the_branch_again_after_a_prune_sends_what_it_needs(self):
        self.push(":doomed")
        self.assertEqual(self.prune()["status"], "ok")
        self.push("doomed")
        proc, clone = self.clone("again")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.age(8)
        self.assertEqual(self.prune()["status"], "ok")
        proc, clone = self.clone("after-drop")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("pack", self.stored(self.secret))

    def test_the_lost_ref_is_named_until_its_objects_are_gone(self):
        self.assertEqual(self.prune()["status"], "ok")          # records the tips
        self.push(":doomed")
        for result in (self.prune(), self.prune()):
            self.assertIn("refs/heads/doomed", result["said"])
            self.assertIn(self.secret[:12], result["said"])
        self.age(8)
        self.assertEqual(self.prune()["status"], "ok")
        self.assertNotIn("refs/heads/doomed", self.prune()["said"])

    def test_a_missing_time_counts_as_young(self):
        self.push(":doomed")
        self.assertEqual(self.prune()["status"], "ok")
        for key in self.stub.files[REPO_ID]:
            if key.startswith(f"{REPO}/objects/aside/"):
                self.stub.mtimes[(REPO_ID, key)] = None
        result = self.prune()
        self.assertEqual((result["status"], result["dropped"]), ("ok", 0), result)

    def test_a_graft_file_and_replace_refs_in_the_environment_change_nothing(self):
        run_git(["checkout", "-q", "main"], self.src, self.env)
        second = self.commit("two.txt", "2\n")
        self.push("main")
        graft = self.work / "grafts"
        graft.write_text(second + "\n", encoding="ascii")        # "second has no parent"
        with unittest.mock.patch.dict(os.environ, {"GIT_GRAFT_FILE": str(graft)}):
            result = self.prune()
        self.assertEqual((result["status"], result["set_aside"]), ("ok", 0), result)
        self.assertEqual(self.stored(self.main), {"pack"})


class TheRecordMustReadBack(unittest.TestCase):
    """A delete follows on the strength of the record, so an upload answered 2xx that did not land counts as
    not recorded (review of 0.10.19)."""

    def _write(self, client):
        said: list[str] = []
        ok = prune._write_record(client, "r", "/aside", {}, {"refs/heads/main": "a" * 40}, {}, [], {}, said.append)
        return ok, " ".join(said)

    def test_a_write_that_did_not_land_is_not_recorded(self):
        client = unittest.mock.MagicMock()
        with unittest.mock.patch.object(prune, "read_listed_text", return_value='{"aside": ["old.pack"]}'):
            ok, said = self._write(client)
        self.assertFalse(ok)
        self.assertIn("the record of what this run saw did not read back", said)

    def test_a_write_that_reads_back_is_recorded(self):
        written = {}
        client = unittest.mock.MagicMock()
        client.upload_file.side_effect = lambda rid, folder, name, body, **kw: written.update(body=body.decode())
        with unittest.mock.patch.object(prune, "read_listed_text", side_effect=lambda *a: written["body"]):
            ok, said = self._write(client)
        self.assertTrue(ok, said)


class PruneRefusalTests(_Fixture):
    def refused(self, why: str) -> None:
        before = {k: v for k, v in self.stub.files[REPO_ID].items() if "/objects/" in k}
        result = self.prune()
        self.assertEqual(result["status"], "error", result)
        self.assertIn(why, result["message"])
        after = {k: v for k, v in self.stub.files[REPO_ID].items() if "/objects/" in k}
        self.assertEqual({k for k in before if k.endswith(".pack")}, {k for k in after if k.endswith(".pack")})

    def test_a_numbered_copy_of_a_ref_stops_it(self):
        self.stub.files[REPO_ID][f"{REPO}/refs/heads/doomed (1)"] = (self.secret + "\n").encode()
        self.refused("doomed (1)")

    def test_a_ref_outside_the_known_namespaces_stops_it(self):
        self.stub.files[REPO_ID][f"{REPO}/refs/notes/x"] = (self.secret + "\n").encode()
        self.refused("refs/notes/x")

    def test_a_ref_nothing_holds_stops_it(self):
        self.stub.files[REPO_ID][f"{REPO}/refs/heads/ghost"] = ("1" * 40 + "\n").encode()
        self.refused("repair")

    def test_no_refs_at_all_stops_it(self):
        for key in [k for k in self.stub.files[REPO_ID] if k.startswith(f"{REPO}/refs/")]:
            del self.stub.files[REPO_ID][key]
        self.refused("no refs")

    def test_an_unreadable_aside_pack_stops_it(self):
        self.push(":doomed")
        self.assertEqual(self.prune()["status"], "ok")
        name = self.packs("aside")[0]
        self.stub.files[REPO_ID][f"{REPO}/objects/aside/{name}"] = b"not a pack"
        self.age(8)
        self.refused(name)

    def test_refs_that_change_during_the_run_stop_every_delete(self):
        self.push(":doomed")
        real = prune._verify_content

        def somebody_pushes(*args, **kwargs):
            real(*args, **kwargs)
            self.stub.files[REPO_ID][f"{REPO}/refs/tags/late"] = (self.main + "\n").encode()

        before = self.packs()
        with unittest.mock.patch.object(prune, "_verify_content", somebody_pushes):
            result = self.prune()
        self.assertEqual(result["status"], "error", result)
        self.assertIn("changed", result["message"])
        self.assertTrue(set(before) <= set(self.packs()), "nothing that was there is gone")

    def test_a_grace_period_under_a_day_is_refused(self):
        result = self.prune(grace_days=0.5)
        self.assertEqual(result["status"], "error")
        self.assertIn("at least 1", result["message"])


class PruneLimitTests(_Fixture):
    """Review r58."""

    def aside_then_age(self) -> None:
        self.push(":doomed")
        self.assertEqual(self.prune()["status"], "ok")
        self.age(8)

    def test_an_account_that_may_not_see_every_folder_is_refused_with_no_override(self):
        self.push(":doomed")
        before = self.packs()
        with unittest.mock.patch.object(SeafileClient, "hidden_history_risk", return_value="not the owner"):
            result = self.prune()
        self.assertEqual(result["status"], "error", result)
        self.assertIn("not the owner", result["message"])
        self.assertEqual((self.packs(), self.packs("aside")), (before, []))

    def test_a_failed_delete_is_incomplete_and_the_later_run_names_what_it_drops(self):
        self.assertEqual(self.prune()["status"], "ok")
        self.aside_then_age()
        real = SeafileClient.delete_entry

        def refuse_aside_packs(client, repo_id, path):
            if "/objects/aside/" in path and path.endswith(".pack"):
                raise ConnectionError("dropped")
            return real(client, repo_id, path)

        with unittest.mock.patch.object(SeafileClient, "delete_entry", refuse_aside_packs):
            result = self.prune()
        self.assertEqual((result["status"], result["dropped"]), ("incomplete", 0), result)
        self.assertIn("Warning: could not delete", result["said"])
        self.assertIn("Warning: not deleted:", result["said"])
        self.assertEqual(self.stored(self.secret), {"aside"})
        self.assertEqual(self.prune()["dropped"], 0, "a delete that may have happened is waited for again")
        self.age(8)
        result = self.prune()
        self.assertGreater(result["dropped"], 0)
        self.assertIn("DROPPED", result["said"])
        self.assertIn("refs/heads/doomed", result["said"])

    def test_the_first_run_ever_names_the_commits_it_sets_aside(self):
        self.push(":doomed")
        said = self.prune()["said"]
        self.assertIn(self.secret[:7], said)
        self.assertIn("add secret.txt", said)

    def test_a_pack_no_earlier_run_saw_is_not_due_whatever_its_time_says(self):
        self.aside_then_age()
        del self.stub.files[REPO_ID][f"{REPO}/objects/aside/pruned-refs.json"]
        result = self.prune()
        self.assertEqual((result["status"], result["dropped"]), ("ok", 0), result)
        self.age(8)
        self.assertGreater(self.prune()["dropped"], 0)

    def _restore_from_trash(self, kept: dict) -> None:
        for key, (data, mtime) in kept.items():
            self.stub.files[REPO_ID][key] = data
            self.stub.mtimes[(REPO_ID, key)] = mtime

    def test_a_pack_restored_from_the_trash_waits_the_grace_period_again(self):
        # Review r59: it keeps its old time, so the second run after the restore dropped it again.
        self.aside_then_age()
        kept = {k: (v, self.stub.mtimes[(REPO_ID, k)]) for k, v in self.stub.files[REPO_ID].items()
                if k.startswith(f"{REPO}/objects/aside/") and k.endswith((".pack", ".idx"))}
        self.assertGreater(self.prune()["dropped"], 0)
        self._restore_from_trash(kept)
        for _ in range(3):
            again = self.prune()
            self.assertEqual((again["status"], again["dropped"]), ("ok", 0), again)
        self.assertEqual(self.stored(self.secret), {"aside"})
        self.assertTrue(self.record()["seen"])
        self.age(8)
        self.assertGreater(self.prune()["dropped"], 0)

    def test_a_record_without_the_found_times_still_drops_on_schedule(self):
        self.aside_then_age()                                    # as 0.10.14 wrote it
        record = self.record()
        record.pop("seen")
        self.stub.files[REPO_ID][RECORD] = json.dumps(record).encode()
        self.assertGreater(self.prune()["dropped"], 0)

    def test_a_found_time_that_cannot_be_read_makes_the_pack_wait(self):
        self.aside_then_age()
        record = self.record()
        record["seen"] = {name: "soon" for name in record["aside"]}
        self.stub.files[REPO_ID][RECORD] = json.dumps(record).encode()
        self.assertEqual(self.prune()["dropped"], 0)

    def test_nothing_is_dropped_when_the_record_cannot_be_written_first(self):
        self.aside_then_age()
        self.stub.faults["upload_fail_path"] = "pruned-refs.json"
        result = self.prune()
        self.stub.faults.clear()
        self.assertEqual((result["status"], result["dropped"]), ("incomplete", 0), result)
        self.assertEqual(self.stored(self.secret), {"aside"})

    def test_an_unreadable_record_is_said_and_drops_nothing(self):
        self.aside_then_age()
        self.stub.files[REPO_ID][f"{REPO}/objects/aside/pruned-refs.json"] = b"not json"
        result = self.prune()
        self.assertEqual((result["status"], result["dropped"]), ("ok", 0), result)
        self.assertIn("what the last prune saw could not be read", result["said"])

    def test_a_run_with_nothing_to_do_changes_nothing(self):
        self.assertEqual(self.prune()["status"], "ok")
        before = dict(self.stub.files[REPO_ID])
        self.assertEqual(self.prune()["status"], "ok")
        objects = {k: v for k, v in self.stub.files[REPO_ID].items() if "/objects/" in k}
        self.assertEqual(objects, {k: v for k, v in before.items() if "/objects/" in k})


class PruneCommandTests(_Fixture):
    def cli(self, *args: str):
        # The launcher puts this checkout first: "-m" ran whatever version was installed (review r59).
        return subprocess.run([sys.executable, str(self.work / "bin" / "_grs_launcher.py"), "gc", URL, *args],
                              cwd=self.src, env=self.env, capture_output=True, text=True)

    def test_the_command_sets_aside_and_says_when_it_drops(self):
        self.push(":doomed")
        done = self.cli("--prune", "--allow-low-disk")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("older than that run's --grace-days (default 7)", done.stdout)
        self.assertEqual(self.stored(self.secret), {"aside"})

    def test_options_that_do_not_go_together_run_nothing(self):
        for args in (("--prune", "--tail"), ("--prune", "--min-packs", "3"), ("--grace-days", "3"),
                     ("--prune", "--grace-days", "0"), ("--prune", "--grace-days=x"),
                     ("--prune", "--grace-days", "inf"), ("--prune=1",), ("--prune", "--allow-non-owner")):
            done = self.cli(*args)
            self.assertEqual(done.returncode, 2, (args, done.stderr))
        self.assertIn("takes a number of days", self.cli("--prune", "--grace-days", "0").stderr)
        self.assertEqual(self.packs("aside"), [])

    def test_a_run_that_drops_says_the_history_still_holds_it(self):
        self.push(":doomed")
        self.assertEqual(self.cli("--prune", "--allow-low-disk").returncode, 0)
        self.age(8)
        done = self.cli("--prune", "--allow-low-disk")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("Dropped objects stay in the library's history", done.stdout)

    def test_a_stopped_run_says_nothing_was_dropped(self):
        self.stub.files[REPO_ID][f"{REPO}/refs/other/x"] = f"{self.main}\n".encode()
        done = self.cli("--prune", "--allow-low-disk")
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("Prune stopped, nothing was dropped", done.stderr)


if __name__ == "__main__":
    unittest.main()
