"""The finds of the seventh review round that were built before 0.12.0 (``reviews/0.12/IDEAS_LEDGER_ROUND7.md`` in the specs tree)."""

from __future__ import annotations

import hashlib
import json
import pathlib
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from e2e_harness import SeafileStub  # noqa: E402

from git_remote_seafile import backup, client as client_module, gc2, git_util, repolog, servertest  # noqa: E402
from git_remote_seafile.client import SeafileAPIError, SeafileClient, SeafileConnectionError  # noqa: E402

REPO = "/repo"
A, B = "a" * 40, "b" * 40


def with_ref(name: str, sha: str):
    def change(state):
        state = state or repolog.State()
        state.refs[name] = sha
        return state
    return change


class Stubbed(unittest.TestCase):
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
        self.files = self.stub.files.setdefault(self.rid, {})

    def commit(self, name: str, sha: str):
        return repolog.commit(self.client, self.rid, REPO, with_ref(name, sha), started_from=None)

    def head(self):
        return repolog.read_head(self.client, self.rid, REPO)

    def rewrite(self, seq: int, change) -> None:
        """Entry *seq* as another version might have written it: *change* edits its JSON, and the checksum is made to hold."""
        path = repolog.entry_path(REPO, seq)
        body = json.loads(self.files[path].split(b"\n")[0])
        change(body)
        line = json.dumps(body, sort_keys=True, separators=(",", ":")).encode("ascii")
        self.files[path] = line + b"\n" + hashlib.sha256(line).hexdigest().encode("ascii") + b"\n"


class WhatFreezesWithTheRelease(Stubbed):
    def test_an_entry_pruned_by_a_later_version_is_called_pruned_not_put_back(self):
        head = repolog.Head(seq=2000, digest="x", state=repolog.State(log_base=1000), top=2000)
        with self.assertRaises(repolog.LogRolledBack) as refused:          # still refused: it cannot be checked
            repolog.check_not_rolled_back(self.client, self.rid, REPO, head, (5, "y"), clone="C:/work/clone")
        self.assertIn("were pruned by a newer version, so this clone cannot check", str(refused.exception))
        self.assertNotIn("put back", str(refused.exception))

    def test_a_later_writers_new_shape_of_a_writers_field_is_still_read(self):
        self.commit("refs/heads/main", A)

        def later(body):
            body["write"] = 2
            body["retired"] = [{"shape": "new"}]
            body["floor"] = body["floor"]
        self.rewrite(0, later)
        head = self.head()
        self.assertEqual((head.state.refs["refs/heads/main"], head.state.retired, head.state.write), (A, (), 2))
        with self.assertRaises(repolog.NewerFormat):
            repolog.writer_head(self.client, self.rid, REPO)

    def test_a_later_writers_new_shape_of_a_readers_field_is_newer_not_damaged(self):
        self.commit("refs/heads/main", A)

        def later(body):
            body["write"] = 2
            body["packs"] = [{"shape": "new"}]
        self.rewrite(0, later)
        with self.assertRaisesRegex(repolog.NewerFormat, "holds a shape this version does not know"):
            self.head()

    def test_a_damaged_entry_at_the_base_does_not_send_the_reader_into_pruned_folders(self):
        self.commit("refs/heads/main", A)
        body = self.files[repolog.entry_path(REPO, 0)]
        del self.files[repolog.entry_path(REPO, 0)]
        self.files[repolog.entry_path(REPO, 1000)] = b"damaged"
        self.files[repolog.entry_path(REPO, 1001)] = body

        def pruned(entry):
            entry.update(seq=1001, log_base=1000, parent="0" * 64)
        self.rewrite(1001, pruned)
        self.assertEqual(self.head().seq, 1001)


class TheServerTest(Stubbed):
    def second_upload(self, error: Exception):
        real = self.client.upload_file
        calls = []

        def upload(*args, **kwargs):
            calls.append(1)
            if len(calls) == 2:
                raise error
            return real(*args, **kwargs)
        return patch.object(self.client, "upload_file", upload)

    def test_a_dropped_connection_on_the_second_write_is_not_taken_as_a_refusal(self):
        for error in (SeafileConnectionError("the connection dropped"), SeafileAPIError("Failed to upload x to /: HTTP 502 bad gateway"), SeafileAPIError("Failed to upload x to /: HTTP 429 slow down")):
            with self.subTest(str(error)), self.second_upload(error), self.assertRaises(SeafileAPIError):
                servertest.write_once_problem(self.client, self.rid, "/")

    def test_a_refusal_is_as_good_as_a_numbered_copy(self):
        said = SeafileAPIError("Failed to upload x to /: HTTP 403 permission denied")
        said.http_status = 403
        with self.second_upload(said):
            self.assertIsNone(servertest.write_once_problem(self.client, self.rid, "/"))


class SizeAndQuiet(unittest.TestCase):
    def test_many_tips_are_not_put_on_a_command_line(self):
        shas = [hashlib.sha1(str(n).encode()).hexdigest() for n in range(3000)]
        seen = {}

        def run(args, input_bytes=None, **kwargs):
            seen["args"], seen["input"] = args, input_bytes
            return b"", b"", 0
        with patch.object(git_util, "run_git", run):
            self.assertTrue(git_util.tips_are_locally_complete(shas))
        self.assertLess(len(" ".join(seen["args"])), 100)
        self.assertEqual(seen["input"].decode().split(), shas)

    def test_a_delete_that_fails_is_said(self):
        client = MagicMock()
        client.delete_file_checked.side_effect = SeafileAPIError("HTTP 502")
        report = gc2.Report()
        self.assertFalse(gc2._delete(client, "r", "/repo/objects/pack2/x.pack", report, before=lambda: None))
        self.assertIn("could not be deleted and stays for the next gc", " ".join(report.notes or []))


class BigMovesAndThrottles(unittest.TestCase):
    def client(self, *statuses):
        made = SeafileClient(server_url="http://stub.invalid", token="t")
        answers = [MagicMock(status_code=s, headers={"Retry-After": "0.01"}) for s in statuses]
        made.session = MagicMock()
        made.session.post.side_effect = answers
        return made

    def test_a_move_or_copy_of_many_names_goes_in_requests_of_a_hundred(self):
        for method in ("move_entries", "copy_entries"):
            client = self.client(200, 200, 200)
            getattr(client, method)("r", "/a", [str(n) for n in range(250)], "/b")
            self.assertEqual([len(c.kwargs["json"]["src_dirents"]) for c in client.session.post.call_args_list], [100, 100, 50])

    def test_a_429_on_a_copy_makes_every_thread_wait(self):
        client = self.client(429, 200)
        with patch.object(client_module, "_start_cooldown") as start, patch.object(client_module, "_wait_cooldown") as wait:
            client.copy_entries("r", "/a", ["x"], "/b")
        self.assertEqual(start.call_count, 1)
        self.assertGreaterEqual(wait.call_count, 1)


class Backups(Stubbed):
    def test_a_later_copy_is_found_when_the_first_was_deleted(self):
        self.files["/repo/HEAD"] = b"x"
        self.files["/repo.pre-0.12-2/UPGRADE-BACKUP.txt"] = b"x"
        self.files["/repo.pre-0.12-10/HEAD"] = b"x"
        self.assertEqual(backup.copies(self.client, self.rid, "/repo"), [("/repo.pre-0.12-2", True), ("/repo.pre-0.12-10", False)])


class TheHuntOnTheseFixes(Stubbed):
    def test_a_refused_delete_is_said(self):
        path = f"{REPO}/objects/pack2/x.pack"
        self.client.upload_file(self.rid, f"{REPO}/objects/pack2", "x.pack", b"x", replace=False)
        self.stub.faults["fail_write_n"] = self.stub.write_calls + 1
        report = gc2.Report()
        self.assertFalse(gc2._delete(self.client, self.rid, path, report, before=lambda: None))
        self.assertIn("could not be deleted", " ".join(report.notes or []))
        self.assertIn(path, self.files)
        self.client.delete_file_checked(self.rid, path)          # already gone counts, and nothing is said
        report = gc2.Report()
        self.assertTrue(gc2._delete(self.client, self.rid, path, report, before=lambda: None))
        self.assertIsNone(report.notes)

    def test_a_push_puts_no_ref_value_on_a_command_line(self):
        shas = [hashlib.sha1(str(n).encode()).hexdigest() for n in range(1500)]
        seen = {}

        def run(args, input_bytes=None, **kwargs):
            seen["args"], seen["input"] = args, input_bytes
            return b"", b"", 0
        with patch.object(git_util, "run_git", run), patch.object(git_util, "filter_existing_objects", lambda x: list(x or [])):
            git_util.get_objects_to_push(shas[:2], shas[2:])
        self.assertLess(len(" ".join(seen["args"])), 100)
        self.assertEqual(seen["input"].decode().split(), shas[:2] + ["^" + x for x in shas[2:]])

    def test_a_remembered_entry_that_is_still_there_is_checked_whatever_the_base_says(self):
        self.commit("refs/heads/main", A)
        first = self.head()
        self.commit("refs/heads/main", B)
        head = self.head()
        pruned = repolog.Head(seq=head.seq, digest=head.digest, state=repolog.State(log_base=1000), top=head.top)
        repolog.check_not_rolled_back(self.client, self.rid, REPO, pruned, (first.seq, first.digest))

    def test_only_a_refusal_status_is_a_refusal(self):
        real = self.client.upload_file

        def second(status):
            calls = []

            def upload(*args, **kwargs):
                calls.append(1)
                if len(calls) == 2:
                    error = SeafileAPIError(f"Failed to upload x to /HTTP 404 notes: it went wrong ({status})")
                    error.http_status = status
                    raise error
                return real(*args, **kwargs)
            return patch.object(self.client, "upload_file", upload)
        for status in (None, 400, 404, 443, 429, 502):
            with self.subTest(status), second(status), self.assertRaises(SeafileAPIError):
                servertest.write_once_problem(self.client, self.rid, "/")
        with second(409):
            self.assertIsNone(servertest.write_once_problem(self.client, self.rid, "/"))

    def test_a_copy_takes_the_number_after_the_highest_and_only_its_own_names_count(self):
        self.files["/repo/HEAD"] = b"x"
        for name in ("repo.pre-0.12-2", "repo.pre-0.12-²", "repo.pre-0.12-02"):
            self.files[f"/{name}/HEAD"] = b"x"
        self.assertEqual([path for path, _ in backup.copies(self.client, self.rid, "/repo")], ["/repo.pre-0.12-2"])
        self.assertEqual(backup.copy(self.client, self.rid, "/repo", say=lambda text: None), "/repo.pre-0.12-3")

    def test_every_batch_of_a_move_is_tried_though_one_fails(self):
        made = SeafileClient(server_url="http://stub.invalid", token="t")
        made.session = MagicMock()
        made.session.post.side_effect = [MagicMock(status_code=s, headers={}) for s in (500, 200)]
        with self.assertRaises(SeafileAPIError):
            made.move_entries("r", "/a", [str(n) for n in range(150)], "/b")
        self.assertEqual(made.session.post.call_count, 2)

    def test_a_long_path_folder_is_one_folder_in_either_spelling(self):
        from git_remote_seafile.blob.cli_read import _plain
        self.assertEqual(_plain("\\\\?\\C:\\a"), "C:\\a")
        self.assertEqual(_plain("\\\\?\\UNC\\host\\share"), "\\\\host\\share")
        self.assertEqual(_plain("/home/a"), "/home/a")

    def test_a_change_in_the_blob_store_runs_the_store_command_tests(self):
        sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "tools"))
        import gates
        chosen = gates.suite_for_changes(["git_remote_seafile/blob/cli_read.py"])
        self.assertTrue(chosen is None or "test_sfblob_placement" in chosen, chosen)          # ``None`` is the whole suite


class TheChecksThatReadSourcesAlwaysRun(unittest.TestCase):
    def test_the_short_gate_run_holds_every_structural_guard(self):
        sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "tools"))
        import gates
        for module in ("test_delete_inventory", "test_write_sites", "test_commit_callers", "test_quiet_failures", "test_cli_commands_say_how_they_write",
                       "test_newer_is_read_only", "test_guard_mutation_rows", "test_ratchets", "test_round3_format", "test_edge_cases", "test_proof_boundary"):
            self.assertIn(module, gates._ALWAYS)


if __name__ == "__main__":
    unittest.main()
