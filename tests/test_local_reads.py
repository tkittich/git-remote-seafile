"""What a file on this computer that is damaged, or cannot be read for a moment, is taken for; and what this computer's clock decides (W633).

"It is not there" is one answer and "it could not be read" another (class D), here as on the server (``test_server_reads.py``)."""

from __future__ import annotations

import ast
import contextlib
import io
import os
import pathlib
import re
import socket
import sqlite3
import sys
import tempfile
import unittest
from typing import Any, Iterator
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from git_remote_seafile import client_credentials, git_util, login, seafile_paths, sqlite_read  # noqa: E402
from git_remote_seafile.blob import cache, names, overlay_hk  # noqa: E402
from git_remote_seafile.snapshot import branches, common, gitrun, lock, payload_guards, payload_manifest, restore_run, stage, vault_store  # noqa: E402

PACKAGE = pathlib.Path(__file__).resolve().parent.parent / "git_remote_seafile"

#: function -> what a file that is there and cannot be read, or is damaged, means to it
READS = {
    "appdirs.py:adopt_legacy_config": "said; tried again next time",
    "blob/batch_put.py:upload": "a file of the person's: the put says it",
    "blob/cache.py:_saved_limit": "said: the cache is not kept to a limit",
    "blob/cli_setup.py:cmd_migrate": "refused",
    "blob/hashcache.py:_load": "hashed again",
    "blob/names.py:default_reader": "refused",
    "blob/names.py:_marker_here": "refused",
    "blob/names.py:load": "refused: the next save would drop the others",
    "blob/overlay_cli.py:machine_here": "/proc: no names of Windows drives",
    "blob/overlay_migrate.py:_names_from": "said: not used",
    "blob/overlay_session.py:load_config": "refused: init would write over the others",
    "blob/putlog.py:search": "said by the caller",
    "client_credentials.py:_credentials_from_config_file": "said; the other sources are asked",
    "gc2.py:merge_small": "a scratch file git has just written",
    "git_util.py:advertised_record_path": "an error",
    "git_util.py:read_advertised_refs": "an error: it guards a prune",
    "git_util.py:write_advertised_refs": "written again",
    "git_util.py:_made_by": "the process of a push's scratch folder: absent or no number is none, anything else is an error and the folder stays",
    "git_util.py:create_packfile": "scratch files git has just written",
    "helper.py:_notice_due": "the notice is shown once more",
    "lfs_setup.py:hook_without_lfs": "said: whether a push uploads large files is not known",
    "login.py:_held": "refused: writing would drop the account in it",
    "login.py:_why_the_file": "the write that follows refuses",
    "packs.py:_read_pack_state": "downloaded again",
    "remote2.py:_read_seen": "an error: it is the memory of how far the log was",
    "safety.py:read_seafile_ignore_rules": "said",
    "seafile_paths.py:seafile_data": "an error",
    "seafile_paths.py:get_seafile_data_dirs": "said",
    "snapshot/branches.py:ref_is_there": "an error: \"no branch\" would start the history again",
    "snapshot/first_run.py:warn_about_secrets": "warned once more",
    "git_util.py:repository_at": "yes, there is one: git is asked, and says why",
    "snapshot/embedded.py:_changes_seen": "every file is read again, and the run says so",
    "snapshot/lock.py:_refuse_beside_a_deleter": "cannot be read: refused; cut short as it was written: there is none",
    "snapshot/lock.py:process_start_token": "no start time: a live pid keeps the lock",
    "snapshot/lock.py:read": "/proc, /etc: that part of the machine's name is left out",
    "snapshot/lock.py:_holder": "held by an unknown run",
    "snapshot/lock.py:_names_another_machine": "cannot be told: left alone",
    "snapshot/lock.py:_remove_if_still": "not removed",
    "snapshot/mtimes.py:apply_recorded_mtimes": "said: no time was restored",
    "snapshot/payload_manifest.py:load_machine_hash_cache": "hashed again",
    "snapshot/payload_manifest.py:_is_network_fs": "/proc: a local disk, whose clock is tried out",
    "snapshot/payload_restore.py:restore_payload": "an error",
    "snapshot/restore_run.py:links_written_as_text": "an error",
    "snapshot/virtualenv.py:_installed": "the folder is kept, and it is said",
    "snapshot/restore_run.py:_settings": "not known to be this run's: left alone",
    "snapshot/stage.py:noted_unmatched": "warned once more",
    "snapshot/stage.py:suggest_excludes": "advised once more",
    "snapshot/vault_store.py:ensure_byte_exact": "an error: the person's rules in it are kept",
    "sqlite_read.py:open_live_sqlite_ro": "None after a few tries: both callers say it",
    "sqlite_read.py:_copy_with_sidecars": "an error, also when it was written to meanwhile: copied again",
    "blob/metacache.py:_connect": "the cache is off or made again, and what it guarded is said to be unguarded",
}

#: function -> what this computer's time of day decides there.  An age of something on the server is judged by the server's times.
CLOCK = {
    "blob/cache.py:sweep_partials": "the age of its own files; one in use is locked",
    "blob/cache.py:evict": "the age of its own files",
    "git_util.py:drop_leftovers": "the age of a file of its own name; a wrong clock takes one of a run that goes on, and that run says its file was gone",
    "git_util.py:stale_scratch": "the age of a scratch folder of its own whose process has ended",
    "blob/overlay_hk.py:forward_clock": "where the run's own count begins",
    "blob/overlay_hk.py:now": "how long a run has taken: never less than it has",
    "blob/overlay_ops.py:server_now": "a hint to try a run; the run decides by listed times",
    "blob/cache.py:touch": "the time a file of its own was put in the cache: what is thrown out first",
    "blob/overlay_migrate.py:write_plan": "the time in a record, for the person",
    "blob/overlay_put.py:__init__": "kept, and nothing asks for it",
    "blob/putlog.py:append": "the time in the log of puts, for the person",
    "snapshot/cli.py:run_command": "the time in the commit's message, for the person",
    "snapshot/payload_manifest.py:hash_one": "when a file's hash was begun, set right by the trial of the disk's clock",
    "client.py:get_server_time": "a server that sends no Date, said; gc then counts nothing as old",
    "fence2.py:ticket_body": "the time in the ticket: its lease ends decades later",
    "gc2.py:read": "the second of two clocks that must agree before anything is old",
    "git_util.py:sweep_stale_scratch": "a day-old scratch folder",
    "helper.py:_notice_due": "a notice once a day",
    "repolog.py:encode": "the time in the entry; both clocks judge its age",
    "snapshot/lock.py:_remove_if_still": "a lock file without a holder in it",
    "snapshot/lock.py:_reclaim_if_stale": "a lock file without a holder in it",
    "snapshot/payload_cli.py:maybe_report_payload_gc": "a report once a week",
    "snapshot/payload_guards.py:record_verification": "for the person",
    "snapshot/payload_guards.py:verification_note": "for the person",
    "snapshot/payload_manifest.py:fs_clock_probe": "measures how far this clock is from the disk's",
    "snapshot/payload_manifest.py:_probe_fs_clock": "its own trial files",
    "snapshot/profile.py:sweep_temp_packs": "git's day-old temporary files, under the vault's lock",
}


def _sites(hit) -> "set[str]":          # type: ignore[no-untyped-def]
    found: "set[str]" = set()

    def walk(node: ast.AST, rel: str, inside: str) -> None:
        for child in ast.iter_child_nodes(node):
            if hit(child):
                found.add(f"{rel}:{inside}")
            walk(child, rel, child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else inside)

    for path in PACKAGE.rglob("*.py"):
        walk(ast.parse(path.read_text(encoding="utf-8")), path.relative_to(PACKAGE).as_posix(), "")
    return found


#: function -> the same, for a file that is opened and read in pieces.  One without a reason here simply raises.
OPENED = {
    "snapshot/restore_run.py:_same_link": "not the same: the difference stays an error",
    "snapshot/embedded.py:_can_be_read": "the file stays as git has it, the run says so, and the next one looks again",
    "blob/cache.py:_fsync_dir": "not flushed; the rename is there",
    "blob/cache.py:_held": "held: its partial is kept",
    "blob/cache.py:_reap_lock": "left",
    "blob/putlog.py:append": "the log of puts, for the person: the put itself is done",
    "fileplace.py:place_new": "an error",
    "blob/transfer.py:_members": "asked for one by one",
    "lfs.py:_copy_hashed": "not copied: uploaded or downloaded as any other",
    "lfs.py:handle_upload": "said to git-lfs, which stops the push",
    "snapshot/embedded.py:_points_at_a_repository": "yes: left as a repository",
    "snapshot/lock.py:machine_token": "that part of the machine's name is left out",
    "snapshot/mtimes.py:_changed_since_staged": "it changed: no time is recorded for it",
    "snapshot/payload_upload.py:_sample_ratio": "said: the run stops (W784)",
    "snapshot/payload_upload.py:one": "said: run again",
    "snapshot/placement.py:measure_deflate_mibs": "a sample for a speed",
    "snapshot/prewrite.py:index_entry_count": "the other of two routes to the same index",
    "snapshot/profile.py:sample_payload": "a sample for advice",
    "snapshot/restore_run.py:verify_restore": "said: it differs",
    "snapshot/restore_run.py:look": "looked at again",
}


def _opened(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    name, given = ast.unparse(node.func), [ast.unparse(a) for a in node.args] + [ast.unparse(k.value) for k in node.keywords if k.arg == "mode"]
    if name == "os.open":
        return "O_WRONLY" not in " ".join(given)
    if name in ("open", "os.fdopen") or name.endswith(".open"):
        mode = next((g.strip("'") for g in given if g.startswith("'") and set(g.strip("'")) <= set("rwaxbt+") and g != "''"), "r")
        return "r" in mode or "+" in mode
    return name in ("json.load", "os.readlink") or name.startswith("shutil.copy")


def _quiet() -> "set[str]":
    """The functions that open a file inside a ``try`` whose handler for an ``OSError`` does not raise."""
    found: "set[str]" = set()

    def catches(handler: ast.ExceptHandler) -> bool:
        kinds = ast.unparse(handler.type) if handler.type else "Exception"
        return any(k in kinds for k in ("OSError", "Exception", "PermissionError")) and not any(isinstance(n, ast.Raise) for n in ast.walk(handler))

    def walk(node: ast.AST, rel: str, inside: str, quiet: bool) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                walk(child, rel, child.name, False)
                continue
            if quiet and _opened(child):
                found.add(f"{rel}:{inside}")
            walk(child, rel, inside, quiet or (isinstance(node, ast.Try) and child in node.body and any(catches(h) for h in node.handlers)))

    for path in PACKAGE.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        walk(tree, path.relative_to(PACKAGE).as_posix(), "", False)
    return found


#: What tells this computer's time of day.
CLOCKS = ("time.time", "time.time_ns", "datetime.now", "datetime.datetime.now", "datetime.utcnow", "time.strftime", "time.ctime")


class EveryOneHasAReason(unittest.TestCase):
    def test_every_file_that_is_opened_where_a_failure_is_caught(self):
        self._same(_quiet(), OPENED, "say here what it takes a file it cannot open for")

    def _same(self, found: "set[str]", table: "dict[str, str]", what: str) -> None:
        self.assertEqual(sorted(found - set(table)), [], what)
        self.assertEqual(sorted(set(table) - found), [], "no longer there: take it out")

    def test_every_file_that_is_read(self):
        def reads(node: ast.AST) -> bool:
            return isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and (
                node.func.attr in ("read_text", "read_bytes") or ast.unparse(node.func) in ("sqlite3.connect", "shutil.copy2"))

        self._same(_sites(reads), READS, "say here what it takes a damaged or unreadable file for: \"it is not there\" is no answer")

    def test_every_use_of_this_computers_clock(self):
        self._same(_sites(lambda node: isinstance(node, ast.Attribute) and ast.unparse(node) in CLOCKS), CLOCK,
                   "say here what a wrong clock does; an age on the server is judged by client.get_server_time and listed times")


class Folder(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="grs-lreads-", ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.at = pathlib.Path(tmp.name)

    def refusing(self, name: str):          # type: ignore[no-untyped-def]
        """Any read of a file called *name* is refused, as for one another program holds."""
        text, data = pathlib.Path.read_text, pathlib.Path.read_bytes

        def guard(real):          # type: ignore[no-untyped-def]
            def read(path, *a, **k):          # type: ignore[no-untyped-def]
                if path.name == name:
                    raise PermissionError(13, "Permission denied", str(path))
                return real(path, *a, **k)
            return read

        stack = contextlib.ExitStack()
        stack.enter_context(mock.patch.object(pathlib.Path, "read_text", guard(text)))
        stack.enter_context(mock.patch.object(pathlib.Path, "read_bytes", guard(data)))
        return stack


class APlaceThatCannotBeAsked(Folder):
    """W636: ``Path.exists`` and ``is_file`` say "no" when the answer was an error, and what was decided on it was a cleanup, a new history, or writing over accounts."""

    @contextlib.contextmanager
    def not_asked(self, name: str) -> "Iterator[None]":
        real = os.stat

        def stat(path: "Any", *args: "Any", **kwargs: "Any") -> os.stat_result:
            if str(path).endswith(name):
                raise PermissionError(13, "refused", str(path))
            return real(path, *args, **kwargs)
        with mock.patch("os.stat", stat):
            yield

    def test_only_no_such_file_is_no(self):
        self.assertFalse(git_util.is_there(self.at / "x"))
        (self.at / "x").write_bytes(b"")
        self.assertTrue(git_util.is_there(self.at / "x"))
        self.assertFalse(git_util.is_there(self.at / "x" / "below"))
        with self.not_asked("x"):
            self.assertRaises(PermissionError, git_util.is_there, self.at / "x")
            self.assertTrue(git_util.may_be_there(self.at / "x"))

    def test_a_history_is_not_whole_because_nobody_could_say_that_it_is_not(self):
        git_dir = vault_store.ensure_vault(self.at / "vault", "main")
        payload_guards.require_complete_history(git_dir, walk=False)
        with self.not_asked("shallow"), self.assertRaises(PermissionError):
            payload_guards.require_complete_history(git_dir, walk=False)

    def test_a_branch_is_not_missing_because_its_file_could_not_be_asked(self):
        with self.not_asked("main"), self.assertRaises(PermissionError):
            branches.ref_is_there(self.at, "main")
        (self.at / "refs" / "heads" / "main").mkdir(parents=True)          # only ``main/x`` is there
        self.assertFalse(branches.ref_is_there(self.at, "main"))

    def test_the_accounts_in_a_file_that_cannot_be_opened_are_not_written_over(self):
        path = self.at / ".git-seafile.json"
        self.assertEqual(login._held(path), {})
        path.write_text('{"server": "https://one.example", "token": "t"}', encoding="utf-8")
        with mock.patch("pathlib.Path.is_file", return_value=False):          # what it says for a folder it may not look into
            self.assertEqual(login._held(path).get("server"), "https://one.example")

    def test_a_restore_is_not_half_deleted_because_it_could_not_be_asked(self):
        vault_store.ensure_vault(self.at, "main")
        own = restore_run._OwnClone(self.at)
        self.assertFalse(own.half_deleted())
        with self.not_asked("HEAD"):
            self.assertFalse(own.half_deleted())
        (self.at / ".git" / "HEAD").unlink()
        self.assertTrue(own.half_deleted())

    def test_a_setting_of_the_desktop_client_that_cannot_be_opened_is_said(self):
        (self.at / "ccnet").mkdir()
        (self.at / "ccnet" / "seafile.ini").write_text("x", encoding="utf-8")
        err = io.StringIO()
        with mock.patch("pathlib.Path.home", return_value=self.at), mock.patch("pathlib.Path.is_file", return_value=False), self.refusing("seafile.ini"), \
                contextlib.redirect_stderr(err):
            seafile_paths.get_seafile_data_dirs()
        self.assertIn("may be missed by the safety check", err.getvalue())


class WhatAKilledRunLeft(Folder):
    """W639: nothing took a killed run's temporary files out of a person's own folders, and the one of `login` holds the token."""

    def _left(self, name: str, *, old: bool = True) -> pathlib.Path:
        path = self.at / name
        path.write_bytes(b"x")
        self.old.update({name} if old else ())
        return path

    def setUp(self) -> None:
        super().setUp()
        self.old: "set[str]" = set()
        git_util._LOOKED_FOR.clear()
        # the later of two times counts, and one of them cannot be set: the clock is moved for the old ones
        real = os.scandir

        class Aged:
            def __init__(self, entry: Any, old: bool) -> None:
                self._entry, self._old, self.name, self.path = entry, old, entry.name, entry.path

            def is_file(self, **kwargs: Any) -> bool:
                return self._entry.is_file(**kwargs)

            def stat(self, **kwargs: Any) -> Any:
                found = self._entry.stat(**kwargs)
                back = 2 * 86400 if self._old else 0
                return mock.Mock(st_mtime=found.st_mtime - 2 * 86400, st_ctime=found.st_ctime - back)

        @contextlib.contextmanager
        def scandir(folder: Any) -> "Iterator[Any]":
            with real(folder) as entries:
                yield [Aged(e, e.name in self.old) for e in entries]
        patcher = mock.patch("git_remote_seafile.git_util.os.scandir", scandir)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_the_next_write_takes_it_away(self):
        mine = self._left("a.json.123.0123abcd.tmp")
        others = [self._left("b.json.123.0123abcd.tmp"), self._left("a.json.tmp"), self._left("a.json.124.0123abcd.tmp", old=False)]
        git_util.write_atomic(self.at / "a.json", b"new")
        self.assertFalse(mine.exists())
        self.assertTrue(all(path.exists() for path in others))

    def test_a_token_goes_with_the_next_login(self):
        left, young = self._left(".git-seafile-ab_12xyz.tmp"), self._left(".git-seafile-ab_12xyy.tmp", old=False)
        login.save_credentials(self.at / ".git-seafile.json", "https://one.example", "t", "me@example.com")
        self.assertEqual((left.exists(), young.exists()), (False, True))


class AScratchFolderOfAKilledRun(Folder):
    """W644: a killed `gc --full` left every pack of the repository in the temporary folder, for good."""

    def test_the_next_run_takes_those_whose_process_has_ended(self):
        gone, here = 2**32 - 1, os.getpid()
        names = {f"git-seaf-full-{gone}-ab12cd_9": True, f"grs-zip-{gone}-ab12cd_9.tmp": True, f"git-seaf-full-{here}-ab12cd_9": False, f"grs-drill-{gone}-ab12cd_9": False,
                 "git-seaf-full-ab12cd_9": False, f"other-{gone}-ab12cd_9": False, "grs-backup-2024-archives": False, f"grs-mine-{gone}-notes": False}
        for name in names:
            if name.endswith(".tmp"):
                (self.at / name).write_bytes(b"x")
            else:
                (self.at / name).mkdir()
                (self.at / name / "pack").write_bytes(b"x")
                os.utime(self.at / name / "pack", (1, 1))
            os.utime(self.at / name, (1, 1))
        young = self.at / f"git-seaf-merge-{gone}-ab12cd_9"
        young.mkdir()
        elsewhere = self.at / f"git-seaf-repair-{gone}-ab12cd_9"          # the run of a container that shares the temporary folder: it writes below the folder, whose own time stays
        elsewhere.mkdir()
        (elsewhere / "pack").write_bytes(b"x")
        os.utime(elsewhere, (1, 1))
        with mock.patch.object(git_util, "_SWEPT", set()):
            made = git_util.new_scratch("git-seaf-full-", self.at)
        self.assertEqual({name: not (self.at / name).exists() for name in names}, names)
        self.assertTrue(young.exists() and elsewhere.exists() and made.is_dir())
        self.assertRegex(made.name, rf"^git-seaf-full-{here}-")
        self.assertEqual([path.name for path in git_util.stale_scratch(self.at)], [f"grs-drill-{gone}-ab12cd_9"])

    def test_every_scratch_is_made_the_one_way(self):
        found = {f"{path.name}:{line.strip()[:60]}" for path in PACKAGE.rglob("*.py") for line in path.read_text(encoding="utf-8").splitlines()
                 if "tempfile.mk" in line and path.name != "git_util.py" and "dir=" not in line and "scratch_name(" not in line}
        self.assertEqual(found, set(), "use git_util.new_scratch")
        made = {prefix for path in PACKAGE.rglob("*.py") for prefix in re.findall(r'(?:new_scratch|scratch_folder|scratch_name)\("([^"]+)"', path.read_text(encoding="utf-8"))}
        self.assertEqual({prefix for prefix in made if not git_util._SCRATCH_NAME.fullmatch(f"{prefix}1-abcd1234")}, set(), "name it in git_util._SCRATCH_NAME, or it is never taken away")
        self.assertGreater(len(made), 8)


class AFileThatCannotBeRead(Folder):
    def test_a_lock_that_cannot_be_read_again_is_not_taken_for_this_machines(self):
        held = lock.VaultLock(self.at)
        held.path.write_text(f"{socket.gethostname()} 1 1 another.machine.token\n", encoding="utf-8")
        with self.refusing(held.path.name):
            self.assertTrue(held._from_elsewhere())
        held.path.unlink()
        self.assertFalse(held._from_elsewhere())

    def test_a_branch_is_not_missing_because_packed_refs_was_held(self):
        (self.at / "packed-refs").write_bytes(b"# \xff\n" + b"1" * 40 + b" refs/heads/main\n")
        self.assertTrue(branches.ref_is_there(self.at, "main"), "a name in another encoding beside it")
        with self.refusing("packed-refs"), self.assertRaisesRegex(common.SnapshotError, "cannot be told"):
            branches.ref_is_there(self.at, "main")
        (self.at / "packed-refs").unlink()
        self.assertFalse(branches.ref_is_there(self.at, "main"))

    def test_a_persons_own_attributes_are_kept(self):
        vault = self.at / "vault"
        git_dir = vault_store.ensure_vault(vault, "main")
        rules = git_dir / "info" / "attributes"
        rules.parent.mkdir(exist_ok=True)
        mine = b"*.caf\xe9 binary\n"
        rules.write_bytes(mine)
        with self.refusing("attributes"), self.assertRaisesRegex(common.SnapshotError, "are to be kept"):
            vault_store.ensure_byte_exact(vault, git_dir)
        self.assertEqual(rules.read_bytes(), mine)
        vault_store.ensure_byte_exact(vault, git_dir)
        self.assertTrue(rules.read_bytes().startswith(mine))
        self.assertIn(vault_store.BYTE_EXACT_MARKER.encode(), rules.read_bytes())

    def test_a_damaged_note_of_what_was_said_ends_no_run(self):
        vault_store.ensure_vault(self.at, "main")
        (self.at / ".git" / stage._NOTED).write_bytes(b"\xff\xfe\x00")
        self.assertEqual(len(stage.noted_unmatched(self.at)), 1)          # the name of no pattern: the next is warned of again
        (self.at / ".git" / stage._ADVISED).write_bytes(b"\xff\xfe\x00")
        source = self.at / "src"
        source.mkdir()
        (source / "a.pyc").write_bytes(b"x")
        gitrun.git(self.at / ".git", source, ["add", "-A"], cwd=source)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            stage.suggest_excludes(self.at / ".git", source, [], remember=False)
        self.assertIn("Warning: the snapshot includes", out.getvalue())

    def test_a_worktree_whose_shared_folder_cannot_be_told_is_an_error(self):
        (self.at / "commondir").write_text("..\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"GIT_DIR": str(self.at)}), self.refusing("commondir"), self.assertRaises(git_util.GitError):
            git_util.advertised_record_path("origin")

    def test_the_size_limit_of_the_cache_is_not_dropped_without_a_word(self):
        path = self.at / cache.LIMIT_FILE
        for content in (b"", b"\xff", b"many"):
            path.write_bytes(content)
            cache._UNREAD_LIMITS.clear()
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertIsNone(cache.Cache(self.at).size_limit)
                cache.Cache(self.at)
            self.assertEqual(err.getvalue().count("size limit of the cache"), 1)
        path.write_bytes(b"500")
        self.assertEqual(cache.Cache(self.at).size_limit, 500)

    def test_a_root_marker_that_cannot_be_read_is_refused_in_words(self):
        roots = names.Roots(self.at / "roots.json")
        (self.at / "f").mkdir()
        names.make_root(str(self.at / "f"), "work", roots)
        with self.refusing(names.MARKER), self.assertRaisesRegex(names.NamesError, "cannot be read"):
            names.make_root(str(self.at / "f"), "work", roots)

    def test_the_newest_part_of_a_database_that_cannot_be_copied_is_not_left_out(self):
        """The safety check read an older database, and a library synced since was not in it."""
        db = self.at / "repo.db"
        con = sqlite3.connect(db)
        self.addCleanup(con.close)
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("CREATE TABLE RepoProperty (repo_id TEXT, key TEXT, value TEXT)")
        con.commit()
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")          # the table is in the main file, the library only in the newest part
        con.execute("INSERT INTO RepoProperty VALUES ('r', 'worktree', '/w')")
        con.commit()
        real = sqlite_read.shutil.copy2

        def refuse(suffix: str):          # type: ignore[no-untyped-def]
            def copy(src, dst, *a, **k):          # type: ignore[no-untyped-def]
                if str(src).endswith(suffix):
                    raise PermissionError(13, "Permission denied", str(src))
                return real(src, dst, *a, **k)
            return mock.patch.object(sqlite_read.shutil, "copy2", copy)

        with refuse("-wal"):
            self.assertFalse(sqlite_read.read_repo_properties(db, attempts=1)[1])
        with refuse("-wal"), mock.patch.dict(os.environ, {"SEAFILE_SERVER": "", "SEAFILE_TOKEN": ""}), \
                mock.patch("git_remote_seafile.client.get_candidate_db_paths", return_value=[db]):          # a login in it is not "there is none"
            asked = client_credentials._CredentialsMixin()
            self.assertFalse(asked._credentials_from_accounts_db(True))
            self.assertIn("could not be read", getattr(asked, "_accounts_db_note", ""))
        with refuse("-shm"):          # Windows locks parts of it, always
            self.assertEqual(sqlite_read.read_repo_properties(db, attempts=1)[:2], ({"r": {"worktree": "/w"}}, True))


    def test_a_database_written_to_while_it_is_copied_is_copied_again(self):
        """The main file was copied, then the program put the newest part into it and took that away: the copy was an older database, and read as whole."""
        for gone_before_the_look in (True, False):
            db = self.at / f"repo{gone_before_the_look}.db"
            con = sqlite3.connect(db)
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("CREATE TABLE RepoProperty (repo_id TEXT, key TEXT, value TEXT)")
            con.commit()
            con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            con.execute("INSERT INTO RepoProperty VALUES ('r', 'worktree', '/w')")
            con.commit()
            real = sqlite_read.shutil.copy2

            def copy(src, dst, *a, con=con, real=real, last=str(db) + ("" if gone_before_the_look else "-wal"), **k):          # type: ignore[no-untyped-def]
                if str(src) != last:
                    return real(src, dst, *a, **k)
                try:
                    if src.suffix == ".db":
                        real(src, dst, *a, **k)
                    con.close()          # the last one to leave puts the newest part into the main file
                    return dst if src.suffix == ".db" else real(src, dst, *a, **k)
                finally:
                    con.close()

            with self.subTest(gone_before_the_look), mock.patch.object(sqlite_read.shutil, "copy2", copy):
                self.assertEqual(sqlite_read.read_repo_properties(db, attempts=1)[:2], ({"r": {"worktree": "/w"}}, True))

    def test_the_partial_of_a_download_whose_lock_cannot_be_opened_is_kept(self):
        kept = cache.Cache(self.at)
        kept.partial_dir().mkdir(parents=True, exist_ok=True)
        self.assertFalse(kept._held("a" * 64))
        with mock.patch.object(cache.os, "open", side_effect=PermissionError(13, "Permission denied")):
            self.assertTrue(kept._held("a" * 64))

    def test_a_lock_that_cannot_be_read_again_is_not_said_to_be_another_machines(self):
        held = lock.VaultLock(self.at)
        held.path.write_text(f"{socket.gethostname()} {os.getpid()} 1 x\n", encoding="utf-8")
        with mock.patch.object(lock.VaultLock, "_names_another_machine", return_value=None), self.assertRaises(common.SnapshotError) as said:
            with held:
                pass
        self.assertNotIn("on another machine", str(said.exception))

    @unittest.skipIf(os.name == "nt", "it asks /proc")
    def test_a_mount_whose_name_is_no_utf8_hides_no_other(self):
        real = pathlib.Path.read_bytes
        text = b"1 0 0:1 / /caf\xe9 rw - ext4 a a\n2 0 0:2 / " + os.fsencode(os.path.realpath(self.at)) + b" rw - nfs4 b b\n"
        with mock.patch.object(pathlib.Path, "read_text", lambda p, **k: (text if str(p) == "/proc/self/mountinfo" else real(p)).decode(k.get("encoding"), k.get("errors", "strict"))), \
                mock.patch.object(sys, "platform", "linux"):
            self.assertTrue(payload_manifest._is_network_fs(self.at))


class ARunsClock(unittest.TestCase):
    def test_a_time_set_forward_and_back_gives_a_run_begun_between_no_more_either(self):
        now = [1000.0, 50.0]
        with mock.patch("time.time", lambda: now[0]), mock.patch("time.monotonic", lambda: now[1]):
            clock = overlay_hk.forward_clock()
            now[:] = 1000.0 + 3610, 60.0
            begun = clock()
            now[:] = 1000.0 + 20, 70.0
            self.assertEqual(clock() - begun, 10)

    def test_sfblob_free_uses_it(self):
        from git_remote_seafile.blob import cli_setup
        self.assertIn("m.now or hk_mod.forward_clock()", pathlib.Path(cli_setup.__file__).read_text(encoding="utf-8"))

    def test_set_back_it_gives_a_run_no_more_time(self):
        clock = overlay_hk.forward_clock()
        begun = clock()
        with mock.patch("time.time", return_value=begun - 86400), mock.patch("time.monotonic", return_value=__import__("time").monotonic() + 500):
            self.assertGreater(clock() - begun, 499)
        with mock.patch("time.time", return_value=begun + 86400):          # the machine slept: ``monotonic`` may have stood still
            self.assertGreater(clock() - begun, 86399)


class ALookThatDecides(unittest.TestCase):
    """W800, W802: the two shapes that gave a wrong answer for one that could not be had."""

    FOLDER = pathlib.Path(__file__).resolve().parent.parent / "git_remote_seafile" / "snapshot"

    def test_nothing_that_decides_what_is_stored_asks_exists(self):
        """From Python 3.14 ``exists``, ``is_dir`` and ``is_file`` answer no for any error: ``prewrite.lstat_says`` tells the three apart."""
        known = {"first_run.py": ["(parent / marker).is_file()", '(vault / ".git").exists()'], "stage.py": ['(vault / ".git").is_dir()', "git_dir.is_dir()"]}          # no project file: kept; the vault, not the source
        for name in ("embedded.py", "first_run.py", "prewrite.py", "stage.py", "payload_upload.py"):
            tree = ast.parse((self.FOLDER / name).read_text(encoding="utf-8"))
            found = [ast.unparse(node).replace("'", '"') for node in ast.walk(tree)
                     if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in ("exists", "is_dir", "is_file") and not node.args and not node.keywords]          # with a keyword it is an entry of a listing
            with self.subTest(name):
                self.assertEqual(sorted(found), sorted(known.get(name, [])))

    def test_what_git_answers_is_never_changed_on_the_way(self):
        """A name read with ``errors="replace"`` is another name: an exclude that is no UTF-8 matched nothing on the next run."""
        for path in sorted(self.FOLDER.glob("*.py")):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.Call):
                    words = {k.arg: ast.unparse(k.value) for k in node.keywords}
                    with self.subTest(f"{path.name}:{node.lineno}"):
                        self.assertFalse(words.get("text") == "True" and words.get("errors") == "'replace'", 'decode with errors="surrogateescape"')

    def test_no_glob_on_pack_staging(self):
        """R01: pack-objects outputs come from stdout hashes, never Path.glob('pack-*.pack')."""
        pkg = pathlib.Path(__file__).resolve().parent.parent / "git_remote_seafile"
        known_clone_readers = {"packs.py"}          # reads clone's objects/pack, not pack-objects staging
        bad = []
        for path in sorted(pkg.rglob("*.py")):
            rel = path.relative_to(pkg).as_posix()
            if rel in known_clone_readers:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                        and node.func.attr == "glob" and node.args
                        and isinstance(node.args[0], ast.Constant) and node.args[0].value == "pack-*.pack"):
                    bad.append(f"{rel}:{node.lineno}")
        self.assertEqual(bad, [])


if __name__ == "__main__":
    unittest.main()
