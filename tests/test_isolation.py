"""The tests see only this tree (found 2026-12-12: a clean Debian run failed a test that the Windows runs passed).

A pip editable install of another checkout puts a finder in ``sys.meta_path`` that answers any ``git_remote_seafile.<name>`` the tree
under test lacks, so a test of a module 0.12 removed (``lock``) imported the 0.10 code from the maintainer's own checkout and passed.
``tools/run_tests_parallel.py`` takes those finders out of each worker; this test says it did, and that no loaded module of the package
comes from outside the tree.
"""

from __future__ import annotations

import importlib.util
import pathlib
import sys
import unittest

_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "tools"))


class TheTestsSeeOnlyThisTree(unittest.TestCase):
    def test_the_runner_takes_the_editable_finders_out(self):
        import run_tests_parallel

        saved = list(sys.meta_path)
        try:
            run_tests_parallel._drop_editable_finders()
            self.assertIsNone(importlib.util.find_spec("git_remote_seafile.lock"), "a module this tree removed must not be found anywhere else")
        finally:
            sys.meta_path[:] = saved

    def test_every_loaded_module_of_the_package_is_from_this_tree(self):
        import git_remote_seafile  # noqa: F401  (make sure at least the package is loaded)

        outside = sorted(f"{name}: {getattr(module, '__file__', None)}" for name, module in sys.modules.items()
                         if name.startswith("git_remote_seafile") and getattr(module, "__file__", None)
                         and _ROOT not in pathlib.Path(module.__file__).resolve().parents)
        self.assertEqual(outside, [], "a module of the package was imported from another checkout")


if __name__ == "__main__":
    unittest.main()
