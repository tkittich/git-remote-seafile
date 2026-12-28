"""An upgrade that cannot see everything, an address a shell changes, a write that was redirected, one "not found" (release review 1: W583 to W586)."""
from __future__ import annotations

import dataclasses
import hashlib
import pathlib
import shutil
import subprocess
import sys
import unittest
import unittest.mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import e2e_harness  # noqa: E402
from _helpers import FS_HOLDS_NON_ASCII  # noqa: E402
from test_upgrade2 import REPO, URL, UpgradeCase  # noqa: E402

from git_remote_seafile import lfs, lfs_setup, upgrade2  # noqa: E402
from git_remote_seafile.client import HiddenFromMember, SeafileAPIError  # noqa: E402
from git_remote_seafile.url import parse_seafile_url  # noqa: E402

Handler = e2e_harness._Handler


class AnUpgrade(UpgradeCase):
    def test_is_the_owners_where_folders_can_be_hidden(self):
        before = dict(self.files)
        self.stub.faults.update(pro_server=True, owner="boss@example.com")
        r = self.upgrade(check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("run it as the library's owner", r.stdout + r.stderr)
        self.assertEqual(self.files, before)
        self.stub.faults.pop("owner")
        self.upgrade()
        self.assertIsNotNone(self.head())

    def test_asks_where_no_person_is_the_owner(self):
        before = dict(self.files)
        said, asked = [], []

        def no(question: str) -> bool:
            asked.append(question)
            return False
        with unittest.mock.patch.object(type(self.client), "hidden_history_risk", return_value="this library is owned by a group"):
            with self.assertRaises(upgrade2.UpgradeError):
                upgrade2.upgrade(self.client, self.rid, REPO, say=said.append, confirm=no, sleep=lambda _s: None)
            self.assertEqual(asked, ["Go on, with no folder hidden from this account?"])
            self.assertIn("a hidden one would be lost", "\n".join(said))
            self.assertEqual(self.files, before)
            self.assertIn("Ready to upgrade", upgrade2.upgrade(self.client, self.rid, REPO, say=said.append, confirm=no, check_only=True))
        with unittest.mock.patch.object(type(self.client), "hidden_history_risk", return_value=HiddenFromMember("not the owner")), self.assertRaises(upgrade2.UpgradeError):
            upgrade2.upgrade(self.client, self.rid, REPO, say=said.append, check_only=True)


class AWrite(UpgradeCase):
    def test_answered_with_a_redirect_is_an_error_and_not_done(self):
        self.files["/x/f"] = b"1"
        real_get = Handler._do_get
        for status, to in ((301, "/login/"), (302, "/login/"), (303, "/login/"), (303, "")):          # "": to its own address, as a GET
            def to_login(h, status=status, to=to):
                h._drain()
                h.send_response(status)
                h.send_header("Location", to or h.path)
                h.send_header("Content-Length", "0")
                h.end_headers()

            def get(h, *a, to=to, **k):
                return h._send(200, b'{"commit_id": "1"}', "application/json") if not to or h.path.startswith("/login/") else real_get(h, *a, **k)
            writes = {"POST": lambda: self.client.create_library("new")}
            if status != 301:          # a 301 keeps the method of any other request
                writes.update(PUT=lambda: self.client.set_history_limit(self.rid, 30), DELETE=lambda: self.client.delete_entry(self.rid, "/x/f"))
            for method, write in writes.items():
                with self.subTest((status, to, method)), unittest.mock.patch.object(Handler, f"do_{method}", to_login), unittest.mock.patch.object(Handler, "_do_get", get):
                    with self.assertRaises(SeafileAPIError) as caught:
                        write()
                    self.assertIn("nothing was written", str(caught.exception))
                    self.assertEqual(caught.exception.http_status, status)
        self.assertIn("/x/f", self.files)


class TheLfsAgent(UpgradeCase):
    def test_does_not_call_an_object_absent_that_its_folder_lists(self):
        data = b"hello" * 10
        oid = hashlib.sha256(data).hexdigest()
        path = f"{REPO}/lfs/{oid[:2]}/{oid[2:4]}/{oid}"
        agent, said = lfs.LFSTransferAgent(self.client, self.rid, REPO), []
        agent._send_json = said.append          # type: ignore[method-assign]
        real = Handler._do_get

        def get(h, *a, **k):
            return h._send(404, b"null") if "/file/" in h.path and oid in h.path else real(h, *a, **k)
        for stored, code in ((True, 503), (False, 404)):
            if stored:
                self.files[path] = data
            else:
                del self.files[path]
            with self.subTest(stored), unittest.mock.patch.object(Handler, "_do_get", get):
                said.clear()
                agent.handle_download({"oid": oid, "size": len(data)})
                self.assertEqual(said[-1]["error"]["code"], code)
                self.assertEqual("not found" in said[-1]["error"]["message"], not stored)


class TheAddressOfTheLfsAgent(unittest.TestCase):
    URLS = tuple(f"seafile://my lib/{name}" for name in ("new$zz", "a$HOME", "R&D", "John's", "x(old)", "a;b", "a|b", "<a>", "a*b?", "a`b`", "#a", "a[1]", "{a,b}", "!a", "a^b", "100%", "caf\u00e9", "a=b~")) + (
        "seafile://https://[::1]:8000/lib/x$y", "seafile://https://user@h.example:8000/lib/a b", "seafile://http://10.0.0.1:8000/sf/lib/R&D", "seafile://h.example.org/my lib/x(1)", "seafile://lib/sub dir/x")

    @unittest.skipUnless(shutil.which("sh"), "needs a shell, which git-lfs uses too")
    def test_reaches_it_through_a_shell(self):
        for url in self.URLS:
            if not (url.isascii() or FS_HOLDS_NON_ASCII):
                continue          # this process cannot hand such a word to a shell at all
            with self.subTest(url):
                args = lfs_setup.agent_args(url)
                got = subprocess.run(["sh", "-c", f"printf '%s\\n' {args}"], capture_output=True, check=True).stdout.decode("utf-8").splitlines()
                self.assertEqual(got[0], "lfs-transfer")
                self.assertEqual(len(got), 2)
                self.assertEqual(dataclasses.replace(parse_seafile_url(got[1]), raw_url=""), dataclasses.replace(parse_seafile_url(url), raw_url=""))
                self.assertIsNone(lfs_setup.what_the_shell_changes(args))
                self.assertEqual(lfs_setup.agent_args(lfs_setup.url_from_args(args)), args)

    def test_written_by_an_earlier_version_is_told_when_the_shell_changes_it(self):
        for args in ("lfs-transfer seafile://lib/new$zz", 'lfs-transfer "seafile://my lib/x$HOME"', "lfs-transfer seafile://lib/R&D", "lfs-transfer seafile://lib/John's"):
            self.assertIsNotNone(lfs_setup.what_the_shell_changes(args), args)
        for args in ('lfs-transfer "seafile://my lib/R&D (old)"', "lfs-transfer seafile://lib/x", "lfs-transfer seafile://https://h.example:8000/lib/x%20y", "lfs-transfer seafile://https://[::1]:8000/lib/x"):
            self.assertIsNone(lfs_setup.what_the_shell_changes(args), args)


del UpgradeCase, URL

if __name__ == "__main__":
    unittest.main()
