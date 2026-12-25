"""A test for each message that tests/test_message_style.py used to list as untested.

Each test triggers the message and quotes a distinctive part of its text, which
is what the style guard looks for.  The behaviour around the message is covered
where the code lives; these pin only that the user is told.
"""

from __future__ import annotations

import contextlib
import io
import pathlib
import sys
import unittest
from unittest.mock import MagicMock, patch

_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "tools"))
sys.path.insert(0, str(_ROOT))

import seafile_snapshot as snap  # noqa: E402
from git_remote_seafile.client import SeafileClient  # noqa: E402
from git_remote_seafile.config import RemoteConfig  # noqa: E402
from git_remote_seafile.packs import fetch_pack_artifact  # noqa: E402
from git_remote_seafile.refs import iter_refs  # noqa: E402


def _stderr():
    err = io.StringIO()
    return err, patch("sys.stderr", err)


class TestClientAndConfigMessages(unittest.TestCase):
    def test_a_token_over_plain_http_is_warned_about(self):
        err, redirect = _stderr()
        with patch.dict("os.environ", {"SEAFILE_SERVER": "http://seafile.example.com",
                                       "SEAFILE_TOKEN": "tok"}, clear=True), redirect:
            SeafileClient()
        self.assertIn("is being sent to", err.getvalue())
        self.assertIn("over plain HTTP", err.getvalue())

    def test_an_implausible_setting_is_replaced_and_said_so(self):
        def config_int(key, default):
            return -1 if key == "seafile.gcthreshold" else default

        err, redirect = _stderr()
        with patch("git_remote_seafile.config.get_git_config_int", side_effect=config_int), \
                patch("git_remote_seafile.config.get_git_config_bool", side_effect=lambda k, d: d), \
                redirect:
            cfg = RemoteConfig.load()
        self.assertEqual(cfg.gc_threshold, 20)
        self.assertIn("implausible seafile.* config ignored", err.getvalue())
        self.assertIn("seafile.gcthreshold=-1", err.getvalue())


class TestRefAndPackMessages(unittest.TestCase):
    def test_an_entry_of_unknown_type_is_named_not_dropped(self):
        client = MagicMock()
        client.list_dir.return_value = [
            {"name": "main", "type": "file"},
            {"name": "odd", "type": "symlink"},
        ]
        client.get_file_text.return_value = "a" * 40
        err, redirect = _stderr()
        with redirect:
            found = list(iter_refs(client, "repo1", "/r", "refs/heads"))
        self.assertEqual([name for name, _ in found], ["refs/heads/main"])
        self.assertIn("ignoring entry 'odd' of unknown type", err.getvalue())

    def test_an_unreadable_ref_is_not_advertised(self):
        client = MagicMock()
        client.list_dir.return_value = [{"name": "main", "type": "file"}]
        client.get_file_text.return_value = ""
        err, redirect = _stderr()
        with redirect:
            found = list(iter_refs(client, "repo1", "/r", "refs/heads"))
        self.assertEqual(found, [])
        self.assertIn("it is not advertised", err.getvalue())

    def test_a_failed_streaming_download_falls_back_and_says_so(self):
        import tempfile

        client = MagicMock()
        client.download_file_to.side_effect = OSError("reset")
        client.get_file_bytes.return_value = b"PACK"
        err, redirect = _stderr()
        with tempfile.TemporaryDirectory() as td, redirect:
            dest = pathlib.Path(td) / "pack-1.pack"
            reason = fetch_pack_artifact(client, "r1", "/p/pack-1.pack", dest, expected_size=4)
        self.assertIsNone(reason)
        self.assertIn("streaming download of pack-1.pack failed", err.getvalue())


class TestSnapshotToolMessages(unittest.TestCase):
    def test_a_marker_that_cannot_be_written_does_not_fail_the_run(self):
        client = MagicMock()
        client.mkdir_p.side_effect = OSError("read-only")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            snap._write_json_marker(client, "rid", "/base", "marker.json", {"a": 1})
        self.assertIn("could not write marker.json", err.getvalue())

    def test_a_single_other_branch_is_restored_with_a_note(self):
        proc = MagicMock(returncode=0, stdout="refs/remotes/origin/HEAD\nrefs/remotes/origin/snapshot\n")
        out = io.StringIO()
        with patch.object(snap.gitrun, "_run", return_value=proc), contextlib.redirect_stdout(out):
            branch = snap._resolve_assumed_branch(pathlib.Path("clone"), "main", "vault.git")
        self.assertEqual(branch, "snapshot")
        self.assertIn("restoring its only branch", out.getvalue())


if __name__ == "__main__":
    unittest.main()
