"""An upload that must not replace is never sent again blind after its answer may have been lost (round 11, Opus O1).

The server numbers a name that is taken (``f (1)``), so a resend of a write that had landed leaves a second file under a fixed name
(the fence marker, the ticket, a run file): a state ``doctor`` then calls broken for good.  After a failure that may have come after the
server applied the write (a reset, a read timeout, a 502), the client looks in the folder: the name at the size sent means it landed,
nothing means it is safe to send again, anything else cannot be told and raises.
"""

from __future__ import annotations

import io
import unittest
from unittest.mock import MagicMock, patch

import requests
import urllib3

from git_remote_seafile.client import SeafileAPIError, SeafileClient, SeafileConnectionError

LINK = '"https://seafile.example.com/seafhttp/upload/xyz"'


def stored(size: int) -> MagicMock:
    return MagicMock(status_code=200, json=lambda: [{"name": "f", "id": "0" * 40, "size": size}])


class LostAnswer(unittest.TestCase):
    def setUp(self) -> None:
        self.client = SeafileClient(server_url="https://seafile.example.com", token="test-tok")
        self.session = self.client.session
        patch.object(self.client, "dir_exists", return_value=True).start()
        self.session.get = MagicMock(return_value=MagicMock(status_code=200, text=LINK))
        self.slept = patch("git_remote_seafile.client.time.sleep").start()
        self.addCleanup(patch.stopall)

    def _folder(self, *entries: dict) -> None:
        patch.object(self.client, "list_dir_checked", return_value=list(entries)).start()

    def _upload(self, payload=b"abc", **kw):
        self.client.upload_file("repo1", "/d", "f", payload, replace=False, **kw)

    def _reset(self) -> requests.ConnectionError:
        return requests.ConnectionError("Connection aborted.", ConnectionResetError(104, "reset"))

    def test_a_reset_after_the_server_applied_it_is_not_sent_again(self):
        self.session.post = MagicMock(side_effect=self._reset())
        self._folder({"name": "f", "size": 3, "type": "file"})
        self._upload()
        self.assertEqual(self.client.session.post.call_count, 1)

    def test_a_reset_with_nothing_in_the_folder_is_sent_again(self):
        self.session.post = MagicMock(side_effect=[self._reset(), stored(3)])
        self._folder()
        self._upload()
        self.assertEqual(self.client.session.post.call_count, 2)

    def test_a_numbered_copy_in_the_folder_is_not_sent_again_and_says_so(self):
        self.session.post = MagicMock(side_effect=self._reset())
        self._folder({"name": "f (1)", "size": 3, "type": "file"})
        with self.assertRaises(SeafileAPIError) as ctx:
            self._upload()
        self.assertIn("landed twice", str(ctx.exception))
        self.assertEqual(self.client.session.post.call_count, 1)

    def test_the_name_at_another_size_cannot_be_told_and_is_not_sent_again(self):
        self.session.post = MagicMock(side_effect=self._reset())
        self._folder({"name": "f", "size": 99, "type": "file"})
        with self.assertRaises(SeafileAPIError) as ctx:
            self._upload()
        self.assertIn("cannot be told", str(ctx.exception))
        self.assertEqual(self.client.session.post.call_count, 1)

    def test_a_listing_that_fails_stops_the_upload(self):
        self.session.post = MagicMock(side_effect=self._reset())
        patch.object(self.client, "list_dir_checked", side_effect=SeafileConnectionError("gone")).start()
        with self.assertRaises(SeafileAPIError):
            self._upload()
        self.assertEqual(self.client.session.post.call_count, 1)

    def test_a_502_after_the_server_applied_it_is_not_sent_again(self):
        self.session.post = MagicMock(return_value=MagicMock(status_code=502, text="Bad Gateway"))
        self._folder({"name": "f", "size": 3, "type": "file"})
        self._upload()
        self.assertEqual(self.client.session.post.call_count, 1)

    def test_a_502_with_nothing_in_the_folder_is_sent_again(self):
        self.session.post = MagicMock(side_effect=[MagicMock(status_code=502, text="Bad Gateway"), stored(3)])
        self._folder()
        self._upload()
        self.assertEqual(self.client.session.post.call_count, 2)

    def test_a_refused_connection_never_reached_the_server_and_is_sent_again_without_a_look(self):
        refused = requests.ConnectionError(urllib3.exceptions.MaxRetryError(None, "/x", reason=urllib3.exceptions.NewConnectionError(None, "refused")))
        self.session.post = MagicMock(side_effect=[refused, stored(3)])
        patch.object(self.client, "list_dir_checked", side_effect=AssertionError("must not look")).start()
        self._upload()
        self.assertEqual(self.client.session.post.call_count, 2)

    def test_a_connect_timeout_never_reached_the_server_either(self):
        self.session.post = MagicMock(side_effect=[requests.exceptions.ConnectTimeout("slow"), stored(3)])
        patch.object(self.client, "list_dir_checked", side_effect=AssertionError("must not look")).start()
        self._upload()
        self.assertEqual(self.client.session.post.call_count, 2)

    def test_a_rewindable_file_is_accepted_when_it_landed(self):
        self.session.post = MagicMock(side_effect=self._reset())
        self._folder({"name": "f", "size": 3, "type": "file"})
        self._upload(io.BytesIO(b"abc"))
        self.assertEqual(self.client.session.post.call_count, 1)

    def test_a_replacing_upload_is_still_sent_again(self):
        """Sending it again replaces: nothing to be numbered."""
        self.session.post = MagicMock(side_effect=[self._reset(), stored(3)])
        patch.object(self.client, "list_dir_checked", side_effect=AssertionError("must not look")).start()
        self.client.upload_file("repo1", "/d", "f", b"abc", replace=True)
        self.assertEqual(self.client.session.post.call_count, 2)


if __name__ == "__main__":
    unittest.main()
