"""The dry run's ``core.ignorecase`` Note is for a difference only (W193)."""

from __future__ import annotations

import contextlib
import io
import pathlib
import unittest
from unittest import mock

from git_remote_seafile.snapshot import vault_store


class TheDryRunNote(unittest.TestCase):
    def said(self, folds: bool, config: "dict[str, list[str]]") -> str:
        out = io.StringIO()
        with mock.patch.object(vault_store, "_SOURCE_CASE_PROBE", True), \
                mock.patch.object(vault_store, "_source_case_rule", return_value=(folds, None)), \
                contextlib.redirect_stderr(out):
            vault_store.note_case_rule_unapplied(pathlib.Path("vault"), pathlib.Path("source"), config)
        return out.getvalue()

    def test_an_unset_key_is_false(self):
        self.assertEqual(self.said(False, {}), "")

    def test_a_difference_is_still_said(self):
        self.assertIn("sets core.ignorecase to true", self.said(True, {}))
        self.assertIn("sets core.ignorecase to false", self.said(False, {"core.ignorecase": ["true"]}))


if __name__ == "__main__":
    unittest.main()
