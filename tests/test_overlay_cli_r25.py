"""The last commands of the batch: ``--at``, ``ls --long``/``--history``, ``init`` with no address, "already there", the put warnings.  Run with ``unittest``."""

from __future__ import annotations

import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_overlay_cli import ADDRESS, _Cli  # noqa: E402

from git_remote_seafile.blob import overlay_cli  # noqa: E402


class TheReadings(_Cli):
    def setUp(self) -> None:
        super().setUp()
        self.ok("init", ADDRESS)
        self.write("a.txt", b"one")
        self.ok("put", "a.txt")
        self.first = self.writer.read_store().layers[0].id
        self.write("a.txt", b"two two")
        self.ok("put", "a.txt")

    def test_ls_at_a_layer_id_shows_the_older_version(self):
        out = self.ok("ls", "a.txt", "--at", self.first[:8])
        self.assertIn("3 bytes", out)
        self.assertIn("7 bytes", self.ok("ls", "a.txt"))

    def test_a_bad_at_is_a_refusal_with_the_forms(self):
        code, _o, err = self.sf("ls", "--at", "yesterday-ish")
        self.assertEqual(code, 1)
        self.assertIn("an age is 30d", err)

    def test_ls_long_shows_time_and_what_deleting_frees(self):
        out = self.ok("ls", "a.txt", "--long")
        self.assertIn("deleting it frees", out)

    def test_history_lists_both_layers_newest_first(self):
        out = self.ok("ls", "--history", "a.txt")
        rows = [ln for ln in out.splitlines() if "file" in ln and "," in ln]
        self.assertEqual(len(rows), 2)
        self.assertTrue(rows[1].startswith(self.first[:12]))

    def test_get_takes_at(self):
        (self.home / "a.txt").unlink()
        self.ok("get", "a.txt", "--at", self.first[:8])
        self.assertEqual((self.home / "a.txt").read_bytes(), b"one")


class TheRepeats(_Cli):
    def setUp(self) -> None:
        super().setUp()
        self.ok("init", ADDRESS)

    def test_a_repeated_put_is_already_there_and_writes_no_layer(self):
        self.write("a.txt", b"one")
        self.ok("put", "a.txt")
        n = len(self.writer.read_store().layers)
        out = self.ok("put", "a.txt")
        self.assertIn("already there", out)
        self.assertEqual(len(self.writer.read_store().layers), n)

    def test_same_size_and_time_but_different_bytes_is_not_already_there(self):
        import os
        f = self.write("a.txt", b"AAAA")
        os.utime(f, ns=(1_700_000_000 * 10**9, 1_700_000_000 * 10**9))
        self.ok("put", "a.txt")
        f.write_bytes(b"BBBB")
        os.utime(f, ns=(1_700_000_000 * 10**9, 1_700_000_000 * 10**9))
        out = self.ok("put", "a.txt")
        self.assertNotIn("already there", out)
        (self.home / "a.txt").unlink()
        self.ok("get", "a.txt")
        self.assertEqual((self.home / "a.txt").read_bytes(), b"BBBB")

    def test_a_folder_put_that_hides_most_of_the_folder_warns(self):
        for i in range(4):
            self.write(f"d/f{i}.txt", b"x" * (i + 1))
        self.ok("put", "d")
        for i in range(1, 4):
            (self.home / "d" / f"f{i}.txt").unlink()
        code, _o, err = self.sf("put", "d")
        self.assertEqual(code, 0, err)
        self.assertIn("this put hides 3 of 4", err)

    def test_init_with_no_address_lists_the_libraries(self):
        m = overlay_cli.Machine(home=self.home, config_dir=self.home / "cfg", cache_dir=self.home / "c", libraries=lambda: ["Alpha", "Beta"])
        code, out, _e = self.sf("init", machine=m)
        self.assertEqual(code, 0)
        self.assertIn("Beta", out)
        self.assertIn("sfblob init seafile://LIBRARY/FOLDER", out)


if __name__ == "__main__":
    unittest.main()
