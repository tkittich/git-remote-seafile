"""Where this machine keeps its settings and caches (``git_remote_seafile/appdirs.py``): the table of the module's docstring, the overrides, the copy of the old config, and the guard that nothing else builds these paths.  Run with ``unittest``."""

from __future__ import annotations

import pathlib
import re
import sys
import tempfile
import unittest
from pathlib import Path

import git_remote_seafile
from git_remote_seafile import appdirs

HOME = Path("/home/u") if sys.platform != "win32" else Path("C:/Users/u")
PKG = pathlib.Path(git_remote_seafile.__file__).parent


class TheTable(unittest.TestCase):
    def test_windows_puts_config_in_roaming_and_cache_in_local(self):
        if sys.platform == "win32":          # "C:/..." is an absolute path only where Path is a Windows path (found by the Debian run, 2026-12-12)
            env = {"APPDATA": "C:/Users/u/AppData/Roaming", "LOCALAPPDATA": "C:/Users/u/AppData/Local"}
            self.assertEqual(appdirs.config_dir(env, "win32", HOME), Path("C:/Users/u/AppData/Roaming/git-remote-seafile"))
            self.assertEqual(appdirs.cache_dir(env, "win32", HOME), Path("C:/Users/u/AppData/Local/git-remote-seafile"))
        self.assertEqual(appdirs.config_dir({}, "win32", HOME), HOME / "AppData" / "Roaming" / "git-remote-seafile")

    def test_windows_does_not_read_xdg(self):
        self.assertEqual(appdirs.cache_dir({"XDG_CACHE_HOME": "/x"}, "win32", HOME), HOME / "AppData" / "Local" / "git-remote-seafile")

    def test_macos_uses_library(self):
        self.assertEqual(appdirs.config_dir({}, "darwin", HOME), HOME / "Library" / "Application Support" / "git-remote-seafile")
        self.assertEqual(appdirs.cache_dir({}, "darwin", HOME), HOME / "Library" / "Caches" / "git-remote-seafile")

    def test_linux_and_wsl_use_xdg_with_the_usual_defaults(self):
        self.assertEqual(appdirs.config_dir({}, "linux", HOME), HOME / ".config" / "git-remote-seafile")
        self.assertEqual(appdirs.cache_dir({}, "linux", HOME), HOME / ".cache" / "git-remote-seafile")
        abs_x = str(Path("/xdg/cfg").resolve())
        self.assertEqual(appdirs.config_dir({"XDG_CONFIG_HOME": abs_x}, "linux", HOME), Path(abs_x) / "git-remote-seafile")
        self.assertEqual(appdirs.cache_dir({"XDG_CACHE_HOME": "relative/dir"}, "linux", HOME), HOME / ".cache" / "git-remote-seafile", "a relative XDG value is ignored (the XDG rule)")


class TheOverrides(unittest.TestCase):
    def test_a_kind_override_wins_then_home_then_the_convention(self):
        env = {"GIT_REMOTE_SEAFILE_HOME": "/all", "GIT_REMOTE_SEAFILE_CACHE_DIR": "/just-cache"}
        self.assertEqual(appdirs.cache_dir(env, "linux", HOME), Path("/just-cache"))
        self.assertEqual(appdirs.config_dir(env, "linux", HOME), Path("/all") / "config")
        self.assertEqual(appdirs.config_dir({"GIT_REMOTE_SEAFILE_CONFIG_DIR": "/cfg", "GIT_REMOTE_SEAFILE_HOME": "/all"}, "linux", HOME), Path("/cfg"))


class TheLegacyConfig(unittest.TestCase):
    def test_the_old_folders_are_where_0_12_kept_them(self):
        self.assertEqual(appdirs.legacy_config_dirs({}, "linux", HOME), [HOME / ".config" / "sfblob"])
        if sys.platform == "win32":          # as above: "C:/X" is absolute only on Windows
            win = appdirs.legacy_config_dirs({"APPDATA": "C:/R", "XDG_CONFIG_HOME": "C:/X"}, "win32", HOME)
            self.assertEqual(win, [Path("C:/X/sfblob"), Path("C:/R/sfblob")])

    def test_the_files_are_copied_once_the_old_ones_stay_and_a_second_call_says_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            old, new = Path(d) / "old", Path(d) / "new"
            old.mkdir()
            (old / "overlay.json").write_text('{"stores": {}}')
            (old / "roots.json").write_text("{}")
            (old / "other.txt").write_text("not ours")
            said = appdirs.adopt_legacy_config(new, [old])
            self.assertIn("copied the settings", said or "")
            self.assertEqual(sorted(p.name for p in new.iterdir()), ["overlay.json", "roots.json"])
            self.assertTrue((old / "overlay.json").exists(), "the old folder is left as it was")
            self.assertIsNone(appdirs.adopt_legacy_config(new, [old]))

    def test_nothing_is_copied_over_a_config_that_exists(self):
        with tempfile.TemporaryDirectory() as d:
            old, new = Path(d) / "old", Path(d) / "new"
            old.mkdir()
            new.mkdir()
            (old / "overlay.json").write_text("old")
            (new / "overlay.json").write_text("new")
            self.assertIsNone(appdirs.adopt_legacy_config(new, [old]))
            self.assertEqual((new / "overlay.json").read_text(), "new")


class TheOnePlace(unittest.TestCase):
    FORBIDDEN = re.compile(r"APPDATA|XDG_|\"\.config\"|\"\.cache\"|'\.config'|'\.cache'|Library/Caches")

    def test_no_other_module_builds_these_paths(self):
        for path in sorted(PKG.rglob("*.py")):
            if path.name in ("appdirs.py", "seafile_paths.py"):          # seafile_paths finds the Seafile DESKTOP CLIENT's folders, not ours
                continue
            for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if line.lstrip().startswith("#"):
                    continue
                if path.name == "prune.py" and "XDG_CONFIG_HOME=str(home)" in line:
                    continue      # not a path of ours: an empty home, so no git setting of the machine reaches a delete decision
                self.assertIsNone(self.FORBIDDEN.search(line), f"{path.relative_to(PKG)}:{n} builds a config or cache path itself: use git_remote_seafile.appdirs ({line.strip()[:80]})")


if __name__ == "__main__":
    unittest.main()
