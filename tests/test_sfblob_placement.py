"""``sfblob get`` and another account's files (ISSUES_0.12 A1, placement.py): in place only below a top folder this account also put to; never under a dot name or a startup folder; never
runnable; everything else under ``<store>-from-<account>/``.  Run with ``unittest``, not pytest."""

from __future__ import annotations

import os
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from _helpers import remove_tree  # noqa: E402
from test_overlay_cli import ADDRESS, _Cli  # noqa: E402

from git_remote_seafile.blob import placement  # noqa: E402

ALICE, BOB = "alice@auth.local", "bob@auth.local"


class TheRule(unittest.TestCase):
    def test_dot_names_and_startup_folders_are_risky_at_any_depth(self):
        for path in (".bashrc", "docs/.ssh/authorized_keys", "AppData/Roaming/x", "docs/Start Menu/Programs/Startup/x.lnk", "Library/LaunchAgents/x.plist", "Documents/PowerShell/profile.ps1", "bin/git"):
            self.assertTrue(placement.risky(path), path)
        self.assertFalse(placement.risky("docs/readme.txt"))

    def test_the_whole_of_home_gets_only_this_accounts_files_in_place(self):
        found = placement.Placement("lib", "me@x", writer_of={"docs/a.txt": "bob@x", "docs/mine": "me@x"})
        self.assertEqual(found.apart("docs/a.txt", explicit=False), "bob@x")
        self.assertIsNone(found.apart("docs/mine", explicit=False))

    def test_a_named_folder_gets_another_accounts_files_in_place_except_the_risky_ones_and_loose_files(self):
        found = placement.Placement("lib", "me@x", writer_of={"docs/a.txt": "bob@x", "docs/.git/hooks/x": "bob@x", "loose.txt": "bob@x"})
        self.assertIsNone(found.apart("docs/a.txt", explicit=True))
        self.assertEqual(found.apart("docs/.git/hooks/x", explicit=True), "bob@x")
        self.assertEqual(found.apart("loose.txt", explicit=True), "bob@x")
        self.assertIsNone(found.apart("loose.txt", explicit=True, single=True), "named by its own name")


class ThePlacement(_Cli):
    def setUp(self) -> None:
        super().setUp()
        self.ok("init", ADDRESS)
        for rel in ("docs/a.txt", ".bashrc", "other/z.txt", "docs/.hidden", "run.sh"):
            self.write(rel, rel.encode())
        self.ok("put", "docs", ".bashrc", "other", "run.sh")
        self.alice_layers = {layer.path.rpartition("/")[2] for layer in self.writer.read_store().valid_layers()}
        self.write("docs/b.txt", b"bob's")
        self.ok("put", "docs/b.txt")
        real = self.store._listing

        def with_modifier(path, **k):
            listing = real(path, **k)
            if listing is not None and "/layers/" in path:
                for e in listing.entries:
                    who = ALICE if e["name"] in self.alice_layers else BOB
                    e["modifier_email"], e["modifier_name"] = who, who
            return listing

        self.store._listing = with_modifier                                            # type: ignore[method-assign]
        self.addCleanup(setattr, self.store, "_listing", real)
        self.me = BOB
        real_me = placement.account
        placement.account = lambda store: self.me
        self.addCleanup(setattr, placement, "account", real_me)
        for rel in ("docs/a.txt", ".bashrc", "other/z.txt", "docs/.hidden", "run.sh", "docs/b.txt"):
            (self.home / rel).unlink()

    def test_get_dot_puts_only_this_accounts_files_in_place_and_says_where_the_rest_went(self):
        code, out, err = self.sf("get", ".")
        self.assertEqual(code, 0, err)
        self.assertEqual((self.home / "docs/b.txt").read_bytes(), b"bob's")                       # his own file: in place
        self.assertFalse((self.home / "docs/a.txt").exists())                                     # Alice's, with `get .`: not in place
        self.assertFalse((self.home / "docs/.hidden").exists())                                   # a dot name: never in place for another account
        self.assertFalse((self.home / ".bashrc").exists())
        self.assertFalse((self.home / "other/z.txt").exists())
        apart = [p for p in self.home.iterdir() if p.name.endswith("-from-alice-auth.local")]
        self.assertEqual(len(apart), 1, list(self.home.iterdir()))
        for rel, data in ((".bashrc", b".bashrc"), ("other/z.txt", b"other/z.txt"), ("docs/.hidden", b"docs/.hidden"), ("run.sh", b"run.sh"), ("docs/a.txt", b"docs/a.txt")):
            self.assertEqual((apart[0] / rel).read_bytes(), data, rel)

    def test_r10_historical_get_attributes_to_selected_layer_author(self):
        self.write("docs/same.txt", b"alpha")
        self.ok("put", "docs/same.txt")
        layer_a = sorted(self.writer.read_store().valid_layers(), key=lambda x: x.key)[-1]
        self.alice_layers.add(layer_a.path.rpartition("/")[2])
        self.write("docs/same.txt", b"alpha")
        self.ok("put", "docs/same.txt")
        (self.home / "docs/same.txt").unlink()
        code, _out, err = self.sf("get", ".", "--at", layer_a.id)
        self.assertEqual(code, 0, err)
        self.assertFalse((self.home / "docs/same.txt").exists(), "Alice's historical layer must not be placed as Bob's")
        apart = [p for p in self.home.iterdir() if p.name.endswith("-from-alice-auth.local")]
        self.assertEqual((apart[0] / "docs/same.txt").read_bytes(), b"alpha")
        self.assertIn(f"written by {ALICE}", err)
        self.assertIn("not put in place", err)

    def test_naming_a_folder_puts_another_accounts_ordinary_files_in_place_but_not_the_risky_ones(self):
        code, out, err = self.sf("get", "docs")
        self.assertEqual(code, 0, err)
        self.assertEqual((self.home / "docs/a.txt").read_bytes(), b"docs/a.txt")                  # Alice's, in the folder that was named
        self.assertEqual((self.home / "docs/b.txt").read_bytes(), b"bob's")
        self.assertFalse((self.home / "docs/.hidden").exists())
        apart = [p for p in self.home.iterdir() if p.name.endswith("-from-alice-auth.local")]
        self.assertEqual([(apart[0] / "docs/.hidden").read_bytes()], [b"docs/.hidden"])

    def test_another_account_is_the_one_left_apart_when_the_other_one_asks(self):
        self.me = ALICE
        code, out, err = self.sf("get", ".")
        self.assertEqual(code, 0, err)
        self.assertTrue((self.home / ".bashrc").exists())
        self.assertTrue((self.home / "other/z.txt").exists())
        self.assertIn("written by bob@auth.local", err)                                           # only Bob's one file is left apart

    def test_a_shared_store_makes_no_risky_empty_folder_by_itself(self):
        (self.home / "kit" / "Startup").mkdir(parents=True)
        (self.home / "kit" / "plain").mkdir()
        (self.home / "kit" / "a.txt").write_bytes(b"x")
        self.ok("put", "kit")
        (self.home / "kit" / "a.txt").unlink()
        (self.home / "kit" / "Startup").rmdir()
        (self.home / "kit" / "plain").rmdir()
        code, out, err = self.sf("get", "kit")
        self.assertEqual(code, 0, err)
        self.assertTrue((self.home / "kit" / "plain").is_dir())
        self.assertFalse((self.home / "kit" / "Startup").exists())
        self.assertIn("the empty folder kit/Startup/ is not made", out + err)

    @unittest.skipIf(os.name == "nt", "execute bits are a POSIX thing")
    def test_another_accounts_file_is_never_made_runnable(self):
        script = self.home / "docs" / "tool.sh"
        script.write_bytes(b"#!/bin/sh\n")
        script.chmod(0o755)
        self.ok("put", "docs/tool.sh")
        self.alice_layers = {layer.path.rpartition("/")[2] for layer in self.writer.read_store().valid_layers()}      # now Alice's too
        script.unlink()
        self.sf("get", "docs/tool.sh")
        self.assertFalse(os.access(script, os.X_OK))

    def test_a_get_that_cannot_tell_who_it_is_writes_nothing_without_o(self):
        self.me = None
        remove_tree(self.home / "docs")
        code, out, err = self.sf("get", ".")
        self.assertNotEqual(code, 0, out)
        self.assertIn("did not say which account", out + err)
        self.assertFalse((self.home / ".bashrc").exists())

    def test_a_file_asked_for_with_o_goes_where_the_person_said(self):
        out_dir = self.elsewhere / "back"
        out_dir.mkdir()
        code, _o, err = self.sf("get", ".bashrc", "-o", str(out_dir))
        self.assertEqual(code, 0, err)
        self.assertEqual((out_dir / ".bashrc").read_bytes(), b".bashrc")
        self.assertNotIn("not put in place", err)


class TheRuleFailsClosed(unittest.TestCase):
    def test_a_windows_short_name_is_risky(self):
        for path in ("Documents/WINDOW~1/profile.ps1", "APPDAT~1/Local/x", "docs/STARTU~2.EXT/x", "a/Startup./x"):
            self.assertTrue(placement.risky(path), path)
        self.assertFalse(placement.risky("docs/report~final.txt"))

    """Round 3, F6: a writer the server did not name is not this account, and a top folder counts only while this account still has a file in it."""

    def test_an_unknown_writer_goes_apart(self):
        found = placement.Placement("lib", "me@x")
        found.unknown.add("docs/a.txt")
        self.assertEqual(found.apart("docs/a.txt", explicit=True), placement.UNKNOWN_ACCOUNT)

    def test_the_account_that_wrote_it_is_never_apart(self):
        found = placement.Placement("lib", "me@x", writer_of={"docs/a.txt": "me@x"})
        self.assertIsNone(found.apart("docs/a.txt", explicit=False))

    def test_powershell_profiles_and_a_bin_folder_are_risky(self):
        for path in ("Documents/WindowsPowerShell/Microsoft.PowerShell_profile.ps1", "Documents/PowerShell/profile.ps1", "bin/git"):
            self.assertTrue(placement.risky(path), path)


if __name__ == "__main__":
    unittest.main()
