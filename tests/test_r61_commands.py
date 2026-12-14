"""Review r61 of the 0.10 line, carried over (2026-12-13): what the drill, ``status`` and ``maintain`` say and hold."""

from __future__ import annotations

import pathlib
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_snapshot_tool import _SnapshotFixture, snap  # noqa: E402


class TestWhatTheCommandsSay(_SnapshotFixture):
    def test_status_warns_when_the_newest_snapshot_is_not_on_the_remote(self):
        self.snapshot("--remote", self.remote)
        (self.code / "new.txt").write_text("n", encoding="utf-8")
        self.snapshot("--no-push")
        rc, out, err = self.run_tool("status", "--source", self.code, "--vault", self.vault, "--exit-warnings")
        self.assertEqual(rc, 3, out + err)
        self.assertIn("the newest snapshot is not on the remote", err)

    def test_a_drill_that_could_not_write_everything_says_so(self):
        (self.code / "odd.txt").write_text("o", encoding="utf-8")
        self.snapshot("--remote", self.remote)

        def refuses_one(_into):          # a destination that cannot hold one of the names
            return lambda name: "refused here" if name.endswith("odd.txt") else None

        with patch.object(snap.restore_names, "destination_name_problem", refuses_one):
            rc, out, err = self.run_tool("drill", "--remote", self.remote)
        self.assertEqual(rc, 3, out + err)          # something is not on the disk
        self.assertIn("NOT every file or name", out)

    def test_the_repack_and_prune_hold_the_vault_lock(self):
        self.snapshot("--remote", self.remote)
        held: list[tuple[str, bool]] = []
        inside = []
        real_git, real_lock = snap.gitrun.git, snap.lock.VaultLock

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

        with patch.object(snap.lock, "VaultLock", Lock), patch.object(snap.gitrun, "git", watch):
            rc, out, err = self.run_tool("maintain", "--vault", self.vault, "--full-repack")
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(held, [("repack", True), ("prune", True)])


if __name__ == "__main__":
    unittest.main()
