"""The errors of the client carry what the server answered, and what decides from them reads that and not the words.

The words quote the server's reply and the library's name: every test here gives an error whose *text* names another status than the one it carries, or none.
"""

from __future__ import annotations

import contextlib
import io
import pathlib
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import requests

from tests.cooldown import no_wait_left_over
from git_remote_seafile import client as client_module
from git_remote_seafile import cli, diagnose, doctor2, gc2, repolog, safety, servertest
from git_remote_seafile.blob import store as store_mod
from git_remote_seafile.client import AmbiguousLibraryError, LibraryNotFoundError, SeafileAPIError, SeafileClient, SeafileConnectionError
from git_remote_seafile.snapshot import climb, common, payload_restore, payload_upload
from tests.e2e_harness import SeafileStub

MIB = 1 << 20
MISLEADING = "upstream said HTTP 413, then HTTP 503 (Connection reset); 404 not found"


def answering(status: int) -> SeafileClient:
    """A client every request of which is answered *status*, with a body that names others."""
    made = SeafileClient(server_url="http://stub.invalid", token="t")
    resp = MagicMock(status_code=status, text=MISLEADING, content=MISLEADING.encode(), headers={})
    resp.iter_content.return_value = [MISLEADING.encode()]
    made.session = MagicMock()
    for method in ("get", "post", "put", "delete", "request"):
        getattr(made.session, method).return_value = resp
    return made


class AFolderIsNeverWrittenOver(unittest.TestCase):
    def test_only_not_there_allows_the_write(self):
        answering(404).refuse_folder("r", "/a")
        for status, said in ((200, "is a folder on the server"), (403, "cannot tell whether /a is a folder"), (500, "cannot tell whether /a is a folder")):
            with self.subTest(status=status), self.assertRaisesRegex(SeafileAPIError, said):
                answering(status).refuse_folder("r", "/a")


class EveryClientMethodGivesItsErrorTheStatus(unittest.TestCase):
    CALLS = {
        "get_repo_id": ("lib",), "list_dir": ("r", "/a"), "dir_exists": ("r", "/a"), "refuse_folder": ("r", "/a"), "mkdir_p": ("r", "/a"), "get_file_bytes": ("r", "/a/b"),
        "head_commit_id": ("r",), "rename_entry": ("r", "/a", "b"), "rename_dir": ("r", "/a", "b"), "copy_entries": ("r", "/a", ["x"], "/b"),
        "move_entries": ("r", "/a", ["x"], "/b"), "delete_entry": ("r", "/a"), "batch_delete_files": ("r", "/a", ["x"]), "create_library": ("lib",), "set_history_limit": ("r", 30),
    }

    def test_it_is_the_answers_status_and_not_one_of_the_body(self):
        for status in (403, 418):
            for name, args in self.CALLS.items():
                with self.subTest(method=name, status=status), self.assertRaises(SeafileAPIError) as caught:
                    getattr(answering(status), name)(*args)
                self.assertEqual(caught.exception.http_status, status, str(caught.exception))

    def test_upload_download_and_update(self):
        with self.assertRaises(SeafileAPIError) as caught:
            answering(418).upload_file("r", "/a", "b", b"x", replace=False)
        self.assertEqual(caught.exception.http_status, 418)
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(SeafileAPIError) as caught:
            answering(418).download_file_to("r", "/a/b", pathlib.Path(tmp) / "x")
        self.assertEqual(caught.exception.http_status, 418)
        with self.assertRaises(SeafileAPIError) as caught:
            answering(418).update_file("r", "/a/b", b"x", head="h", read_timeout=1.0)
        self.assertEqual(caught.exception.http_status, 418)


class _Stubbed(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.stub = SeafileStub().start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.stub.stop()

    def setUp(self) -> None:
        no_wait_left_over(self)
        self.stub.reset()
        self.client = SeafileClient(server_url=self.stub.base_url, token="t")
        self.rid = self.client.get_repo_id("testlib")
        self.client.mkdir_p(self.rid, "/d")
        patcher = patch.object(client_module.time, "sleep")
        patcher.start()
        self.addCleanup(patcher.stop)


class AnUploadThatEndsKeepsWhyItEnded(_Stubbed):
    def big(self) -> io.BytesIO:
        return io.BytesIO(b"x" * (client_module.CHUNKED_UPLOAD_MIN_BYTES + 1))

    def test_a_refusal_carries_its_status_whole_or_in_chunks(self):
        self.stub.faults["upload"] = 413
        for content in (b"small", self.big()):
            with self.assertRaises(SeafileAPIError) as caught:
                self.client.upload_file(self.rid, "/d", "x", content, replace=True)
            self.assertEqual(caught.exception.http_status, 413)
            self.assertEqual(diagnose.size_refusal(caught.exception, 1), "413")

    def test_a_lost_connection_is_still_one_after_the_last_attempt(self):
        """The error that ended the upload was the base class, so ``sfblob`` exited 1 and never asked whether the quota is full; only its words said "Connection"."""
        dropped = requests.ConnectionError("reset by peer")
        for content in (b"small", self.big()):
            with patch.object(requests.Session, "post", side_effect=dropped), self.assertRaises(SeafileConnectionError) as caught:
                self.client.upload_file(self.rid, "/d", "x", content, replace=True)
            self.assertIsNone(caught.exception.http_status)
            self.assertEqual(diagnose.size_refusal(caught.exception, 64 * MIB), "reset")
            self.assertTrue(store_mod.lost_connection(store_mod._failure("the upload failed", caught.exception)))


class WhatASizeRefusalIs(unittest.TestCase):
    def test_the_words_do_not_make_one(self):
        self.assertIsNone(diagnose.size_refusal(SeafileAPIError(MISLEADING, http_status=403), 64 * MIB))
        self.assertIsNone(diagnose.size_refusal(SeafileAPIError("Connection pool is full"), 64 * MIB))


class WhatAPushBackIs(unittest.TestCase):
    def test_the_status_is_and_the_words_are_not(self):
        self.assertIsNone(climb.throttle_status(SeafileAPIError(MISLEADING, http_status=403)))
        self.assertIsNone(climb.throttle_status(RuntimeError(MISLEADING)))
        self.assertEqual(climb.throttle_status(SeafileAPIError("busy", http_status=503)), 503)

    def test_an_error_that_wraps_one_hands_the_status_on(self):
        busy = SeafileAPIError("busy", http_status=429)
        self.assertEqual(climb.throttle_status(store_mod._failure("upload failed", busy)), 429)
        with self.assertRaises(common.SnapshotError) as caught:
            payload_upload._api(MagicMock(side_effect=busy), "listing")
        self.assertEqual(climb.throttle_status(caught.exception), 429)


class WhatIsDownloadedAgain(unittest.TestCase):
    def tries(self, *errors: Exception) -> int:
        """How many downloads were asked for when copy *n* of an object answers ``errors[n]`` every time."""
        asked = []

        def download_file_to(_rid: str, path: str, *_args: object, **_kwargs: object) -> bool:
            asked.append(path)
            raise errors[int(path[-1])]
        with tempfile.TemporaryDirectory() as tmp, patch.object(payload_restore.time, "sleep"):
            why = payload_restore._download_verified(SimpleNamespace(download_file_to=download_file_to), "r", [f"/o{n}" for n in range(len(errors))], pathlib.Path(tmp) / "x", {"sha256": "a" * 64, "size": 1}, pathlib.Path(tmp))
        self.assertIsInstance(why, payload_restore.NotFetched)
        return len(asked)

    def test_a_busy_server_is_asked_again_and_a_refusal_that_mentions_one_is_not(self):
        self.assertEqual(self.tries(SeafileAPIError("busy", http_status=503)), len(payload_restore._DOWNLOAD_WAITS))
        self.assertEqual(self.tries(SeafileAPIError(MISLEADING, http_status=403)), 1)

    def test_a_refused_copy_is_not_the_end_while_another_is_named(self):
        refused = SeafileAPIError(MISLEADING, http_status=403)
        self.assertEqual(self.tries(refused, refused), 2)
        busy = SeafileAPIError("busy", http_status=503)
        self.assertEqual(self.tries(busy, refused), 2 * len(payload_restore._DOWNLOAD_WAITS), "every copy is asked in every round (W575)")


class WhatTheLibraryCheckSays(unittest.TestCase):
    def listing(self, *repos: "dict[str, str]") -> SeafileClient:
        made = SeafileClient(server_url="http://stub.invalid", token="t")
        made.session = MagicMock()
        made.session.get.return_value = MagicMock(status_code=200, json=lambda: list(repos))
        return made

    def check(self, client: SeafileClient, name: str = "code") -> "tuple[list[str], str]":
        said = io.StringIO()
        with contextlib.redirect_stderr(said):
            return safety.check_preflight_safety(client, name, "/p", push_mode=False, synced_libs=[]), said.getvalue()

    def test_two_libraries_of_one_name_stop_it(self):
        """The branch looked for "multiple libraries", which the client never said ("Multiple Seafile libraries match"): the run went on with a warning."""
        client = self.listing({"id": "a", "name": "code", "type": "srepo"}, {"id": "b", "name": "code", "type": "srepo"})
        with self.assertRaises(AmbiguousLibraryError):
            client.get_repo_id("code")
        with self.assertRaises(safety.SafetyError) as caught:
            self.check(client)
        self.assertIn("Ambiguous library 'code'", str(caught.exception))

    def test_a_missing_library_stops_it(self):
        with self.assertRaises(safety.SafetyError) as caught:
            self.check(self.listing({"id": "a", "name": "other"}))
        self.assertIn("Seafile library not found", str(caught.exception))

    def test_a_busy_server_whose_words_hold_404_is_a_warning(self):
        warnings, said = self.check(answering(503), "lib-404")
        self.assertEqual(warnings, [])
        self.assertIn("could not confirm the target library", said)

    def test_the_error_knows_whether_it_says_how_to_create(self):
        for name, says in (("othr", False), ("zzzzzz", True)):
            with self.assertRaises(LibraryNotFoundError) as caught:
                self.listing({"id": "a", "name": "other"}).get_repo_id(name)
            self.assertEqual((caught.exception.says_how_to_create, "--create-library" in str(caught.exception)), (says, says))


class TheLogAndTheServerTest(_Stubbed):
    def test_a_refused_link_is_a_refusal_of_the_entry(self):
        """Nothing was sent, so nothing can have landed: it read "may or may not have been made"."""
        refused = SeafileAPIError("Failed to get upload link", http_status=403)
        with patch.object(self.client, "upload_file", side_effect=refused), self.assertRaises(SeafileAPIError) as caught:
            repolog.append(self.client, self.rid, "/d", None, repolog.State())
        self.assertIn("nothing was written", str(caught.exception))
        self.assertEqual(caught.exception.http_status, 403)

    def test_a_refused_link_says_nothing_about_write_once(self):
        """The probe's second write was never tried: its 403 is not the server refusing to replace a file."""
        real, asked = self.client._send_waiting_out_a_throttle, []

        def second_link_refused(send):
            asked.append(1)
            return real(send) if len(asked) == 1 else MagicMock(status_code=403, text="no")
        with patch.object(self.client, "_send_waiting_out_a_throttle", second_link_refused), self.assertRaises(SeafileAPIError) as caught:
            servertest.write_once_problem(self.client, self.rid, "/d")
        self.assertEqual((caught.exception.http_status, caught.exception.never_sent), (403, True))


class WhatACommandDecidesFromIsNotItsOwnWording(unittest.TestCase):
    def test_one_note_speaks_for_every_delete_that_failed(self):
        client, report = MagicMock(), gc2.Report()
        client.delete_file_checked.side_effect = SeafileAPIError("no", http_status=502)
        for name in "ab":
            self.assertFalse(gc2._delete(client, "r", f"/{name}", report, before=lambda: None))
        self.assertEqual(len(report.notes or []), 1)

    def verify(self, *found: doctor2.Finding) -> "tuple[bool, str]":
        said = io.StringIO()
        with patch.object(doctor2, "check", return_value=list(found)), contextlib.redirect_stdout(said), contextlib.redirect_stderr(said):
            return cli._verify_upgrade(MagicMock(), "seafile://l/p", cli.CommandReport()), said.getvalue()

    def test_broken_refs_get_the_advice_for_broken_refs(self):
        """``upgrade`` looked for "recorded as missing objects" after ``doctor`` had been reworded, so the advice to run a plain fetch was given in the one state it fails in."""
        _good, said = self.verify(doctor2.Finding("warn", "1 ref(s) are recorded as broken", doctor2.BROKEN_REFS))
        self.assertIn("a ref recorded as broken makes a plain", said)
        self.assertNotIn("a ref recorded as broken makes", self.verify(doctor2.Finding("ok", "fine"))[1])

    def test_what_an_older_version_wrote_is_a_warning_and_a_fault_is_a_failure(self):
        good, said = self.verify(doctor2.Finding("FAIL", "take it in", doctor2.STRAYS))
        self.assertTrue(good, said)
        self.assertIn("take it in", said)
        self.assertFalse(self.verify(doctor2.Finding("FAIL", "an older version wrote into this repository"))[0])


if __name__ == "__main__":
    unittest.main()
