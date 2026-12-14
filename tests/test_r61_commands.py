"""Review r61: what doctor, check-safety, the drill, --status, --reset-to-remote and --maintain say and hold."""

from __future__ import annotations

import io
import os
import pathlib
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_snapshot_tool import _SnapshotFixture, _git, snap  # noqa: E402


class TestWhatTheCommandsSay(_SnapshotFixture):
    def test_status_warns_when_the_newest_snapshot_is_not_on_the_remote(self):
        self.snapshot("--remote", self.remote)
        (self.code / "new.txt").write_text("n", encoding="utf-8")
        self.snapshot("--no-push")
        rc, out, err = self.run_tool("--source", self.code, "--vault", self.vault, "--status", "--exit-warnings")
        self.assertEqual(rc, 3, out + err)
        self.assertIn("the newest snapshot is not on the remote", err)

    def test_a_drill_that_could_not_write_everything_says_so(self):
        (self.code / "odd.txt").write_text("o", encoding="utf-8")
        self.snapshot("--remote", self.remote)

        def refuses_one(_into):          # a destination that cannot hold one of the names
            return lambda name: "refused here" if name.endswith("odd.txt") else None

        with patch.object(snap, "destination_name_problem", refuses_one):
            rc, out, err = self.run_tool("--restore-drill", "--remote", self.remote)
        self.assertEqual(rc, 3, out + err)          # something is not on the disk
        self.assertIn("NOT every file or name", out)

    def test_reset_to_remote_names_what_it_leaves_behind(self):
        self.snapshot("--remote", self.remote)
        other = self.tmp / "other-vault"
        (self.code / "theirs.txt").write_text("t", encoding="utf-8")
        self.run_tool("--source", self.code, "--vault", other, "--remote", self.remote)
        (self.code / "mine.txt").write_text("m", encoding="utf-8")
        self.snapshot("--no-push")
        mine = _git(self.vault, "rev-parse", "snapshot").stdout.strip()
        rc, out, err = self.snapshot("--remote", self.remote, "--reset-to-remote")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("--reset-to-remote leaves 1 local snapshot(s)", out)
        self.assertIn(mine, out)

    def test_the_repack_and_prune_hold_the_vault_lock(self):
        self.snapshot("--remote", self.remote)
        held: list[tuple[str, bool]] = []
        inside = []
        real_git, real_lock = snap.git, snap.VaultLock

        class Lock(real_lock):
            def __enter__(self):
                inside.append(1)
                return super().__enter__()

            def __exit__(self, *exc):
                inside.pop()
                return super().__exit__(*exc)

        def watch(git_dir, work_tree, args, **kwargs):
            if args[:1] in (["repack"], ["prune"]):
                held.append((args[0], bool(inside)))
            return real_git(git_dir, work_tree, args, **kwargs)

        with patch.object(snap, "VaultLock", Lock), patch.object(snap, "git", watch):
            rc, out, err = self.run_tool("--vault", self.vault, "--maintain", "--full-repack")
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(held, [("repack", True), ("prune", True)])


class TestSafetyChecksSwitchedOff(unittest.TestCase):
    def test_check_safety_does_not_call_that_passed(self):
        from git_remote_seafile import cli

        with patch.dict(os.environ, SEAFILE_SKIP_SAFETY_CHECKS="1"), \
                patch.object(cli, "RemoteHelper"), patch.object(cli, "discover_local_synced_libraries", return_value=[]), \
                patch.object(cli, "check_preflight_safety", return_value=[]), \
                patch("sys.argv", ["git-remote-seafile", "check-safety", "seafile://code/p"]), \
                patch("sys.stdout", new_callable=io.StringIO) as out:
            cli.main()
        self.assertIn("safety checks are switched off", out.getvalue())
        self.assertNotIn("[PASSED]", out.getvalue())


if __name__ == "__main__":
    unittest.main()
