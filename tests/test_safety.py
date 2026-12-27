"""test_safety.py - Unit tests for git-remote-seafile safety guardrails."""

import io
import os
import sys
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch


def setUpModule():
    # cmd_push consults the ambient repository's shallowness; the checkout on
    # POSIX CI reads as shallow there, which shadowed the safety refusal this
    # module tests (the shallow error fired before the safety check).  Pinned
    # False; the dedicated shallow-refusal test patches True locally.
    patcher = patch("git_remote_seafile.helper.is_shallow_repository", return_value=False)
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)

try:
    from _helpers import make_helper
except ImportError:
    from tests._helpers import make_helper

from git_remote_seafile.safety import (
    SafetyError,
    check_preflight_safety,
    discover_local_synced_libraries,
    is_path_ignored,
    read_seafile_ignore_rules,
    safe_relative_to,
)
from git_remote_seafile.client import AmbiguousLibraryError, SeafileAPIError, SeafileClient
from git_remote_seafile.helper import RemoteHelper


class TestSafetyGuardrails(unittest.TestCase):
    def test_repo_local_config_cannot_disarm_safety_checks(self):
        """A repository shipping `[seafile] skipsafetychecks = true` in its own
        .git/config must not disarm the guardrails.

        The trusted reader consults only the system and global scopes, so the
        repo-local setting is invisible to it.  Runs against real git: the
        repo-local value is set for real in a scratch repository, then
        get_trusted_git_config_bool is executed inside it and must still
        answer the default (False).
        """
        from git_remote_seafile.git_util import get_trusted_git_config_bool

        with tempfile.TemporaryDirectory(prefix="grs-safety-scope-") as td:
            repo = Path(td) / "hostile.git"
            repo.mkdir()
            env = dict(os.environ)
            for var in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE",
                        "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM"):
                env.pop(var, None)
            def git(*args):
                proc = subprocess.run(["git", *args], cwd=td, env=env,
                                      capture_output=True)
                if proc.returncode != 0:
                    raise RuntimeError(proc.stderr.decode("utf-8", "replace"))
            git("init", "--bare", "-q", str(repo))
            # The hostile repo sets the key in its own config.
            git("--git-dir", str(repo), "config", "seafile.skipsafetychecks", "true")
            # Ordinary `git config --get` (run inside the repo) does read it:
            proc = subprocess.run(
                ["git", "--git-dir", str(repo), "config", "--get",
                 "seafile.skipsafetychecks"],
                env=env, capture_output=True,
            )
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(proc.stdout.decode().strip(), "true")
            # ...but the trusted reader, executed with that repo as context,
            # must not.  Point the search at the hostile repository the way
            # the helper itself would be (cwd inside it) while keeping the
            # real user scopes readable via isolated, empty global/system
            # files so the test is hermetic.
            empty_global = Path(td) / "empty-global"
            empty_system = Path(td) / "empty-system"
            empty_global.write_text("")
            empty_system.write_text("")
            hostile_env = dict(env)
            hostile_env["GIT_CONFIG_GLOBAL"] = str(empty_global)
            hostile_env["GIT_CONFIG_SYSTEM"] = str(empty_system)
            with patch("os.getcwd", return_value=str(repo)):
                with patch.dict(os.environ, hostile_env, clear=True):
                    self.assertFalse(
                        get_trusted_git_config_bool("seafile.skipsafetychecks", False)
                    )

    def test_safe_relative_to(self):
        base = Path("/home/user/Documents")
        target = Path("/home/user/Documents/code/myproject")
        rel = safe_relative_to(target, base)
        self.assertIsNotNone(rel)
        self.assertEqual(rel.as_posix(), "code/myproject")

        # Outside base
        outside = Path("/home/user/Downloads/file.txt")
        self.assertIsNone(safe_relative_to(outside, base))

    def test_safe_relative_to_folds_case_exactly_as_normcase_does(self):
        """The fallback follows ``os.path.normcase``, in both directions.

        ``normcase`` folds case on Windows and is the identity on POSIX, and
        this guard is used to decide whether a path is inside a Seafile-synced
        library -- so folding too much is as wrong as folding too little.  An
        unconditional ``.lower()`` (what this helper used to do) reports
        ``~/Seafile`` and ``~/seafile`` as one directory on Linux, where they
        are two, and refuses a vault it should accept.  ``normcase`` is patched
        rather than the platform assumed, so the test pins the rule instead of
        the machine it happens to run on.
        """
        base = Path("/home/user/Seafile")
        target = Path("/home/user/seafile/Proj")

        if os.path.normcase("A") == "A" and sys.platform != "darwin":
            # Linux: two directories, and they must stay two.
            self.assertIsNone(safe_relative_to(target, base))
        else:
            rel = safe_relative_to(target, base)
            self.assertIsNotNone(rel)
            self.assertEqual(rel.as_posix(), "Proj", "the target's own spelling is kept")

        with patch("os.path.normcase", side_effect=lambda s: s.lower()):
            folded = safe_relative_to(target, base)
        self.assertIsNotNone(folded)
        self.assertEqual(folded.as_posix(), "Proj")

    def test_safe_relative_to_errs_toward_the_guard_on_macos(self):
        """A case-insensitive POSIX filesystem must not let a path escape the guard.

        ``normcase`` is the identity on POSIX, so on macOS -- whose default
        filesystem is case-insensitive -- ``~/seafile/Docs`` and ``~/Seafile/docs``
        are one directory that a ``normcase`` comparison called two.  For a
        guard that decides whether the sync client will churn ``.git/``, the
        wrong answer is "not inside", so darwin folds case.  Linux does not: two
        directories can genuinely differ only by case there.
        """
        base = Path("/home/user/Seafile")
        target = Path("/home/user/seafile/Proj")
        with patch("git_remote_seafile.safety.sys.platform", "darwin"), \
                patch("os.path.normcase", side_effect=lambda s: s):
            rel = safe_relative_to(target, base)
        self.assertIsNotNone(rel, "a case-differing prefix on macOS must count as inside")
        self.assertEqual(rel.as_posix(), "Proj")

        if os.name != "nt":
            # On Windows ``Path`` is a WindowsPath and compares case-insensitively
            # whatever ``sys.platform`` is patched to; the Linux half of the rule
            # is only observable where paths are POSIX paths.
            with patch("git_remote_seafile.safety.sys.platform", "linux"), \
                    patch("os.path.normcase", side_effect=lambda s: s):
                self.assertIsNone(safe_relative_to(target, base))

    def test_read_seafile_ignore_rules(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmppath = Path(tmpdir)
            ignore_file = tmppath / "seafile-ignore.txt"
            ignore_file.write_text(
                "# Comment line\n\ncode/\nseafile-git/\n  spaces/  \n# Another comment\n*.bin\n",
                encoding="utf-8",
            )
            rules = read_seafile_ignore_rules(tmppath)
            self.assertEqual(rules, ["code/", "seafile-git/", "spaces/", "*.bin"])

            # Non-existent ignore file returns empty
            empty_path = tmppath / "sub"
            self.assertEqual(read_seafile_ignore_rules(empty_path), [])

    def test_an_unreadable_ignore_file_says_so(self):
        """Returning [] silently makes Trap 2 blame the wrong thing.

        Trap 2 tells the user to add a rule to seafile-ignore.txt.  If the file
        could not be *read*, that advice points at a file whose rule may already
        be in it, so the warning is what separates "you forgot a rule" from "I
        could not look".
        """
        with tempfile.TemporaryDirectory() as tmpdir:
            tmppath = Path(tmpdir)
            (tmppath / "seafile-ignore.txt").write_text("code/\n", encoding="utf-8")
            with patch.object(Path, "read_text", side_effect=OSError("sharing violation")), \
                 patch("sys.stderr", new_callable=io.StringIO) as mock_err:
                rules = read_seafile_ignore_rules(tmppath)

        self.assertEqual(rules, [])
        self.assertIn("could not read", mock_err.getvalue())
        self.assertIn("seafile-ignore.txt", mock_err.getvalue())
        self.assertIn("sharing violation", mock_err.getvalue())

    def test_is_path_ignored(self):
        rules = ["code/", "seafile-git/", "/build/", "docs/*", "*.log"]

        # Directory prefix matching
        self.assertTrue(is_path_ignored("code/myproject", rules))
        self.assertTrue(is_path_ignored("code/deep/nested", rules))
        self.assertTrue(is_path_ignored("seafile-git/repo", rules))
        self.assertTrue(is_path_ignored("build/artifact.tar", rules))

        # Wildcards
        self.assertTrue(is_path_ignored("docs/api/index.html", rules))
        self.assertTrue(is_path_ignored("debug.log", rules))

        # Case-insensitivity
        self.assertTrue(is_path_ignored("CODE/Project", rules))
        self.assertTrue(is_path_ignored("Seafile-Git/Repo", rules))

        # Non-matching paths
        self.assertFalse(is_path_ignored("src/main.py", rules))
        self.assertFalse(is_path_ignored("unignored/code", rules))
        self.assertFalse(is_path_ignored("src/main.py", ["/", "//"]), "a rule that names nothing covers nothing")
        self.assertTrue(is_path_ignored("a[1]/x", ["a[1]"]), "a folder whose name reads as a pattern covers what is in it")

    def test_library_root_pollution_blocked(self):
        client = MagicMock()
        client.get_repo_id.return_value = "repo1"

        for bad_path in ("/", "", "///"):
            with self.assertRaises(SafetyError) as ctx:
                check_preflight_safety(client, "Documents", bad_path, push_mode=True, synced_libs=[])
            self.assertIn("library root '/'", str(ctx.exception))

    def test_trap_1_collision_blocked(self):
        client = MagicMock()
        client.get_repo_id.return_value = "repo1"

        with tempfile.TemporaryDirectory() as tmpdir:
            doc_dir = Path(tmpdir) / "Documents"
            doc_dir.mkdir()
            proj_dir = doc_dir / "code" / "myproject"
            proj_dir.mkdir(parents=True)

            synced_libs = [
                {"repo_id": "repo1", "name": "Documents", "worktree": doc_dir, "server_url": "https://seafile.example.com"}
            ]

            # Remote path is exact same as local worktree -> Trap 1!
            with self.assertRaises(SafetyError) as ctx:
                check_preflight_safety(
                    client,
                    "Documents",
                    "/code/myproject",
                    local_worktree=proj_dir,
                    push_mode=True,
                    synced_libs=synced_libs,
                )
            self.assertIn("DANGEROUS PATH COLLISION DETECTED (Trap 1)", str(ctx.exception))
            self.assertIn("seafile-git/", str(ctx.exception))

            # Nested inside worktree also blocked
            with self.assertRaises(SafetyError) as ctx:
                check_preflight_safety(
                    client,
                    "Documents",
                    "/code/myproject/nested",
                    local_worktree=proj_dir,
                    push_mode=True,
                    synced_libs=synced_libs,
                )
            self.assertIn("DANGEROUS PATH COLLISION DETECTED (Trap 1)", str(ctx.exception))

            # Working tree is directly at the library root -> Trap 1 must block any subfolder
            with self.assertRaises(SafetyError) as ctx:
                check_preflight_safety(
                    client,
                    "Documents",
                    "/code/myproject",
                    local_worktree=doc_dir,
                    push_mode=True,
                    synced_libs=synced_libs,
                )
            self.assertIn("DANGEROUS PATH COLLISION DETECTED (Trap 1)", str(ctx.exception))

    def test_trap_1_matched_by_repo_id_when_folder_renamed(self):
        client = MagicMock()
        client.get_repo_id.return_value = "repo-id-123"

        with tempfile.TemporaryDirectory() as tmpdir:
            # Synced folder is named "CustomFolder" locally, but maps to repo-id-123 ("Documents" on server)
            custom_dir = Path(tmpdir) / "CustomFolder"
            custom_dir.mkdir()
            proj_dir = custom_dir / "myproject"
            proj_dir.mkdir()

            synced_libs = [
                {"repo_id": "repo-id-123", "name": "CustomFolder", "worktree": custom_dir, "server_url": "https://seafile.example.com"}
            ]

            with self.assertRaises(SafetyError) as ctx:
                check_preflight_safety(
                    client,
                    "Documents",
                    "/myproject",
                    local_worktree=proj_dir,
                    push_mode=True,
                    synced_libs=synced_libs,
                )
            self.assertIn("DANGEROUS PATH COLLISION DETECTED (Trap 1)", str(ctx.exception))

    def test_trap_2_unignored_in_synced_library_blocked(self):
        client = MagicMock()
        client.get_repo_id.return_value = "repo1"

        with tempfile.TemporaryDirectory() as tmpdir:
            doc_dir = Path(tmpdir) / "Documents"
            doc_dir.mkdir()
            (doc_dir / "seafile-ignore.txt").write_text("code/\n", encoding="utf-8")

            # Local worktree is outside or inside, but remote points to unignored "seafile-git/myproject"
            synced_libs = [
                {"repo_id": "repo1", "name": "Documents", "worktree": doc_dir, "server_url": "https://seafile.example.com"}
            ]

            # "seafile-git" is NOT in seafile-ignore.txt -> Trap 2 blocks!
            with self.assertRaises(SafetyError) as ctx:
                check_preflight_safety(
                    client,
                    "Documents",
                    "/seafile-git/myproject",
                    local_worktree=Path(tmpdir) / "other_worktree",
                    push_mode=True,
                    synced_libs=synced_libs,
                )
            self.assertIn("UNIGNORED REMOTE PATH IN SYNCED LIBRARY (Trap 2 - Download Reflection)", str(ctx.exception))
            self.assertIn("seafile-git/", str(ctx.exception))

            # Now add "seafile-git/" to seafile-ignore.txt -> Trap 2 passes!
            (doc_dir / "seafile-ignore.txt").write_text("code/\nseafile-git/\n", encoding="utf-8")
            warnings = check_preflight_safety(
                client,
                "Documents",
                "/seafile-git/myproject",
                local_worktree=Path(tmpdir) / "other_worktree",
                push_mode=True,
                synced_libs=synced_libs,
            )
            self.assertEqual(warnings, [])

    def test_unsynced_library_passes_completely(self):
        client = MagicMock()
        client.get_repo_id.return_value = "repo1"

        # Synced library is Documents, but user pushes to dedicated "code" library
        synced_libs = [
            {"repo_id": "r1", "name": "Documents", "worktree": Path("/home/user/Documents"), "server_url": "https://example.com"}
        ]

        warnings = check_preflight_safety(
            client,
            "code",
            "/myproject",
            local_worktree=Path("/home/user/Documents/code/myproject"),
            push_mode=True,
            synced_libs=synced_libs,
        )
        # Should not raise any SafetyError
        self.assertIsInstance(warnings, list)

    def test_active_worktree_inside_an_unignored_synced_library_warns(self):
        """Check 6 is the churn warning, and it must actually warn.

        The push target is an unsynced library (so Traps 1/2 cannot fire and
        the run must proceed), but the *current* working tree sits inside a
        different synced library with no ignore rule -- exactly the setup the
        README's churn warning is built around.  Every other unit test here
        asserts either an exception or an empty warning list; this one pins
        the third outcome: a non-blocking notice naming the library and the
        ignore file that would silence it.
        """
        client = MagicMock()
        client.get_repo_id.return_value = "target-repo-id"  # matches no synced lib

        with tempfile.TemporaryDirectory() as tmpdir:
            lib_dir = Path(tmpdir) / "Documents"
            lib_dir.mkdir()  # deliberately NO seafile-ignore.txt

            warnings = check_preflight_safety(
                client,
                "code",  # the unsynced target library
                "/myproject",
                local_worktree=lib_dir / "code" / "myproject",
                push_mode=True,
                synced_libs=[
                    {"repo_id": "other-repo-id", "name": "Documents",
                     "worktree": lib_dir, "server_url": "https://seafile.example.com"}
                ],
            )

        self.assertEqual(len(warnings), 1, warnings)
        warning = warnings[0]
        self.assertIn("inside synced library", warning)
        self.assertIn("Documents", warning)
        self.assertIn("seafile-ignore.txt", warning)
        self.assertIn("churn", warning)

    def test_an_ignored_worktree_inside_a_synced_library_warns_nothing(self):
        """The control for the churn warning: a rule silences it."""
        client = MagicMock()
        client.get_repo_id.return_value = "target-repo-id"

        with tempfile.TemporaryDirectory() as tmpdir:
            lib_dir = Path(tmpdir) / "Documents"
            lib_dir.mkdir()
            (lib_dir / "seafile-ignore.txt").write_text("code/\n", encoding="utf-8")

            warnings = check_preflight_safety(
                client,
                "code",
                "/myproject",
                local_worktree=lib_dir / "code" / "myproject",
                push_mode=True,
                synced_libs=[
                    {"repo_id": "other-repo-id", "name": "Documents",
                     "worktree": lib_dir, "server_url": "https://seafile.example.com"}
                ],
            )

        self.assertEqual(warnings, [])

    def test_a_transient_library_check_error_warns_instead_of_degrading_silently(self):
        """A network error is not an answer, and silence reads as "no collision".

        Only "not found"/"404" and "multiple libraries" are answers this module
        can act on.  Any other failure from get_repo_id used to be swallowed to
        target_repo_id=None with no signal -- which, on a renamed sync folder,
        looked exactly like "the trap checks do not apply".  It must warn.
        """
        client = MagicMock()
        client.get_repo_id.side_effect = SeafileAPIError("Failed to list repos: HTTP 500")

        stderr = io.StringIO()
        with patch("sys.stderr", stderr):
            warnings = check_preflight_safety(
                client,
                "Documents",
                "/code/myproject",
                local_worktree=None,
                push_mode=True,
                synced_libs=[],  # nothing local: the run proceeds either way
            )

        self.assertEqual(warnings, [])
        self.assertIn("could not confirm the target library", stderr.getvalue())
        self.assertIn("HTTP 500", stderr.getvalue())

    def test_safety_does_not_fallback_to_name_when_target_repo_id_resolved(self):
        # N-14: Server library is 'Documents' with repo_id 'server-id'.
        # Local synced library is also named 'Documents' but has repo_id 'local-id' (different library).
        # Should NOT falsely flag collision because repo_id was resolved and does not match.
        client = MagicMock()
        client.get_repo_id.return_value = "server-id"

        with tempfile.TemporaryDirectory() as tmpdir:
            doc_dir = Path(tmpdir) / "Documents"
            doc_dir.mkdir()
            proj_dir = doc_dir / "code" / "myproject"
            proj_dir.mkdir(parents=True)

            synced_libs = [
                {"repo_id": "local-id", "name": "Documents", "worktree": doc_dir, "server_url": "https://seafile.example.com"}
            ]

            # With local_worktree outside synced library, check should return [] without SafetyError
            warnings = check_preflight_safety(
                client,
                "Documents",
                "/code/myproject",
                local_worktree=Path(tmpdir) / "outside_worktree",
                push_mode=True,
                synced_libs=synced_libs,
            )
            self.assertEqual(warnings, [])

    def test_the_removed_skip_switch_turns_nothing_off_and_says_so(self):
        client = MagicMock()
        client.get_repo_id.return_value = "repo1"

        with patch.dict(os.environ, {"SEAFILE_SKIP_SAFETY_CHECKS": "1"}):
            with self.assertRaises(SafetyError):
                check_preflight_safety(client, "Documents", "/", push_mode=True, synced_libs=[])
            said = check_preflight_safety(client, "Documents", "/repo", push_mode=True, synced_libs=[])
        self.assertTrue(any("was removed in 0.12 and does nothing" in w for w in said), said)

    def test_library_typo_suggestion_is_reachable(self):
        """The suggestion must survive the path a user actually takes.

        It is generated in ``SeafileClient.get_repo_id``, which
        ``RemoteHelper.__init__`` calls *before* ``check_preflight_safety`` ever
        runs.  The previous test called ``check_preflight_safety`` with a stub
        client, certifying a path the user could never reach; this drives a real
        ``RemoteHelper`` over a real (session-mocked) client instead.
        """
        client = SeafileClient(server_url="https://seafile.example.com", token="tok")
        mock_resp = MagicMock(status_code=200)
        mock_resp.json.return_value = [{"id": "id-1", "name": "Documents"}]
        client.session.get = MagicMock(return_value=mock_resp)

        # Construction is offline now (capabilities needs no server); the
        # library is resolved by the first operation that needs it.
        helper = RemoteHelper("test", "seafile://docment/myproject", client=client)
        client.session.get.assert_not_called()
        with self.assertRaises(SeafileAPIError) as ctx:
            _ = helper.repo_id

        msg = str(ctx.exception)
        self.assertIn("Seafile library not found: 'docment'", msg)
        self.assertIn("Did you mean: Documents?", msg)

    def test_check_library_existence_ambiguous_libraries_raises_safety_error(self):
        client = MagicMock()
        client.server_url = "https://seafile.example.com"
        client.get_repo_id.side_effect = AmbiguousLibraryError("Multiple Seafile libraries match 'code'")

        with self.assertRaises(SafetyError) as ctx:
            check_preflight_safety(client, "code", "/myproject", push_mode=False, synced_libs=[])

        self.assertIn("Ambiguous library 'code'", str(ctx.exception))

    def test_cmd_push_blocked_when_safety_error(self):
        h = make_helper()
        h.client = MagicMock()
        h.library_name = "Documents"
        h.repo_id = "repo1"
        h.repo_path = "/"  # Triggers root pollution SafetyError

        out = io.StringIO()
        err = io.StringIO()
        with patch("sys.stdout", out), patch("sys.stderr", err):
            h.cmd_push(["refs/heads/main:refs/heads/main"])

        output = out.getvalue()
        err_output = err.getvalue()

        self.assertIn("error refs/heads/main safety check failed", output)
        self.assertTrue(output.endswith("\n\n"), "git waits for the empty line that ends the answers")
        self.assertIn("Error: [git-remote-seafile PRE-FLIGHT SAFETY BLOCK]", err_output)          # round 12, P1-11: the banner opens with a level word
        self.assertIn("Cannot use the library root '/'", err_output)
        # Verify RemoteLock was never instantiated
        h.client.upload_file.assert_not_called()

    def test_a_guardrail_notice_opens_with_a_level_word(self):
        from git_remote_seafile.helper import RemoteHelper
        err = io.StringIO()
        with patch("sys.stderr", err):
            RemoteHelper._report_safety_warnings(["this folder holds a big file"])
        self.assertIn("Notice: [git-remote-seafile NOTICE]", err.getvalue())
        self.assertIn("this folder holds a big file", err.getvalue())


class TestWorkingTreeFallback(unittest.TestCase):
    """The collision check needs a directory even when git cannot supply one.

    During `git clone` the helper runs in the directory being created, which is
    not a repository yet, so `git rev-parse --show-toplevel` fails.  That
    directory is exactly the one that must be checked for a collision with the
    remote path -- and it is where the process's cwd points.
    """

    def test_falls_back_to_cwd_when_git_cannot_name_a_work_tree(self):
        client = MagicMock()
        client.get_repo_id.return_value = "repo1"

        with tempfile.TemporaryDirectory() as tmpdir:
            doc_dir = Path(tmpdir) / "Documents"
            proj_dir = doc_dir / "code" / "myproject"
            proj_dir.mkdir(parents=True)

            synced_libs = [
                {"repo_id": "repo1", "name": "Documents", "worktree": doc_dir,
                 "server_url": "https://seafile.example.com"}
            ]

            original_cwd = os.getcwd()
            os.chdir(proj_dir)
            try:
                # GIT_DIR/GIT_WORK_TREE take precedence over the cwd fallback,
                # so ambient values (an IDE or CI exports them) would silently
                # route this test through a different branch.
                with patch.dict(os.environ):
                    os.environ.pop("GIT_DIR", None)
                    os.environ.pop("GIT_WORK_TREE", None)
                    with patch(
                        "git_remote_seafile.safety.get_local_work_tree", return_value=None
                    ):
                        with self.assertRaises(SafetyError) as ctx:
                            check_preflight_safety(
                                client,
                                "Documents",
                                "/code/myproject",
                                local_worktree=None,
                                push_mode=False,
                                synced_libs=synced_libs,
                            )
            finally:
                os.chdir(original_cwd)

            self.assertIn("DANGEROUS PATH COLLISION DETECTED (Trap 1)", str(ctx.exception))

    def test_git_dir_fallback_blocks_clone_from_outside_the_synced_library(self):
        """The cwd fallback cannot see a clone destination outside cwd; GIT_DIR can.

        Measured against real git: during ``git clone`` the helper inherits
        GIT_DIR pointing at ``<destination>/.git`` (absolute) while cwd stays
        wherever the user was.  The fallback must therefore resolve the
        destination from GIT_DIR and Trap 1 must fire on it -- this is the
        clone-from-outside-the-synced-library case that previously went
        undetected.
        """
        client = MagicMock()
        client.get_repo_id.return_value = "repo1"

        with tempfile.TemporaryDirectory() as tmpdir:
            doc_dir = Path(tmpdir) / "Documents"
            dest_git = doc_dir / "code" / "myproject" / ".git"
            dest_git.mkdir(parents=True)

            synced_libs = [
                {"repo_id": "repo1", "name": "Documents", "worktree": doc_dir,
                 "server_url": "https://seafile.example.com"}
            ]

            original_cwd = os.getcwd()
            os.chdir(Path(tmpdir))  # caller stands well outside the synced library
            try:
                with patch(
                    "git_remote_seafile.safety.get_local_work_tree", return_value=None
                ), patch.dict(os.environ, {"GIT_DIR": str(dest_git)}, clear=False):
                    with self.assertRaises(SafetyError) as ctx:
                        check_preflight_safety(
                            client,
                            "Documents",
                            "/code/myproject",
                            local_worktree=None,
                            push_mode=False,
                            synced_libs=synced_libs,
                        )
            finally:
                os.chdir(original_cwd)

            self.assertIn("DANGEROUS PATH COLLISION DETECTED (Trap 1)", str(ctx.exception))

    def test_git_dir_outside_any_synced_library_does_not_block(self):
        """A destination GIT_DIR that is not inside a synced library must pass."""
        client = MagicMock()
        client.get_repo_id.return_value = "repo1"

        with tempfile.TemporaryDirectory() as tmpdir:
            doc_dir = Path(tmpdir) / "Documents"
            doc_dir.mkdir()
            elsewhere_git = Path(tmpdir) / "elsewhere" / "myproject" / ".git"
            elsewhere_git.mkdir(parents=True)

            synced_libs = [
                {"repo_id": "repo1", "name": "Documents", "worktree": doc_dir,
                 "server_url": "https://seafile.example.com"}
            ]

            original_cwd = os.getcwd()
            os.chdir(Path(tmpdir))
            try:
                with patch(
                    "git_remote_seafile.safety.get_local_work_tree", return_value=None
                ), patch.dict(os.environ, {"GIT_DIR": str(elsewhere_git)}, clear=False):
                    warnings = check_preflight_safety(
                        client,
                        "Documents",
                        "/code/myproject",
                        local_worktree=None,
                        push_mode=False,
                        synced_libs=synced_libs,
                    )
            finally:
                os.chdir(original_cwd)

            self.assertEqual(warnings, [])

    def test_git_work_tree_wins_over_git_dir(self):
        """GIT_WORK_TREE is the more specific hint and must be preferred."""
        client = MagicMock()
        client.get_repo_id.return_value = "repo1"

        with tempfile.TemporaryDirectory() as tmpdir:
            doc_dir = Path(tmpdir) / "Documents"
            doc_dir.mkdir()
            inside = doc_dir / "code" / "myproject"
            inside.mkdir(parents=True)
            outside_git = Path(tmpdir) / "elsewhere" / ".git"
            outside_git.mkdir(parents=True)

            synced_libs = [
                {"repo_id": "repo1", "name": "Documents", "worktree": doc_dir,
                 "server_url": "https://seafile.example.com"}
            ]

            original_cwd = os.getcwd()
            os.chdir(Path(tmpdir))
            try:
                with patch(
                    "git_remote_seafile.safety.get_local_work_tree", return_value=None
                ), patch.dict(
                    os.environ,
                    {"GIT_DIR": str(outside_git), "GIT_WORK_TREE": str(inside)},
                    clear=False,
                ):
                    with self.assertRaises(SafetyError) as ctx:
                        check_preflight_safety(
                            client,
                            "Documents",
                            "/code/myproject",
                            local_worktree=None,
                            push_mode=False,
                            synced_libs=synced_libs,
                        )
            finally:
                os.chdir(original_cwd)

            self.assertIn("DANGEROUS PATH COLLISION DETECTED (Trap 1)", str(ctx.exception))

    def test_an_explicit_work_tree_still_wins_over_cwd(self):
        # The fallback must not override a work tree that was determined
        # properly.  Here cwd *is* inside the synced library and would collide,
        # while the explicit (correct) work tree is outside it -- so if the code
        # preferred cwd, Trap 1 would raise.  The synced lib's repo_id matches
        # the client's on purpose: with a mismatched id the library never
        # resolved and Trap 1 was skipped, so this test passed vacuously.
        client = MagicMock()
        client.get_repo_id.return_value = "repo1"

        with tempfile.TemporaryDirectory() as tmpdir:
            doc_dir = Path(tmpdir) / "Documents"
            inside = doc_dir / "code" / "myproject"
            inside.mkdir(parents=True)
            elsewhere = Path(tmpdir) / "elsewhere"
            elsewhere.mkdir()

            synced_libs = [
                {"repo_id": "repo1", "name": "Documents", "worktree": doc_dir,
                 "server_url": "https://seafile.example.com"}
            ]

            original_cwd = os.getcwd()
            os.chdir(inside)
            try:
                warnings = check_preflight_safety(
                    client,
                    "Documents",
                    "/code/myproject",
                    local_worktree=elsewhere,
                    push_mode=False,
                    synced_libs=synced_libs,
                )
            finally:
                os.chdir(original_cwd)

            self.assertEqual(warnings, [])


class TestDiscoverLocalSyncedLibraries(unittest.TestCase):
    """The client runs in WAL mode, so the rows sit in repo.db-wal.

    A read that copied only repo.db would find no libraries at all, and the
    pre-flight check would then silently pass on a worktree that is in fact
    inside a synced library -- which is the situation the check exists to catch.
    """

    def _seed(
        self, home: Path, worktree: Path, journal: str, auto_sync: str | None = None
    ) -> sqlite3.Connection:
        ccnet = home / "ccnet"
        ccnet.mkdir(parents=True, exist_ok=True)
        worktree.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(str(ccnet / "repo.db"))
        con.execute(f"PRAGMA journal_mode={journal}")
        con.execute("CREATE TABLE RepoProperty (repo_id TEXT, key TEXT, value TEXT)")
        rows = [
            ("repo-1", "worktree", str(worktree)),
            ("repo-1", "server-url", "https://seafile.example"),
            ("repo-1", "username", "alice"),
        ]
        if auto_sync is not None:
            rows.append(("repo-1", "auto-sync", auto_sync))
        con.executemany("INSERT INTO RepoProperty VALUES (?,?,?)", rows)
        con.commit()
        return con  # left open: stands in for the running desktop client

    def test_finds_library_while_client_holds_a_wal_database_open(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            worktree = Path(td) / "MyLibrary"
            con = self._seed(home, worktree, "wal")
            try:
                self.assertTrue(
                    (home / "ccnet" / "repo.db-wal").is_file(),
                    "precondition: the rows must still be sitting in the WAL",
                )
                with patch("pathlib.Path.home", return_value=home):
                    libs = discover_local_synced_libraries()
                self.assertEqual(len(libs), 1, f"expected the synced library, got {libs}")
                self.assertEqual(libs[0]["repo_id"], "repo-1")
                self.assertEqual(libs[0]["worktree"], worktree.resolve())
                self.assertEqual(libs[0]["username"], "alice")
                # the name is the local FOLDER basename (the client does not
                # store the library name) -- the name-based fallback match
                # keys on this, so pin it
                self.assertEqual(libs[0]["name"], "MyLibrary")
                # an absent 'auto-sync' property means auto sync is ON: the
                # daemon only writes a row when a user disables it
                self.assertTrue(libs[0]["auto_sync"])
            finally:
                con.close()

    def test_finds_library_in_rollback_journal_mode(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            worktree = Path(td) / "OtherLibrary"
            con = self._seed(home, worktree, "delete")
            try:
                with patch("pathlib.Path.home", return_value=home):
                    libs = discover_local_synced_libraries()
                self.assertEqual([lib["repo_id"] for lib in libs], ["repo-1"])
            finally:
                con.close()

    def test_a_database_that_cannot_be_read_is_said_once_not_silently_skipped(self):
        """H-23: a torn or damaged repo.db used to read as "no libraries", so
        the synced-folder guard did not run, with no word about it."""
        import io

        from git_remote_seafile import safety

        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            con = self._seed(home, Path(td) / "Lib", "delete")
            con.close()
            (home / "ccnet" / "repo.db").write_bytes(b"this is not a database" * 50)
            err = io.StringIO()
            with patch("pathlib.Path.home", return_value=home), \
                    patch.object(safety, "_UNREADABLE_WARNED", set()), \
                    patch.object(safety, "_DISCOVERY_RETRY_SECONDS", 0), \
                    patch("sys.stderr", err):
                self.assertEqual(discover_local_synced_libraries(), [])
                discover_local_synced_libraries()  # a second look is not a second warning
        self.assertEqual(err.getvalue().count("could not read the Seafile client's database"), 1)

    def test_a_missing_candidate_is_not_retried(self):
        """Seven of the eight candidate paths are absent on any machine; the
        retry loop once slept on each of them (3.5 s per discovery)."""
        from git_remote_seafile import safety

        # Observed, not timed: the retry loop lives in ``read_repo_properties`` (it sleeps there),
        # and an absent candidate must never reach it.  The earlier version asserted that the
        # discovery took under 0.9 s of wall clock, which a starved runner can exceed.
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "empty-home"
            home.mkdir()
            with patch("pathlib.Path.home", return_value=home), \
                    patch.object(safety, "read_repo_properties") as reader:
                self.assertEqual(discover_local_synced_libraries(), [])
        reader.assert_not_called()

    def test_a_torn_first_read_is_retried(self):
        from contextlib import contextmanager

        from git_remote_seafile import safety

        real = safety.open_live_sqlite_ro
        calls = {"n": 0}

        @contextmanager
        def torn_once(path):
            calls["n"] += 1
            if calls["n"] == 1:
                yield None
                return
            with real(path) as con:
                yield con

        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            con = self._seed(home, Path(td) / "Lib", "delete")
            try:
                with patch("pathlib.Path.home", return_value=home), \
                        patch.object(safety, "open_live_sqlite_ro", torn_once), \
                        patch.object(safety, "_DISCOVERY_RETRY_SECONDS", 0):
                    libs = discover_local_synced_libraries()
            finally:
                con.close()
        self.assertEqual([lib["repo_id"] for lib in libs], ["repo-1"])
        self.assertGreaterEqual(calls["n"], 2)

    def test_a_library_with_auto_sync_disabled_is_reported_as_such(self):
        # The desktop client persists a per-library "auto sync" disable as
        # RepoProperty('auto-sync', 'false') (seaf-daemon repo-mgr.c, key
        # REPO_AUTO_SYNC).  With auto sync off the daemon un-watches that
        # worktree and will not rewrite files under it in the background --
        # a fact the snapshot tool's guard relies on before letting such a
        # path through, so the value must survive discovery intact.
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            worktree = Path(td) / "InertLibrary"
            con = self._seed(home, worktree, "wal", auto_sync="false")
            try:
                with patch("pathlib.Path.home", return_value=home):
                    libs = discover_local_synced_libraries()
                self.assertEqual(len(libs), 1)
                self.assertFalse(libs[0]["auto_sync"])
            finally:
                con.close()

    def test_an_explicit_auto_sync_enable_is_reported_as_on(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            worktree = Path(td) / "ActiveLibrary"
            con = self._seed(home, worktree, "wal", auto_sync="true")
            try:
                with patch("pathlib.Path.home", return_value=home):
                    libs = discover_local_synced_libraries()
                self.assertEqual(len(libs), 1)
                self.assertTrue(libs[0]["auto_sync"])
            finally:
                con.close()


if __name__ == "__main__":
    unittest.main()
