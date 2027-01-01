"""test_lfs.py - Git LFS custom transfer agent: protocol, streaming, validation."""

from __future__ import annotations

import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import sys

from git_remote_seafile.client import UPLOAD_RESTARTS, SeafileAPIError, SeafileClient, UploadCorruptedError
from git_remote_seafile.lfs import PART_SUFFIX, LFSTransferAgent

sys.path.insert(0, str(Path(__file__).resolve().parent))
from e2e_harness import REPO_ID, SeafileStub  # noqa: E402


class TestLFSUploadAgainstTheStub(unittest.TestCase):
    """ROADMAP Z30: an object is uploaded under a name of its own and renamed onto its oid.

    Two machines uploading one object at once each wrote the final name and the server kept
    the loser as a conflict copy.  The stub's rename answers success and leaves a "(1)" copy
    on a taken name, as the server does, so these runs see what a race leaves.
    """

    DATA = b"LFS-OBJECT-BYTES" * 100
    OID = hashlib.sha256(DATA).hexdigest()

    @classmethod
    def setUpClass(cls):
        cls.stub = SeafileStub().start()
        cls.client = SeafileClient(server_url=cls.stub.base_url, token="t")

    @classmethod
    def tearDownClass(cls):
        cls.stub.stop()

    def setUp(self):
        self.stub.reset()
        self.agent = LFSTransferAgent(self.client, REPO_ID, "/git-test")
        self.addCleanup(self.agent.close)
        handle, self.local = tempfile.mkstemp()
        Path(self.local).write_bytes(self.DATA)
        import os
        os.close(handle)
        self.addCleanup(Path(self.local).unlink, missing_ok=True)
        self.folder, self.name = self.agent._object_subpath(self.OID)
        self.path = f"{self.folder}/{self.name}"
        self.uploaded: list[str] = []
        real_upload = self.client.upload_file

        def recording_upload(repo_id, parent_dir, filename, *args, **kwargs):
            self.uploaded.append(filename)
            return real_upload(repo_id, parent_dir, filename, *args, **kwargs)

        patcher = patch.object(self.client, "upload_file", recording_upload)
        patcher.start()
        self.addCleanup(patcher.stop)

    def stored(self) -> dict[str, bytes]:
        return {k: v for k, v in self.stub.files.get(REPO_ID, {}).items() if k.startswith(self.folder)}

    def upload(self) -> dict:
        out = io.StringIO()
        with patch("sys.stdout", out):
            self.agent.handle_upload({"event": "upload", "oid": self.OID, "path": self.local})
        return [json.loads(x) for x in out.getvalue().splitlines() if x][-1]

    def test_an_object_goes_up_under_a_part_name_and_is_left_alone(self):
        resp = self.upload()
        self.assertNotIn("error", resp)
        self.assertEqual(len(self.uploaded), 1)
        self.assertTrue(self.uploaded[0].startswith(self.name + PART_SUFFIX), self.uploaded)
        self.assertEqual(self.stored(), {self.path: self.DATA})

    def test_a_copy_the_server_stored_wrong_is_removed_and_sent_again_under_a_new_name(self):
        sent = self.client.upload_file
        for broken in (1, UPLOAD_RESTARTS + 1):
            with self.subTest(broken=broken):
                self.stub.files.get(REPO_ID, {}).clear()
                del self.uploaded[:]

                def stores_wrong(repo_id, parent_dir, filename, *args, broken=broken, **kwargs):
                    if len(self.uploaded) >= broken:
                        return sent(repo_id, parent_dir, filename, *args, **kwargs)
                    self.uploaded.append(filename)
                    self.stub.files.setdefault(REPO_ID, {})[f"{parent_dir}/{filename}"] = b"one byte too long"
                    raise UploadCorruptedError("one byte too long")

                with patch.object(self.client, "upload_file", stores_wrong):
                    resp = self.upload()
                self.assertEqual(len(set(self.uploaded)), min(broken + 1, UPLOAD_RESTARTS + 1))
                if broken == 1:
                    self.assertNotIn("error", resp)
                    self.assertEqual(self.stored(), {self.path: self.DATA})
                else:
                    self.assertIn("one byte too long", resp["error"]["message"])
                    self.assertEqual(self.stored(), {})

    def test_a_repair_that_cannot_look_again_or_cannot_copy_replaces_nothing(self):
        self.stub.files.setdefault(REPO_ID, {})[self.path] = b"damaged"
        with patch.object(self.agent, "_classify", side_effect=["damaged", "unknown"]):
            self.assertIn("could not be checked", self.upload()["error"]["message"])
        with patch.object(self.agent, "_copy_hashed", return_value="it does not hash"):
            self.assertIn("nothing was replaced", self.upload()["error"]["message"])
        self.assertEqual((self.uploaded, self.stored()), ([], {self.path: b"damaged"}))
        self.assertIn("could not be copied", self.agent._copy_hashed(str(Path(self.local).parent / "not-there"), self.agent._temp_dir / "c", self.OID))

    def test_a_full_disk_is_not_a_bad_local_file(self):
        """The object on the server is damaged, and the local one may be the only good copy: it was called bad when there was no room to check it."""
        self.stub.files.setdefault(REPO_ID, {})[self.path] = b"damaged"
        real = open

        def full(path, mode="r", *args, **kwargs):
            if "w" in mode and str(path).endswith(".repair"):
                raise OSError(28, "No space left on device")
            return real(path, mode, *args, **kwargs)
        with patch("builtins.open", full):
            said = self.upload()["error"]["message"]
        self.assertIn("No space left on device", said)
        self.assertNotIn("does not hash", said)
        self.assertEqual(self.stored(), {self.path: b"damaged"})
        Path(self.local).write_bytes(b"x" * len(self.DATA))
        self.assertIn("the local file does not hash to", self.upload()["error"]["message"])

    def test_a_download_that_breaks_is_an_error_git_lfs_reads(self):
        out = io.StringIO()
        with patch.object(self.client, "download_file_to", side_effect=SeafileAPIError("HTTP 503")), patch("sys.stdout", out):
            self.agent.handle_download({"event": "download", "oid": self.OID})
        [resp] = [json.loads(x) for x in out.getvalue().splitlines() if x]
        self.assertEqual((resp["event"], resp["error"]["code"]), ("complete", 500))
        self.assertIn("HTTP 503", resp["error"]["message"])

    def test_a_peer_that_stored_the_same_bytes_first_is_kept_and_its_numbered_copy_is_left_alone(self):
        real = self.client.upload_file

        def peer_wins(repo_id, parent_dir, filename, *args, **kwargs):
            real(repo_id, parent_dir, filename, *args, **kwargs)
            self.stub.files[REPO_ID][self.path] = self.DATA  # another machine's rename landed first

        with patch.object(self.client, "upload_file", peer_wins):
            resp = self.upload()
        self.assertNotIn("error", resp)
        stored = self.stored()
        self.assertEqual(stored[self.path], self.DATA)
        self.assertEqual([n for n in stored if n != self.path and not n.endswith(')')], [], stored)    # no part file, no conflict copy

    def test_a_damaged_object_under_the_oid_is_replaced(self):
        self.stub.files.setdefault(REPO_ID, {})[self.path] = b"cut short"
        resp = self.upload()
        self.assertNotIn("error", resp)
        self.assertEqual(self.stored(), {self.path: self.DATA})

    def test_a_short_local_object_never_replaces_a_good_remote_one(self):
        """fable-C3 (review 134c8af): git-lfs can hand over a short copy; the remote object at
        the oid was deleted and the short one renamed onto it, and the answer was ``complete``."""
        self.stub.files.setdefault(REPO_ID, {})[self.path] = self.DATA
        Path(self.local).write_bytes(self.DATA[:400])
        out = io.StringIO()
        with patch("sys.stdout", out):
            self.agent.handle_upload(
                {"event": "upload", "oid": self.OID, "path": self.local, "size": len(self.DATA)})
        resp = [json.loads(x) for x in out.getvalue().splitlines() if x][-1]
        self.assertIn("error", resp)
        self.assertEqual(self.stored(), {self.path: self.DATA})

    def test_a_damaged_object_is_repaired_with_the_own_copy_and_another_writers_copy_stays(self):
        theirs = self.path + " (1)"
        self.stub.files.setdefault(REPO_ID, {}).update({self.path: b"x" * 9, theirs: self.DATA})
        resp = self.upload()
        self.assertNotIn("error", resp)
        self.assertEqual(self.stored(), {self.path: self.DATA, theirs: self.DATA})

    def test_a_repair_overwrites_in_one_operation_and_renames_and_deletes_nothing(self):
        """Repair without delete: the damaged object is overwritten with bytes that hash to the oid."""
        self.stub.files.setdefault(REPO_ID, {})[self.path] = b"x" * 9
        with patch.object(self.client, "delete_entry") as deleted, patch.object(self.client, "rename_entry") as renamed:
            resp = self.upload()
        self.assertNotIn("error", resp)
        self.assertEqual(self.stored(), {self.path: self.DATA})
        deleted.assert_not_called()
        renamed.assert_not_called()

    def test_a_local_object_that_changes_after_the_hash_is_not_what_is_uploaded(self):
        """The repair sends a private copy that was hashed as it was made (review of 0.10.18, S2)."""
        self.stub.files.setdefault(REPO_ID, {})[self.path] = b"x" * 9
        real = LFSTransferAgent._copy_hashed

        def copy_then_change(agent, source, target, oid):
            ok = real(agent, source, target, oid)
            Path(source).write_bytes(b"Z" * len(self.DATA))          # the file changes right after the hash
            return ok

        with patch.object(LFSTransferAgent, "_copy_hashed", copy_then_change):
            resp = self.upload()
        self.assertNotIn("error", resp)
        self.assertEqual(self.stored(), {self.path: self.DATA})

    def test_a_damaged_object_of_a_gibibyte_or_more_is_not_repaired_in_place(self):
        self.stub.files.setdefault(REPO_ID, {})[self.path] = b"x" * 9
        with patch("git_remote_seafile.lfs.CHUNKED_UPLOAD_MIN_BYTES", 10):
            resp = self.upload()
        self.assertIn("is not repaired in place", resp["error"]["message"])
        self.assertEqual(self.stored(), {self.path: b"x" * 9})

    def test_a_folder_under_the_oid_is_reported_and_nothing_is_uploaded_or_deleted(self):
        client = MagicMock()
        client.list_dir.return_value = [{"name": self.name, "type": "dir"}]
        agent = LFSTransferAgent(client, REPO_ID, "/git-test")
        self.addCleanup(agent.close)
        out = io.StringIO()
        with patch("sys.stdout", out):
            agent.handle_upload({"event": "upload", "oid": self.OID, "path": self.local, "size": len(self.DATA)})
        resp = [json.loads(x) for x in out.getvalue().splitlines() if x][-1]
        self.assertIn("A folder holds the name", resp["error"]["message"])
        client.upload_file.assert_not_called()
        client.delete_entry.assert_not_called()
        client.rename_entry.assert_not_called()

    def test_a_repair_another_writer_finished_while_the_hash_ran_uploads_nothing(self):
        client = MagicMock()
        client.list_dir.side_effect = [
            [{"name": self.name, "size": 9}],
            [{"name": self.name, "size": len(self.DATA)}],
        ]
        agent = LFSTransferAgent(client, REPO_ID, "/git-test")
        self.addCleanup(agent.close)
        out = io.StringIO()
        with patch("sys.stdout", out):
            agent.handle_upload({"event": "upload", "oid": self.OID, "path": self.local, "size": len(self.DATA)})
        resp = [json.loads(x) for x in out.getvalue().splitlines() if x][-1]
        self.assertNotIn("error", resp)
        client.upload_file.assert_not_called()
        client.delete_entry.assert_not_called()

    def test_a_local_object_that_does_not_hash_to_the_oid_replaces_nothing(self):
        self.stub.files.setdefault(REPO_ID, {})[self.path] = self.DATA
        Path(self.local).write_bytes(self.DATA[:400])    # no size in the request: the hash decides
        resp = self.upload()
        self.assertIn("error", resp)
        self.assertEqual(self.stored(), {self.path: self.DATA})

    def test_bytes_of_the_right_size_that_are_not_the_oid_are_never_published_under_it(self):
        """Nothing was at the name, so the size check alone would have stored them (RESUME.md D1 step 2)."""
        Path(self.local).write_bytes(b"Z" * len(self.DATA))
        resp = self.upload()
        self.assertIn("error", resp)
        self.assertEqual(self.stored(), {}, "the temporary is dropped and the oid's name stays free")

    def test_a_numbered_copy_the_rename_leaves_is_never_deleted(self):
        """Two uploaders of one object: the loser's rename lands as a numbered copy.  It stays (class A: no delete by a judgment)."""
        client = MagicMock()
        client.list_dir.side_effect = [
            [],
            [{"name": self.name, "size": len(self.DATA)}, {"name": self.name + " (1)", "size": len(self.DATA)}],
        ]
        client.rename_entry.return_value = True
        # The upload reads what it is handed, as the real one does: the bytes are hashed on the way.
        client.upload_file.side_effect = lambda *a, **k: a[3].read() if hasattr(a[3], "read") else None
        agent = LFSTransferAgent(client, REPO_ID, "/git-test")
        self.addCleanup(agent.close)
        out = io.StringIO()
        with patch("sys.stdout", out):
            agent.handle_upload({"event": "upload", "oid": self.OID, "path": self.local, "size": len(self.DATA)})
        resp = [json.loads(x) for x in out.getvalue().splitlines() if x][-1]
        self.assertNotIn("error", resp)
        client.delete_entry.assert_not_called()

    def test_a_local_file_of_another_size_than_git_lfs_announced_is_refused_before_anything_is_sent(self):
        """fable-G0.2 / gemini-4-hydrogen-2-G0.1: the size check had no test of its own; with the
        remote empty only that check stops the short file (the hash check needs a remote object)."""
        Path(self.local).write_bytes(self.DATA[:400])
        out = io.StringIO()
        with patch("sys.stdout", out):
            self.agent.handle_upload(
                {"event": "upload", "oid": self.OID, "path": self.local, "size": len(self.DATA)})
        resp = [json.loads(x) for x in out.getvalue().splitlines() if x][-1]
        self.assertIn("expects", resp["error"]["message"])
        self.assertEqual(self.uploaded, [])
        self.assertEqual(self.stored(), {})

    def test_our_part_file_is_dropped_when_a_peer_settled_the_object_and_our_rename_did_not_happen(self):
        """The rename answers failure, but another uploader's object of the right size is in place:
        the upload is a success (the read-back proved the object) and its part file is litter."""
        real = self.client.upload_file

        def peer_wins(repo_id, parent_dir, filename, *args, **kwargs):
            real(repo_id, parent_dir, filename, *args, **kwargs)
            self.stub.files[REPO_ID][self.path] = self.DATA

        with patch.object(self.client, "upload_file", peer_wins), \
                patch.object(self.client, "rename_entry", side_effect=SeafileAPIError("the server refused to rename")):
            resp = self.upload()
        self.assertNotIn("error", resp)
        self.assertEqual(self.stored(), {self.path: self.DATA})        # no <oid>.part-xxxx left

    def test_an_empty_object_is_downloaded_and_hashed(self):
        empty_oid = hashlib.sha256(b"").hexdigest()
        folder, name = self.agent._object_subpath(empty_oid)
        self.stub.files.setdefault(REPO_ID, {})[f"{folder}/{name}"] = b""
        out = io.StringIO()
        with patch("sys.stdout", out):
            self.agent.handle_download({"event": "download", "oid": empty_oid, "size": 0})
        resp = [json.loads(x) for x in out.getvalue().splitlines() if x][-1]
        self.assertNotIn("error", resp, resp)
        self.assertEqual(Path(resp["path"]).read_bytes(), b"")

    def test_a_rename_the_server_does_not_perform_is_an_error_and_leaves_no_part_file(self):
        with patch.object(self.client, "rename_entry", side_effect=SeafileAPIError("the server refused to rename")),                 patch.object(self.client, "rename_entry_result", return_value=(500, None)):
            resp = self.upload()
        self.assertIn("the server refused to place", resp["error"]["message"])
        self.assertIn("the server refused to rename", resp["error"]["message"])
        self.assertEqual(self.stored(), {})

    def test_lfs_upload_surfaces_rename_error(self):
        from git_remote_seafile.client import SeafileAPIError
        with patch.object(self.client, "rename_entry", side_effect=SeafileAPIError("403 Forbidden")):
            resp = self.upload()
        self.assertIn("403 Forbidden", resp["error"]["message"])
        self.assertIn("refused to place", resp["error"]["message"])
        self.assertEqual(self.stored(), {})

class TestLFSTransferAgent(unittest.TestCase):
    def test_lfs_init(self):
        mock_client = MagicMock()
        agent = LFSTransferAgent(mock_client, "repo1", "/git-test")
        try:
            stdout_buf = io.StringIO()
            with patch("sys.stdout", stdout_buf):
                agent.handle_init({"event": "init", "operation": "upload"})
            self.assertEqual(stdout_buf.getvalue().strip(), "{}")
        finally:
            agent.close()

    def test_lfs_upload_success(self):
        mock_client = MagicMock()
        # Before the upload the object is absent; afterwards the listing shows it whole.
        mock_client.list_dir.side_effect = [          # the repository's folder (is it an sfblob store?), then the object's, twice
            [], [], [{"type": "file", "name": "1234567890abcdef", "size": len(b"SAMPLE-LFS-CONTENT")}],
        ]
        agent = LFSTransferAgent(mock_client, "repo1", "/git-test")
        try:
            with tempfile.NamedTemporaryFile(delete=False) as tf:
                tf.write(b"SAMPLE-LFS-CONTENT")
                temp_path = tf.name

            stdout_buf = io.StringIO()
            with patch("sys.stdout", stdout_buf):
                agent.handle_upload({"event": "upload", "oid": "1234567890abcdef", "path": temp_path})

            msgs = [json.loads(line) for line in stdout_buf.getvalue().strip().splitlines() if line]
            resp = msgs[-1]
            self.assertEqual(resp["event"], "complete")
            self.assertEqual(resp["oid"], "1234567890abcdef")
            progress_events = [m for m in msgs if m.get("event") == "progress"]
            self.assertEqual(len(progress_events), 1)
            self.assertEqual(progress_events[0]["oid"], "1234567890abcdef")
            self.assertEqual(progress_events[0]["bytesSoFar"], len(b"SAMPLE-LFS-CONTENT"))
            mock_client.upload_file.assert_called_once()
        finally:
            agent.close()
            Path(temp_path).unlink(missing_ok=True)

    def test_lfs_upload_progress_reports_incremental_deltas(self):
        mock_client = MagicMock()
        def fake_upload(repo_id, parent_dir, filename, path, replace=True, progress_callback=None):
            if progress_callback:
                progress_callback(100, 300)
                progress_callback(250, 300)
                progress_callback(300, 300)
            return True

        mock_client.upload_file.side_effect = fake_upload
        agent = LFSTransferAgent(mock_client, "repo1", "/git-test")
        try:
            with tempfile.NamedTemporaryFile(delete=False) as tf:
                tf.write(b"X" * 300)
                temp_path = tf.name

            stdout_buf = io.StringIO()
            with patch("sys.stdout", stdout_buf):
                agent.handle_upload({"event": "upload", "oid": "oid123", "path": temp_path})

            msgs = [json.loads(line) for line in stdout_buf.getvalue().strip().splitlines() if line]
            progress = [m for m in msgs if m.get("event") == "progress"]
            # Verify incremental deltas: 100-0=100, 250-100=150, 300-250=50
            self.assertEqual([(p["bytesSoFar"], p["bytesSinceLast"]) for p in progress], [
                (100, 100),
                (250, 150),
                (300, 50),
            ])
        finally:
            agent.close()
            Path(temp_path).unlink(missing_ok=True)

    def test_lfs_upload_skips_when_object_already_exists_with_same_size(self):
        mock_client = MagicMock()
        agent = LFSTransferAgent(mock_client, "repo1", "/git-test")
        try:
            with tempfile.NamedTemporaryFile(delete=False) as tf:
                tf.write(b"SAMPLE-LFS-CONTENT")
                temp_path = tf.name

            local_size = len(b"SAMPLE-LFS-CONTENT")
            oid = "1234567890abcdef1234567890abcdef1234567890abcdef1234567890abcdef"
            _, filename = agent._object_subpath(oid)
            mock_client.list_dir.return_value = [
                {"type": "file", "name": filename, "size": local_size}
            ]

            stdout_buf = io.StringIO()
            with patch("sys.stdout", stdout_buf):
                agent.handle_upload({"event": "upload", "oid": oid, "path": temp_path})

            msgs = [json.loads(line) for line in stdout_buf.getvalue().strip().splitlines() if line]
            resp = msgs[-1]
            self.assertEqual(resp["event"], "complete")
            self.assertEqual(resp["oid"], oid)
            mock_client.upload_file.assert_not_called()
        finally:
            agent.close()
            Path(temp_path).unlink(missing_ok=True)

    def test_lfs_upload_streams_from_disk(self):
        """An LFS object can be far larger than RAM, so it must not be read in."""
        mock_client = MagicMock()
        agent = LFSTransferAgent(mock_client, "repo1", "/git-test")
        try:
            with tempfile.NamedTemporaryFile(delete=False) as tf:
                tf.write(b"SAMPLE-LFS-CONTENT")
                temp_path = tf.name

            stdout_buf = io.StringIO()
            with patch("sys.stdout", stdout_buf):
                agent.handle_upload({"event": "upload", "oid": "abcdef01", "path": temp_path})

            msgs = [json.loads(line) for line in stdout_buf.getvalue().strip().splitlines() if line]
            resp = msgs[-1]
            self.assertEqual(resp["event"], "complete")

            args, _ = mock_client.upload_file.call_args
            self.assertNotIsInstance(
                args[3], (bytes, bytearray),
                "the LFS payload must be a path or file object, not the file's bytes",
            )
        finally:
            agent.close()
            Path(temp_path).unlink(missing_ok=True)

    def test_lfs_upload_file_not_found(self):
        mock_client = MagicMock()
        agent = LFSTransferAgent(mock_client, "repo1", "/git-test")
        try:
            stdout_buf = io.StringIO()
            with patch("sys.stdout", stdout_buf):
                agent.handle_upload({"event": "upload", "oid": "missingoid", "path": "/nonexistent/path"})

            resp = json.loads(stdout_buf.getvalue().strip())
            self.assertEqual(resp["event"], "complete")
            self.assertIn("error", resp)
            self.assertEqual(resp["error"]["code"], 400)
        finally:
            agent.close()

    def test_lfs_download_success(self):
        mock_client = MagicMock()

        def fake_download(repo_id, file_path, dest, progress_callback=None, max_bytes=None):
            Path(dest).write_bytes(b"BINARY-OBJECT-BYTES")
            return True

        mock_client.download_file_to = MagicMock(side_effect=fake_download)
        agent = LFSTransferAgent(mock_client, "repo1", "/git-test")
        try:
            stdout_buf = io.StringIO()
            with patch("sys.stdout", stdout_buf):
                agent.handle_download({"event": "download", "oid": "abcdef0123456789"})

            msgs = [json.loads(line) for line in stdout_buf.getvalue().strip().splitlines() if line]
            resp = msgs[-1]
            self.assertEqual(resp["event"], "complete")
            self.assertEqual(resp["oid"], "abcdef0123456789")
            self.assertTrue(Path(resp["path"]).is_file())
            self.assertEqual(Path(resp["path"]).read_bytes(), b"BINARY-OBJECT-BYTES")
            progress_events = [m for m in msgs if m.get("event") == "progress"]
            self.assertEqual(len(progress_events), 1)
            mock_client.get_file_bytes.assert_not_called()
        finally:
            agent.close()

    def test_lfs_upload_skips_duplicate_existing_file(self):
        mock_client = MagicMock()
        mock_client.list_dir.return_value = [
            {"name": "1234567890abcdef", "size": len(b"SAMPLE-LFS-CONTENT"), "type": "file"}
        ]
        agent = LFSTransferAgent(mock_client, "repo1", "/git-test")
        try:
            with tempfile.NamedTemporaryFile(delete=False) as tf:
                tf.write(b"SAMPLE-LFS-CONTENT")
                temp_path = tf.name

            stdout_buf = io.StringIO()
            with patch("sys.stdout", stdout_buf):
                agent.handle_upload({"event": "upload", "oid": "1234567890abcdef", "path": temp_path})

            msgs = [json.loads(line) for line in stdout_buf.getvalue().strip().splitlines() if line]
            resp = msgs[-1]
            self.assertEqual(resp["event"], "complete")
            self.assertEqual(resp["oid"], "1234567890abcdef")
            # Upload should be skipped
            mock_client.upload_file.assert_not_called()
        finally:
            agent.close()
            Path(temp_path).unlink(missing_ok=True)

    def test_lfs_rejects_invalid_oid_path_traversal(self):
        mock_client = MagicMock()
        agent = LFSTransferAgent(mock_client, "repo1", "/git-test")
        try:
            # Traversal in upload
            stdout_buf = io.StringIO()
            with patch("sys.stdout", stdout_buf):
                agent.handle_upload({"event": "upload", "oid": "../../etc/passwd", "path": "/some/path"})
            resp = json.loads(stdout_buf.getvalue().strip())
            self.assertEqual(resp["event"], "complete")
            self.assertEqual(resp["error"]["code"], 400)
            self.assertIn("Invalid OID", resp["error"]["message"])

            # Traversal in download
            stdout_buf_dl = io.StringIO()
            with patch("sys.stdout", stdout_buf_dl):
                agent.handle_download({"event": "download", "oid": "../../etc/shadow"})
            resp_dl = json.loads(stdout_buf_dl.getvalue().strip())
            self.assertEqual(resp_dl["event"], "complete")
            self.assertEqual(resp_dl["error"]["code"], 400)
            self.assertIn("Invalid OID", resp_dl["error"]["message"])
        finally:
            agent.close()

    def test_lfs_download_not_found_404(self):
        mock_client = MagicMock()
        mock_client.download_file_to.return_value = False
        agent = LFSTransferAgent(mock_client, "repo1", "/git-test")
        try:
            stdout_buf = io.StringIO()
            with patch("sys.stdout", stdout_buf):
                agent.handle_download({"event": "download", "oid": "missingoid"})

            resp = json.loads(stdout_buf.getvalue().strip())
            self.assertEqual(resp["event"], "complete")
            self.assertEqual(resp["error"]["code"], 404)
        finally:
            agent.close()

    def test_lfs_download_flags_a_size_mismatch(self):
        # git-lfs sends the expected size with the request; a truncated or
        # corrupted remote object used to be handed over silently and only
        # fail later on the final hash.
        mock_client = MagicMock()

        def fake_download(repo_id, file_path, dest, progress_callback=None, max_bytes=None):
            Path(dest).write_bytes(b"SHORT")
            return True

        mock_client.download_file_to = MagicMock(side_effect=fake_download)
        agent = LFSTransferAgent(mock_client, "repo1", "/git-test")
        try:
            stdout_buf = io.StringIO()
            with patch("sys.stdout", stdout_buf):
                agent.handle_download(
                    {"event": "download", "oid": "abcdef0123456789", "size": 1024}
                )

            resp = json.loads(stdout_buf.getvalue().strip())
            self.assertEqual(resp["event"], "complete")
            self.assertEqual(resp["error"]["code"], 502)
            self.assertIn("expected 1024", resp["error"]["message"])
            self.assertIn("downloaded 5 bytes", resp["error"]["message"])
        finally:
            agent.close()

    def test_lfs_download_of_a_same_size_wrong_content_object_is_an_error(self):
        # The size matches, the content does not: bit rot or a hand edit on the server.
        # It must not be handed to git-lfs to install under the object's name.
        good = b"GOOD-CONTENT"
        oid = hashlib.sha256(good).hexdigest()
        mock_client = MagicMock()
        written = []

        def fake_download(repo_id, file_path, dest, progress_callback=None, max_bytes=None):
            Path(dest).write_bytes(b"BAD!-CONTENT")           # same length as `good`
            written.append(Path(dest))
            return True

        mock_client.download_file_to = MagicMock(side_effect=fake_download)
        agent = LFSTransferAgent(mock_client, "repo1", "/git-test")
        try:
            stdout_buf = io.StringIO()
            with patch("sys.stdout", stdout_buf):
                agent.handle_download({"event": "download", "oid": oid, "size": len(good)})
            resp = json.loads(stdout_buf.getvalue().strip().splitlines()[-1])
            self.assertEqual(resp["error"]["code"], 502)
            self.assertIn("does not hash", resp["error"]["message"])
            self.assertNotIn("path", resp)
            self.assertFalse(written[0].exists())

            # And the right content is handed over.
            def fake_good(repo_id, file_path, dest, progress_callback=None, max_bytes=None):
                Path(dest).write_bytes(good)
                return True

            mock_client.download_file_to = MagicMock(side_effect=fake_good)
            stdout_ok = io.StringIO()
            with patch("sys.stdout", stdout_ok):
                agent.handle_download({"event": "download", "oid": oid, "size": len(good)})
            resp = json.loads(stdout_ok.getvalue().strip().splitlines()[-1])
            self.assertNotIn("error", resp)
            self.assertEqual(Path(resp["path"]).read_bytes(), good)
        finally:
            agent.close()

    def test_lfs_download_is_cut_off_at_the_size_git_lfs_announced(self):
        """A server that streams without end must not fill the disk before the
        size is compared: the announced size is the cap, and no size means no cap."""
        for msg_size, want in ((5, 5), (0, 0), (None, None), (True, None), (-1, None), ("5", None)):
            mock_client = MagicMock()
            mock_client.download_file_to = MagicMock(return_value=False)
            agent = LFSTransferAgent(mock_client, "repo1", "/git-test")
            try:
                msg = {"event": "download", "oid": "abcdef0123456789"}
                if msg_size is not None:
                    msg["size"] = msg_size
                with patch("sys.stdout", io.StringIO()):
                    agent.handle_download(msg)
                self.assertEqual(
                    mock_client.download_file_to.call_args.kwargs.get("max_bytes"), want, msg_size
                )
            finally:
                agent.close()

    def test_lfs_download_accepts_a_matching_size(self):
        mock_client = MagicMock()

        def fake_download(repo_id, file_path, dest, progress_callback=None, max_bytes=None):
            Path(dest).write_bytes(b"EXACT")
            return True

        mock_client.download_file_to = MagicMock(side_effect=fake_download)
        agent = LFSTransferAgent(mock_client, "repo1", "/git-test")
        try:
            stdout_buf = io.StringIO()
            with patch("sys.stdout", stdout_buf):
                agent.handle_download(
                    {"event": "download", "oid": "abcdef0123456789", "size": 5}
                )

            msgs = [json.loads(line) for line in stdout_buf.getvalue().strip().splitlines() if line]
            resp = msgs[-1]
            self.assertEqual(resp["event"], "complete")
            self.assertNotIn("error", resp)
        finally:
            agent.close()

    def test_lfs_upload_internal_server_error(self):
        mock_client = MagicMock()
        mock_client.upload_file.side_effect = RuntimeError("Network timeout")
        agent = LFSTransferAgent(mock_client, "repo1", "/git-test")
        temp_path = tempfile.mktemp()
        Path(temp_path).write_bytes(b"DATA")
        try:
            stdout_buf = io.StringIO()
            with patch("sys.stdout", stdout_buf):
                agent.handle_upload({"event": "upload", "oid": "oid123", "path": temp_path})

            resp = json.loads(stdout_buf.getvalue().strip())
            self.assertEqual(resp["event"], "complete")
            self.assertEqual(resp["error"]["code"], 500)
            self.assertIn("Network timeout", resp["error"]["message"])
        finally:
            agent.close()
            Path(temp_path).unlink(missing_ok=True)

    def test_lfs_agent_protocol_loop_resilience(self):
        mock_client = MagicMock()
        agent = LFSTransferAgent(mock_client, "repo1", "/git-test")
        try:
            input_stream = io.StringIO(
                "INVALID_CORRUPT_JSON_LINE\n"
                '{"event": "init"}\n'
                '{"event": "unknown_event_type"}\n'
                '{"event": "terminate"}\n'
            )
            stdout_buf = io.StringIO()
            with patch("sys.stdin", input_stream), patch("sys.stdout", stdout_buf):
                agent.run()

            output_lines = [json.loads(line) for line in stdout_buf.getvalue().strip().splitlines()]
            # Line 1: init response -> {}
            self.assertEqual(output_lines[0], {})
            # Line 2: unknown event -> 400 error.  The reply must carry the
            # "event" key -- git-lfs dispatches on it, and a bare {"error": ...}
            # matches no state of its wait loop.
            self.assertEqual(output_lines[1]["event"], "complete")
            self.assertEqual(output_lines[1]["error"]["code"], 400)
            self.assertIn("Unknown event: unknown_event_type", output_lines[1]["error"]["message"])
        finally:
            agent.close()

    def test_an_upload_the_server_acknowledges_but_does_not_hold_is_an_error(self):
        """Review 4f1cdd4 (glm-5.3 G6.1): a 2xx was the whole proof, so a proxy that
        answered success for a failed upload made git-lfs record the object as pushed.
        The listing must show the object at its size, or the upload is reported failed."""
        for listed in ([], [{"type": "file", "name": "oid123", "size": 3}]):
            with self.subTest(listed=listed):
                mock_client = MagicMock()
                mock_client.list_dir.side_effect = [[], [], listed]
                agent = LFSTransferAgent(mock_client, "repo1", "/git-test")
                temp_path = tempfile.mktemp()
                Path(temp_path).write_bytes(b"DATA")
                try:
                    stdout_buf = io.StringIO()
                    with patch("sys.stdout", stdout_buf):
                        agent.handle_upload({"event": "upload", "oid": "oid123", "path": temp_path})
                    resp = [json.loads(x) for x in stdout_buf.getvalue().splitlines() if x][-1]
                    self.assertEqual(resp["event"], "complete")
                    self.assertIn("error", resp)
                    self.assertIn("the server accepted the upload but does not list", resp["error"]["message"])
                finally:
                    agent.close()
                    Path(temp_path).unlink(missing_ok=True)

    def test_a_json_line_that_is_not_an_object_is_skipped_not_fatal(self):
        """Review 4f1cdd4 (deepseek-v4.1-flash G6.1): ``[1]`` is valid JSON with no event;
        ``msg.get`` raised and the agent died with a traceback."""
        agent = LFSTransferAgent(MagicMock(), "repo1", "/git-test")
        try:
            stdout_buf, stderr_buf = io.StringIO(), io.StringIO()
            lines = ['[1, 2]', '"x"', '3', '{not json', '{"event": "init"}', '{"event": "terminate"}']
            stdin = io.StringIO("".join(line + "\n" for line in lines))
            with patch("sys.stdin", stdin), patch("sys.stdout", stdout_buf), patch("sys.stderr", stderr_buf):
                agent.run()
            self.assertEqual([json.loads(x) for x in stdout_buf.getvalue().splitlines() if x], [{}])
            self.assertIn("a JSON line that is not an object", stderr_buf.getvalue())
            self.assertIn("Warning: git-remote-seafile lfs: ignoring malformed JSON line", stderr_buf.getvalue())          # round 12, P1-11
        finally:
            agent.close()
