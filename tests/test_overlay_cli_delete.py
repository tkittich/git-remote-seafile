"""``delete`` and ``undo`` through the overlay commands (git_remote_seafile/blob/overlay_cli.py, overlay_ops.py; draft 12 section 7).  Run with ``unittest``, not pytest."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import pathlib
import posixpath
import sys
import tempfile
import unittest
from collections.abc import Callable
from unittest import mock
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import cooldown  # noqa: E402
from test_overlay_cli import ADDRESS, _Cli  # noqa: E402

from git_remote_seafile.client import SeafileClient  # noqa: E402
from git_remote_seafile.blob import cache as cache_mod, cli_common, freshness, overlay_cli, proof, store  # noqa: E402
from git_remote_seafile.blob import overlay_ops  # noqa: E402
from git_remote_seafile.blob import overlay_put as op  # noqa: E402


class TheDeleteAndUndo(_Cli):
    def setUp(self) -> None:
        super().setUp()
        self.ok("init", ADDRESS)
        self.asked: "list[str]" = []
        self.answer = True
        self.machine.confirm = lambda q: (self.asked.append(q), self.answer)[1]

    def put(self, rel: str, data: bytes = b"data") -> pathlib.Path:
        f = self.write(rel, data)
        self.ok("put", rel)
        return f

    def view(self) -> "dict[str, tuple]":
        return self.writer.read_store().view_entries()

    def test_delete_asks_once_hides_the_path_and_names_the_undo_command_and_date(self):
        self.put("docs/a.txt", b"12345")
        out = self.ok("delete", "docs/a.txt")
        self.assertEqual(len(self.asked), 1)
        self.assertIn("the bytes only they hold (5 bytes)", self.asked[0], "the plan is the question, printed once")
        self.assertIn("deleted docs/a.txt; undo until ", out)
        self.assertIn("sfblob undo docs/a.txt", out)
        self.assertIn("nothing is freed by itself: `sfblob free` frees the space, from", out)
        code, _o, err = self.sf("get", "docs/a.txt")
        self.assertEqual(code, 1)
        self.assertIn("is not in the store", err)

    def test_a_declined_question_changes_nothing_and_no_terminal_needs_yes(self):
        self.put("a.txt")
        self.answer = False
        code, _o, err = self.sf("delete", "a.txt")
        self.assertEqual(code, 1)
        self.assertIn("nothing was changed", err)
        self.assertEqual(sorted(self.view()), ["a.txt"])
        self.machine.confirm = None
        code, _o, err = self.sf("delete", "a.txt")
        self.assertIn("Hint: run it again with --yes", err)
        self.assertEqual(self.sf("delete", "a.txt", "--yes")[0], 0)

    def test_a_file_put_into_the_folder_while_the_question_is_open_is_not_deleted(self):
        self.put("docs/a.txt")

        def answer(_question):
            self.put("docs/b.txt", b"arrived meanwhile")
            return True

        self.machine.confirm = answer
        code, _o, err = self.sf("delete", "docs")
        self.assertEqual(code, 1)
        self.assertIn("changed while the question was open", err)
        self.assertEqual(sorted(self.view()), ["docs/a.txt", "docs/b.txt"])

    def test_r05_delete_refuses_when_wait_shortens_or_hidden_object_is_added_during_confirm(self):
        self.put("docs/a.txt", b"three")

        def shorten_wait(_question):
            self.ok("config", "wait", "2h")
            return True

        self.machine.confirm = shorten_wait
        code, _o, err = self.sf("delete", "docs/a.txt")
        self.assertEqual(code, 1)
        self.assertIn("changed while the question was open", err)

        self.ok("config", "wait", "7d")

        def swap_and_restore(_question):
            self.put("docs/a.txt", b"twenty-five-bytes-hidden!")
            self.put("docs/a.txt", b"three")
            return True

        self.machine.confirm = swap_and_restore
        code, _o, err = self.sf("delete", "docs/a.txt")
        self.assertEqual(code, 1)
        self.assertIn("changed while the question was open", err)

    def test_undo_brings_it_back_and_get_restores_it(self):
        f = self.put("docs/a.txt", b"back to life")
        f.unlink()
        self.ok("delete", "docs/a.txt")
        out = self.ok("undo", "docs/a.txt")
        self.assertIn("back: docs/a.txt (1 file)", out)
        self.ok("get", "docs/a.txt")
        self.assertEqual(f.read_bytes(), b"back to life")

    def test_undo_of_a_file_whose_stored_contents_are_gone_does_not_say_it_is_back(self):
        """Opus review 2026-12-26: "back", exit 0, of a name over nothing."""
        self.put("docs/a.txt", b"vanishing")
        self.ok("delete", "docs/a.txt")
        for name in [n for n in self.stub.files[self.rid] if "/blobs/" in n]:
            del self.stub.files[self.rid][name]
            self.stub.touch(self.rid, name)
        code, out, err = self.sf("undo", "docs/a.txt")
        self.assertEqual(code, 1, out + err)
        self.assertNotIn("back:", out)
        self.assertIn("stored contents of 1 file are gone", err)

    def test_r11_undo_at_layer_checks_that_layers_blob_not_newer_visible_blob(self):
        self.put("docs/a.txt", b"alpha")
        layer_a = self.writer.read_store().valid_layers()[-1].id
        self.put("docs/a.txt", b"newer")
        self.ok("delete", "--at", layer_a, "--yes")
        alpha_sha = hashlib.sha256(b"alpha").hexdigest()
        for name in [n for n in self.stub.files[self.rid] if n.endswith("/" + alpha_sha)]:
            del self.stub.files[self.rid][name]
            self.stub.touch(self.rid, name)
        code, out, err = self.sf("undo", "--at", layer_a)
        self.assertEqual(code, 1, out + err)
        self.assertNotIn("back:", out)
        self.assertIn("stored contents of 1 file are gone", err)

    def test_undo_that_brings_back_part_of_a_folder_exits_1(self):
        self.put("d/a.txt", b"stays")
        self.put("d/b.txt", b"goes")
        self.ok("delete", "d", "--yes")
        digest = hashlib.sha256(b"goes").hexdigest()
        for name in [n for n in self.stub.files[self.rid] if n.endswith("/" + digest)]:
            del self.stub.files[self.rid][name]
            self.stub.touch(self.rid, name)
        code, out, err = self.sf("undo", "d")
        self.assertEqual(code, 1, out + err)
        self.assertIn("back: d (1 file)", out)

    def test_undo_that_cannot_look_for_the_bytes_says_nothing_is_back(self):
        self.put("docs/a.txt", b"unknown")
        self.ok("delete", "docs/a.txt")
        with patch.object(store.Store, "lacking", side_effect=store.StoreError("no answer")):
            code, out, err = self.sf("undo", "docs/a.txt")
        self.assertEqual(code, 1, out + err)
        self.assertNotIn("back:", out)
        self.assertIn("could not be checked", err)

    def test_a_bare_undo_takes_the_latest_delete_and_says_so(self):
        self.put("a.txt")
        self.put("b.txt")
        self.ok("delete", "a.txt")
        self.ok("delete", "b.txt")
        code, _out, err = self.sf("undo")
        self.assertEqual(code, 0, err)
        self.assertIn("undoing the latest delete (b.txt)", err)
        self.assertEqual(sorted(self.view()), ["b.txt"])

    def test_an_undo_after_the_window_says_so_and_writes_nothing(self):
        self.put("a.txt")
        self.ok("delete", "a.txt")
        files = set(self.stub.files[self.rid])
        self.stub.clock += 7 * 86400 + 10
        code, _o, err = self.sf("undo", "a.txt")
        self.assertEqual(code, 1)
        self.assertIn("deleted too long ago to undo", err)
        self.assertEqual(set(self.stub.files[self.rid]), files)

    def test_an_undo_listed_after_its_deadline_counts_for_nobody_and_is_removed(self):
        self.put("a.txt")
        self.ok("delete", "a.txt")
        targets = overlay_ops.targets_for(self.writer.read_store(), name="a.txt")
        real = self.writer.write_record

        def slow(kind, obj):
            written = real(kind, obj)
            self.stub.clock = int(obj["expires"]) + 5                           # the file was listed after the deadline
            return dataclasses.replace(written, listed=self.stub.clock)

        self.writer.write_record = slow                                          # type: ignore[method-assign]
        res = overlay_ops.undo(self.writer, targets, machine="m1")
        self.assertTrue(res[0].late)
        self.assertEqual([k for k in self.stub.files[self.rid] if k.endswith(".undo")], [], "the late undo record is removed by exact name")

    def test_undo_of_a_file_under_a_deleted_folder_brings_back_only_that_file(self):
        self.write("d/x.txt", b"x")
        self.write("d/y.txt", b"y")
        self.ok("put", "d")
        self.ok("delete", "d")
        self.ok("undo", "d/x.txt")
        self.assertEqual(sorted(self.view()), ["d/x.txt"])

    def test_undo_of_a_folder_whose_files_were_deleted_one_by_one_names_them(self):
        self.put("d/x.txt")
        self.ok("delete", "d/x.txt")
        code, _o, err = self.sf("undo", "d")
        self.assertEqual(code, 1)
        self.assertIn("deleted below it: d/x.txt", err)
        self.assertIn("Hint: sfblob undo d/x.txt", err)

    def test_two_records_of_one_path_are_both_cancelled_by_one_undo(self):
        self.put("a.txt")
        self.ok("delete", "a.txt")
        self.put("a.txt", b"second")
        self.ok("delete", "a.txt")
        self.assertEqual(len(overlay_ops.live_records(self.writer.read_store())), 2)
        self.ok("undo", "a.txt")
        self.assertEqual(overlay_ops.live_records(self.writer.read_store()), [])
        self.assertEqual(sorted(self.view()), ["a.txt"])

    def test_delete_at_a_layer_falls_back_to_what_is_older_and_undo_at_brings_it_back(self):
        self.put("a.txt", b"one")
        self.put("a.txt", b"second")
        newest = sorted(self.writer.read_store().valid_layers(), key=lambda x: x.key)[-1].id
        out = self.ok("delete", "--at", newest[:12])
        self.assertIn(f"sfblob undo --at {newest[:12]}", out)
        self.assertEqual(self.view()["a.txt"][0], hashlib.sha256(b"one").hexdigest())
        self.ok("undo", "--at", newest[:12])
        self.assertEqual(self.view()["a.txt"][0], hashlib.sha256(b"second").hexdigest())

    def test_a_path_that_is_not_stored_and_a_whole_place_are_refused(self):
        self.put("a.txt")
        code, _o, err = self.sf("delete", "nope.txt")
        self.assertEqual(code, 1)
        self.assertIn("is not in the store", err)
        code, _o, err = self.sf("delete", ".")
        self.assertIn("top of a place", err)

    def test_undo_says_back_only_of_what_get_can_read(self):
        """Scan of 2026-12-26: a numbered copy and an unfinished upload begin with the hash too, and ``get`` reads neither."""
        files = self.stub.files[self.rid]
        self.put("docs/a.txt", b"one one")
        self.put("docs/b.txt", b"two two")
        key = next(k for k in files if "/blobs/" in k and files[k] == b"one one")
        for suffix in (" (1)", ".part-0a1b2c3d"):
            with self.subTest(suffix):
                self.ok("delete", "docs")
                files[key + suffix] = files.pop(key)
                self.stub.listing_cache.clear()
                code, out, err = self.sf("undo", "docs")
                self.assertEqual(code, 1)
                self.assertIn("back: docs (1 file)", out)
                self.assertIn("docs/a.txt", err)
                files[key] = files.pop(key + suffix)
                self.stub.listing_cache.clear()

    def test_a_layer_whose_folder_cannot_be_listed_is_not_called_not_stored(self):
        """Third review: it was taken for a write that did not land, written again, and then "nothing was stored" was said of files that were there."""
        real = op.OverlayWriter._entries

        def entries(writer, folder):
            if folder.startswith("layers") and any("/layers/" in k for k in self.stub.files[self.rid]):
                raise freshness.NotFresh("the folder was listed a moment ago and is gone")
            return real(writer, folder)

        self.write("docs/n.txt", b"new contents")
        with patch.object(op.OverlayWriter, "_entries", entries):
            code, out, err = self.sf("put", "docs/n.txt")
        self.assertNotEqual(code, 0)
        self.assertNotIn("nothing was stored", out + err)
        self.assertEqual(len([k for k in self.stub.files[self.rid] if "/layers/" in k]), 1, "written once")
        self.assertIn("n.txt", self.ok("ls", "docs"))

    def test_undo_says_back_of_a_tombstone_because_get_brings_it_back(self):
        files = self.stub.files[self.rid]
        self.put("docs/a.txt", b"one one")
        key = next(k for k in files if "/blobs/" in k and files[k] == b"one one")
        self.ok("delete", "docs/a.txt")
        files[key + ".gc-0123456789abcdef00"] = files.pop(key)
        self.stub.listing_cache.clear()
        self.assertIn("back: docs/a.txt", self.ok("undo", "docs/a.txt"))
        self.ok("get", "docs/a.txt", "-o", str(self.work / "again.txt"))

    def test_one_not_found_for_the_folder_just_written_to_does_not_fail_the_put(self):
        """It was "run it again" (W478), with the pending file left behind; twice in a row the file is written again, and what may be there is cleaned up."""
        real = op.OverlayWriter._entries
        for misses in (1, 2):
            with self.subTest(misses):
                left = [misses]

                def entries(writer, folder, left=left):
                    if folder == "pending" and left[0]:
                        left[0] -= 1
                        raise freshness.NotFresh("the folder was listed a moment ago and is gone")
                    return real(writer, folder)

                self.write("docs/n.txt", b"new contents %d" % misses)
                with patch.object(op.OverlayWriter, "_entries", entries):
                    self.ok("put", "docs/n.txt")
                self.assertEqual(left, [0])
                self.assertEqual([k for k in self.stub.files[self.rid] if "/pending/" in k], [])

    def test_ls_deleted_lists_the_records_with_their_undo_dates(self):
        self.put("a.txt")
        self.assertIn("nothing deleted can be undone", self.ok("ls", "--deleted"))
        self.ok("delete", "a.txt")
        out = self.ok("ls", "--deleted")
        self.assertIn("a.txt  deleted ", out)
        self.assertIn("undo until ", out)

    def test_two_files_with_the_same_bytes_free_nothing_when_one_is_deleted(self):
        self.put("a.txt", b"same")
        self.put("b.txt", b"same")
        self.ok("delete", "a.txt")
        self.assertIn("the bytes only they hold (0 bytes)", self.asked[0])

    def test_delete_in_json_names_the_record_and_both_dates(self):
        self.put("a.txt")
        code, out, _e = self.sf("delete", "a.txt", "--yes", "--json")
        doc = json.loads(out)
        self.assertEqual((code, doc["ok"], doc["deleted"][0]["target"]), (0, True, "a.txt"))
        self.assertEqual(doc["deleted"][0]["free_after"] - doc["deleted"][0]["undo_until"], 3600)

    def test_an_older_delete_past_its_window_does_not_fail_an_undo_that_worked(self):
        """Real server drill, round 23: the path had been deleted long ago too; the new delete is undone and the old record is only a note."""
        self.put("a.txt", b"first")
        self.ok("delete", "a.txt")
        self.stub.clock += 7 * 86400 + 10
        self.put("a.txt", b"second")
        self.ok("delete", "a.txt")
        listing = self.ok("ls", "--deleted")
        self.assertNotIn("undo window ended", listing)                      # a delete whose window is over is not restorable: it is not listed
        self.assertIn("undo until", listing)
        code, out, err = self.sf("undo", "a.txt")
        self.assertEqual(code, 0, err)
        self.assertIn("back: a.txt", out)
        self.assertIn("an older delete of a.txt was past its undo window", err)

    def test_a_delete_then_put_again_shows_the_new_file_and_the_old_delete_stays_live_for_the_old_bytes(self):
        self.put("a.txt", b"old")
        self.ok("delete", "a.txt")
        self.put("a.txt", b"new")
        self.assertEqual(self.view()["a.txt"][0], hashlib.sha256(b"new").hexdigest())


class TwoNamesThatDifferByCase(_Cli):
    def test_the_one_that_is_typed_is_meant(self):
        """W713: on a disk that ignores case ``docs/A.txt`` was read as the ``docs/a.txt`` that lies there, and that one, stored too, was deleted."""
        self.assertEqual(self.sf("init", ADDRESS)[0], 0)
        writer = op.OverlayWriter(self.store, "linux")
        one, two = self.write("one", b"1", base=self.elsewhere), self.write("two", b"22", base=self.elsewhere)
        writer.put([op.FileSpec("docs/A.txt", one, 1), op.FileSpec("docs/a.txt", two, 1)])
        self.write("docs/a.txt", b"22")
        self.assertEqual(self.sf("delete", "--yes", "docs/A.txt")[0], 0)
        self.assertEqual(sorted(writer.read_store().view()), ["docs/a.txt"])
        self.assertEqual(self.sf("undo", "docs/A.txt")[0], 0)
        self.assertEqual(sorted(writer.read_store().view()), ["docs/A.txt", "docs/a.txt"])
        if sys.platform == "win32":
            self.assertEqual(self.sf("delete", "--yes", "DOCS/a.txt")[0], 0)          # stored nowhere as it is typed: the file on the disk says which
            self.assertEqual(sorted(writer.read_store().view()), ["docs/A.txt"])


    def test_a_link_to_the_other_spelling_is_what_it_leads_to(self):
        """W776: ``put Docs/f`` through a link ``Docs -> docs`` stored ``docs/f``, and ``get Docs/f`` gave back an older ``Docs/f`` as proved."""
        self.assertEqual(self.sf("init", ADDRESS)[0], 0)
        op.OverlayWriter(self.store, "linux").put([op.FileSpec("Docs/f", self.write("one", b"OLD", base=self.elsewhere), 1)])
        self.write("docs/f", b"NEW work")
        try:
            os.symlink("docs", self.home / "Docs")
        except OSError:
            self.skipTest("no links, or a disk that takes both names for one")
        self.ok("put", "Docs/f")
        (self.home / "docs/f").unlink()
        self.ok("get", "Docs/f")
        self.assertEqual((self.home / "docs/f").read_bytes(), b"NEW work")
        self.ok("get", "--overwrite", "Docs")
        self.assertEqual((self.home / "docs/f").read_bytes(), b"NEW work")
        self.assertEqual(self.sf("delete", "--yes", "Docs/f")[0], 0)
        self.assertEqual(sorted(op.OverlayWriter(self.store, "linux").read_store().view()), ["Docs/f"])

    def test_no_name_through_a_link_is_the_one_that_is_typed(self):
        """W776, without a link on the disk: the rule itself, on every system."""
        self.write("docs/a.txt")
        machine = self.machine
        self.assertEqual(cli_common.as_typed(machine, "DOCS/a.txt", "docs/a.txt"), "DOCS/a.txt")
        for link in ("DOCS", "docs"):
            with self.subTest(link), patch.object(cli_common.names, "is_link_or_junction", lambda path, link=link: path.name == link):
                self.assertIsNone(cli_common.as_typed(machine, f"{link}/a.txt", "docs/a.txt" if link == "DOCS" else "DOCS/a.txt"))
        if sys.platform != "win32":
            with patch.object(cli_common.names, "is_link_or_junction", lambda path: path.name == "l"):
                self.assertIsNone(cli_common.as_typed(machine, "l/../DOCS/a.txt", "docs/a.txt"))

    @unittest.skipUnless(sys.platform == "win32", "only Windows reads these names as another file")
    def test_a_dot_a_blank_or_a_short_name_is_the_stored_one_that_is_typed(self):
        """W766: ``docs/a.txt.`` (put on Linux) was read as the ``docs/a.txt`` on the disk, and that one was deleted."""
        self.assertEqual(self.sf("init", ADDRESS)[0], 0)
        writer = op.OverlayWriter(self.store, "linux")
        source = self.write("one", b"1", base=self.elsewhere)
        pairs = {"docs/a.txt.": "docs/a.txt", "docs/b.txt ": "docs/b.txt", "docs./c.txt": "docs/c.txt", "docs/longfi~1.txt": "docs/longfilename.txt"}
        writer.put([op.FileSpec(name, source, 1) for name in (*pairs, *pairs.values())])
        for name in pairs.values():
            self.write(name, b"1")
        for typed, other in pairs.items():
            with self.subTest(typed):
                self.assertEqual(self.sf("delete", "--yes", typed)[0], 0)
                self.assertNotIn(typed, writer.read_store().view())
                self.assertIn(other, writer.read_store().view())
                self.assertIn("1 file, 1 byte", self.ok("ls", "--history", typed))
                self.assertEqual(self.sf("undo", typed)[0], 0)
                self.assertIn(typed, writer.read_store().view())
        self.assertEqual(self.sf("delete", "--yes", "docs/a.txt")[0], 0)
        self.assertEqual(self.sf("delete", "--yes", "docs/a.txt.")[0], 0)
        self.assertEqual(self.sf("undo", "docs/a.txt")[0], 0)
        for typed in ("docs/a.txt.", "docs/a.txt. ", "docs/...", "docs/ "):          # W792: stored nowhere (any more) as it is typed: never the one beside it, or the folder
            with self.subTest(typed):
                self.sf("delete", "--yes", typed)
                before = writer.read_store().view()
                self.assertNotEqual(self.sf("delete", "--yes", typed)[0], 0)
                self.assertNotEqual(self.sf("get", typed, "--overwrite")[0], 0)
                self.assertNotEqual(self.sf("get", typed, "-o", "out")[0], 0)
                self.assertEqual(writer.read_store().view(), before)
                self.assertLess(set(pairs.values()), {*before, "docs"})

    def test_a_short_name_is_read_but_not_deleted(self):
        """W792: with nothing stored under the short name it is the long-named file, as it always was; only a ``delete`` wants the whole name."""
        self.assertEqual(self.sf("init", ADDRESS)[0], 0)
        writer = op.OverlayWriter(self.store, "linux")
        writer.put([op.FileSpec("docs/longfilename.txt", self.write("docs/longfilename.txt", b"1"), 1)])
        if not (self.home / "docs/longfi~1.txt").exists():
            self.skipTest("this volume makes no short names")
        self.assertIn("longfilename", self.ok("ls", "docs/longfi~1.txt"))
        self.ok("get", "docs/longfi~1.txt", "-o", "out.txt")
        code, out, err = self.sf("delete", "--yes", "docs/longfi~1.txt")
        self.assertNotEqual(code, 0)
        self.assertIn("is a short name of docs/longfilename.txt", out + err)
        self.assertIn("docs/longfilename.txt", writer.read_store().view())
        self.write("docs/longfilename.txt", b"never stored")
        self.assertNotEqual(self.sf("get", "docs/longfi~1.txt", "--overwrite")[0], 0)
        self.assertEqual((self.home / "docs/longfilename.txt").read_bytes(), b"never stored")
        import _winapi
        _winapi.CreateJunction(str(self.home / "docs"), str(self.home / "jl"))
        writer.put([op.FileSpec("docs/longfi~1.txt", self.write("n", b"2", base=self.elsewhere), 1)])
        self.assertNotEqual(self.sf("delete", "--yes", "jl/longfi~1.txt")[0], 0)          # through a link the word cannot be read as it was typed
        self.assertIn("docs/longfilename.txt", writer.read_store().view())

    def test_a_short_name_with_o_replaces_nothing(self):
        """W804: ``-o`` went past the check: the long-named file in the folder was replaced, by its own older bytes or by those of the short-named one."""
        self.assertEqual(self.sf("init", ADDRESS)[0], 0)
        writer = op.OverlayWriter(self.store, "linux")
        writer.put([op.FileSpec("docs/longfilename.txt", self.write("one", b"1", base=self.elsewhere), 1), op.FileSpec("docs/longfi~1.txt", self.write("two", b"2", base=self.elsewhere), 1)])
        self.write("docs/longfilename.txt", b"never stored")
        if not (self.home / "docs/longfi~1.txt").exists():
            self.skipTest("this volume makes no short names")
        self.assertNotEqual(self.sf("get", "docs/longfi~1.txt", "-o", "docs/longfi~1.txt", "--overwrite")[0], 0)
        self.assertNotEqual(self.sf("get", "docs/longfi~1.txt", "-o", "docs", "--overwrite")[0], 0)
        self.assertEqual(self.sf("delete", "--yes", "docs/longfi~1.txt")[0], 0)
        self.assertNotEqual(self.sf("get", "docs/longfi~1.txt", "-o", "docs", "--overwrite")[0], 0)
        self.assertEqual((self.home / "docs/longfilename.txt").read_bytes(), b"never stored")
        self.ok("get", "docs/longfilename.txt", "-o", "docs", "--overwrite")
        self.assertEqual((self.home / "docs/longfilename.txt").read_bytes(), b"1")

    def test_a_link_with_a_digit_after_a_tilde_is_no_short_name(self):
        """W804: ``jd~1x/a.txt`` was called a short name of ``docs/a.txt``."""
        if os.name != "nt":
            self.skipTest("Windows junctions")
        import _winapi
        self.assertEqual(self.sf("init", ADDRESS)[0], 0)
        self.write("docs/a.txt", b"1")
        self.ok("put", "docs")
        _winapi.CreateJunction(str(self.home / "docs"), str(self.home / "jd~1x"))
        self.ok("get", "jd~1x/a.txt", "--overwrite")
        self.ok("delete", "--yes", "jd~1x/a.txt")

    def test_a_link_has_a_short_name_too(self):
        """W816: the exception made for ``jd~1x`` let the short name of a link through: a ``delete`` of a stored ``LONGJU~1/x.txt`` hid ``docs/x.txt``, and a ``get`` replaced it."""
        if os.name != "nt":
            self.skipTest("Windows junctions")
        import _winapi
        self.assertEqual(self.sf("init", ADDRESS)[0], 0)
        self.write("docs/x.txt", b"1")
        self.ok("put", "docs")
        _winapi.CreateJunction(str(self.home / "docs"), str(self.home / "long junction name"))
        if not (self.home / "LONGJU~1").exists():
            self.skipTest("this volume makes no short names")
        writer = op.OverlayWriter(self.store, "linux")
        writer.put([op.FileSpec("LONGJU~1/x.txt", self.write("n", b"2", base=self.elsewhere), 1)])
        self.write("docs/x.txt", b"never stored")
        self.assertNotEqual(self.sf("delete", "--yes", "LONGJU~1/x.txt")[0], 0)
        self.assertNotEqual(self.sf("get", "LONGJU~1/x.txt", "--overwrite")[0], 0)
        self.assertNotEqual(self.sf("get", "LONGJU~1", "--overwrite")[0], 0)
        self.assertEqual((self.home / "docs/x.txt").read_bytes(), b"never stored")
        self.assertIn("docs/x.txt", writer.read_store().view())

    def test_a_short_name_outside_home(self):
        """W817: another machine stored ``+abs/.../longfi~1.txt``: the same ``delete`` a second time hid this machine's ``longfilename.txt``, and a ``get`` replaced it."""
        self.assertEqual(self.sf("init", ADDRESS)[0], 0)
        own = self.write("long folder name/longfilename.txt", b"1", base=self.elsewhere)
        folder = self.elsewhere / "long folder name"
        if not (folder / "longfi~1.txt").exists():
            self.skipTest("this volume makes no short names")
        self.ok("put", str(folder))
        writer = op.OverlayWriter(self.store, "linux")
        name = next(n for n in writer.read_store().view() if n.endswith("/longfilename.txt"))
        above = name[:-len("long folder name/longfilename.txt")]
        for part, typed in ((above + "long folder name/longfi~1.txt", folder / "longfi~1.txt"), (above + "longfo~1/longfilename.txt", self.elsewhere / "longfo~1" / "longfilename.txt")):
            with self.subTest(part):
                writer.put([op.FileSpec(part, self.write("n", b"2", base=self.elsewhere), 1)])
                own.write_bytes(b"never stored")
                self.sf("delete", "--yes", str(typed))
                self.assertIn(name, writer.read_store().view())
                self.assertNotEqual(self.sf("delete", "--yes", str(typed))[0], 0)
                self.assertNotEqual(self.sf("get", str(typed), "--overwrite")[0], 0)
                self.assertIn(name, writer.read_store().view())
                self.assertEqual(own.read_bytes(), b"never stored")

    def test_a_folder_above_may_be_typed_by_its_short_name(self):
        """The check of W792: %TEMP% often holds one (``C:\\Users\\RUNNER~1``), and outside home and roots every such path was refused."""
        self.assertEqual(self.sf("init", ADDRESS)[0], 0)
        self.write("a long folder/work/f.txt", b"1", base=self.elsewhere)
        short = self.elsewhere / "ALONGF~1"
        if not short.exists():
            self.skipTest("this volume makes no short names")
        self.ok("put", str(self.elsewhere / "a long folder"))
        with mock.patch.object(tempfile, "gettempdir", lambda: str(short / "work")):
            self.ok("delete", "--yes", str(short / "work" / "f.txt"))
        self.ok("root", "wk", str(self.elsewhere / "a long folder"))
        self.ok("put", str(self.elsewhere / "a long folder"))
        self.ok("delete", "--yes", str(short / "work" / "f.txt"))

    def test_a_dotted_name_is_the_one_of_this_folder_and_not_of_home(self):
        """The check of W792: with nothing beside it on this disk, ``delete a.txt.`` typed in ``docs`` deleted the ``a.txt.`` of home."""
        self.assertEqual(self.sf("init", ADDRESS)[0], 0)
        writer = op.OverlayWriter(self.store, "linux")
        both = [("a.txt.", b"home"), ("docs/a.txt.", b"in docs"), ("d./x", b"home"), ("docs/d./x", b"in docs")]
        writer.put([op.FileSpec(name, self.write(f"n{n}", data, base=self.elsewhere), 1) for n, (name, data) in enumerate(both)])
        self.write("docs/other", b"1")
        self.cwd = str(self.home / "docs")
        self.ok("get", "a.txt.", "-o", "out")
        self.assertEqual((self.home / "docs/out").read_bytes(), b"in docs")
        for typed, home in (("a.txt.", "a.txt."), ("./a.txt.", "a.txt."), ("d.", "d./x")):
            with self.subTest(typed):
                self.assertEqual(self.sf("delete", "--yes", typed)[0], 0)
                self.assertIn(home, writer.read_store().view())
                self.assertNotIn(f"docs/{home}", writer.read_store().view())
                self.assertEqual(self.sf("undo", typed)[0], 0)
                self.assertIn(f"docs/{home}", writer.read_store().view())

    def test_the_one_that_is_typed_is_meant_by_undo_and_by_the_history_too(self):
        """W724: seen from its own folder the name was read in the spelling of the disk only: `undo` brought the other file back, and the history was the other's."""
        self.assertEqual(self.sf("init", ADDRESS)[0], 0)
        writer = op.OverlayWriter(self.store, "linux")
        one, two = self.write("one", b"1", base=self.elsewhere), self.write("two", b"22", base=self.elsewhere)
        writer.put([op.FileSpec("docs/A.txt", one, 1)])
        writer.put([op.FileSpec("docs/a.txt", two, 1)])
        self.write("docs/a.txt", b"22")
        self.cwd = str(self.home / "docs")
        listed = self.ok("ls", "--history", "A.txt")
        self.assertIn("1 file, 1 byte", listed)
        self.assertNotIn("2 bytes", listed)
        for name in ("docs/A.txt", "docs/a.txt"):
            self.assertEqual(self.sf("delete", "--yes", name)[0], 0)
        self.assertEqual(self.sf("undo", "A.txt")[0], 0)
        self.assertEqual(sorted(writer.read_store().view()), ["docs/A.txt"])


    def test_a_path_typed_through_a_link_that_has_no_name_itself_is_the_one_it_leads_to(self):
        """W730: ``/c`` for ``/mnt/c`` in WSL: what was stored by that path was "not in the store" when it was typed so again."""
        machine = mock.Mock(home="/home/me", flavor="posix", wsl_mounts={"/mnt/c": "c"}, cwd=lambda: "/home/me", realpath=lambda path: path)
        with mock.patch.object(cli_common.os, "path", posixpath):
            self.assertIsNone(cli_common.as_typed(machine, "/c/Users/me/a.txt", "+abs/c/Users/me/a.txt"))


class TheTopOfAPlace(_Cli):
    def test_delete_of_a_whole_drive_or_share_is_refused_and_a_posix_file_at_the_top_is_not_a_place(self):
        """Round 27 (Gemini C2): after the A11 change ``_is_place("+abs/e")`` was False and ``delete +abs/e`` removed every file stored from that drive."""
        from git_remote_seafile.blob import overlay_cli
        for name in ("", "+abs", "+abs/e", "+abs/unc", "+abs/unc/host", "+abs/unc/host/share", "+work"):
            self.assertTrue(overlay_cli._is_place(name), name)
        for name in ("+abs/foo.txt", "+abs/e/x", "+abs/unc/host/share/x", "+work/x", "docs", "docs/a.txt"):
            self.assertFalse(overlay_cli._is_place(name), name)


class TheProvedDelete(_Cli):
    """D82/D109 (round 27): ``delete`` reads the store again after it wrote, and never prints "deleted" for a path a layer listed before the record still shows."""

    def _stale(self, times: int):
        """Make the first *times* delete records stale: just before each is written, another machine puts the same path (a layer with a higher ``seq``, listed before the record)."""
        real = type(self.writer).write_record
        left = {"n": times}
        other = self.work / "other.txt"

        def write_record(w, kind, rec):
            if kind == "delete" and left["n"] > 0:
                left["n"] -= 1
                for i in range(2):                                       # two layers: the second has a ``seq`` above the record's, whatever the ids say
                    other.write_bytes(b"another machine's version %d.%d" % (left["n"], i))
                    self.writer.put([op.FileSpec("a.txt", other, 1)])
                self.stub.clock += 5                                     # the record is listed a few seconds after those layers (the same second would be a tie: the next test)
            return real(w, kind, rec)
        type(self.writer).write_record = write_record                    # type: ignore[method-assign,assignment]
        self.addCleanup(setattr, type(self.writer), "write_record", real)

    def test_a_clean_delete_writes_one_record_and_says_deleted(self):
        self.ok("init", ADDRESS)
        self.write("a.txt", b"one")
        self.ok("put", "a.txt")
        out = self.ok("delete", "a.txt", "--yes")
        self.assertIn("deleted a.txt", out)
        self.assertEqual(len(self.writer.read_store().deletes), 1)

    def test_a_path_another_machine_stored_meanwhile_is_left_and_deleting_again_hides_it(self):
        """A second record written unasked hid, and later freed, what another machine had been told is stored (W592)."""
        self.ok("init", ADDRESS)
        self.write("a.txt", b"one")
        self.ok("put", "a.txt")
        self._stale(1)
        code, out, err = self.sf("delete", "a.txt", "--yes")
        self.assertEqual(code, 1, out + err)
        self.assertIn("NOT deleted: another machine changed a.txt while this command ran", out)
        self.assertNotIn("deleted a.txt;", out)
        self.assertIn("a.txt", self.writer.read_store().view())
        self.assertEqual(len(self.writer.read_store().deletes), 1)
        self.stub.clock += 5
        self.assertIn("deleted a.txt;", self.ok("delete", "a.txt", "--yes"))
        self.assertNotIn("a.txt", self.writer.read_store().view())

    def _while_it_runs(self, act: "Callable[[], object]", *extra: str, before: bool) -> "tuple[int, str]":
        """``delete d`` and what it says; another machine does *act* right before its record is written, or right after."""
        real = type(self.writer).write_record

        def write(w, kind, rec):
            if kind != "delete":
                return real(w, kind, rec)
            self.stub.clock += 5
            if before:
                act()
                self.stub.clock += 5
            done = real(w, kind, rec)
            if not before:
                self.stub.clock += 5
                act()
            return done
        with patch.object(type(self.writer), "write_record", write):
            code, out, err = self.sf("delete", "d", "--yes", *extra)
        self.stub.clock += 5
        return code, err + out

    def test_of_a_folder_of_which_part_still_shows_says_that_the_rest_is_hidden(self):
        """"NOT deleted" of a folder all of whose other files were hidden, and freed a week later."""
        other = op.OverlayWriter(self.store, "m2")
        src = self.work / "other"

        def put(times: int, data: bytes = b"x") -> None:
            for n in range(times):
                src.write_bytes(data + b" %d" % n)
                self.assertTrue(other.put([op.FileSpec("d/f0.txt", src, 1)]).stored)
        for before, act, why in ((True, lambda: put(2), "changed what still shows"), (False, lambda: self.sf("undo", "d/f0.txt"), "undid part of the delete")):
            with self.subTest(why):
                self.setUp()
                other = op.OverlayWriter(self.store, "m2")
                src = self.work / "other"
                self.ok("init", ADDRESS)
                for n in range(3):
                    self.write(f"d/f{n}.txt", b"%d" % n)
                self.ok("put", "d")
                code, out = self._while_it_runs(act, before=before)
                self.assertEqual(code, 1, out)
                self.assertIn("deleted in part: 2 files of d are hidden, and 1 file still shows (first: d/f0.txt)", out)
                self.assertIn(why, out)
                self.assertIn("sfblob undo d", out)
                self.assertNotIn("NOT deleted", out)
                self.assertEqual(set(self.writer.read_store().view()), {"d/f0.txt"})
                self.ok("undo", "d")
                self.assertEqual(len(self.writer.read_store().view()), 3)
        code, out = self._while_it_runs(lambda: self.sf("undo", "d/f0.txt"), "--json", before=False)
        said, = json.loads(out)["deleted"]
        self.assertEqual((code, said["still_shown"], said["also_hidden"]), (1, ["d/f0.txt"], []))

    def test_names_a_file_stored_after_the_plan_was_printed(self):
        self.ok("init", ADDRESS)
        self.write("d/a.txt", b"old")
        self.ok("put", "d")
        other, src, real = op.OverlayWriter(self.store, "m2"), self.work / "other", overlay_ops.delete

        def late(*args, **kw):
            self.stub.clock += 5
            src.write_bytes(b"precious")
            self.assertTrue(other.put([op.FileSpec("d/x.txt", src, 1)]).stored)
            self.stub.clock += 5
            return real(*args, **kw)
        with patch.object(overlay_ops, "delete", late):
            code, out, err = self.sf("delete", "d", "--yes")
        self.assertEqual(code, 1, out + err)
        self.assertIn("it also hides 1 file that another machine stored or brought back while this command ran (first: d/x.txt)", out)

    def test_that_hides_what_another_machine_stored_meanwhile_says_which(self):
        self.ok("init", ADDRESS)
        other, src = op.OverlayWriter(self.store, "m2"), self.work / "other"
        for n in range(40):          # the ids decide which of the two wins
            self.write("d/a.txt", b"old %d" % n)
            self.ok("put", "d")

            def act(n: int = n) -> None:
                src.write_bytes(b"new %d" % n)
                self.assertTrue(other.put([op.FileSpec("d/a.txt", src, 1)]).stored)
            code, out = self._while_it_runs(act, before=True)
            self.assertEqual(code, 1, out)
            if "it also hides" in out:
                break
            self.assertIn("NOT deleted: another machine changed d", out)
        self.assertIn("it also hides 1 file that another machine stored or brought back while this command ran (first: d/a.txt)", out)
        self.assertIn("sfblob undo d/a.txt", out)
        self.ok("undo", "d/a.txt")
        self.assertEqual(self.writer.read_store().view()["d/a.txt"], hashlib.sha256(b"new %d" % n).hexdigest())

    def test_another_machines_later_put_is_not_deleted_again(self):
        self.ok("init", ADDRESS)
        self.write("a.txt", b"one")
        self.ok("put", "a.txt")
        real = type(self.writer).write_record
        other = self.work / "later.txt"
        other.write_bytes(b"put after the delete record")

        def write_record(w, kind, rec):
            out = real(w, kind, rec)
            if kind == "delete":
                self.stub.clock += 5
                self.writer.put([op.FileSpec("a.txt", other, 1)])         # listed AFTER the record: meant to show
            return out
        type(self.writer).write_record = write_record                    # type: ignore[method-assign,assignment]
        self.addCleanup(setattr, type(self.writer), "write_record", real)
        out = self.ok("delete", "a.txt", "--yes")
        self.assertIn("deleted a.txt", out)
        self.assertEqual(len(self.writer.read_store().deletes), 1, "a put that landed after the record is not a stale read: no second record")
        self.assertIn("a.txt", self.writer.read_store().view())

    def test_a_put_listed_in_the_same_second_as_the_record_is_not_hidden_by_the_retry(self):
        """Round 28 (Opus 2): a tie cannot be told from a stale read, and a retry must never hide another machine's newer put."""
        self.ok("init", ADDRESS)
        self.write("a.txt", b"one")
        self.ok("put", "a.txt")
        real = type(self.writer).write_record
        other = self.work / "same-second.txt"
        other.write_bytes(b"put in the same second")

        def write_record(w, kind, rec):
            out = real(w, kind, rec)
            if kind == "delete":
                for i in range(2):
                    other.write_bytes(b"put in the same second %d" % i)
                    self.writer.put([op.FileSpec("a.txt", other, 1)])   # no clock step: listed in the record's second, with a higher seq
            return out
        type(self.writer).write_record = write_record                    # type: ignore[method-assign,assignment]
        self.addCleanup(setattr, type(self.writer), "write_record", real)
        code, out, err = self.sf("delete", "a.txt", "--yes")
        self.assertEqual(code, 1, out + err)                             # round 28 (DeepSeek A28-1): the tie is not claimed as deleted either
        self.assertIn("NOT confirmed", out)
        self.assertNotIn("deleted a.txt;", out)
        self.assertEqual(len(self.writer.read_store().deletes), 1, "no second record")
        self.assertIn("a.txt", self.writer.read_store().view())

    def test_a_stale_proof_read_does_not_make_a_hidden_path_NOT_deleted(self):
        """Round 28 (Opus 3): the proof reads through a proved root; a plain read that lags is not what it judges by."""
        from git_remote_seafile.blob import freshness
        self.ok("init", ADDRESS)
        self.write("a.txt", b"one")
        self.ok("put", "a.txt")
        calls = {"n": 0}
        real_proved = overlay_ops.proved_read

        def flaky(writer, tries=3, witnesses=()):
            calls["n"] += 1
            if calls["n"] == 1:
                raise freshness.NotFresh("a replica lags")
            return real_proved(writer, tries, witnesses)
        overlay_ops.proved_read = flaky
        self.addCleanup(setattr, overlay_ops, "proved_read", real_proved)
        code, out, err = self.sf("delete", "a.txt", "--yes")
        self.assertEqual(code, 1, out + err)                              # not proved is not "deleted" (round 34, Gemini D7); nor "NOT deleted"
        self.assertNotIn("NOT deleted", out)
        self.assertIn("NOT confirmed: the delete of", out)
        self.assertNotIn("a.txt", self.writer.read_store().view())

    def test_a_proved_read_that_does_not_list_our_own_record_is_not_believed(self):
        """Round 28 (Gemini 2.1): a consistent lagging replica passes every id check; the record we wrote must be in what we read."""
        from git_remote_seafile.blob import freshness
        self.ok("init", ADDRESS)
        self.write("a.txt", b"one")
        self.ok("put", "a.txt")
        real_read = type(self.writer).read_proved
        state = {"calls": 0}

        def lagging(w, root):
            st = real_read(w, root)
            state["calls"] += 1
            if state["calls"] <= proof.STALL_TRIES:                      # every try of the proved read is from before the write: it has no delete record
                st.deletes = []
            return st
        type(self.writer).read_proved = lagging                          # type: ignore[method-assign]
        self.addCleanup(setattr, type(self.writer), "read_proved", real_read)
        with cooldown.faked_sleep():
            code, out, err = self.sf("delete", "a.txt", "--yes")
        self.assertEqual(code, 1, out + err)                              # not proved is not "deleted" (round 34, Gemini D7); nor "NOT deleted"
        self.assertNotIn("NOT deleted", out)
        self.assertIn("NOT confirmed: the delete of", out)
        self.assertEqual(len(self.writer.read_store().deletes), 1, "no spurious second record on a replica that merely lags")
        del freshness

    def test_a_concurrent_undo_is_not_deleted_again_by_the_retry(self):
        """Round 28 (Gemini 2.3): a layer the record outranks that shows because an undo cancelled it is the person's choice, not a stale read."""
        self.ok("init", ADDRESS)
        self.write("a.txt", b"one")
        self.ok("put", "a.txt")
        real = type(self.writer).write_record
        me = self

        def write_record(w, kind, rec):
            out = real(w, kind, rec)
            if kind == "delete" and not getattr(me, "_undone", False):
                me._undone = True
                me.stub.clock += 3
                me.sf("undo", "a.txt")                                    # another machine undoes it before the proof reads
            return out
        type(self.writer).write_record = write_record                    # type: ignore[method-assign,assignment]
        self.addCleanup(setattr, type(self.writer), "write_record", real)
        code, out, err = self.sf("delete", "a.txt", "--yes")
        self.assertEqual((code, err), (1, ""))
        self.assertIn("NOT deleted: the delete of a.txt was undone while this command ran", out)
        self.assertEqual(len(self.writer.read_store().deletes), 1, "no second delete record: the undo stands")
        self.assertIn("a.txt", self.writer.read_store().view())

    def test_a_stale_layer_under_a_later_put_does_not_make_the_retry_hide_the_later_put(self):
        """Round 28 (Gemini 2.2): the path is shown by a put listed after the record; a retry would hide it."""
        self.ok("init", ADDRESS)
        self.write("a.txt", b"one")
        self.ok("put", "a.txt")
        self._stale(1)                                                   # two layers with a higher seq, listed before the record
        real = type(self.writer).write_record
        other = self.work / "later2.txt"

        def write_record(w, kind, rec):
            out = real(w, kind, rec)
            if kind == "delete":
                self.stub.clock += 10
                other.write_bytes(b"keep: put ten seconds after the record")
                self.writer.put([op.FileSpec("a.txt", other, 1)])
            return out
        type(self.writer).write_record = write_record                    # type: ignore[method-assign,assignment]
        self.addCleanup(setattr, type(self.writer), "write_record", real)
        code, out, err = self.sf("delete", "a.txt", "--yes")
        self.assertEqual(len(self.writer.read_store().deletes), 1, "no overshooting second record")
        self.assertIn("a.txt", self.writer.read_store().view())


class AnUndoListedLate(_Cli):
    def test_it_still_keeps_the_bytes_when_free_runs(self):
        """A re-upload or a sync gives the file a new time; the undo then counts for no reading, but it was written, so nothing is freed on its account."""
        self.ok("init", ADDRESS)
        self.stub.faults["keep_days"] = -1
        self.ok("config", "wait", "2h")
        self.write("a.txt", b"the file the user took back")
        self.ok("put", "a.txt")
        sha = hashlib.sha256(b"the file the user took back").hexdigest()
        blob = next(k for k in self.stub.files[self.rid] if k.endswith("/" + sha))
        self.stub.clock += 2
        self.ok("delete", "a.txt", "--yes")
        self.stub.clock += 2
        self.ok("undo", "a.txt")
        self.assertIn("a.txt", self.writer.read_store().view_entries())
        undo = next(k for k in self.stub.files[self.rid] if "/undos/" in k or "/deletes/" in k and self.writer.read_store().undos[0].id in k)
        self.stub.clock += 30 * 86400
        self.stub.mtimes[(self.rid, undo)] = self.stub.clock
        self.stub.touch(self.rid, undo)
        self.stub.clock += 2
        self.sf("free")
        self.assertIn(blob, self.stub.files[self.rid])
        code, out, err = self.sf("status")
        self.assertIn("what they name is not shown, and is kept", err)


class ALayerListedLate(_Cli):
    def test_free_keeps_the_files_of_a_layer_that_was_copied_or_synced(self):
        """Nobody deleted anything: one layer file got a new time.  A machine with no memory of it freed everything only that layer named."""
        self.ok("init", ADDRESS)
        self.stub.faults["keep_days"] = -1
        self.write("a.txt", b"an older file")
        self.ok("put", "a.txt")
        self.stub.clock += 2
        before = set(self.stub.files[self.rid])
        self.write("precious.txt", b"never deleted by anyone")
        self.ok("put", "precious.txt")
        layer = next(k for k in set(self.stub.files[self.rid]) - before if "/layers/" in k)
        sha = hashlib.sha256(b"never deleted by anyone").hexdigest()
        blob = next(k for k in self.stub.files[self.rid] if k.endswith("/" + sha))
        self.stub.clock += 30 * 86400
        self.stub.mtimes[(self.rid, layer)] = self.stub.clock
        self.stub.touch(self.rid, layer)
        self.stub.clock += 2
        cold_store = store.Store(SeafileClient(server_url=self.stub.base_url, token="t"), self.rid, self.store.root,
                                 cache_mod.Cache(self.work / "cache2"))
        cold = overlay_cli.Machine(home=str(self.home), config_dir=self.work / "cfg2", cache_dir=self.work / "cache2",
                                   cwd=lambda: self.cwd, env={}, label="m2", open_store=lambda address: cold_store, now=self.now)
        self.sf("init", ADDRESS, machine=cold)
        code, out, err = self.sf("free", machine=cold)
        self.assertIn(blob, self.stub.files[self.rid], out + err)


class APartialDeleteOrUndo(_Cli):
    def setUp(self) -> None:
        super().setUp()
        self.ok("init", ADDRESS)
        self.machine.confirm = lambda q: True
        for name in ("x.txt", "y.txt"):
            self.write(name, name.encode())
            self.ok("put", name)

    def failing(self, nth: int) -> None:
        """The *nth* ``delete``/``undo`` record written from here fails."""
        real, seen = type(self.writer).write_record, []

        def write_record(w, kind, rec):
            if kind in ("delete", "undo"):
                seen.append(kind)
                if len(seen) == nth:
                    raise store.StoreError("the write failed")
            return real(w, kind, rec)

        type(self.writer).write_record = write_record                    # type: ignore[method-assign,assignment]
        self.addCleanup(setattr, type(self.writer), "write_record", real)

    def test_a_delete_that_fails_partway_says_what_it_already_deleted(self):
        """W387: only the error was printed, while the first path was hidden and its undo window running."""
        self.failing(2)
        code, out, err = self.sf("delete", "x.txt", "y.txt", "--yes")
        self.assertNotEqual(code, 0, out)
        self.assertIn("deleted before this failed: x.txt", out + err)

    def test_an_undo_whose_second_copy_fails_has_still_brought_the_file_back(self):
        """W388."""
        self.ok("delete", "x.txt", "--yes")
        self.failing(2)
        code, out, err = self.sf("undo", "x.txt")
        self.assertEqual(code, 0, out + err)
        self.assertIn("is back; the second copy", out + err)
        self.assertIn("x.txt", self.writer.read_store().view_entries())


class AnUndoOfAFolderWithEarlierDeletes(_Cli):
    def test_it_says_what_is_still_hidden_under_it(self):
        """W399: "back: p (1 file)", and not a word that ``p/a`` is still hidden."""
        self.ok("init", ADDRESS)
        self.machine.confirm = lambda q: True
        for name in ("p/a", "p/b"):
            self.write(name, name.encode())
        self.ok("put", "p")
        self.ok("delete", "p/a", "--yes")
        self.ok("delete", "p", "--yes")
        code, out, err = self.sf("undo", "p")
        self.assertEqual(code, 0, err)
        self.assertIn("made under it earlier still stands (first: p/a)", out + err)

    def test_lengthened_delete_wait_between_prompt_and_delete_is_honored(self):
        self.ok("init", ADDRESS)
        self.write("a.txt", b"alpha")
        self.ok("put", "a.txt")
        self.machine.confirm = lambda q: True
        from git_remote_seafile.blob import cli_change

        real_ask = cli_change._ask_to_delete

        def lengthen_during_prompt(m, writer, *args, **kwargs):
            writer.write_record("setting", {"v": 1, "kind": "setting", "nonce": writer.token(), "seq": writer.read_store().next_seq(), "name": "wait", "value": 30 * 86400, "machine": m.label})
            return real_ask(m, writer, *args, **kwargs)

        with unittest.mock.patch.object(cli_change, "_ask_to_delete", lengthen_during_prompt):
            code, out, err = self.sf("--json", "delete", "a.txt")
        self.assertEqual(code, 0, out + err)
        doc = json.loads(out)
        d = doc["deleted"][0]
        rec = next(r for r in self.writer.read_store().deletes if r.id == d["record"])
        self.assertEqual(rec.obj["wait"], 30 * 86400)


if __name__ == "__main__":
    unittest.main()
