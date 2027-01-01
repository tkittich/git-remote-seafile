"""``upgrade <library> --all``: every repository of a library is found, shown and converted, and nothing else is touched."""

from __future__ import annotations

import contextlib
import pathlib
import subprocess
import sys
import unittest
from types import SimpleNamespace
from unittest import mock
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import format1  # noqa: E402
from e2e_harness import commit_file, init_repo, run_git, run_helper  # noqa: E402
from test_upgrade2 import REPO, URL, UpgradeCase  # noqa: E402

from git_remote_seafile import backup, doctor2, fence2, repolog, upgrade2, upgrade_all  # noqa: E402
from git_remote_seafile.client import SeafileAPIError, SeafileClient  # noqa: E402
from git_remote_seafile.url import parse_seafile_url, shell_quote  # noqa: E402


ALL = "seafile://testlib"
OTHER = "/team/other"


class TheSmallAids(UpgradeCase):
    def test_a_push_just_made_is_mentioned_before_anybody_is_locked_out(self):
        done = run_helper(["upgrade", URL, "--dry-run"], self.src, self.env)
        self.assertIn("something was pushed", done.stderr)

    def test_the_machines_that_take_snapshots_here_are_named_with_their_versions(self):
        run_git(["commit", "--allow-empty", "-q", "-m", "snapshot 2026-12-01T10:00:00+07:00 on old-laptop\n\nGit-Remote-Seafile: 0.10.23"], self.src, self.env)
        format1.push(self.client, self.rid, REPO, self.src, self.env, ["refs/heads/main"])
        done = run_helper(["upgrade", URL, "--dry-run"], self.src, self.env)
        self.assertIn("old-laptop (last 2026-12-01, version 0.10.23)", done.stderr)

    def test_machines_that_could_not_be_read_are_not_no_machines(self):
        """W568: the line that names the machines to update was left out when git failed."""
        failed = subprocess.CompletedProcess([], 128, b"", b"fatal: injected\n")
        with patch.object(upgrade2, "run_git_checked", return_value=failed):
            said = upgrade2._machines(SimpleNamespace(bare=self.src, env=self.env), ["1" * 40])
        self.assertEqual(said, "Whether machines take snapshots here could not be read (fatal: injected): if any do, update each before it runs again")

    def test_doctor_names_the_copy_that_still_takes_quota(self):
        self.upgrade()
        done = run_helper(["doctor", URL], self.src, self.env, check=False)
        self.assertIn("the copy from before the upgrade is still at 'old.pre-0.12'", done.stdout)


class TwoRepositories(UpgradeCase):
    """``/old``, ``/team/other``, a store, a backup copy and a folder that is none of these."""

    def setUp(self):
        super().setUp()
        src = init_repo(self.work / f"other-{self.tag}", self.env)
        commit_file(src, "o.txt", "other\n", "other", self.env)
        format1.push(self.client, self.rid, OTHER, src, self.env, ["refs/heads/main"])
        self.files["/plain/objects/note.txt"] = b"a folder that only looks a little like one\n"
        self.files["/plain/refs/list.txt"] = b"x\n"
        self.files["/store/.seafile-store"] = b"{}"
        self.files["/old.pre-0.12/refs/heads/main"] = b"0" * 40
        self.files["/old.pre-0.12/objects/pack/pack-" + "a" * 40 + ".pack"] = b"x"

    def all_of_it(self, *options: str, check: bool = True):
        return run_helper(["upgrade", ALL, "--all", *options], self.src, self.env, check=check)

class ACopySomebodyWentBackTo(TwoRepositories):
    """Upgrade review 2026-12-25, 3: going back is using the copy, and ``--all`` left it out by its name without a word."""

    def setUp(self):
        super().setUp()
        for name in [n for n in self.files if n.startswith("/old.pre-0.12/")]:
            del self.files[name]
        self.upgrade()
        self.copied = f"{REPO}.pre-0.12"
        self.stub.mtimes[(self.rid, f"{self.copied}/{backup.DONE_FILE}")] = 2_000_000_000
        for name in [n for n in self.files if n.startswith(f"{self.copied}/") and backup.DONE_FILE not in n]:
            self.stub.mtimes[(self.rid, name)] = 1_999_999_999

    def push_to(self, name: str) -> None:
        self.files[f"{self.copied}/{name}"] = self.sha("side").encode() + b"\n"
        self.stub.mtimes[(self.rid, f"{self.copied}/{name}")] = 2_000_000_100

    def test_a_copy_nobody_wrote_to_is_named_and_left_alone(self):
        done = self.all_of_it("--yes")
        self.assertIn(f"{ALL}{self.copied}: left alone, a backup copy nobody wrote to since it was made", done.stdout)
        self.assertIsNone(repolog.read_head(self.client, self.rid, self.copied))
        self.assertIn("bytes of the quota): delete it when you are satisfied", run_helper(["doctor", URL], self.src, self.env, check=False).stdout)

    def test_a_copy_an_older_version_pushed_to_is_converted_like_the_others_and_never_called_deletable(self):
        self.push_to("refs/heads/after")
        said = run_helper(["doctor", URL], self.src, self.env, check=False).stdout
        self.assertIn("it is a repository of its own now, so do not delete it", said)
        self.assertNotIn("delete it when", said)
        done = self.all_of_it("--yes")
        self.assertIn("2 of 2 converted.", done.stdout)
        head = repolog.read_head(self.client, self.rid, self.copied)
        assert head is not None
        self.assertIn("refs/heads/after", head.state.refs)
        self.assertIn(f"{ALL}{self.copied}: already converted", self.all_of_it("--yes").stdout)

    def test_each_trace_of_use_counts_and_none_does_not(self):
        self.assertFalse(backup.used(self.client, self.rid, self.copied))
        for name in ("refs/tags/v2", "objects/pack/pack-" + "b" * 40 + ".pack", ".git-lock.d/x.json", "log/0/0000000000"):
            with self.subTest(name=name):
                self.push_to(name)
                self.assertTrue(backup.used(self.client, self.rid, self.copied))
                del self.files[f"{self.copied}/{name}"]
                del self.stub.mtimes[(self.rid, f"{self.copied}/{name}")]
                for left in (".git-lock.d", "log", "log/0"):
                    self.stub.dirs.get(self.rid, set()).discard(f"{self.copied}/{left}")
                self.assertFalse(backup.used(self.client, self.rid, self.copied))

    def test_a_copy_without_its_note_is_in_use_only_where_use_left_something(self):
        """A run that stopped left no note to date the files by: what only use makes is then all there is to go on."""
        del self.files[f"{self.copied}/{backup.DONE_FILE}"]
        self.assertFalse(backup.used(self.client, self.rid, self.copied))
        self.push_to("log/0/0000000000")
        self.assertTrue(backup.used(self.client, self.rid, self.copied))

    def test_the_next_upgrade_does_not_call_a_copy_in_use_deletable(self):
        self.push_to("refs/heads/after")
        said: "list[str]" = []
        backup.copy(self.client, self.rid, REPO, say=said.append)
        self.assertIn("it is a repository in use, so it is left alone", " ".join(said))
        self.assertNotIn("delete it", " ".join(said))

    def test_a_repository_in_the_copy_of_a_whole_library_is_judged_by_its_own_files(self):
        whole = f"/{backup.ROOT_NAME}"
        for name in [n for n in self.files if n.startswith(f"{OTHER}/")]:
            self.files[whole + name] = self.files[name]
            self.stub.mtimes[(self.rid, whole + name)] = 1_999_999_999
        self.files[f"{whole}/{backup.DONE_FILE}"] = b"x"
        self.stub.mtimes[(self.rid, f"{whole}/{backup.DONE_FILE}")] = 2_000_000_000
        self.assertEqual((f"{whole}{OTHER}" in upgrade_all.find(self.client, self.rid).copies), True)
        self.stub.mtimes[(self.rid, f"{whole}{OTHER}/refs/heads/main")] = 2_000_000_100
        self.assertIn(f"{whole}{OTHER}", upgrade_all.find(self.client, self.rid).repositories)


class WholeLibrary(TwoRepositories):
    def test_a_repository_whose_upgrade_stopped_after_the_refs_were_moved_is_found(self):
        """Review of the classes D (W159): no ``refs/`` and no ``log/`` yet, and ``upgrade --all`` said "1 of 1 converted" without looking at it."""
        for name in [n for n in self.files if n.startswith(f"{OTHER}/refs/")]:
            self.files[name.replace(f"{OTHER}/refs/", f"{OTHER}/refs.pre2-1a2b3c4d/", 1)] = self.files.pop(name)
        self.assertIn(OTHER, upgrade_all.find(self.client, self.rid).repositories)

    def test_the_search_finds_repositories_and_stores_and_nothing_else(self):
        found = upgrade_all.find(self.client, self.rid)
        self.assertEqual(sorted(found.repositories), sorted([REPO, OTHER]))
        self.assertEqual(found.stores, ["/store"])
        self.assertEqual(upgrade_all.find(self.client, self.rid, "/team").repositories, [OTHER])

    def test_a_dry_run_shows_every_one_and_changes_nothing(self):
        before = dict(self.files)
        done = self.all_of_it("--dry-run")
        self.assertIn(f"{ALL}{REPO}: old format", done.stdout)
        self.assertIn(f"{ALL}{OTHER}: old format", done.stdout)
        self.assertIn(f"sfblob init {ALL}/store", done.stdout)
        self.assertIn("2 of 2 would go through. Nothing was changed.", done.stdout)
        self.assertEqual(self.files, before)

    def test_every_repository_is_converted_and_a_second_run_finds_nothing_to_do(self):
        done = self.all_of_it("--yes")
        self.assertIn("2 of 2 converted.", done.stdout)
        for base in (REPO, OTHER):
            self.assertIsNotNone(repolog.read_head(self.client, self.rid, base))
        self.assertEqual(self.files["/plain/refs/list.txt"], b"x\n")
        self.assertIsNone(repolog.read_head(self.client, self.rid, "/old.pre-0.12"), "a backup copy was upgraded")
        again = self.all_of_it("--yes")
        self.assertIn(f"{ALL}{OTHER}: already converted", again.stdout)
        self.assertNotIn("converted.", again.stdout.replace("already converted", ""))

    def test_one_that_cannot_be_converted_does_not_stop_the_others(self):
        self.files[f"{REPO}/refs/heads/main (1)"] = b"0" * 40 + b"\n"          # a conflict copy: only a person can say which value holds
        done = self.all_of_it("--yes", check=False)
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertIn("1 of 2 converted. Not converted: ", done.stdout)
        self.assertIsNotNone(repolog.read_head(self.client, self.rid, OTHER))
        self.assertIsNone(repolog.read_head(self.client, self.rid, REPO))
        self.assertIn("main (1)", done.stderr)          # the Error: line is on stderr (round 10, R10-9)
        self.assertIn("Error:", done.stderr)

    def test_without_a_terminal_it_asks_for_yes(self):
        done = self.all_of_it(check=False)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("--yes", done.stderr)

    def test_branches_are_still_there_after_it(self):
        self.all_of_it("--yes")
        clone = self.work / f"clone-{self.tag}"
        run_git(["clone", "-q", ALL + OTHER, str(clone)], self.work, self.env)
        self.assertTrue((clone / "o.txt").exists())


class HowTheFolderWasTyped(UpgradeCase):
    """W706: the names printed were cut out of the address by its text, and the advised command made an empty store at one that is nowhere."""

    def test_every_name_printed_is_an_address_of_the_place(self):
        src = init_repo(self.work / f"other-{self.tag}", self.env)
        commit_file(src, "o.txt", "other\n", "other", self.env)
        format1.push(self.client, self.rid, "/my team/other", src, self.env, ["refs/heads/main"])
        self.files["/my team/50% $x/.seafile-store"] = b"{}"
        server = "seafile://" + self.stub.base_url
        for typed, base in (("seafile://testlib/my%20team", "seafile://testlib"), ("seafile://testlib//my team/", "seafile://testlib"), ("seafile://testlib", "seafile://testlib"),
                            (server.replace("http://", "http://me:s3cret@") + "/testlib/my%20team", server + "/testlib")):
            with self.subTest(typed=typed):
                done = run_helper(["upgrade", typed, "--all", "--dry-run"], self.src, self.env)
                self.assertIn(f"  {base}/my team/other: old format", done.stdout)
                store = f"{base}/my team/50%25 $x"
                self.assertIn(f"converted with two commands: sfblob init {shell_quote(store)}, then sfblob upgrade", done.stdout)
                self.assertEqual(parse_seafile_url(store).repo_path, "/my team/50% $x")
                self.assertNotIn("s3cret", done.stdout + done.stderr)
        done = run_helper(["upgrade", "seafile://testlib/my%20team", "--all", "--yes"], self.src, self.env)
        self.assertIn("1 of 1 converted.", done.stdout)


class WhatGoesWrongInTheMiddle(TwoRepositories):
    def run_all(self, **options) -> "tuple[int, str]":
        said: "list[str]" = []
        failed = upgrade_all.run(self.client, self.rid, ALL, "", say=said.append, confirm=None, **options)
        return failed, "\n".join(said)

    def test_too_little_quota_for_the_copies_starts_nothing(self):
        before = dict(self.files)
        with patch.object(upgrade2, "quota_short", return_value="the copy needs more than the quota has left"):
            _failed, said = self.run_all(dry_run=True)
            self.assertIn("free space first, or add --no-backup", said)
            with self.assertRaisesRegex(upgrade2.UpgradeError, "not started: the copy needs"):
                self.run_all()
        self.assertEqual(self.files, before)

    def test_what_stopped_is_called_what_the_log_says_it_is(self):
        """Upgrade review 2026-12-25, 1: a failure after the commit was "was not converted"."""
        real = upgrade2.upgrade

        def fails_after(client, repo_id, folder, **options):
            real(client, repo_id, folder, **options)
            raise SeafileAPIError("HTTP 503 busy")

        with patch.object(upgrade2, "upgrade", fails_after):
            failed, said = self.run_all()
        self.assertEqual(failed, 2)
        self.assertIn(f"{ALL}{REPO} was converted, and then something failed (HTTP 503 busy)", said)
        self.assertNotIn("not converted", said.lower())
        self.assertIn("2 of 2 converted. Converted, but to be checked: ", said)

    def test_one_that_cannot_be_looked_at_after_it_stopped_is_not_known(self):
        with patch.object(upgrade2, "upgrade", side_effect=upgrade2.UpgradeError("boom")), patch.object(repolog, "has_entries", side_effect=SeafileAPIError("HTTP 503")):
            failed, said = self.run_all()
        self.assertEqual(failed, 2)
        self.assertIn(f"{ALL}{REPO} stopped, and it cannot be told whether it was converted (HTTP 503): boom", said)
        self.assertIn("0 of 2 converted. Not known: ", said)

    def test_late_work_that_was_not_taken_in_is_not_called_not_converted(self):
        self.run_all()
        self.files[f"{REPO}/refs/heads/late"] = self.sha("side").encode() + b"\n"
        with patch.object(upgrade2, "upgrade", side_effect=upgrade2.UpgradeError("boom")):
            failed, said = self.run_all()
        self.assertEqual(failed, 1)
        self.assertIn(f"{ALL}{REPO} was converted before, and what an older version wrote into it since was not taken in: boom", said)
        self.assertIn("0 of 1 converted. Not taken in: ", said)

    def test_one_that_stops_half_way_is_named_and_the_next_still_runs(self):
        real = upgrade2.upgrade

        def fails_for_one(client, repo_id, folder, **options):
            if folder == REPO:
                raise upgrade2.UpgradeError("the server refused to copy the packs")
            return real(client, repo_id, folder, **options)

        with patch.object(upgrade2, "upgrade", fails_for_one):
            failed, said = self.run_all()
        self.assertEqual(failed, 1)
        self.assertIn(f"{ALL}{REPO} was not converted: the server refused", said)
        self.assertIn("1 of 2 converted.", said)

    def test_one_that_cannot_be_looked_at_is_in_the_counts(self):
        """Walk-through of 2026-12-25: "1 of 1 would go through" was said of two repositories, one of which could not be read, with exit 1."""
        real = upgrade2.describe

        def not_for_one(client, repo_id, folder):
            if folder == REPO:
                raise upgrade2.UpgradeError("damaged: run 'git-remote-seafile repair <url>'")
            return real(client, repo_id, folder)

        with patch.object(upgrade2, "describe", not_for_one):
            failed, said = self.run_all(dry_run=True)
            self.assertEqual(failed, 1)
            self.assertIn("1 of 2 would go through. 1 could not be looked at. Nothing was changed.", said)
            self.assertIn(f"{ALL}{REPO}: cannot be looked at (damaged: run 'git-remote-seafile repair {ALL}{REPO}')", said)
            failed, said = self.run_all()
            self.assertEqual(failed, 1)
            self.assertIn(f"1 of 2 converted. 1 could not be looked at. Not converted: {ALL}{REPO}.", said)
            failed, said = self.run_all()          # nothing old is left, and one is still not known
            self.assertEqual(failed, 1)
            self.assertIn(f"1 could not be looked at: {ALL}{REPO}. Nothing was changed. Run the same command again", said)

    def test_a_check_that_fails_after_converting_does_not_say_not_converted(self):
        """W392."""
        with patch.object(doctor2, "check", side_effect=OSError("HTTP 503")):
            failed, said = self.run_all()
        self.assertEqual(failed, 2)
        self.assertIn("was converted, but could not be checked afterwards (HTTP 503)", said)
        self.assertIn("2 of 2 converted. Converted, but to be checked: ", said)

    def test_a_converted_repository_that_does_not_check_is_reported(self):
        with patch.object(doctor2, "check", return_value=[("FAIL", "a packfile the log names is missing")]):
            failed, said = self.run_all()
        self.assertEqual(failed, 2)
        self.assertIn("was converted and then did not check: a packfile the log names is missing", said)

    def test_a_converted_repository_with_no_log_is_reported(self):
        with patch.object(doctor2, "check", return_value=None):
            failed, said = self.run_all()
        self.assertEqual(failed, 2)
        self.assertIn("was converted and then did not check: it has no log after the upgrade", said)


class AFolderThatCannotBeRead(TwoRepositories):
    def test_a_listed_folder_that_answers_not_found_stops_the_search(self):
        """W384: its repository was left out, not named as skipped, and the exit code was 0."""
        real = SeafileClient.list_dir_checked
        for gone in (OTHER, f"{OTHER}/objects"):
            with self.subTest(gone=gone), mock.patch.object(SeafileClient, "list_dir_checked", lambda c, rid, p, gone=gone, **kw: None if p == gone else real(c, rid, p, **kw)):
                with self.assertRaisesRegex(upgrade2.UpgradeError, "could not be read"):
                    upgrade_all.find(self.client, self.rid)


class OneShortListing(TwoRepositories):
    """W798, W799: one answer that lacks one name, at every listing of one folder; every other answer is right."""

    def asked_with_one_short(self, folder: str, name: str, run):
        """What *run* gives with *name* left out of the first, second... listing of *folder*, until there is no such listing."""
        real, before = SeafileClient.list_dir_checked, dict(self.files)
        for at in range(1, 30):
            asked = []

            def short(client, repo_id, path, *args, asked=asked, at=at, **kwargs):
                found = real(client, repo_id, path, *args, **kwargs)
                asked += [path] if path.rstrip("/") == folder else []
                return [e for e in found if e.get("name") != name] if found and path.rstrip("/") == folder and len(asked) == at else found
            self.files.clear()
            self.files.update(before)
            with patch.object(SeafileClient, "list_dir_checked", short):
                got = run()
            yield got
            if len(asked) < at:
                self.assertGreater(at, 2, "asked once and believed")
                return
        self.fail("no end of listings")

    def test_a_copy_called_complete_is_complete(self):
        for name in ("refs", "objects", "HEAD"):
            self.files[f"{REPO}/HEAD"] = b"ref: refs/heads/main\n"
            whole = {k[len(REPO):]: v for k, v in self.files.items() if k.startswith(REPO + "/")}
            for copied in self.asked_with_one_short(REPO, name, lambda: backup.copy(self.client, self.rid, REPO, say=lambda text: None)):
                held = {k[len(copied):]: v for k, v in self.files.items() if k.startswith(copied + "/")}
                self.assertIsNotNone(held.pop("/" + backup.DONE_FILE))
                self.assertEqual(held, whole)

    def test_a_copy_without_the_branches_set_aside_is_not_made(self):
        """W807: a stopped upgrade had set the branches aside and an older version pushed one again; one empty answer for the folder set aside, and the copy "of the whole" had only that one."""
        aside = f"{REPO}/refs.pre2-abcd1234"
        for key in [k for k in self.files if k.startswith(f"{REPO}/refs/")]:
            self.files[key.replace("/refs/", "/refs.pre2-abcd1234/", 1)] = self.files.pop(key)
        self.files[f"{REPO}/refs/heads/main"] = next(v for k, v in self.files.items() if k.startswith(aside))
        real, before = SeafileClient.list_dir_checked, dict(self.files)
        for at in range(1, 5):
            asked = []

            def empty(client, repo_id, path, *args, asked=asked, at=at, **kwargs):
                asked += [path] if path.rstrip("/") == aside else []
                return [] if path.rstrip("/") == aside and len(asked) == at else real(client, repo_id, path, *args, **kwargs)
            self.files.clear()
            self.files.update(before)
            with self.subTest(at=at), patch.object(SeafileClient, "list_dir_checked", empty):
                try:
                    upgrade2.upgrade(self.client, self.rid, REPO, say=lambda text: None, sleep=lambda s: None)
                except upgrade2.UpgradeError:          # a later question notices: nothing is claimed
                    pass
                self.assertGreaterEqual(len(asked), at)
                self.assertEqual([k for k in self.files if k.endswith(backup.DONE_FILE)], [])

    def test_a_deleted_folder_is_not_made_again_for_one_old_answer(self):
        """W808: `gc` and `doctor` put the placeholder into an ``objects`` folder that was deleted, and the library's trash then lists the deleted one no longer."""
        upgrade2.upgrade(self.client, self.rid, REPO, say=lambda text: None, sleep=lambda s: None)
        state = repolog.writer_head(self.client, self.rid, REPO).state
        for key in [k for k in self.files if k.startswith(f"{REPO}/objects/")]:
            del self.files[key]
        real, before = SeafileClient.list_dir_checked, dict(self.files)
        for at in range(1, 5):
            asked = []

            def old(client, repo_id, path, *args, asked=asked, at=at, **kwargs):
                found = real(client, repo_id, path, *args, **kwargs)
                asked += [path] if path.rstrip("/") == REPO else []
                return [*found, {"name": "objects", "type": "dir"}] if path.rstrip("/") == REPO and len(asked) == at else found
            self.files.clear()
            self.files.update(before)
            with self.subTest(at=at), patch.object(SeafileClient, "list_dir_checked", old):
                with contextlib.suppress(SeafileAPIError):          # a folder that is listed and not found ends the run
                    fence2.put_back(self.client, self.rid, REPO, state)
                self.assertEqual([k for k in self.files if k.startswith(f"{REPO}/objects/")], [])

    def test_no_repository_is_left_out_of_all(self):
        for folder, name in (("", "team"), ("/team", "other"), (OTHER, "objects"), (OTHER, "refs"), (f"{OTHER}/objects", "pack")):
            for found in self.asked_with_one_short(folder, name, lambda: upgrade_all.find(self.client, self.rid)):
                self.assertEqual((found.repositories, found.stores), ([REPO, OTHER], ["/store"]))

    def test_a_copy_in_use_is_not_called_a_backup(self):
        copied = backup.copy(self.client, self.rid, REPO, say=lambda text: None)
        self.files[f"{copied}/log/0/0000000000"] = b"x"
        for name in (backup.DONE_FILE, "log"):
            for used in self.asked_with_one_short(copied, name, lambda: backup.used(self.client, self.rid, copied)):
                self.assertTrue(used)
        del self.files[f"{copied}/log/0/0000000000"]
        self.files[f"{copied}/fresh.txt"] = b"written later"

        def asked() -> bool:
            self.stub.mtimes.update({(self.rid, f"{copied}/{name}"): when for name, when in ((backup.DONE_FILE, 2_000_000_000), ("fresh.txt", 2_000_000_100))})
            return backup.used(self.client, self.rid, copied)
        for name in (backup.DONE_FILE, "fresh.txt"):
            for used in self.asked_with_one_short(copied, name, asked):
                self.assertTrue(used)

    def test_a_copy_with_a_newer_file_in_an_inner_folder_is_not_called_a_backup(self):
        copied = backup.copy(self.client, self.rid, REPO, say=lambda text: None)
        self.files[f"{copied}/refs/heads/late"] = b"1" * 40

        def asked() -> bool:
            self.stub.mtimes.update({
                (self.rid, f"{copied}/{backup.DONE_FILE}"): 2_000_000_000,
                (self.rid, f"{copied}/refs/heads/late"): 2_000_000_100,
            })
            return backup.used(self.client, self.rid, copied)

        for used in self.asked_with_one_short(f"{copied}/refs/heads", "late", asked):
            self.assertTrue(used)

    def test_a_branch_of_an_older_version_is_not_nothing_to_do(self):
        self.upgrade()
        self.files[f"{REPO}/refs/heads/late"] = b"1" * 40
        for state, _lines in self.asked_with_one_short(f"{REPO}/refs/heads", "late", lambda: upgrade2.describe(self.client, self.rid, REPO)):
            self.assertEqual(state, "strays")
        del self.files[f"{REPO}/refs/heads/late"]
        self.files[f"{REPO}/refs/heads/feat/x"] = b"1" * 40
        for folder, name in ((f"{REPO}/refs/heads", "feat"), (f"{REPO}/refs/heads/feat", "x")):
            for state, _lines in self.asked_with_one_short(folder, name, lambda: upgrade2.describe(self.client, self.rid, REPO)):
                self.assertEqual(state, "strays")


class AnEmptyCopy(UpgradeCase):
    def test_a_folder_that_lists_nothing_is_not_copied_and_marked_complete(self):
        """W385."""
        with mock.patch.object(backup, "tree", return_value={}), self.assertRaisesRegex(backup.BackupError, "nothing to copy"):
            backup.copy(self.client, self.rid, REPO, say=lambda line: None)
        self.assertEqual(backup.copies(self.client, self.rid, REPO), [])


if __name__ == "__main__":
    unittest.main()
