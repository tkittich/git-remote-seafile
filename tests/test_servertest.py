"""The server test before a repository relies on it (servertest.py; DESIGN_0.12_REDESIGN.md 3.5, idea 6)."""

from __future__ import annotations

import pathlib
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from e2e_harness import SeafileStub  # noqa: E402

from git_remote_seafile import servertest, upgrade2  # noqa: E402
from git_remote_seafile.client import SeafileClient  # noqa: E402


class AgainstTheStub(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.stub = SeafileStub().start()

    @classmethod
    def tearDownClass(cls):
        cls.stub.stop()

    def setUp(self):
        self.stub.reset()
        self.client = SeafileClient(server_url=self.stub.base_url, token="e2e-token")
        self.rid = self.client.get_repo_id("testlib")

    def test_a_server_that_keeps_the_first_file_passes_and_leaves_no_probe_behind(self):
        self.client.mkdir_p(self.rid, "/repo")
        self.assertIsNone(servertest.write_once_problem(self.client, self.rid, "/repo"))
        self.assertEqual([k for k in self.stub.files.get(self.rid, {}) if ".git-seafile-probe-" in k], [])

    def test_an_unreachable_server_is_an_error_and_not_a_verdict(self):
        with patch.object(self.client, "upload_file", side_effect=OSError("down")):
            with self.assertRaises(OSError):
                servertest.write_once_problem(self.client, self.rid, "/repo")


class TheLibraryIsPutBackWhileTheServerIsTested(unittest.TestCase):
    """A good server: the probe's file goes with the library that is put back, and that is no verdict (restore review, 2026-12-27)."""

    setUpClass = classmethod(AgainstTheStub.setUpClass.__func__)          # type: ignore[attr-defined]
    tearDownClass = classmethod(AgainstTheStub.tearDownClass.__func__)          # type: ignore[attr-defined]
    setUp = AgainstTheStub.setUp

    def put_back_before(self, method: str, nth: int):
        """The probe file is gone just before the *nth* call of *method*."""
        real, calls = getattr(self.client, method), []

        def one(*args, **kwargs):
            calls.append(1)
            if len(calls) == nth:
                for path in [p for p in self.stub.files[self.rid] if ".git-seafile-probe-" in p]:
                    del self.stub.files[self.rid][path]
            return real(*args, **kwargs)
        return patch.object(self.client, method, one)

    def test_a_good_server_is_not_called_unfit(self):
        self.client.mkdir_p(self.rid, "/repo")
        for what, method, nth in (("not stored", "get_file_bytes", 2), ("overwritten", "upload_file", 2), ("gone at the last read", "get_file_bytes", 3)):
            with self.subTest(what), self.put_back_before(method, nth):
                self.assertIsNone(servertest.write_once_problem(self.client, self.rid, "/repo"))
            self.assertEqual([k for k in self.stub.files.get(self.rid, {}) if ".git-seafile-probe-" in k], [])
            with self.subTest(f"{what}: one probe alone does say it"), self.put_back_before(method, nth):
                self.assertIsNotNone(servertest._write_once_probe(self.client, self.rid, "/repo"))


class AServerThatOverwrites(unittest.TestCase):
    class _Overwriting:
        def __init__(self):
            self.files: dict[str, bytes] = {}

        def upload_file(self, rid, folder, name, data, replace=True, **kw):
            self.files[f"{folder}/{name}"] = data          # ignores replace=False
            return True

        def get_file_bytes(self, rid, path, **kw):
            return self.files.get(path)

        def list_dir(self, rid, folder, **kw):
            return [{"name": p.rsplit("/", 1)[1], "type": "file"} for p in self.files if p.rsplit("/", 1)[0] == folder]

        def remove_leftover(self, rid, path, **kw):
            self.files.pop(path, None)
            return True

    def test_is_refused_with_the_reason_and_cleaned_up(self):
        server = self._Overwriting()
        problem = servertest.write_once_problem(server, "rid", "/repo")
        self.assertIn("overwrote a file that already existed although it was told not to", problem)
        self.assertEqual(server.files, {})

    def test_a_server_that_damages_the_first_file_instead_of_numbering_is_refused_too(self):
        """Surviving mutation M6: the check is "still the first bytes", not "not the second bytes"."""
        server = self._Overwriting()
        real = server.upload_file
        sent: "list[int]" = []

        def damages(rid, folder, name, data, replace=True, **kw):
            sent.append(1)
            return real(rid, folder, name, b"damaged" if len(sent) % 2 == 0 else data, replace=replace, **kw)

        server.upload_file = damages
        self.assertIn("overwrote a file that already existed", servertest.write_once_problem(server, "rid", "/repo"))

    def test_a_proxy_that_remembers_the_not_found_answer_is_refused(self):
        """Opus round 1: the file is asked for before it is made, so a cache that keeps that answer shows itself."""
        server = self._Overwriting()
        remembered: "dict[str, object]" = {}
        real = server.get_file_bytes

        def cached(rid, path, **kw):
            if path not in remembered:
                remembered[path] = real(rid, path)
            return remembered[path]

        server.get_file_bytes = cached
        self.assertIn("did not store a probe file as written", servertest.write_once_problem(server, "rid", "/repo"))

    def test_the_verdict_needs_two_probes_with_names_of_their_own(self):
        server = self._Overwriting()
        names: "list[str]" = []
        real = server.upload_file

        def noted(rid, folder, name, data, replace=True, **kw):
            names.append(name)
            return real(rid, folder, name, data, replace=replace, **kw)

        server.upload_file = noted
        self.assertIn("overwrote a file that already existed", servertest.write_once_problem(server, "rid", "/repo"))
        self.assertEqual((len(names), len(set(names))), (4, 2))
        self.assertEqual(server.files, {})

    def test_a_server_that_overwrites_most_of_the_time_is_refused(self):
        """Bad, good, good, bad: two good probes after a bad one do not clear it."""
        with patch.object(servertest, "_write_once_probe", side_effect=["bad", None, None, "bad"]) as probe:
            self.assertEqual(servertest.write_once_problem(None, "rid", "/repo"), "bad")          # type: ignore[arg-type]
        self.assertEqual(probe.call_count, 4)

    def test_what_doctor_writes_must_read_back(self):
        server = self._Overwriting()
        server.delete_entry = lambda rid, path: server.files.pop(path, None)          # type: ignore[attr-defined]
        self.assertIsNone(servertest.store_problem(server, "rid", "/repo"))
        with patch.object(server, "get_file_bytes", side_effect=[None, *[b"git-seafile doctor"] * 3]):
            self.assertIsNone(servertest.store_problem(server, "rid", "/repo"))          # one probe that is gone: a library put back meanwhile
        with patch.object(server, "get_file_bytes", return_value=b"something else"):
            self.assertIn("did not round-trip cleanly in /repo", servertest.store_problem(server, "rid", "/repo"))
        self.assertEqual(server.files, {})

    def test_store_problem_cleans_up_probe_when_read_fails(self):
        server = self._Overwriting()
        server.delete_entry = lambda rid, path: server.files.pop(path, None)          # type: ignore[attr-defined]
        with patch.object(server, "get_file_bytes", side_effect=OSError("read failed")), self.assertRaises(OSError):
            servertest.store_problem(server, "rid", "/repo")
        self.assertEqual(server.files, {})

    def test_a_link_that_drops_in_the_second_probe_is_an_error_and_not_a_verdict(self):
        with patch.object(servertest, "_write_once_probe", side_effect=["bad", OSError("down")]), self.assertRaises(OSError):
            servertest.write_once_problem(None, "rid", "/repo")          # type: ignore[arg-type]

    def test_upgrade_does_not_start_on_it(self):
        with patch.object(servertest, "write_once_problem", return_value="the server overwrote a file"), patch.object(SeafileClient, "hidden_history_risk", return_value=None):
            with self.assertRaises(upgrade2.UpgradeError) as ctx:
                # describe() decides the repository needs upgrading; only the order matters: the test is before anything is written
                with patch.object(upgrade2, "describe", return_value=("old", ["old format"])):
                    upgrade2.upgrade(SeafileClient(server_url="http://127.0.0.1:1", token="t"), "rid", "/repo", say=lambda text: None)
        self.assertIn("not started: the server overwrote a file", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
