"""What a rename's answer means (review r42): a redirect renamed, with or without a readable landing; anything else did not."""
from __future__ import annotations

import unittest
from unittest.mock import MagicMock

from git_remote_seafile.client import SeafileClient


def answer(status: int, location: str = "", text: str = "") -> "tuple[int, str | None]":
    client = SeafileClient(server_url="http://127.0.0.1:1", token="t")
    client.session = MagicMock()
    client.session.post.return_value = MagicMock(status_code=status, headers={"Location": location}, text=text)
    return client.rename_entry_result("r", "/d/tmp", "name")


class TheReply(unittest.TestCase):
    def test_a_301_that_names_the_landing(self):
        self.assertEqual(answer(301, "http://s/api2/repos/r/file/?p=/d/name%20%281%29"), (200, "name (1)"))

    def test_a_301_that_cannot_be_read_still_renamed(self):
        for location in ("", "http://s/elsewhere", "http://s/api2/repos/r/file/?p=/other/name"):
            with self.subTest(location):
                self.assertEqual(answer(301, location), (200, None))

    def test_a_landing_of_dot_dot_names_nothing(self):
        self.assertEqual(answer(301, "http://s/api2/repos/r/file/?p=/d/.."), (200, None))

    def test_a_307_renamed_nothing(self):
        self.assertEqual(answer(307, "https://s/api2/repos/r/file/?p=/d/tmp"), (307, None))


if __name__ == "__main__":
    unittest.main()
