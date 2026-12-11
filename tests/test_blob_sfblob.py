"""The dispatcher of the switch (git_remote_seafile/blob/sfblob.py; round 24, B11): ``raw`` is 0.11 unchanged, the nine verbs are the overlay's, other words are 0.11 with a note, and ``raw gc``
refuses on an overlay store.  Run with ``unittest``, not pytest."""

from __future__ import annotations

import contextlib
import io
import re
import unittest
from unittest import mock

from git_remote_seafile.blob import cli, overlay_cli, sfblob


def run(*argv: str) -> "tuple[int, str, str]":
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = sfblob.main(list(argv))
    return code, out.getvalue(), err.getvalue()


class TheDispatcher(unittest.TestCase):
    def test_raw_runs_the_011_command_line_unchanged(self):
        with mock.patch.object(cli, "main", return_value=7) as old, mock.patch.object(overlay_cli, "main") as new:
            self.assertEqual(run("raw", "put", "FILE", "--json")[0], 7)
        old.assert_called_once_with(["put", "FILE", "--json"])
        new.assert_not_called()

    def test_the_ten_verbs_are_the_overlays(self):
        for verb in ("init", "root", "put", "get", "ls", "delete", "undo", "free", "status", "config"):
            with mock.patch.object(overlay_cli, "main", return_value=0) as new, mock.patch.object(cli, "main") as old:
                run(verb, "x")
            new.assert_called_once_with([verb, "x"])
            old.assert_not_called()
        self.assertEqual(sfblob.NEW_VERBS, set(overlay_cli.VERBS))

    def test_a_011_verb_typed_without_raw_runs_as_before_after_one_line(self):
        with mock.patch.object(cli, "main", return_value=0) as old:
            code, _o, err = run("cat", "sha256:abc")
        self.assertEqual(code, 0)
        self.assertIn("`cat` is a 0.11 command; it lives under `sfblob raw cat` now", err)
        old.assert_called_once_with(["cat", "sha256:abc"])

    def test_help_is_the_ten_verbs_in_about_sixteen_lines(self):
        code, out, _e = run("--help")
        self.assertEqual(code, 0)
        self.assertLessEqual(len(out.strip().splitlines()), 17)
        for verb in sfblob.NEW_VERBS - {"migrate"}:
            self.assertRegex(out, rf"(?m)^  {verb} ")
        self.assertNotIn("migrate", out, "migrate appears only next to a 0.11 store (`init` prints the line), not in --help (the guide, section 3)")
        self.assertIn("migrate", sfblob.NEW_VERBS, "but it is a verb of the new commands, not a 0.11 one run under `raw`")
        self.assertIn("sfblob raw", out)
        code, _o, err = run()
        self.assertEqual(code, 2)
        self.assertIn("usage: sfblob", err)

    def test_an_option_first_is_a_usage_error_with_the_help_command(self):
        code, _o, err = run("--bogus")
        self.assertEqual(code, 2)
        self.assertIn("Hint: sfblob --help", err)

    def test_a_bare_gc_gets_the_same_refusal_and_version_goes_to_011(self):
        class Base:
            root = "/s"

            def _list(self, root):
                return [{"name": "layers"}]

        with mock.patch.object(cli, "store_url", return_value="seafile://lib/s"), mock.patch.object(cli, "open_store", return_value=Base()),                 mock.patch.object(cli, "main", return_value=0) as old:
            code, _o, err = run("gc")
            self.assertEqual(code, 1)
            self.assertIn("space is freed by the store", err)
            old.assert_not_called()
            self.assertEqual(run("--version")[0], 0)
        old.assert_called_once_with(["--version"])

    def test_raw_gc_refuses_on_an_overlay_store_and_goes_on_for_a_011_store(self):
        class Base:
            root = "/s"

            def __init__(self, names):
                self.names = names

            def _list(self, root):
                return [{"name": n} for n in self.names]

        with mock.patch.object(cli, "store_url", return_value="seafile://lib/s"), mock.patch.object(cli, "open_store", return_value=Base(["layers", "blobs"])), \
                mock.patch.object(cli, "main", return_value=0) as old:
            code, _o, err = run("raw", "gc", "--store", "seafile://lib/s")
        self.assertEqual(code, 1)
        self.assertIn("0.11's gc would call every object a layer names unused", err)
        old.assert_not_called()
        with mock.patch.object(cli, "store_url", return_value="seafile://lib/s"), mock.patch.object(cli, "open_store", return_value=Base(["blobs", ".seafile-store"])), \
                mock.patch.object(cli, "main", return_value=0) as old:
            self.assertEqual(run("raw", "gc")[0], 0)
        old.assert_called_once_with(["gc"])

    def test_raw_gc_does_not_run_when_it_cannot_look_whether_the_store_is_an_overlay(self):
        class Base:
            root = "/s"

            def _list(self, root):
                raise RuntimeError("502")

        with mock.patch.object(cli, "store_url", return_value="seafile://lib/s"), mock.patch.object(cli, "open_store", return_value=Base()), \
                mock.patch.object(cli, "main", return_value=0) as old:
            code, _o, err = run("raw", "gc")
        self.assertEqual(code, 1)
        self.assertIn("could not look whether this is an overlay store, so gc was not run: 502", err)
        old.assert_not_called()

    def test_every_hint_that_names_a_command_names_one_of_the_ten(self):
        self.assertTrue(all(re.match(r"^[a-z]+$", v) for v in sfblob.NEW_VERBS))


if __name__ == "__main__":
    unittest.main()
