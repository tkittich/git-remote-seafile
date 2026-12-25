"""Round 3 of the 0.12 review against a **real** Seafile (CE or Pro, the throwaway container; run by ``python tools/realserver_ci.py --only tests.test_realserver_round3``).  What the stub
cannot prove: who wrote a file is named by the server, a server-numbered copy can be set aside under a name of its own and deleted by it, a batch delete takes a folder's files and
leaves a folder, and a server-side copy keeps the bytes.  Skipped unless ``SEAFILE_TEST_LIBRARY`` is set."""

from __future__ import annotations

import hashlib
import os
import sys
import time
import unittest
from pathlib import Path
from urllib.parse import quote

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

_LIBRARY = os.environ.get("SEAFILE_TEST_LIBRARY", "").strip()


@unittest.skipUnless(_LIBRARY, "needs a Seafile server: set SEAFILE_SERVER, SEAFILE_TOKEN and SEAFILE_TEST_LIBRARY")
class RealServerRound3(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from git_remote_seafile.client import SeafileClient

        cls.client = SeafileClient()
        cls.rid = cls.client.get_repo_id(_LIBRARY)
        cls.base = "/grs-round3-" + time.strftime("%Y%m%d%H%M%S") + f"-{os.getpid()}"

    @classmethod
    def tearDownClass(cls):
        url = f"{cls.client.server_url}/api2/repos/{cls.rid}/dir/?p={quote(cls.base, safe='/')}"
        cls.client.session.delete(url, timeout=120)

    def names(self, folder):
        return {str(e["name"]): e for e in self.client.list_dir(self.rid, f"{self.base}/{folder}", fresh=True)}

    def put(self, folder, name, data=b"x"):
        self.client.mkdir_p(self.rid, f"{self.base}/{folder}")
        self.client.upload_file(self.rid, f"{self.base}/{folder}", name, data, replace=False)

    def test_a_listing_names_the_account_that_wrote_each_file(self):
        self.put("who", "a.txt")
        entry = self.names("who")["a.txt"]
        self.assertTrue(entry.get("modifier_email"), entry)

    def test_a_numbered_copy_is_set_aside_under_its_own_name_and_deleted_by_it(self):
        self.put("copy", "x", b"one")
        try:
            self.client.upload_file(self.rid, f"{self.base}/copy", "x", b"one", replace=False)
        except Exception:                                              # noqa: BLE001 - a server may refuse instead of numbering: then there is nothing to set aside
            self.skipTest("this server refuses a second upload instead of numbering it")
        found = self.names("copy")
        numbered = [n for n in found if n.startswith("x (")]
        if not numbered:
            self.skipTest("this server made no numbered copy")
        self.client.rename_entry_result(self.rid, f"{self.base}/copy/{numbered[0]}", "x.dup-run-1")
        after = self.names("copy")
        self.assertIn("x.dup-run-1", after)
        self.assertNotIn(numbered[0], after)
        self.client.delete_file_checked(self.rid, f"{self.base}/copy/x.dup-run-1")
        self.assertNotIn("x.dup-run-1", self.names("copy"))
        self.assertEqual(self.client.get_file_bytes(self.rid, f"{self.base}/copy/x"), b"one")

    def test_a_batch_delete_takes_the_files_of_a_folder_and_leaves_a_folder_that_was_not_sent(self):
        from git_remote_seafile import gc2

        for i in range(120):
            self.put("batch", f"f{i:03d}", b"y")
        self.client.mkdir_p(self.rid, f"{self.base}/batch/adir")
        self.put("batch/adir", "inner", b"z")
        report = gc2.Report()
        sent = gc2._delete_batches(self.client, self.rid, {f"{self.base}/batch": [f"f{i:03d}" for i in range(120)] + ["adir"]}, report, before=lambda: None)
        self.assertEqual(sent, 120, report.notes)
        left = self.names("batch")
        self.assertEqual(sorted(left), ["adir"])
        self.assertIn("inner", self.names("batch/adir"))

    def test_a_server_side_copy_under_new_names_keeps_the_bytes(self):
        from git_remote_seafile import payload2

        data = b"a large file's bytes"
        sha = hashlib.sha256(data).hexdigest()
        self.put(f"payload/objects/{sha[:2]}", sha, data)
        adopted, skipped = payload2.copy_under_new_names(self.client, self.rid, self.base, f"{self.base}/payload/objects", {sha[:2]: {sha: len(data)}}, 5)
        self.assertEqual((len(adopted), skipped), (1, 0))
        self.assertRegex(adopted[0], rf"{sha}-5-[0-9a-f]{{8}}")
        self.assertEqual(self.client.get_file_bytes(self.rid, f"{self.base}/payload2/{sha[:2]}/{adopted[0]}"), data)
        self.assertEqual(self.client.get_file_bytes(self.rid, f"{self.base}/payload/objects/{sha[:2]}/{sha}"), data, "the original is untouched")


if __name__ == "__main__":
    unittest.main()
