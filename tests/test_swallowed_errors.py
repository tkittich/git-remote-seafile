"""Errors a handler used to swallow, so the command looked as if all was well (the handler audit, W390-W397).  Run with ``unittest``."""

from __future__ import annotations

import contextlib
import io
import json
import pathlib
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from git_remote_seafile import cli, doctor2, lfs  # noqa: E402
from git_remote_seafile.client import SeafileAPIError, SeafileClient  # noqa: E402
from git_remote_seafile.helper import RemoteHelper  # noqa: E402
from git_remote_seafile.snapshot import payload_guards  # noqa: E402


def helper() -> "mock.Mock":
    return mock.Mock(client=mock.Mock(), repo_id="r", repo_path="/p", remote_name="origin", library_name="lib")


class TheWarningsAboutWhatIsNotListed(unittest.TestCase):
    def test_tracked_refs_that_cannot_be_checked_are_still_warned_about(self):
        """W390: ``fetch --prune`` acts on what is not listed."""
        h = helper()
        h.client.hidden_history_risk.side_effect = SeafileAPIError("HTTP 503")
        with mock.patch("git_remote_seafile.helper.tracked_remote_names", return_value={"refs/heads/main"}), mock.patch("sys.stderr", io.StringIO()) as err:
            RemoteHelper._warn_if_tracked_refs_may_be_hidden(h, set())
        self.assertIn("could not check whether refs this clone tracks are hidden", err.getvalue())

    def test_a_ref_that_may_only_be_hidden_is_named_with_what_not_to_do(self):
        h = helper()
        for risk, tracked in (("this account is not the owner", {"refs/heads/main", "refs/heads/kept"}), ("", {"refs/heads/kept"}), ("this account is not the owner", {"refs/heads/main"})):
            h.client.hidden_history_risk.return_value = risk
            with self.subTest(risk=risk, tracked=tracked), mock.patch("git_remote_seafile.helper.tracked_remote_names", return_value=tracked), mock.patch("sys.stderr", io.StringIO()) as err:
                RemoteHelper._warn_if_tracked_refs_may_be_hidden(h, {"refs/heads/main"})
                if risk and "refs/heads/kept" in tracked:
                    self.assertRegex(err.getvalue(), r"1 ref\(s\) .* not listed by the server \(for example refs/heads/kept\), and this account is not the owner.*do not fetch with --prune")
                else:
                    self.assertEqual(err.getvalue(), "")

    def test_a_pack_listing_that_fails_does_not_drop_the_moved_repository_warning(self):
        """W390: the push made a moved repository anew without a word."""
        h = helper()
        h._repository_has_objects.side_effect = SeafileAPIError("HTTP 503")
        with mock.patch("git_remote_seafile.helper.remote_tracking_refs", return_value=["refs/remotes/origin/main"]), mock.patch("sys.stderr", io.StringIO()) as err:
            RemoteHelper._warn_if_made_anew(h)
        self.assertIn("this push creates the repository anew", err.getvalue())
        self.assertIn("holds packfiles could not be checked (HTTP 503)", err.getvalue())


class AnUpgradeNobodyVerified(unittest.TestCase):
    def test_a_check_that_could_not_run_or_found_no_log_is_not_success(self):
        """W391, W827: both printed a warning/fail and exited 0 when ``report.no()`` was not called."""
        for effect, said in ((dict(side_effect=SeafileAPIError("HTTP 503")), "could not be checked"), (dict(return_value=None), "has no log after the upgrade")):
            out, err = io.StringIO(), io.StringIO()
            report = cli.CommandReport(out=out, err=err, routes={"note": "err", "warn": "err"})
            with self.subTest(said=said), mock.patch.object(doctor2, "check", **effect):
                self.assertFalse(cli._verify_upgrade(helper(), "seafile://lib/p", report))
                self.assertEqual(report.finish(), 1)
                self.assertIn(said, out.getvalue() + err.getvalue())


class ALargeFileFolderThatCannotBeListed(unittest.TestCase):
    OID = "a" * 64

    def agent(self, *listings) -> "tuple[lfs.LFSTransferAgent, mock.Mock]":
        client = mock.create_autospec(SeafileClient, instance=True)
        client.list_dir.side_effect = list(listings)
        agent = lfs.LFSTransferAgent(client, "11111111-2222-3333-4444-555555555555", "/r")
        self.addCleanup(agent.close)
        agent._may_write = ""
        return agent, client

    def upload(self, agent) -> "dict":
        path = agent._temp_dir / "local"
        path.write_bytes(b"x")
        with mock.patch("sys.stdout", io.StringIO()) as out:
            agent.handle_upload({"event": "upload", "oid": self.OID, "path": str(path), "size": 1})
        return [json.loads(line) for line in out.getvalue().splitlines()][-1]

    def test_a_listing_that_fails_uploads_nothing_and_says_it_could_not_look(self):
        """W393: it was read as "not there", and a second copy was stored beside the first."""
        agent, client = self.agent(SeafileAPIError("HTTP 503"), SeafileAPIError("HTTP 503"))
        said = self.upload(agent)
        self.assertIn("could not be checked", said["error"]["message"])
        client.upload_file.assert_not_called()

    def test_one_failure_is_looked_at_again(self):
        agent, client = self.agent(SeafileAPIError("HTTP 503"), [{"name": self.OID, "size": 1}])
        self.assertNotIn("error", self.upload(agent))
        client.upload_file.assert_not_called()


class NotesThatSaidNever(unittest.TestCase):
    def test_a_verify_record_that_cannot_be_read_is_not_never(self):
        """W396."""
        client = mock.create_autospec(SeafileClient, instance=True)
        client.get_file_text.side_effect = SeafileAPIError("HTTP 503")
        self.assertIn("record of it could not be read", payload_guards.verification_note(client, "r", "/p"))

    def test_a_sync_check_that_cannot_run_says_so(self):
        """W397."""
        with mock.patch("git_remote_seafile.safety.discover_local_synced_libraries", side_effect=OSError("no temp folder")):
            self.assertIn("could not check whether the Seafile client", payload_guards.synced_payload_library_note("r") or "")


class AnAccountsDatabaseThatCannotBeRead(unittest.TestCase):
    def test_the_missing_login_message_names_it(self):
        """W395: the login is there, and the message said only that none was found."""
        client = SeafileClient.__new__(SeafileClient)
        client.server_url = "https://seafile.example"
        client._git_credential_note = ""
        opened = contextlib.nullcontext(object())
        with mock.patch("git_remote_seafile.client_credentials.open_live_sqlite_ro", return_value=opened), \
                mock.patch("git_remote_seafile.client.get_candidate_db_paths", return_value=["accounts.db"]), \
                mock.patch.object(SeafileClient, "_account_row", side_effect=LookupError):
            self.assertFalse(client._credentials_from_accounts_db(require_token=True))
        self.assertIn("accounts.db could not be read", client._missing_credentials_message(True, pathlib.Path("config.json"), None, None))


if __name__ == "__main__":
    unittest.main()
