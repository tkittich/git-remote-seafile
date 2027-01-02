"""The server client's one contract for a write: it is done when it returns, and it raises when it is not.

Driven through the real ``SeafileClient`` against the stub.  A hand-made fake that answered what its author expected let a refused delete
pass for a done one (``gc``, 2026-12-14).
"""

from __future__ import annotations

import ast
import contextlib
import io
import pathlib
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from e2e_harness import SeafileStub  # noqa: E402

from git_remote_seafile import client_files  # noqa: E402
from git_remote_seafile.client import SeafileAPIError, SeafileClient  # noqa: E402

#: every write of the client that answers by raising
WRITES = ("upload_file", "mkdir_p", "delete_entry", "delete_file_checked", "batch_delete_files", "rename_entry", "rename_dir", "copy_entries", "move_entries", "set_history_limit")
PACKAGE = pathlib.Path(__file__).resolve().parent.parent / "git_remote_seafile"


class AgainstTheStub(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.stub = SeafileStub().start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.stub.stop()

    def setUp(self) -> None:
        self.stub.reset()
        self.client = SeafileClient(server_url=self.stub.base_url, token="t")
        self.addCleanup(self.client.close)
        self.rid = self.client.get_repo_id("testlib")
        self.client.upload_file(self.rid, "/repo/d", "x", b"x", replace=False)
        said = patch.object(client_files, "_LEFTOVER_SAID", False)
        said.start()
        self.addCleanup(said.stop)

    def refuse_the_next_write(self) -> None:
        self.stub.faults["fail_write_n"] = self.stub.write_calls + 1

    def held(self, path: str) -> bool:
        return path in self.stub.files.get(self.rid, {})


class ADeleteTheServerDidNotMake(AgainstTheStub):
    def refused(self, call) -> None:
        self.refuse_the_next_write()
        with self.assertRaises(SeafileAPIError) as caught:
            call()
        self.assertEqual(caught.exception.http_status, 500)
        self.assertTrue(self.held("/repo/d/x"))

    def test_of_a_name_raises_with_the_status(self):
        # the /file/ request is refused, and /dir/ (asked next) has no folder of that name
        self.refuse_the_next_write()
        with self.assertRaises(SeafileAPIError) as caught:
            self.client.delete_entry(self.rid, "/repo/d/x")
        self.assertEqual(caught.exception.http_status, 500)          # why the file stayed, not the folder request's "not found"
        self.assertTrue(self.held("/repo/d/x"))

    def test_of_a_batch_raises_with_the_status(self):
        self.refused(lambda: self.client.batch_delete_files(self.rid, "/repo/d", ["x"]))

    def test_of_a_name_that_is_not_there_is_done(self):
        self.client.delete_file_checked(self.rid, "/repo/d/never")
        self.client.delete_entry(self.rid, "/repo/d/never")

    def test_of_a_leftover_is_said_once_and_does_not_stop_the_run(self):
        err = io.StringIO()
        with patch.object(self.client, "delete_entry", side_effect=SeafileAPIError("could not delete: HTTP 403")), contextlib.redirect_stderr(err):
            self.assertFalse(self.client.remove_leftover(self.rid, "/repo/d/x"))
            self.assertFalse(self.client.remove_leftover(self.rid, "/repo/d/x"))
        self.assertEqual(err.getvalue().count("a leftover file on the server could not be removed"), 1, err.getvalue())


class AFileIsNotTheFolderOfItsName(AgainstTheStub):
    """Scan V7: ``mkdir_many`` took a file named like a folder for the folder, and remembered it as one."""

    def test_mkdir_many_and_mkdir_p_both_refuse(self):
        for call in (lambda: self.client.mkdir_many(self.rid, "/repo/d", ["x"]), lambda: self.client.mkdir_p(self.rid, "/repo/d/x")):
            with self.assertRaises(SeafileAPIError) as caught:
                call()
            self.assertIn("a file has that name", str(caught.exception))


class ACopyMadeByTwoAtOnce(AgainstTheStub):
    """Seafile makes "x (1)" when two clients create "x" at once.  ``mkdir_many`` is what a batched ``sfblob put`` uses."""

    def test_mkdir_many_removes_its_own_empty_copy_and_only_names_a_persons(self):
        self.stub.explicit_dirs = True
        for name, own in (("objects", True), ("mine", False)):
            with self.subTest(name):
                real = self.client.session.post

                def post(url, *a, name=name, real=real, **k):          # the other client's create of the same folder lands with ours
                    answer = real(url, *a, **k)
                    if url.endswith(f"/repo/{name}"):
                        self.stub.dirs[self.rid].add(f"/repo/{name} (1)")
                    return answer

                with contextlib.redirect_stderr(io.StringIO()) as err, patch.object(self.client.session, "post", post):
                    self.client.mkdir_many(self.rid, "/repo", [name, "other"])
                folders = {e["name"] for e in self.client.list_dir(self.rid, "/repo", fresh=True)}
                self.assertEqual((name in folders, "other" in folders, f"{name} (1)" in folders), (True, True, not own))
                self.assertEqual(err.getvalue().count(f"/repo/{name} (1)"), 0 if own else 1, err.getvalue())


class AFolderTheServerDidNotMake(AgainstTheStub):
    def test_mkdir_many_says_so_and_does_not_remember_it_as_made(self):
        real = self.client.session.post

        def post(url, *a, **k):
            return MagicMock(status_code=403, text="no", headers={}) if url.endswith("/repo/no") else real(url, *a, **k)

        self.stub.explicit_dirs = True
        with patch.object(self.client.session, "post", post), self.assertRaises(SeafileAPIError) as caught:
            self.client.mkdir_many(self.rid, "/repo", ["d", "yes", "no"])
        self.assertEqual(caught.exception.http_status, 403)
        known = {path for _, path in self.client._known_dirs}
        self.assertEqual({f"/repo/{n}" for n in ("d", "yes", "no")} & known, {"/repo/d", "/repo/yes"})


class NoWriteAnswersYesOrNo(unittest.TestCase):
    def test_every_write_returns_nothing(self):
        found = {}
        for module in PACKAGE.glob("client*.py"):
            for node in ast.walk(ast.parse(module.read_text(encoding="utf-8"))):
                if isinstance(node, ast.FunctionDef) and node.name in WRITES and node.returns is not None:
                    found[f"{module.name}:{node.name}"] = ast.unparse(node.returns)
        self.assertEqual({k: v for k, v in found.items() if v != "None"}, {})
        self.assertEqual({name.split(":")[1] for name in found}, set(WRITES))


class TestReadOnlyClientProtocol(unittest.TestCase):
    def test_readonly_protocol_has_no_writes_and_matches_client(self):
        from git_remote_seafile.client import ReadOnlyClient
        import test_ratchets
        proto_methods = {
            name for name, val in ReadOnlyClient.__dict__.items()
            if not name.startswith("_") and callable(val)
        }
        self.assertTrue(proto_methods, "ReadOnlyClient must declare read-only methods")
        self.assertEqual(proto_methods & set(WRITES), set())
        self.assertEqual(proto_methods & test_ratchets.WRITES, set())
        for name in proto_methods:
            self.assertTrue(hasattr(SeafileClient, name), f"SeafileClient missing {name}")


if __name__ == "__main__":
    unittest.main()
