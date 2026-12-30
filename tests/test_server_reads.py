"""One "not found" from the server is "cannot tell", not "it is not there" (class D): every read that asks the server once has a reason here, and the reader for large files is held to it (W632)."""

from __future__ import annotations

import ast
import hashlib
import os
import pathlib
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from e2e_harness import SeafileStub  # noqa: E402

from git_remote_seafile import gc2, listing, repolog  # noqa: E402
from git_remote_seafile.client import ListedButUnreadableError, SeafileAPIError, SeafileClient, WrongSizeError  # noqa: E402

PACKAGE = pathlib.Path(__file__).resolve().parent.parent / "git_remote_seafile"

#: these answer ``None`` or ``False`` for one "not found".  The safe ones are in ``listing``: ``entries_of`` (``client.list_dir``), ``folder_entries``, ``folder_is_there``, ``file_of``, ``judged``, ``hash_of``
ONE_ANSWER = {"get_file_bytes", "get_file_text", "download_file_to", "list_dir_checked", "list_dir_listing", "dir_exists"}

#: function -> what it makes of a "not found".  "It is not there" is no reason: a read that means that goes through ``listing``.
READS = {
    "blob/batch_put.py:upload": "nothing landed: the files are sent one at a time",
    "blob/overlay_gc.py:_body": "a run whose body is not known: every folder is listed",
    "blob/overlay_hk.py:_left_nothing": "not known to have left nothing: its files stay",
    "blob/overlay_hk.py:_prune": "not known to have left nothing: its files stay",
    "blob/overlay_put.py:_listing": "PROTOCOL.md: the proof asks the folder above, and refuses",
    "blob/overlay_put.py:read_back": "the write is refused as lost",
    "blob/pins.py:write": "refused: the pin could not be read back",
    "blob/pins.py:_read_pin_files": "refused: nothing is decided from the pin",
    "blob/store.py:_listing": "require_gone asks the folder above",
    "blob/store.py:_list_or_none": "require_gone asks the folder above",
    "blob/store.py:_prove_by_reading": "refused: it could not be proved",
    "blob/store.py:_fetch_into": "stat asks the folder, then it is tried again",
    "doctor2.py:listed": "an error",
    "freshcopy.py:copy_to_fresh_names": "nothing proved to have arrived: the caller stops",
    "freshcopy.py:remove_stage": "the folder stays",
    "gc2.py:_sweep_lost_entries": "nothing is swept; the next gc looks again",
    "gc2.py:_sweep_temporaries": "nothing is swept; the next gc looks again",
    "gc2.py:merge_small": "not merged",
    "gc2.py:full": "nothing is moved",
    "helper.py:_list_old_layout": "the folder above is asked",
    "lfs.py:handle_download": "the folder is asked",
    "lists2.py:write_list": "written again under another name",
    "packs.py:fetch_pack_artifact": "\"missing\": both callers ask the folder or refuse",
    "refs.py:_listing": "asked after a listing that asked the folder above; an error or a warning",
    "refs.py:_fetch_ref": "a listed ref that could not be read",
    "repair2.py:_store_packs": "the move is sent, and the listing after it decides",
    "repolog.py:_download": "an error",
    "repolog.py:_stands_alone": "no: nothing is set aside",
    "repolog.py:entries_set_aside": "could not be judged: leave it",
    "servertest.py:_write_once_probe": "the probe is made twice",
    "servertest.py:_store_probe": "the probe is made twice",
    "snapshot/payload_guards.py:_write_json_marker": "not proved to have landed, and said",
    "snapshot/payload_restore.py:read": "the caller asks the folder",
    "upgrade2.py:_tree": "an error",
}


#: functions with more than one such read; every other has one
MORE = {"packs.py:fetch_pack_artifact": 2, "servertest.py:_write_once_probe": 3}


def _raw_reads() -> "dict[str, int]":
    found: "dict[str, int]" = {}

    def walk(node: ast.AST, rel: str, inside: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.Attribute) and child.attr in ONE_ANSWER:
                found[f"{rel}:{inside}"] = found.get(f"{rel}:{inside}", 0) + 1
            walk(child, rel, child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else inside)

    for path in PACKAGE.rglob("*.py"):
        rel = path.relative_to(PACKAGE).as_posix()
        if not rel.startswith("client") and rel != "listing.py":
            walk(ast.parse(path.read_text(encoding="utf-8")), rel, "")
    return found


class EveryDirectReadHasAReason(unittest.TestCase):
    def test_no_new_one_and_none_that_is_gone(self):
        found = _raw_reads()
        self.assertEqual(sorted(set(found) - set(READS)), [], "one \"not found\" is not \"it is not there\": read it through listing.py, or say here what the caller makes of it")
        self.assertEqual(sorted(set(READS) - set(found)), [], "no longer there: take it out of READS")
        self.assertEqual({k: n for k, n in found.items() if n > 1}, MORE, "one more in a function that is listed: is its reason still true?")


class ServerCase(unittest.TestCase):
    def setUp(self) -> None:
        self.stub = SeafileStub().start()
        self.addCleanup(self.stub.stop)
        self.client = SeafileClient(server_url=self.stub.base_url, token="e2e-token")
        self.rid = self.client.get_repo_id("testlib")
        self.files = self.stub.files.setdefault(self.rid, {})

    def not_found(self, name: str, path: str, times: int):
        """The first *times* calls of the client's *name* for *path* answer as for a 404."""
        real, left = getattr(SeafileClient, name), [times]

        def answer(client, repo_id, asked, *a, **k):
            if asked.strip("/") == path.strip("/") and left[0] > 0:
                left[0] -= 1
                return False if name == "download_file_to" else None
            return real(client, repo_id, asked, *a, **k)

        return patch.object(SeafileClient, name, answer)


class ALargeFile(ServerCase):
    def setUp(self) -> None:
        super().setUp()
        self.body = b"g" * 3000
        self.sha = hashlib.sha256(self.body).hexdigest()
        self.files["/d/f"] = self.body

    def test_it_is_hashed_and_one_not_found_is_asked_again(self):
        self.assertEqual(listing.hash_of(self.client, self.rid, "/d/f"), self.sha)
        with self.not_found("download_file_to", "/d/f", 1):
            self.assertEqual(listing.hash_of(self.client, self.rid, "/d/f"), self.sha)

    def test_a_listed_file_that_does_not_arrive_is_an_error(self):
        with self.not_found("download_file_to", "/d/f", 99), self.assertRaises(ListedButUnreadableError):
            listing.hash_of(self.client, self.rid, "/d/f")

    def test_a_body_of_another_size_than_the_folder_lists_is_not_the_file(self):
        def short(client, repo_id, path, dest, *a, hasher, **k):
            hasher.update(b"a sign-in page")
            return True

        with patch.object(SeafileClient, "download_file_to", short), self.assertRaises(ListedButUnreadableError):
            listing.hash_of(self.client, self.rid, "/d/f")

    def test_a_cut_or_a_longer_body_is_asked_for_once_more(self):
        real = SeafileClient.download_file_to
        for times, right in ((1, True), (9, False)):
            left = [times]

            def wrong(client, *a, left=left, **k):
                if left[0]:
                    left[0] -= 1
                    raise WrongSizeError("Truncated download of /d/f: got 5 of 3000 bytes")
                return real(client, *a, **k)

            with patch.object(SeafileClient, "download_file_to", wrong):
                if right:
                    self.assertEqual(listing.hash_of(self.client, self.rid, "/d/f"), self.sha)
                else:
                    with self.assertRaisesRegex(ListedButUnreadableError, "could not be read whole .Truncated"):
                        listing.hash_of(self.client, self.rid, "/d/f")
        with self.assertRaises(WrongSizeError):
            self.client.download_file_to(self.rid, "/d/f", os.devnull, max_bytes=10)

    def garbled(self, *bodies: bytes):
        """The first downloads answer with these bytes, at the size the folder lists."""
        real, left = SeafileClient.download_file_to, list(bodies)

        def answer(client, repo_id, path, dest, *a, hasher=None, **k):
            if left:
                hasher.update(left.pop(0) * 3000)
                return True
            return real(client, repo_id, path, dest, *a, hasher=hasher, **k)
        return patch.object(SeafileClient, "download_file_to", answer)

    def test_it_is_called_damaged_only_when_two_downloads_agree(self):
        """W752: one garbled answer of the right size was enough, and a cleanup deleted the last whole copy."""
        for bodies, held in ((b"", True), (b"?", True), (b"??", False)):
            with self.subTest(bodies), self.garbled(*(bytes([b]) for b in bodies)):
                self.assertIs(listing.holds_the_object(self.client, self.rid, "/d/f", self.sha), held)
        with self.garbled(b"?", b"!"), self.assertRaisesRegex(ListedButUnreadableError, "two downloads"):
            listing.holds_the_object(self.client, self.rid, "/d/f", self.sha)
        self.assertIsNone(listing.holds_the_object(self.client, self.rid, "/d/other", self.sha))

    def test_nobody_judges_by_one_download(self):
        package = pathlib.Path(listing.__file__).parent
        self.assertEqual([str(p.relative_to(package)) for p in package.rglob("*.py") if "hash_of(" in p.read_text(encoding="utf-8")], ["listing.py"])

    def test_only_its_folder_says_that_it_is_gone(self):
        self.assertIsNone(listing.hash_of(self.client, self.rid, "/d/other"))
        self.assertIsNone(listing.hash_of(self.client, self.rid, "/nowhere/f"))

    def test_an_empty_file_is_a_file(self):
        self.files["/d/empty"] = b""
        self.assertEqual(listing.hash_of(self.client, self.rid, "/d/empty"), hashlib.sha256(b"").hexdigest())

    def test_gc_does_not_call_the_listed_copy_damaged_when_it_could_not_be_read(self):
        """Its advice for a damaged one is to put another file in its place."""
        listed, spare = f"/r/payload2/{self.sha[:2]}/{self.sha}", f"payload2/{self.sha[:2]}/{self.sha}-7-abcdabcd"
        self.files[listed], self.files[f"/r/{spare}"] = self.body, b"x" * 3000

        def why() -> "str | None":
            return gc2._LastCopies(self.client, self.rid, "/r", {self.sha: [self.sha]}, ()).why_kept(spare)

        self.assertIsNone(why())
        with self.not_found("download_file_to", listed, 1):
            self.assertIsNone(why())
        with self.not_found("download_file_to", listed, 99):
            self.assertIn("could not be looked at", why() or "")
        self.files[listed] = b"y" * 3000
        self.assertIn("is gone or damaged", why() or "")


class AFolder(ServerCase):
    def test_none_only_when_the_folder_above_does_not_list_it(self):
        self.files["/d/f"] = b"x"
        with self.not_found("list_dir_checked", "/d", 1):
            self.assertEqual([e["name"] for e in listing.folder_entries(self.client, self.rid, "/d") or []], ["f"])
        with self.not_found("list_dir_checked", "/d", 99), self.assertRaises(ListedButUnreadableError):
            listing.folder_entries(self.client, self.rid, "/d")
        self.assertIsNone(listing.folder_entries(self.client, self.rid, "/other"))


class TheLog(ServerCase):
    def test_nothing_was_written_is_not_said_on_one_not_found(self):
        """The answer to the upload was a refusal and the entry is there: the change was made."""
        head = repolog.append(self.client, self.rid, "/r", None, repolog.State())
        assert head is not None
        real = SeafileClient.upload_file

        def lands_and_says_no(client, *a, **k):
            real(client, *a, **k)
            raise SeafileAPIError("HTTP 403", http_status=403)

        path = repolog.entry_path("/r", head.seq + 1)
        with patch.object(SeafileClient, "upload_file", lands_and_says_no), self.not_found("get_file_bytes", path, 1):
            after = repolog.append(self.client, self.rid, "/r", head, head.state)
        assert after is not None
        self.assertEqual(after.seq, head.seq + 1)


if __name__ == "__main__":
    unittest.main()
