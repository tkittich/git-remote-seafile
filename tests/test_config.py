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
            self.assertEqual(cfg.gc_threshold, 20)
            self.assertEqual(cfg.gc_max_pack_mib, 1024)

    def test_remote_config_load_custom(self):
        def mock_get(key: str, default: str | None = None) -> str | None:
            mapping = {
                "seafile.gcthreshold": "50",
                "seafile.gcmaxpackmib": "256",
            }
            return mapping.get(key, default)

        with patch("git_remote_seafile.git_util.get_git_config", side_effect=mock_get):
            cfg = RemoteConfig.load()
            self.assertEqual(cfg.gc_threshold, 50)
            self.assertEqual(cfg.gc_max_pack_mib, 256)

    def test_retired_keys_are_not_read_by_a_run(self):
        """A run asks for none of them (``doctor`` says when one is still set: test_settings_report)."""
        asked: list[str] = []

        def mock_get(key: str, default: str | None = None) -> str | None:
            asked.append(key)
            return {"seafile.locksettle": "0", "seafile.locklease": "5", "seafile.gcmaxmib": "4096"}.get(key, default)

        with patch("git_remote_seafile.git_util.get_git_config", side_effect=mock_get):
            with patch("sys.stderr", new_callable=io.StringIO) as err:
                cfg = RemoteConfig.load()
        self.assertNotIn("seafile.locksettle", asked)
        self.assertNotIn("seafile.gcmaxmib", asked)
        self.assertNotIn("seafile.locklease", asked)
        self.assertNotIn("no longer a setting", err.getvalue())
        self.assertEqual(cfg.gc_threshold, 20)

    def test_implausible_config_falls_back_to_documented_defaults(self):
        """A threshold of 0 would merge on every push; refuse to honor it.

        Values that defeat the mechanism outright fall back to the documented
        defaults with a warning instead of being used as-is.
        """
        def mock_get(key: str, default: str | None = None) -> str | None:
            mapping = {
                "seafile.gcthreshold": "0",
                "seafile.gcmaxpackmib": "0",
            }
            return mapping.get(key, default)

        with patch("git_remote_seafile.git_util.get_git_config", side_effect=mock_get):
            with patch("sys.stderr", new_callable=io.StringIO) as mock_err:
                cfg = RemoteConfig.load()

        self.assertEqual(cfg.gc_threshold, 20)
        self.assertEqual(cfg.gc_max_pack_mib, 1024)
        self.assertIn("seafile.gcthreshold=0 -> 20", mock_err.getvalue())
        self.assertIn("seafile.gcmaxpackmib=0 -> 1024", mock_err.getvalue())

    def test_get_git_config_helpers(self):
        with patch("git_remote_seafile.git_util.run_git", return_value=(b"hello\n", b"", 0)):
            self.assertEqual(get_git_config("test.str"), "hello")

        with patch("git_remote_seafile.git_util.run_git", return_value=(b"true\n", b"", 0)):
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

    def test_a_login_in_the_remotes_address_hides_it_from_no_command(self):
        """W711: ``gc`` missed the limit a push had learned, and was refused by the proxy every time."""
        from git_remote_seafile.config import remote_name_for_url

        self.write("[remote \"origin\"]\n\turl = seafile://https://me:s3cret@host.example/lib/one\n[remote \"other\"]\n\turl = work:two\n"
                   "[url \"seafile://https://me:s3cret@host.example/lib/\"]\n\tinsteadOf = work:\n")
        self.assertEqual(remote_name_for_url("seafile://https://host.example/lib/one"), "origin")
        self.assertEqual(remote_name_for_url("seafile://https://me:s3cret@host.example/lib/one"), "origin")
        self.assertEqual(remote_name_for_url("seafile://https://host.example/lib/two"), "other")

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
