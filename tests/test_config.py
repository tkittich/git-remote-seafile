"""test_config.py - Unit tests for configuration resolution."""

from __future__ import annotations

import io
import os
import unittest
from unittest.mock import patch

from git_remote_seafile.config import (
    RemoteConfig,
    get_git_config,
    get_git_config_bool,
    get_git_config_int,
)


class TestConfigModule(unittest.TestCase):
    """Direct tests for config.py configuration loader."""

    def test_remote_config_load_defaults(self):
        with patch("git_remote_seafile.git_util.get_git_config", return_value=None):
            cfg = RemoteConfig.load()
            self.assertEqual(cfg.lock_timeout, 60)
            self.assertEqual(cfg.lock_lease, 60)
            self.assertEqual(cfg.lock_settle, 1)
            self.assertTrue(cfg.auto_gc)
            self.assertEqual(cfg.gc_threshold, 20)
            self.assertEqual(cfg.gc_max_mib, 2048)  # 2 x the 1024 MiB pack size cap
            self.assertEqual(cfg.gc_max_pack_mib, 1024)

    def test_remote_config_load_custom(self):
        def mock_get(key: str, default: str | None = None) -> str | None:
            mapping = {
                "seafile.locktimeout": "30",
                "seafile.locklease": "120",
                "seafile.autogc": "true",
                "seafile.gcthreshold": "50",
                "seafile.gcmaxpackmib": "256",
            }
            return mapping.get(key, default)

        with patch("git_remote_seafile.git_util.get_git_config", side_effect=mock_get):
            cfg = RemoteConfig.load()
            self.assertEqual(cfg.lock_timeout, 30)
            self.assertEqual(cfg.lock_lease, 120)
            self.assertEqual(cfg.lock_settle, 1)
            self.assertTrue(cfg.auto_gc)
            self.assertEqual(cfg.gc_threshold, 50)
            self.assertEqual(cfg.gc_max_mib, 2 * 256)  # derived, not a second key
            self.assertEqual(cfg.gc_max_pack_mib, 256)

    def test_the_settlement_window_is_not_a_git_config_setting(self):
        """It is a race guard, fixed at one second; only the test suite moves it.

        ``seafile.locksettle`` used to be a documented key whose only
        legitimate use was ``0`` in tests, and a user setting it traded a
        correctness property for a second.  A value still present is reported
        and ignored.
        """
        def mock_get(key: str, default: str | None = None) -> str | None:
            return {"seafile.locksettle": "0"}.get(key, default)

        with patch.dict("os.environ", {}, clear=False):
            os.environ.pop("SEAFILE_TEST_LOCK_SETTLE", None)
            with patch("git_remote_seafile.git_util.get_git_config", side_effect=mock_get):
                cfg = RemoteConfig.load()
        self.assertEqual(cfg.lock_settle, 1)

    def test_the_test_override_moves_the_window(self):
        with patch.dict("os.environ", {"SEAFILE_TEST_LOCK_SETTLE": "0"}):
            self.assertEqual(RemoteConfig.load().lock_settle, 0)
        with patch.dict("os.environ", {"SEAFILE_TEST_LOCK_SETTLE": "not-a-number"}):
            self.assertEqual(RemoteConfig.load().lock_settle, 1)

    def test_the_e2e_suite_still_runs_one_push_with_the_default_window(self):
        """The e2e harness sets the window to 0 for every run, so the shipped default
        is exercised end to end by exactly one test.  If it is renamed or loses the
        line that drops the override, nothing else would notice."""
        import ast
        import pathlib

        source = pathlib.Path(__file__).with_name("test_e2e.py").read_text(encoding="utf-8")
        cls = next(
            (n for n in ast.walk(ast.parse(source))
             if isinstance(n, ast.ClassDef) and n.name == "TestDefaultSettlementWindow"),
            None,
        )
        self.assertIsNotNone(cls, "TestDefaultSettlementWindow is gone from tests/test_e2e.py")
        body = ast.get_source_segment(source, cls) or ""
        self.assertIn("SEAFILE_TEST_LOCK_SETTLE", body)
        self.assertIn('["push"', body)

    def test_retired_keys_are_neither_read_nor_reported(self):
        """0.8.8 retired them with a warning; the warning cost a `git config`
        call per operation and has had four releases to be read."""
        asked: list[str] = []

        def mock_get(key: str, default: str | None = None) -> str | None:
            asked.append(key)
            return {"seafile.locksettle": "0", "seafile.gcmaxmib": "4096"}.get(key, default)

        with patch("git_remote_seafile.git_util.get_git_config", side_effect=mock_get):
            with patch("sys.stderr", new_callable=io.StringIO) as err:
                cfg = RemoteConfig.load()
        self.assertNotIn("seafile.locksettle", asked)
        self.assertNotIn("seafile.gcmaxmib", asked)
        self.assertNotIn("no longer a setting", err.getvalue())
        self.assertEqual(cfg.lock_settle, 1)
        self.assertEqual(cfg.gc_max_mib, 2 * cfg.gc_max_pack_mib)

    def test_a_lease_above_the_cap_is_lowered_to_it_with_a_warning(self):
        def mock_get(key: str, default: str | None = None) -> str | None:
            return {"seafile.locklease": "86400"}.get(key, default)

        with patch("git_remote_seafile.git_util.get_git_config", side_effect=mock_get):
            with patch("sys.stderr", new_callable=io.StringIO) as mock_err:
                cfg = RemoteConfig.load()
        self.assertEqual(cfg.lock_lease, 900)
        self.assertIn("seafile.locklease=86400 -> 900", mock_err.getvalue())

    def test_implausible_config_falls_back_to_documented_defaults(self):
        """A zero lease would expire every lock immediately; refuse to honor it.

        Values that defeat the mechanism outright fall back to the documented
        defaults with a warning instead of being used as-is.
        """
        def mock_get(key: str, default: str | None = None) -> str | None:
            mapping = {
                "seafile.locktimeout": "-5",
                "seafile.locklease": "0",
                "seafile.gcthreshold": "0",
                "seafile.gcmaxpackmib": "0",
            }
            return mapping.get(key, default)

        with patch("git_remote_seafile.git_util.get_git_config", side_effect=mock_get):
            with patch("sys.stderr", new_callable=io.StringIO) as mock_err:
                cfg = RemoteConfig.load()

        self.assertEqual(cfg.lock_timeout, 60)
        self.assertEqual(cfg.lock_lease, 60)
        self.assertEqual(cfg.lock_settle, 1)
        self.assertEqual(cfg.gc_threshold, 20)
        self.assertEqual(cfg.gc_max_mib, 2048)
        self.assertEqual(cfg.gc_max_pack_mib, 1024)
        self.assertIn("seafile.locklease=0 -> 60", mock_err.getvalue())
        self.assertIn("seafile.gcthreshold=0 -> 20", mock_err.getvalue())
        self.assertIn("seafile.gcmaxpackmib=0 -> 1024", mock_err.getvalue())

    def test_get_git_config_helpers(self):
        with patch("git_remote_seafile.git_util.run_git", return_value=(b"hello\n", b"", 0)):
            self.assertEqual(get_git_config("test.str"), "hello")

        with patch("git_remote_seafile.git_util.run_git", return_value=(b"yes\n", b"", 0)):
            self.assertTrue(get_git_config_bool("test.bool"))

        with patch("git_remote_seafile.git_util.run_git", return_value=(b"42\n", b"", 0)):
            self.assertEqual(get_git_config_int("test.int", 0), 42)


class TestPerRemotePackCap(unittest.TestCase):
    """ROADMAP Z31: a 413 is one server's proxy, so the cap it teaches is kept per remote.

    Real ``git config`` against a temporary global file, because the loader reads the key
    through git and the point is which of two keys wins.
    """

    def setUp(self):
        import tempfile

        self._dir = tempfile.TemporaryDirectory(prefix="grs-cfg-")
        self.addCleanup(self._dir.cleanup)
        self.cfgfile = os.path.join(self._dir.name, "gitconfig")
        env = patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": self.cfgfile, "GIT_CONFIG_NOSYSTEM": "1"})
        env.start()
        self.addCleanup(env.stop)

    def write(self, text: str) -> None:
        with open(self.cfgfile, "wb") as handle:
            handle.write(text.encode("utf-8"))

    def test_the_remotes_own_cap_wins_and_other_remotes_keep_the_repository_wide_one(self):
        self.write("[seafile]\n\tgcmaxpackmib = 512\n[remote \"origin\"]\n\tseafilegcmaxpackmib = 8\n")
        self.assertEqual(RemoteConfig.load("origin").gc_max_pack_mib, 8)
        self.assertEqual(RemoteConfig.load("origin").gc_max_mib, 16, "the download budget follows the cap in use")
        self.assertEqual(RemoteConfig.load("mirror").gc_max_pack_mib, 512)
        self.assertEqual(RemoteConfig.load().gc_max_pack_mib, 512)
        self.assertEqual(RemoteConfig.load("seafile://lib/repo").gc_max_pack_mib, 512)

    def test_without_either_key_the_default_stands(self):
        self.write("")
        self.assertEqual(RemoteConfig.load("origin").gc_max_pack_mib, 1024)

    def test_an_implausible_remote_value_names_its_own_key(self):
        self.write("[remote \"origin\"]\n\tseafilegcmaxpackmib = 0\n")
        with patch("sys.stderr", new_callable=io.StringIO) as err:
            cfg = RemoteConfig.load("origin")
        self.assertEqual(cfg.gc_max_pack_mib, 1024)
        self.assertIn("remote.origin.seafilegcmaxpackmib=0 -> 1024", err.getvalue())

    def test_a_url_is_not_a_remote_name(self):
        from git_remote_seafile.config import remote_cap_key

        self.assertEqual(remote_cap_key("origin"), "remote.origin.seafilegcmaxpackmib")
        self.assertEqual(remote_cap_key("team/mirror"), "remote.team/mirror.seafilegcmaxpackmib")
        for not_a_name in (None, "", "seafile://lib/repo", "https://host/x"):
            self.assertIsNone(remote_cap_key(not_a_name), not_a_name)

    def test_a_command_given_only_a_url_finds_the_remote_that_has_it(self):
        from git_remote_seafile.config import remote_name_for_url

        self.write(
            "[remote \"origin\"]\n\turl = seafile://lib/one\n"
            "[remote \"mirror\"]\n\turl = seafile://lib/two/\n"
        )
        self.assertEqual(remote_name_for_url("seafile://lib/one"), "origin")
        self.assertEqual(remote_name_for_url("seafile://lib/two"), "mirror")
        self.assertIsNone(remote_name_for_url("seafile://lib/none"))
        self.write("")
        self.assertIsNone(remote_name_for_url("seafile://lib/one"))

    def test_a_url_rewritten_by_insteadof_finds_the_remote_configured_with_the_other_spelling(self):
        from git_remote_seafile.config import remote_name_for_url

        self.write(
            "[remote \"origin\"]\n\turl = work:one\n"
            "[url \"seafile://lib/\"]\n\tinsteadOf = work:\n"
        )
        # the helper is handed the rewritten spelling; the config holds the short one
        self.assertEqual(remote_name_for_url("seafile://lib/one"), "origin")
        self.assertEqual(remote_name_for_url("work:one"), "origin")
        self.assertIsNone(remote_name_for_url("seafile://lib/two"))


if __name__ == "__main__":
    unittest.main()
