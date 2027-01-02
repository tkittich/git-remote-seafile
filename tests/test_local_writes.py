"""Files this program writes on the person's own computer (W624 to W629, found by the local disk modes of ``failure_sweep.py``)."""

from __future__ import annotations

import ast
import contextlib
import errno
import io
import json
import os
import pathlib
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import requests

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from git_remote_seafile import appdirs, cli, git_util, repair2, report, upgrade2  # noqa: E402
from git_remote_seafile.blob import cache, putlog  # noqa: E402
from git_remote_seafile.snapshot import cli as snapshot_cli, common, gitrun, lock, restore_names, restore_run  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parent.parent
PACKAGE = ROOT / "git_remote_seafile"

#: function -> why it may open a file for writing by itself.  Anything else a later run reads goes through ``git_util.write_atomic``.
WRITES = {
    "git_util.py:write_atomic": "the one that does it",
    "git_util.py:push_staging": "one number in a scratch folder; one that is no number names no process, and the age decides",
    "git_util.py:install_packfile": "a staging folder; os.replace gives the names",
    "blob/cache.py:fetch_lock": "an empty file that is only locked",
    "blob/hashcache.py:_save": "a temporary file, then os.replace",
    "blob/names.py:_save": "mkstemp, then os.replace",
    "fileplace.py:place_new": "a volume that has neither a no-replace rename nor hard links; a failed copy is said",
    "blob/store.py:one_folder": "a part file, admitted whole or deleted",
    "blob/store.py:get_to": "a stage file beside the destination, hashed, then placed",
    "blob/transfer.py:*": "a part file, hashed before it is used",
    "blob/putlog.py:append": "a log of lines; its reader leaves out one that is cut short",
    "client.py:*": "a download into the caller's scratch file, checked by the caller",
    "gc2.py:full": "a scratch folder",
    "lfs.py:_copy_hashed": "the agent's temporary folder",
    "login.py:_write_settings": "mkstemp, then os.replace",
    "packs.py:fetch_pack_artifact": "a scratch folder; checked before it is installed",
    "snapshot/gitrun.py:_known_as_deleter": "a line about a running git; its reader takes one that is cut short for none",
    "snapshot/lock.py:__enter__": "the lock: made in one act, deleted when its holder cannot be written",
    "snapshot/lock.py:_reclaim_guard": "an empty file that is only locked",
    "remote2.py:_record": "an empty file that is only locked",
    "report.py:stderr_may_close": "the null device",
    "snapshot/payload_gc_run.py:*": "a scratch repository",
    "snapshot/payload_manifest.py:add_manifest_to_index": "a temporary file git reads once",
    "snapshot/payload_manifest.py:_probe_fs_clock": "an empty file whose time is read",
    "object_repair.py:*": "a temporary folder, hashed before it is sent",
    "snapshot/restore_names.py:_volume_keeps_name": "an empty file whose name is tried out",
    "sqlite_read.py:_copy_with_sidecars": "a scratch folder",
}


def _writers() -> "dict[str, list[int]]":
    """Every ``write_text``, ``write_bytes`` and opening for writing of the package, by function."""
    found: "dict[str, list[int]]" = {}

    def walk(node: ast.AST, name: str, rel: str) -> None:
        for child in ast.iter_child_nodes(node):
            inner = child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else name
            if isinstance(child, ast.Call):
                called = child.func.attr if isinstance(child.func, ast.Attribute) else getattr(child.func, "id", "")
                modes = [a.value for a in ast.walk(child) if isinstance(a, ast.Constant) and isinstance(a.value, str) and a.value.strip("bt+") in ("w", "a", "x")]
                if called in ("write_text", "write_bytes", "NamedTemporaryFile") or (called in ("copy", "copy2", "copyfile", "copytree", "move") and getattr(getattr(child.func, "value", None), "id", "") == "shutil") \
                        or (called in ("open", "fdopen") and modes) or (called == "open" and "O_CREAT" in ast.dump(child)):
                    found.setdefault(f"{rel}:{inner}", []).append(child.lineno)
            walk(child, inner, rel)

    for path in sorted(PACKAGE.rglob("*.py")):
        walk(ast.parse(path.read_text(encoding="utf-8")), "", path.relative_to(PACKAGE).as_posix())
    return found


class AFileALaterRunReadsIsWrittenWhole(unittest.TestCase):
    def test_every_other_way_to_write_has_a_reason(self):
        found = _writers()
        wanted = {key for key in found if key not in WRITES and f"{key.split(':')[0]}:*" not in WRITES}
        self.assertEqual({key: found[key] for key in wanted}, {}, "write it with git_util.write_atomic, or say in WRITES why a half-written one does no harm")
        used = {key for key in WRITES if key in found or (key.endswith(":*") and any(f.startswith(key[:-1]) for f in found))}
        self.assertEqual(sorted(set(WRITES) - used), [], "no longer there")

    def test_old_settings_are_copied_all_or_none_and_a_failure_is_said(self):
        """W631: half a file, or one of two, was "copied already" at every later run."""
        with tempfile.TemporaryDirectory() as tmp:
            old, new = pathlib.Path(tmp) / "old", pathlib.Path(tmp) / "new"
            old.mkdir()
            for name in appdirs.LEGACY_FILES:
                (old / name).write_text("{}", encoding="ascii")
            real, calls = os.replace, []

            def full(src, dst):
                calls.append(dst)
                if len(calls) == 2:
                    raise OSError(errno.ENOSPC, "No space left on device")
                real(src, dst)

            with mock.patch.object(git_util.os, "replace", side_effect=full):
                said = appdirs.adopt_legacy_config(new, [old])
            self.assertIn("could not be copied", said or "")
            self.assertEqual(list(new.iterdir()), [])
            self.assertIn("copied the settings", appdirs.adopt_legacy_config(new, [old]) or "")

    @unittest.skipIf(os.name == "nt", "links and permissions of POSIX")
    def test_a_link_stays_a_link_and_a_file_keeps_its_permissions(self):
        with tempfile.TemporaryDirectory() as tmp:
            real, link = pathlib.Path(tmp) / "real", pathlib.Path(tmp) / "link"
            real.write_text("old", encoding="ascii")
            real.chmod(0o600)
            link.symlink_to(real)
            git_util.write_atomic(link, b"new")
            self.assertEqual((link.is_symlink(), real.read_text(encoding="ascii"), real.stat().st_mode & 0o777), (True, "new", 0o600))

    def test_a_line_of_the_put_log_cut_short_does_not_take_the_next_with_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            store_cache = cache.Cache(pathlib.Path(tmp) / "blobs")
            path = putlog.log_path(store_cache)
            assert path is not None
            path.write_bytes(b'{"time": "x", "pa')
            for name in ("one", "two"):
                putlog.append(store_cache, "s", [("ref", 1, name)])
            self.assertEqual([row["path"] for row in putlog.search(store_cache, None)], ["one", "two"])
            self.assertNotIn(b"\n\n", path.read_bytes())

    def test_no_temporary_directory_that_deletes_itself(self):
        """W625: ``tempfile.TemporaryDirectory`` calls itself without end while another program holds the folder."""
        users = [path.relative_to(PACKAGE).as_posix() for path in PACKAGE.rglob("*.py") if any(
            isinstance(node, ast.Attribute) and node.attr == "TemporaryDirectory" for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))))]
        self.assertEqual(users, [], "use git_util.scratch_folder")

    def test_no_silent_oserror_on_fsync(self):
        """R08: os.fsync errors other than unsupported-operation errno must never be swallowed."""
        bad = []
        for path in sorted(PACKAGE.rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Try):
                    continue
                has_fsync = any(
                    isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute) and c.func.attr == "fsync"
                    for b in node.body for c in ast.walk(b)
                )
                if not has_fsync:
                    continue
                for h in node.handlers:
                    if isinstance(h.type, ast.Name) and h.type.id == "OSError" and len(h.body) == 1 and isinstance(h.body[0], ast.Pass):
                        bad.append(f"{path.relative_to(PACKAGE).as_posix()}:{h.lineno}")
        self.assertEqual(bad, [])

    def test_a_write_that_fails_leaves_the_old_file_and_no_other(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "f"
            path.write_text("old", encoding="ascii")
            with mock.patch.object(git_util.os, "replace", side_effect=OSError(errno.ENOSPC, "full")), self.assertRaises(OSError):
                git_util.write_atomic(path, b"new")
            self.assertEqual([(p.name, p.read_text(encoding="ascii")) for p in pathlib.Path(tmp).iterdir()], [("f", "old")])


class AFailureOfThisComputerIsToldInWords(unittest.TestCase):
    def test_the_words(self):
        for exc, words in ((OSError(errno.ENOSPC, "No space left on device", "/x"), "disk is full"), (OSError(errno.EFBIG, "File too large"), "disk is full"),
                           (PermissionError(errno.EACCES, "Permission denied", "/x"), "a file or folder on this computer could not be used"),
                           (requests.ConnectionError("no route"), "the connection failed"), (TimeoutError("slow"), "the connection failed"),
                           (BrokenPipeError(errno.EPIPE, "Broken pipe"), "ended too soon"), (OSError(errno.EINVAL, "Invalid argument"), "ended too soon"),
                           (OSError(errno.EINVAL, "Invalid argument", "/x"), "a file or folder on this computer could not be used")):
            with self.subTest(repr(exc)):
                said = report.local_failure(exc)
                self.assertIn(words, said)
                self.assertTrue(said.endswith("then run the same command again"), said)

    def test_the_main_command(self):
        with mock.patch.object(cli, "_main", side_effect=OSError(errno.ENOSPC, "No space left on device")), mock.patch.object(sys, "stderr", new=mock.Mock()) as err:
            self.assertEqual(cli.main(), 1)
        self.assertIn("Error: this computer's disk is full", "".join(call.args[0] for call in err.write.call_args_list))

    def test_the_snapshot_tool_and_its_document(self):
        """Also before the run begins: the folder for git's settings is the first thing it makes."""
        for where, what in (("pinned_git_environment", gitrun), ("run_command", snapshot_cli)):
            with self.subTest(where), mock.patch.object(what, where, side_effect=OSError(errno.ENOSPC, "No space left on device")):
                done = _captured(["--json", str(ROOT), "--no-push"])
            self.assertEqual(done[0], 1)
            document = json.loads(done[1])
            self.assertEqual((document["status"], document["exit_code"]), ("failed", 1))
            self.assertIn("disk is full", document["error"])

    def test_a_repair_says_what_it_had_done(self):
        def stopped(_client, _rid, _path, run, **_options):
            run.written.append("The lock-out ticket was written again. ")
            raise OSError(errno.ENOSPC, "No space left on device")

        with mock.patch.object(repair2, "_look_and_repair", side_effect=stopped), self.assertRaises(upgrade2.UpgradeError) as caught:
            repair2.repair(mock.Mock(), "rid", "/r")
        self.assertTrue(str(caught.exception).startswith("The lock-out ticket was written again. this computer's disk is full"), str(caught.exception))

    def test_a_restore_says_what_became_of_the_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            into = pathlib.Path(tmp) / "into"

            def stopped(_remote, folder, *_rest):
                folder.mkdir()
                raise OSError(errno.ENOSPC, "No space left on device")

            with mock.patch.object(restore_run, "_restore", side_effect=stopped), self.assertRaises(common.SnapshotError) as caught:
                restore_run.restore("seafile://lib/x", into, "main", None)
            self.assertIn("disk is full", str(caught.exception))
            self.assertIn("Nothing was written to", str(caught.exception))
            self.assertFalse(into.exists())


def _captured(argv: "list[str]") -> "tuple[int, str]":
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        return snapshot_cli.main(argv), out.getvalue()


class AFolderThatCannotBeDeleted(unittest.TestCase):
    def test_a_finished_run_stays_finished(self):
        for empty in (True, False):
            with self.subTest(empty=empty), tempfile.TemporaryDirectory() as tmp:
                with mock.patch.object(os, "rmdir", side_effect=PermissionError(errno.EACCES, "held")), mock.patch.object(sys, "stderr", new=mock.Mock()) as err:
                    with git_util.scratch_folder("t-", tmp, empty=empty) as folder:
                        self.assertTrue(folder.is_dir())
                said = "".join(str(call.args[0]) for call in err.write.call_args_list)
                self.assertEqual("could not delete the folder" in said, not empty)

    @unittest.skipIf(os.name == "nt" or getattr(os, "geteuid", lambda: 0)() == 0, "the permissions of POSIX, for one who is not root")
    def test_a_folder_that_may_not_be_read_is_deleted_all_the_same(self):
        with tempfile.TemporaryDirectory() as tmp:
            with git_util.scratch_folder("t-", tmp) as folder:
                (folder / "shut").mkdir()
                (folder / "shut" / "f").write_bytes(b"x")
                (folder / "shut").chmod(0)
            self.assertFalse(folder.exists())

    def test_a_temporary_file_that_stays_is_named(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "f"
            path.write_bytes(b"x")
            with mock.patch.object(pathlib.Path, "unlink", side_effect=PermissionError(errno.EACCES, "held")), mock.patch.object(sys, "stderr", new=mock.Mock()) as err:
                git_util.delete_scratch(path)
            self.assertIn(str(path), "".join(str(call.args[0]) for call in err.write.call_args_list))

    def test_a_drill_that_passed_has_passed(self):
        """W631: the folder it could not delete made "the backup restores" into an error, exit 1."""
        out = io.StringIO()
        with mock.patch.object(restore_run, "restore", return_value=False), mock.patch.object(restore_run, "_remove_tree", side_effect=PermissionError(errno.EACCES, "held")), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()) as err:
            restore_run.restore_drill("seafile://lib/x", "main", None, sample=1, branch_explicit=False, allow_synced=True)
        self.assertIn("restore drill passed", out.getvalue())
        folder = pathlib.Path(err.getvalue().partition("the drill's folder ")[2].partition(" (held)")[0])
        self.assertTrue(folder.name.startswith("grs-drill-"), err.getvalue())
        folder.rmdir()

    def test_a_link_probe_is_never_a_file_of_the_restored_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            into = pathlib.Path(tmp)
            (into / ".git").mkdir()
            with mock.patch.object(os, "symlink", side_effect=lambda _to, probe: pathlib.Path(probe).write_bytes(b"")), mock.patch.object(os, "unlink", side_effect=PermissionError(errno.EACCES, "held")):
                self.assertTrue(restore_names.can_make_links(into))
            self.assertEqual([path.name for path in into.iterdir()], [".git"])

    def test_a_name_probe_is_never_a_file_of_the_restored_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            into = pathlib.Path(tmp)
            (into / ".git").mkdir()
            unlink = os.unlink
            with mock.patch.object(os, "unlink", side_effect=PermissionError(errno.EACCES, "held")):
                restore_names.probed_name_problem(into)
            self.assertEqual([path.name for path in into.iterdir()], [".git"])
            for path in os.listdir(os.fsencode(into / ".git")):
                unlink(os.path.join(os.fsencode(into / ".git"), path))


class ALockOfOneselfThatStayed(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.git_dir = pathlib.Path(folder.name)
        self.lock = self.git_dir / "seafile-snapshot.lock"
        with mock.patch.object(pathlib.Path, "unlink", side_effect=PermissionError(errno.EACCES, "held")), lock.VaultLock(self.git_dir):
            pass
        self.assertTrue(self.lock.exists())
        self.addCleanup(lock.VaultLock._left.discard, self.lock)

    def test_the_run_goes_on_with_it_and_deletes_it_when_it_can(self):
        """W628: "another snapshot is running", and it was the run itself."""
        with lock.VaultLock(self.git_dir):
            self.assertTrue(self.lock.exists())
        self.assertFalse(self.lock.exists())
        self.assertNotIn(self.lock, lock.VaultLock._left)

    def test_it_is_still_a_lock_to_another_process(self):
        code = ("import pathlib, sys; from git_remote_seafile.snapshot import common, lock\n"
                "try:\n    lock.VaultLock(pathlib.Path(sys.argv[1])).__enter__()\nexcept common.SnapshotError as exc:\n    print(exc)")
        done = subprocess.run([sys.executable, "-c", code, str(self.git_dir)], cwd=ROOT, capture_output=True, text=True)
        self.assertIn(f"another snapshot is running ({socket.gethostname()} pid {os.getpid()})", done.stdout, done.stderr)

    def test_one_that_another_run_has_taken_meanwhile_is_not_ours(self):
        self.lock.write_text(f"{socket.gethostname()} {os.getppid()}", encoding="ascii")
        with self.assertRaises(common.SnapshotError):
            lock.VaultLock(self.git_dir).__enter__()

    def test_one_deleted_by_hand_is_forgotten(self):
        self.lock.unlink()
        with lock.VaultLock(self.git_dir), self.assertRaises(common.SnapshotError):
            lock.VaultLock(self.git_dir).__enter__()

    def test_a_second_lock_inside_the_first_is_refused(self):
        with lock.VaultLock(self.git_dir), self.assertRaises(common.SnapshotError):
            lock.VaultLock(self.git_dir).__enter__()


if __name__ == "__main__":
    unittest.main()
