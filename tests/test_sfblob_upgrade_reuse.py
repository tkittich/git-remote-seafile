"""A second ``sfblob upgrade`` that reuses the copy an earlier run made says so (round 12, part 4, F2; class AC)."""

from __future__ import annotations

import pathlib
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_overlay_migrate import _Old  # noqa: E402

from git_remote_seafile.blob import overlay_migrate, overlay_put  # noqa: E402


class TheWayBackIsNamed(_Old):
    def test_the_second_run_says_which_copy_is_the_way_back_and_what_it_lacks(self):
        self.old_put("a.txt", b"alpha")
        failed = [(overlay_migrate.Layer("migrated/_unpinned", {}), overlay_put.PutResult("failed", why="injected"))]
        with mock.patch.object(overlay_migrate, "write_plan", return_value=failed):
            self.sf("upgrade")
        code, out, err = self.sf("upgrade")
        said = out + err
        self.assertIn("the copy an earlier run made", said)
        self.assertIn("not what 0.11 wrote since", said)
        self.assertIn("To go back", said)


if __name__ == "__main__":
    unittest.main()
