"""The zip read (round 29, slice 1): every row of the failure table against the stub.  Run with ``unittest``."""

from __future__ import annotations

import pathlib
import sys
import unittest
import unittest.mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from e2e_harness import SeafileStub  # noqa: E402
from git_remote_seafile.blob import transfer  # noqa: E402
from git_remote_seafile.client import SeafileClient  # noqa: E402

FOLDER = "/store/layers/ab"


class TheZipRead(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.stub = SeafileStub().start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.stub.stop()

    def setUp(self) -> None:
        self.stub.reset()
        self.client = SeafileClient(server_url=self.stub.base_url, token="t")
        self.rid = self.client.get_repo_id("testlib")
        self.data = {f"r{i:03}.layer": f"body-{i}".encode() * (i + 1) for i in range(20)}
        for name, body in self.data.items():
            self.stub.files.setdefault(self.rid, {})[f"{FOLDER}/{name}"] = body
        self.wanted = [(n, len(b)) for n, b in self.data.items()]
        self.zip = transfer.Zip(self.client, sleep=lambda s: None)

    def fetch(self, wanted=None):
        return self.zip.fetch(self.rid, FOLDER, self.wanted if wanted is None else wanted)

    def test_twenty_files_come_back_in_one_task(self):
        got = self.fetch()
        self.assertEqual(got, self.data)
        self.assertEqual(self.zip.stats.tasks, 1)

    def test_a_single_name_is_left_to_the_caller(self):
        self.assertEqual(self.fetch(self.wanted[:1]), {})
        self.assertEqual(self.zip.stats.tasks, 0)

    def test_a_name_that_is_gone_splits_the_task_until_the_rest_arrive(self):
        wanted = self.wanted + [("gone.layer", 5)]
        got = self.fetch(wanted)
        self.assertNotIn("gone.layer", got)
        for name, body in got.items():
            self.assertEqual(body, self.data[name])
        self.assertGreaterEqual(len(got), 18)                              # at most the one valid name paired with the gone one is left to the single read
        self.assertLess(self.zip.stats.tasks, 3 * len(wanted))
        self.assertTrue(self.zip.usable)

    def test_the_session_does_not_retry_a_500_of_the_task(self):
        before = getattr(self.stub, "zip_tasks_asked", 0)
        self.zip.fetch(self.rid, FOLDER, self.wanted[:2] + [("gone.layer", 5)])
        asked = self.stub.zip_tasks_asked - before
        self.assertEqual(asked, self.zip.stats.tasks)                     # one request per task: no urllib3 retries

    def test_a_throttle_stops_zipping_and_never_splits(self):
        self.client.zip_task = lambda *a: ("throttled", "HTTP 429")          # type: ignore[method-assign] - the client's own wait is a minute: its answer is what counts
        self.assertEqual(self.fetch(), {})
        self.assertFalse(self.zip.usable)
        self.assertEqual(self.zip.stats.splits, 0)

    def test_a_pro_403_stops_zipping(self):
        self.stub.faults["zip_task"] = 403
        self.assertEqual(self.fetch(), {})
        self.assertIn("denied", self.zip.stats.refused)

    def test_a_414_halves_the_line_limit_and_the_files_still_arrive(self):
        self.stub.faults["zip_max_names"] = 5
        got = self.fetch()
        self.assertEqual(got, self.data)
        self.assertLess(self.zip.max_url, transfer.MAX_URL)

    def test_a_long_name_alone_is_left_out(self):
        zip_ = transfer.Zip(self.client, max_url=200, sleep=lambda s: None)
        long = "x" * 300 + ".layer"
        groups = zip_.plan([(long, 5)] + self.wanted)
        self.assertTrue(all(long not in [n for n, _ in g] for g in groups))

    def test_names_are_planned_by_count_url_bytes_and_expected_size(self):
        self.assertEqual([len(g) for g in transfer.Zip(self.client, max_names=8).plan(self.wanted)], [8, 8, 4])
        total = sum(s for _, s in self.wanted)
        sizes = [len(g) for g in transfer.Zip(self.client, max_zip=total // 2).plan(self.wanted)]
        self.assertGreater(len(sizes), 1)
        self.assertGreaterEqual(sum(sizes), 18)                            # a group of one is left to the single read

    def test_a_task_that_fails_for_size_lowers_the_ceiling_and_splits(self):
        self.stub.faults["zip_max_bytes"] = 300
        got = self.fetch()
        self.assertLess(self.zip.max_zip, transfer.MAX_ZIP)
        for name, body in got.items():
            self.assertEqual(body, self.data[name])

    def test_a_member_that_is_not_the_wanted_name_is_never_read(self):
        self.stub.faults["zip_extra"] = "../../escape.layer"
        self.assertEqual(self.fetch(), self.data)

    def test_a_member_left_out_of_the_archive_is_left_to_the_caller(self):
        self.stub.faults["zip_drop"] = "r003.layer"
        got = self.fetch()
        self.assertNotIn("r003.layer", got)
        self.assertEqual(len(got), 19)

    def test_the_last_files_mark_of_a_link_names_the_file_server(self):
        self.client._adjust_url("https://h.example.org/files/seafhttp/files/abc/name")
        self.assertEqual(self.client._file_root, "https://h.example.org/files/seafhttp")

    def test_a_size_the_listing_did_not_give_is_left_to_the_caller(self):
        wanted = [(n, s + (1 if n == "r005.layer" else 0)) for n, s in self.wanted]
        got = self.fetch(wanted)
        self.assertNotIn("r005.layer", got)

    def test_a_download_that_is_gone_splits_and_a_dead_download_stops(self):
        self.stub.faults["zip_gone"] = 1
        self.assertEqual(self.fetch(), {})                                  # every token is unknown: split down to nothing, no file wrong
        self.stub.faults.pop("zip_gone")
        self.stub.faults["zip_download"] = 500
        zip_ = transfer.Zip(self.client, sleep=lambda s: None)
        self.assertEqual(zip_.fetch(self.rid, FOLDER, self.wanted), {})
        self.assertFalse(zip_.usable)

    def test_a_poll_that_stalls_waits_and_goes_on(self):
        self.stub.faults["zip_poll_stall"] = 3
        self.assertEqual(self.fetch(), self.data)

    def test_a_server_without_progress_and_a_size_cap_splits_instead_of_stopping(self):
        self.stub.faults["zip_no_progress"] = 1
        self.stub.faults["zip_max_bytes"] = 600
        with unittest.mock.patch.object(transfer, "MIN_ZIP", 100):
            got = self.fetch()
        self.assertGreater(self.zip.stats.splits, 0)
        self.assertGreater(len(got), 0)
        for name, body in got.items():
            self.assertEqual(body, self.data[name])

    def test_tasks_that_fail_when_already_small_stop_zipping(self):
        self.client.zip_progress = lambda token: {"failed": True}          # type: ignore[method-assign]
        self.assertEqual(self.fetch(), {})
        self.assertFalse(self.zip.usable)
        self.assertLessEqual(self.zip.stats.tasks, transfer.DEAD_END)

    def test_a_progress_of_nothing_goes_to_the_download(self):
        polls = []
        self.client.zip_progress = lambda token: polls.append(1) or {"zipped": 0, "total": 0}          # type: ignore[method-assign]
        self.assertEqual(self.fetch(), self.data)
        self.assertEqual(len(polls), 1)

    def test_a_file_that_is_gone_does_not_stop_the_file_server_being_learnt_later(self):
        client = SeafileClient(server_url=self.stub.base_url, token="t")
        rid = client.get_repo_id("testlib")
        client.zip_download("none", __import__("io").BytesIO(), 10, (rid, f"{FOLDER}/gone.layer"))
        self.assertFalse(client._file_root_asked)
        client.zip_download("none", __import__("io").BytesIO(), 10, (rid, f"{FOLDER}/r001.layer"))
        self.assertTrue(client._file_root_asked)                     # the next sample was asked about

    def test_the_zip_is_fetched_from_the_file_server_the_links_name(self):
        """A split-host or sub-path server: the download link names the file server, and the zip link is built on it (BACKLOG 11i)."""
        asked = []

        def fake(method, url, **kw):
            asked.append(url)
            raise RuntimeError("stop")

        self.client._adjust_url("https://files.example.org:8443/sub/seafhttp/files/abc/name")
        self.client._xfer = fake                                     # type: ignore[method-assign]
        with self.assertRaises(RuntimeError):
            self.client.zip_download("tok", None, 100)
        self.assertEqual(asked, ["https://files.example.org:8443/sub/seafhttp/zip/tok"])

    def test_a_server_with_no_progress_to_give_still_gives_the_archive(self):
        """A server may answer "progress not found" for every task: the download is asked for, and the files arrive."""
        self.stub.faults["zip_no_progress"] = 1
        self.assertEqual(self.fetch(), self.data)
        self.assertEqual(self.zip.stats.tasks, 1)

    def test_the_same_name_asked_twice_is_one_member(self):
        self.assertEqual(self.fetch(self.wanted + self.wanted[:3]), self.data)


if __name__ == "__main__":
    unittest.main()
