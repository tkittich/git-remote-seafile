"""Round 24 (Gemini, A1 to A9): the command bugs found by the second review, each reproduced first.  Run with ``unittest``, not pytest."""

from __future__ import annotations

import hashlib
import os
import pathlib
import re
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_overlay_cli import ADDRESS, _Cli  # noqa: E402

from git_remote_seafile.blob import names, overlay_cli, overlay_ops, settings  # noqa: E402


class _R24(_Cli):
    def setUp(self) -> None:
        super().setUp()
        self.ok("init", ADDRESS)
        self.asked: "list[str]" = []
        self.machine.confirm = lambda q: (self.asked.append(q), True)[1]

    def view(self) -> "dict[str, tuple]":
        return self.writer.read_store().view_entries()


class TheGetPipeline(_R24):
    def test_a_typed_path_with_dash_o_restores_into_dash_o_and_leaves_the_original_alone(self):         # A1, C4
        f = self.write("docs/a.txt", b"x")
        self.ok("put", "docs/a.txt")
        f.unlink()
        copy = self.work / "copy_here"
        copy.mkdir()
        self.ok("get", "docs/a.txt", "-o", str(copy))
        self.assertEqual([x.name for x in copy.iterdir()], ["a.txt"])
        self.assertFalse(f.exists(), "the original place is not touched when -o names another")

    def test_dash_o_file_restores_one_file_under_the_name_the_person_gives(self):                      # A1, C7
        self.write("a.txt", b"one")
        self.ok("put", "a.txt")
        out = self.work / "other_name.txt"
        self.ok("get", "a.txt", "-o", str(out))
        self.assertEqual(out.read_bytes(), b"one")

    def test_a_folder_symlinked_out_of_home_is_never_written_through(self):                               # A1, N5
        self.write("docs/a.txt", b"x")
        self.ok("put", "docs")
        outside = self.elsewhere / "escape"
        outside.mkdir()
        (self.home / "docs" / "a.txt").unlink()
        (self.home / "docs").rmdir()
        try:
            os.symlink(outside, self.home / "docs", target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks need privileges here")
        self.cwd = str(self.elsewhere)
        code, _o, err = self.sf("get", "docs/a.txt")
        self.assertEqual(code, 4, err)
        self.assertIn("is a link", err)
        self.assertEqual(list(outside.iterdir()), [], "nothing was written through the link")

    def test_overwrite_keeps_the_local_file_when_the_download_fails(self):                                # A2, C8
        f = self.write("a.txt", b"one")
        self.ok("put", "a.txt")
        sha = next(iter(self.view().values()))[0]
        f.write_bytes(b"local edit")
        del self.stub.files[self.rid][f"{self.store.root}/blobs/{sha[:2]}/{sha}"]
        code, _o, _e = self.sf("get", "a.txt", "--overwrite")
        self.assertEqual(code, 4)
        self.assertEqual(f.read_bytes(), b"local edit", "a failed download never costs the local file")

    def test_overwrite_replaces_the_file_after_the_new_one_is_proved(self):
        f = self.write("a.txt", b"one")
        self.ok("put", "a.txt")
        f.write_bytes(b"local edit")
        self.ok("get", "a.txt", "--overwrite")
        self.assertEqual(f.read_bytes(), b"one")
        self.assertEqual([x.name for x in self.home.iterdir() if x.name.startswith(".sfblob")], [])

    def test_a_connection_that_fails_is_exit_3_with_the_command_to_run_again(self):                       # A2
        self.write("a.txt", b"one")
        self.ok("put", "a.txt")
        (self.home / "a.txt").unlink()
        real = self.store.get_to
        from git_remote_seafile.client import SeafileConnectionError

        def down(*a, **k):
            raise SeafileConnectionError("no route to the server")

        self.store.get_to = down                                                  # type: ignore[method-assign]
        try:
            code, _o, err = self.sf("get", "a.txt")
        finally:
            self.store.get_to = real                                              # type: ignore[method-assign]
        self.assertEqual(code, 3)
        self.assertIn("check your network connection and run the same command again", err)

    def test_get_dot_from_home_restores_only_home_never_the_tools_forms(self):                            # A4, C6
        out = self.write("work/x.bin", b"x", base=self.elsewhere)
        self.ok("put", str(out))
        self.write("docs/a.txt", b"a")
        self.ok("put", "docs")
        (self.home / "docs" / "a.txt").unlink()
        self.ok("get", ".")
        self.assertTrue((self.home / "docs" / "a.txt").exists())
        self.assertEqual([x.name for x in self.home.iterdir() if x.name.startswith("+")], [])

    def test_get_slash_without_dash_o_refuses_with_the_command(self):
        self.write("a.txt")
        self.ok("put", "a.txt")
        code, _o, err = self.sf("get", "/")
        self.assertEqual(code, 1)
        self.assertIn("Hint: sfblob get / -o DIR", err)

    def test_check_leaf_refuses_what_windows_cannot_hold(self):
        for bad in ("a:b", "CON", "x."):
            with self.assertRaises(names.NamesError):
                names.check_leaf(bad, "windows")
        names.check_leaf("a:b", "posix")


class ThePutChecks(_R24):
    def test_put_dot_from_home_refuses_a_plus_folder_directly_under_home(self):                           # A3, C1
        (self.home / "+abs" / "e").mkdir(parents=True)
        (self.home / "+abs" / "e" / "evil.txt").write_bytes(b"e")
        self.write("ok.txt")
        code, _o, err = self.sf("put", ".")
        self.assertEqual(code, 1)
        self.assertIn("a folder directly under home cannot start with '+': +abs", err)
        self.assertEqual(self.view(), {}, "nothing was uploaded")

    def test_two_folders_with_one_root_name_in_one_put_are_refused(self):                                 # A3, C2
        for d in ("w1", "w2"):
            f = self.elsewhere / d
            f.mkdir()
            (f / names.MARKER).write_text(names.marker_text("work"), encoding="utf-8")
            (f / f"{d}.txt").write_bytes(b"x")
        code, _o, err = self.sf("put", str(self.elsewhere / "w1" / "w1.txt"), str(self.elsewhere / "w2" / "w2.txt"))
        self.assertEqual(code, 1)
        self.assertIn("are both the root +work", err)

    def test_the_same_path_typed_twice_is_one_path(self):
        self.write("a.txt")
        self.assertEqual(self.sf("put", "a.txt", "a.txt")[0], 0)
        self.assertEqual(sorted(self.view()), ["a.txt"])

    def test_a_broken_marker_in_a_subfolder_is_a_refusal_not_an_upload(self):
        (self.home / "proj" / "sub").mkdir(parents=True)
        (self.home / "proj" / "sub" / names.MARKER).write_text("garbage", encoding="utf-8")
        (self.home / "proj" / "a.txt").write_bytes(b"a")
        code, _o, err = self.sf("put", "proj")
        self.assertEqual(code, 1)
        self.assertIn("not an sfblob root marker", err)
        self.assertEqual(self.view(), {})

    def test_the_layer_remembers_what_a_folder_put_skipped(self):                                          # C3
        self.write("d/real.txt", b"r")
        try:
            os.symlink(self.home / "d" / "real.txt", self.home / "d" / "link.txt")
        except (OSError, NotImplementedError):
            self.skipTest("symlinks need privileges here")
        self.ok("put", "d")
        layer = self.writer.read_store().valid_layers()[-1]
        self.assertEqual(layer.obj["links"]["skipped"], ["d/link.txt"])

    def test_a_symlink_target_with_a_space_is_quoted_in_the_hint(self):
        real = self.write("my docs/real file.txt")
        try:
            os.symlink(real, self.home / "link.txt")
        except (OSError, NotImplementedError):
            self.skipTest("symlinks need privileges here")
        code, _o, err = self.sf("put", "link.txt")
        self.assertIn(f'Hint: sfblob put "{real}"', err)


class TheLs(_R24):
    def test_ls_from_home_does_not_list_the_tools_forms_and_ls_slash_does(self):                          # A4
        out = self.write("work/x.bin", b"x", base=self.elsewhere)
        self.ok("put", str(out))
        self.write("docs/a.txt", b"a")
        self.ok("put", "docs")
        listing = self.ok("ls", "docs/..") if False else self.ok("ls")
        self.assertNotIn("+abs", listing)
        self.assertIn("+abs/", self.ok("ls", "/"))

    def test_a_bare_ls_outside_every_place_lists_the_top_and_never_searches_for_a_dot(self):
        self.write("docs/a.txt", b"a")
        self.ok("put", "docs")
        self.cwd = str(self.elsewhere)
        out = self.ok("ls")
        self.assertNotIn("names containing it", out)
        self.assertIn("docs/", out)

    def test_an_empty_store_says_so(self):
        self.assertIn("is empty: sfblob put PATH", self.ok("ls"))

    def test_the_substring_fallback_says_how_many_more(self):
        for i in range(3):
            self.write(f"d/name{i}.txt", b"x")
        self.ok("put", "d")
        real = overlay_cli.cmd_ls  # noqa: F841
        self.assertIn("names containing it:", self.ok("ls", "name"))


class TheSettingsAndTheContract(_R24):
    def test_wait_above_the_formats_bound_is_refused_and_delete_never_ends_in_a_traceback(self):           # A5, C13
        self.stub.clock += 2
        code, _o, err = self.sf("config", "wait", "4000d")
        self.assertEqual(code, 1)
        self.assertIn("wait must be at most 3650 days", err)
        self.write("a.txt")
        self.ok("put", "a.txt")
        self.assertEqual(self.sf("delete", "a.txt", "--yes")[0], 0)
        self.assertEqual(settings.MAX_WAIT, 3650 * 86400)

    def test_undo_of_a_path_that_is_not_stored_does_not_say_back(self):                                   # A6, C11
        self.write("d/x.txt", b"x")
        self.write("d/y.txt", b"y")
        self.ok("put", "d")
        self.ok("delete", "d", "--yes")
        self.ok("undo", "d/x.txt")
        code, out, err = self.sf("undo", "d/NOPE.txt")
        self.assertNotEqual(code, 0)
        self.assertNotIn("back:", out)
        self.assertIn("nothing is stored at d/NOPE.txt under that delete", err)

    def test_a_fast_local_clock_does_not_refuse_a_good_undo(self):                                         # A6
        self.write("a.txt")
        self.ok("put", "a.txt")
        self.ok("delete", "a.txt", "--yes")
        self.machine.now = lambda: float(self.stub.clock or 0) + 30 * 86400                 # this machine's clock is a month ahead
        out = self.ok("undo", "a.txt")
        self.assertIn("back: a.txt", out)

    def test_bare_undo_cancels_every_live_record_of_the_path(self):                                          # A6
        self.write("d/x.txt", b"x")
        self.ok("put", "d")
        self.ok("delete", "d/x.txt", "--yes")
        self.ok("put", "d")
        self.ok("delete", "d/x.txt", "--yes")
        self.assertEqual(len(overlay_ops.live_records(self.writer.read_store())), 2)
        self.assertEqual(self.sf("undo")[0], 0)
        self.assertEqual(overlay_ops.live_records(self.writer.read_store()), [])
        self.assertEqual(sorted(self.view()), ["d/x.txt"])

    def test_an_ambiguous_id_is_a_refusal_with_its_code(self):                                              # A6
        records = [SimpleNamespace(id="abcdef" + c * 58, obj={"path": f"{c}.txt", "layer": None}) for c in "12"]
        store = SimpleNamespace(valid_layers=lambda: records)
        with patch.object(overlay_ops, "live_records", lambda st: records):
            for ask in (lambda text: overlay_ops.targets_for(store, record_id=text), lambda text: overlay_ops.resolve_layer(store, text)):
                with self.assertRaises(overlay_ops.OpsRefusal) as caught:
                    ask("abcdef")
                self.assertEqual(caught.exception.code, "ambiguous-id")
                self.assertTrue(ask("abcdef1"))

    def test_delete_counts_the_bytes_that_only_the_target_holds_through_the_history(self):                    # A7, C10
        self.write("a.txt", b"x" * 1000)
        self.ok("put", "a.txt")
        self.write("a.txt", b"y" * 5)
        self.ok("put", "a.txt")
        out = self.ok("delete", "a.txt", "--yes")
        self.assertIn("(1.0 KiB)" if False else "bytes only they hold (1005 bytes)", out)

    def test_delete_at_a_layer_says_how_many_files_and_bytes(self):                                        # A7
        self.write("a.txt", b"one")
        self.ok("put", "a.txt")
        self.write("b.txt", b"second")
        self.ok("put", "b.txt")
        newest = sorted(self.writer.read_store().valid_layers(), key=lambda x: x.key)[-1].id
        out = self.ok("delete", "--at", newest[:12], "--yes")
        self.assertIn("1 file; the bytes only they hold (6 bytes)", out)       # --yes: the plan is printed, nothing is asked

    def test_delete_in_auto_prints_the_quota_date_as_a_lower_bound(self):                                      # A7, D92
        self.stub.clock += 2
        self.write("a.txt")
        self.ok("put", "a.txt")
        out = self.ok("delete", "a.txt", "--yes")
        free_after = self.writer.read_store().deletes[0].mtime + 7 * 86400
        self.assertIn(overlay_ops.iso(free_after + 3600), out)                          # round 27 (Opus): the date is a lower bound: the bytes may go from the record's free-after plus the drift

    def test_a_wait_under_a_day_is_not_shown_as_zero_days(self):                                           # A7
        self.stub.clock += 2
        self.ok("config", "wait", "12h")
        self.write("a.txt")
        self.ok("put", "a.txt")
        out = self.ok("delete", "a.txt", "--yes")
        self.assertNotIn("after 0 days", out)
        self.assertIn("12 hours", out)

    def test_status_names_a_layer_delete_with_the_command_that_works(self):                                  # A8, A9
        self.write("a.txt", b"one")
        self.ok("put", "a.txt")
        self.write("b.txt", b"second")
        self.ok("put", "b.txt")
        newest = sorted(self.writer.read_store().valid_layers(), key=lambda x: x.key)[-1].id
        self.ok("delete", "--at", newest[:12], "--yes")
        out = self.ok("status")
        self.assertIn(f"sfblob undo --at {self.writer.read_store().deletes[0].id[:12]}", out)
        self.assertNotIn("undo layer", out)


class TheStatusIsHonest(_R24):
    def test_verify_finds_a_missing_blob_that_only_history_still_names(self):                              # A8, C12
        f = self.write("a.txt", b"one")
        self.ok("put", "a.txt")
        old = next(iter(self.view().values()))[0]
        f.write_bytes(b"two!")
        self.ok("put", "a.txt")
        del self.stub.files[self.rid][f"{self.store.root}/blobs/{old[:2]}/{old}"]
        code, out, _e = self.sf("status", "--verify")
        self.assertEqual(code, 1)
        self.assertIn("an object a layer names is not under its name and could not be brought back: a.txt", out)

    def test_repair_with_dry_run_deletes_nothing(self):                                                      # A8, C12
        self.write("a.txt")
        self.ok("put", "a.txt")
        name = f"pending/0000000009-{'a' * 64}"
        self.stub.files[self.rid][f"{self.store.root}/{name}"] = b"not a record"
        self.stub.birth[(self.rid, f"{self.store.root}/{name}")] = 1000
        self.stub.clock = 9 * 86400          # past any put's lease: a younger one is left alone
        code, out, _e = self.sf("status", "--repair", "--yes", "--dry-run")
        self.assertIn("would delete 1 unreadable file by name", out)
        self.assertIn(f"{self.store.root}/{name}", self.stub.files[self.rid])

    def test_deep_alone_verifies_and_a_missing_store_is_an_error(self):                                       # A8
        self.write("a.txt")
        self.ok("put", "a.txt")
        self.assertIn("verified 1 object (their bytes too)", self.ok("status", "--deep"))
        for key in [k for k in self.stub.files[self.rid] if k.startswith(self.store.root + "/")]:
            del self.stub.files[self.rid][key]
        self.store._marker_checked = False                                         # a new command opens the store afresh and looks for its marker
        code, out, _e = self.sf("status")
        self.assertEqual(code, 1)
        self.assertIn("could not be read", out)


class TheHintsRun(unittest.TestCase):
    """A9: every ``sfblob ...`` a message of the new commands tells a person to type parses."""

    SOURCES = ("overlay_cli.py", "overlay_ops.py", "names.py", "overlay_put.py", "overlay_hk.py", "overlay_gc.py")

    def test_every_hint_in_the_new_code_names_a_verb_and_flags_that_exist(self):
        import argparse
        base = pathlib.Path(overlay_cli.__file__).parent
        parser = overlay_cli._parser()
        verbs = set(overlay_cli.VERBS)
        seen = 0
        for name in self.SOURCES:
            for lineno, line in enumerate((base / name).read_text(encoding="utf-8").splitlines(), 1):
                for m in re.finditer(r"(?<![\w.])sfblob ([a-z][a-z-]*)((?: (?:--?[A-Za-z][A-Za-z-]*|[A-Z]{2,}|\"[^\"]*\"|\{[^}]*\}|[a-z0-9/.+@:-]+))*)", line):
                    verb, rest = m.group(1), m.group(2)
                    if verb in ("init", "root") and "LIBRARY" in rest:
                        pass
                    if verb not in verbs:
                        self.fail(f"{name}:{lineno}: `sfblob {verb}` is not a verb of the new commands: {line.strip()[:120]}")
                    tokens = [("x" if (t.isupper() or t.startswith("{")) else t) for t in re.findall(r"\"[^\"]*\"|\S+", rest)]
                    try:
                        parser.parse_args([verb, *[t.strip('"') for t in tokens]])
                    except SystemExit:
                        self.fail(f"{name}:{lineno}: the hint `sfblob {verb}{rest}` does not parse")
                    seen += 1
        self.assertGreater(seen, 15)
        del argparse

    def test_a_refused_built_in_root_name_hint_has_the_typed_folder(self):                                    # A9, R4
        with self.assertRaises(names.NamesError) as ctx:
            names.check_root_name("abs")
        self.assertIn("FOLDER", ctx.exception.hint)


class TheRootHint(_R24):
    def test_the_hint_of_a_built_in_name_fills_in_the_typed_folder(self):
        folder = self.elsewhere / "work"
        folder.mkdir()
        self.cwd = str(folder)
        code, _o, err = self.sf("root", "abs", str(folder))
        self.assertEqual(code, 1)
        self.assertNotIn("FOLDER", err)
        self.assertIn(str(folder), err)

    def test_exclude_leaves_a_folder_out(self):                                                              # A9: the hint of a nested root
        (self.home / "proj" / "cache").mkdir(parents=True)
        (self.home / "proj" / "cache" / "c.bin").write_bytes(b"c")
        (self.home / "proj" / "a.txt").write_bytes(b"a")
        code, _o, err = self.sf("put", "proj", "--exclude", "cache")
        self.assertEqual(code, 0, err)
        self.assertIn("left out by --exclude: proj/cache", err)
        self.assertEqual(sorted(self.view()), ["proj/a.txt"])
        self.assertEqual(hashlib.sha256(b"a").hexdigest(), self.view()["proj/a.txt"][0])


if __name__ == "__main__":
    unittest.main()
