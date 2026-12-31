"""``listing.agreed_entries``: what is recorded for good from what a folder does not show (W791)."""

from __future__ import annotations

import unittest
from unittest import mock

from git_remote_seafile import listing
from git_remote_seafile.client_base import ListedButUnreadableError


class Agreed(unittest.TestCase):
    def ask(self, *answers: str, first: "str | None" = None) -> "tuple[str, int]":
        left = [[{"name": n} for n in names] for names in answers]
        with mock.patch.object(listing, "entries_of", lambda *args, **kwargs: left.pop(0) if left else self.fail("asked too often")):
            got = listing.agreed_entries(None, "r", "/f", None if first is None else [{"name": n} for n in first])          # type: ignore[arg-type]
        return "".join(e["name"] for e in got), len(answers) - len(left)

    def test_two_that_agree_are_enough(self):
        self.assertEqual(self.ask("ab", "ab"), ("ab", 2))
        self.assertEqual(self.ask("ab", first="ab"), ("ab", 1))

    def test_what_was_seen_once_is_asked_for_again(self):
        self.assertEqual(self.ask("ab", "a", "a", "ab"), ("ab", 4))
        self.assertEqual(self.ask("", "", "ab", first="ab"), ("ab", 3))
        self.assertEqual(self.ask("ab", "a", "a", "a"), ("a", 4))          # taken away in between

    def test_an_empty_folder_says_so_three_times(self):
        self.assertEqual(self.ask("", "", ""), ("", 3))
        self.assertEqual(self.ask("", "", "ab", "ab"), ("ab", 3))

    def test_a_folder_somebody_writes_into_is_not_refused(self):
        self.assertEqual(self.ask("a", "ab"), ("ab", 2))

    def test_one_that_changes_each_time_is(self):
        with self.assertRaises(ListedButUnreadableError):
            self.ask(*["a", "b"] * 5)


if __name__ == "__main__":
    unittest.main()
