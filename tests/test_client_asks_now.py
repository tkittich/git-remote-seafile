"""Every listing and file read of the client names a one-off, so a cache keyed on the URL cannot answer a decision from before a write (review r47)."""
from __future__ import annotations

import unittest
from unittest.mock import MagicMock

from git_remote_seafile.client import SeafileClient


class AsksNow(unittest.TestCase):
    def test_listings_folder_checks_and_file_reads(self):
        client = SeafileClient(server_url="http://127.0.0.1:1", token="t")
        client.session = MagicMock()
        missing = MagicMock(status_code=404, headers={}, text="")
        root = MagicMock(status_code=200, headers={}, text="", json=lambda: [])          # a library always has its root
        client.session.get.side_effect = lambda url, **_: root if "?p=/&" in url else missing
        for ask in (lambda: client.list_dir("r", "/a"), lambda: client.dir_exists("r", "/a"), lambda: client.get_file_bytes("r", "/f"),
                    lambda: client.list_dir("r", "/a")):
            ask()
        urls = [c.args[0] for c in client.session.get.call_args_list]
        self.assertTrue(all("&_=" in u for u in urls), urls)
        self.assertEqual(len(set(urls)), len(urls))
        self.assertTrue(all(c.kwargs["headers"] == {"Cache-Control": "no-cache"} for c in client.session.get.call_args_list))


if __name__ == "__main__":
    unittest.main()
