"""W303: a layer that is lost or damaged locked an sfblob store for ever.  ``status --repair`` records it as lost (a ``lost`` setting naming its id): reading and
writing go on, **nothing is freed while it is not back**, and a layer that returns is simply read again.  Run with ``unittest``, not pytest."""

from __future__ import annotations

import pathlib
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_overlay_cli import ADDRESS, _Cli  # noqa: E402
from git_remote_seafile.blob import cli_status, overlay_ops  # noqa: E402
from git_remote_seafile.blob import format_v1 as fmt  # noqa: E402


class LostLayer(_Cli):
    """Three layers: ``docs/`` (two files), ``only.txt``, and a new ``docs/a``; the middle one is the one that goes."""

    def setUp(self) -> None:
        super().setUp()
        self.ok("init", ADDRESS)
        self.write("docs/a", b"one")
        self.write("docs/b", b"bee")
        self.ok("put", "docs")
        before = set(self.layers())
        self.write("only.txt", b"only in this layer")
        self.ok("put", "only.txt")
        (self.middle,) = set(self.layers()) - before
        self.write("docs/a", b"two")
        self.ok("put", "docs")

    # -- helpers ----------------------------------------------------------------------------------------------------------------------------------
    def files(self) -> "dict[str, bytes]":
        return self.stub.files[self.rid]

    def layers(self) -> "list[str]":
        return [k for k in self.files() if "/layers/" in k]

    def lose(self, key: str) -> "tuple[bytes, object]":
        saved = (self.files().pop(key), self.stub.birth.pop((self.rid, key), None))
        self.stub.touch(self.rid, key)
        return saved

    def bring_back(self, key: str, saved: "tuple[bytes, object]") -> None:
        """As a restore from the library's history does: the same bytes, listed at the same time."""
        self.files()[key] = saved[0]
        if saved[1] is not None:
            self.stub.birth[(self.rid, key)] = saved[1]
        self.stub.touch(self.rid, key)

    def stored(self, data: bytes) -> bool:
        return data in self.files().values()

    def recorded(self) -> "set[str]":
        return self.writer.read_store().given_up()

    def locked(self) -> bool:
        code, out, err = self.sf("delete", "docs/b", "--yes")
        return code != 0 and "incomplete" in out + err

    def test_the_loss_of_the_layer_just_put_is_noticed(self):
        """W366: the machine that made a layer did not remember it until it had read the store again."""
        self.machine.cache_dir = self.work / "meta"
        before = set(self.layers())
        self.write("late.txt", b"the newest put")
        self.ok("put", "late.txt")
        (newest,) = set(self.layers()) - before
        self.lose(newest)
        self.assertTrue(self.locked())

    # -- the way out ------------------------------------------------------------------------------------------------------------------------------
    def test_a_lost_parent_is_recorded_and_the_store_works_again(self):
        self.lose(self.middle)
        self.assertTrue(self.locked())
        out = self.ok("status", "--repair", "--yes")
        self.assertIn("recorded 1 layer as lost", out)
        self.ok("delete", "docs/b", "--yes")
        self.write("new.txt", b"new")
        self.ok("put", "new.txt")
        code, out, err = self.sf("ls")
        self.assertEqual(code, 0, out + err)
        self.assertIn("new.txt", out)
        self.assertNotIn("only.txt", out)
        self.assertIn("recorded as lost", out + err)
        self.ok("status")

    def test_nothing_is_freed_and_a_layer_that_returns_is_read_again(self):
        saved = self.lose(self.middle)
        self.ok("status", "--repair", "--yes")
        self.ok("delete", "docs", "--yes")
        self.stub.clock = (self.stub.clock or 1000) + 400 * 86400          # long after every wait
        code, out, err = self.sf("free")
        self.assertNotEqual(code, 0, out + err)
        self.assertIn("lost", out + err)
        self.assertTrue(self.stored(b"only in this layer") and self.stored(b"one"))
        self.assertNotIn("`sfblob free` frees them", self.ok("status"))
        self.bring_back(self.middle, saved)
        code, out, err = self.sf("ls")
        self.assertIn("only.txt", out)
        self.assertNotIn("recorded as lost", out + err)
        self.ok("free")
        self.assertTrue(self.stored(b"only in this layer"), "the returned layer's object is still there after freeing")

    def test_a_damaged_parent_is_recorded_and_deleted_after_one_question(self):
        self.files()[self.middle] = self.files()[self.middle][:-1]
        self.stub.touch(self.rid, self.middle)
        out = self.ok("status", "--repair", "--yes")
        self.assertNotIn(self.middle, self.files())
        self.assertEqual(len(self.recorded()), 1)
        self.assertIn("recorded 1 layer as lost", out)
        self.ok("delete", "docs/b", "--yes")

    def test_a_lost_layer_uploaded_again_by_hand_is_still_a_way_out(self):
        saved = self.lose(self.middle)
        self.stub.clock = (self.stub.clock or 1000) + 400 * 86400
        self.files()[self.middle] = saved[0]          # listed now: late, so no reader counts it
        self.stub.touch(self.rid, self.middle)
        self.assertTrue(self.locked())
        self.ok("status", "--repair", "--yes")
        self.ok("delete", "docs/b", "--yes")

    def test_a_copied_store_records_nothing(self):
        self.machine.cache_dir = self.work / "meta"
        self.ok("status")          # a machine that remembers the layers has something it could record
        later = (self.stub.clock or 1000) + 400 * 86400
        for key in self.layers():
            self.stub.birth[(self.rid, key)] = later
            self.stub.touch(self.rid, key)
        self.stub.clock = later + 100
        code, out, err = self.sf("status", "--repair", "--yes")
        self.assertNotEqual(code, 0)
        self.assertIn("copied or synced", out + err)
        self.assertEqual(self.recorded(), set())

    def test_a_vanished_newest_layer_is_left_to_accept_revert(self):
        """It looks the same as a library put back on purpose, and recording it would stop freeing for good."""
        self.machine.cache_dir = self.work / "meta"
        self.ok("status")          # this machine has seen all three
        newest = sorted(self.layers(), key=lambda k: k.rsplit("/", 1)[-1])[-1]
        self.lose(newest)
        code, out, err = self.sf("status", "--repair", "--yes")
        self.assertIn("--accept-revert", out + err)
        self.assertEqual(self.recorded(), set())
        self.ok("status", "--accept-revert", "--yes")
        self.write("docs/a", b"three")
        self.ok("put", "docs")
        self.ok("delete", "docs/b", "--yes")

    def test_a_stray_file_stops_freeing_only_and_the_repair_says_where_to_delete_it(self):
        for folder in ("layers", "deletes"):
            key = self.middle.split("/layers/")[0] + f"/{folder}/desktop.ini"
            self.files()[key] = b"[x]\n"
            self.stub.touch(self.rid, key)
            self.ok("delete", "docs/b", "--yes")
            self.ok("undo", "docs/b")
            code, out, err = self.sf("status", "--repair", "--yes")
            self.assertIn("web interface", out + err)
            self.assertIn(key, self.files(), "a file that is not ours is never deleted")
            with self.assertRaises(overlay_ops.OpsRefusal):          # nor does it let a pin go
                overlay_ops.require_known_format(self.writer.read_store(), for_freeing=True)
            code, out, err = self.sf("free")
            self.assertNotEqual(code, 0, out + err)
            del self.files()[key]
            self.stub.touch(self.rid, key)

    def cut_the_newest(self) -> None:
        """One no later layer is built on: only the record says it is gone, so these two hold only if the record itself stops freeing."""
        self.machine.cache_dir = self.work / "meta"
        self.ok("status")
        newest = sorted(self.layers(), key=lambda k: k.rsplit("/", 1)[-1])[-1]
        self.files()[newest] = self.files()[newest][:-1]
        self.stub.touch(self.rid, newest)
        self.ok("status", "--repair", "--yes")
        self.assertEqual(len(self.recorded()), 1)

    def test_a_recorded_newest_layer_stops_free(self):
        self.cut_the_newest()
        code, out, err = self.sf("free")
        self.assertNotEqual(code, 0, out + err)
        self.assertIn("recorded as lost", out + err)

    def test_a_pin_is_not_released_while_a_layer_is_lost(self):
        self.cut_the_newest()
        st = self.writer.read_store()
        overlay_ops.require_known_format(st)
        with self.assertRaises(overlay_ops.OpsRefusal):
            overlay_ops.require_known_format(st, for_freeing=True)

    def test_an_unreadable_delete_record_stops_a_change(self):
        self.ok("delete", "only.txt", "--yes")
        key = next(k for k in self.files() if "/deletes/" in k)
        self.files()[key] = self.files()[key][:-1]
        self.stub.touch(self.rid, key)
        self.assertTrue(self.locked())


    # -- what the fresh review found --------------------------------------------------------------------------------------------------------------
    def test_an_older_version_cannot_write_or_free_after_a_loss_is_recorded(self):
        """0.12.0rc12 does not know the ``lost`` setting and would free with the layer away: ``needs`` makes it read the store as a later version's."""
        self.lose(self.middle)
        self.ok("status", "--repair", "--yes")
        with patch.object(fmt, "KNOWN_NEEDS", set()):
            self.assertTrue(self.writer.read_store().too_new)

    def test_two_lost_layers_one_built_only_on_the_other(self):
        self.machine.cache_dir = self.work / "meta"
        self.write("c.txt", b"sea")
        self.ok("put", "c.txt")
        self.ok("status")
        in_order = sorted(self.layers(), key=lambda k: k.rsplit("/", 1)[-1])
        for key in in_order[1:3]:
            self.lose(key)
        self.ok("status", "--repair", "--yes")
        self.assertEqual(len(self.recorded()), 2)
        self.ok("delete", "docs/b", "--yes")

    def test_a_renamed_copy_is_not_recorded_as_lost(self):
        renamed = self.middle + " (SFConflict a@b 2026)"
        self.files()[renamed] = self.files().pop(self.middle)
        self.stub.touch(self.rid, self.middle)
        code, out, err = self.sf("status", "--repair", "--yes")
        self.assertIn("rename it back", out + err)
        self.assertNotIn("Delete it", out + err)
        self.assertEqual(self.recorded(), set())

    def test_a_damaged_file_that_reads_on_the_second_look_is_not_recorded(self):
        self.files()[self.middle] = self.files()[self.middle][:-1]
        self.stub.touch(self.rid, self.middle)
        with patch.object(cli_status, "_still_unreadable", lambda writer, found: "it reads now"):
            _code, out, err = self.sf("status", "--repair", "--yes")
        self.assertIn("it reads now", out + err)
        self.assertEqual(self.recorded(), set())
        self.assertIn(self.middle, self.files())

    def test_nothing_promises_freeing_while_a_layer_is_lost(self):
        self.lose(self.middle)
        self.ok("status", "--repair", "--yes")
        out = self.ok("delete", "docs", "--yes")
        self.assertNotIn("frees the space", out)
        self.assertIn("nothing is freed", out)
        self.assertNotIn("quota back", self.ok("status"))

    def test_ls_of_a_file_says_no_space_that_a_delete_would_not_free(self):
        self.cut_the_newest()
        kept = sorted(self.writer.read_store().view_entries())[0]
        self.assertNotIn("frees", self.ok("ls", kept))

    def test_a_repair_run_again_does_not_ask_for_a_recorded_layer_to_be_put_again(self):
        data = self.files()[self.middle][:-1]
        self.files()[self.middle] = data
        self.stub.touch(self.rid, self.middle)
        with patch.object(cli_status, "_delete_by_name", side_effect=KeyboardInterrupt):
            try:
                self.sf("status", "--repair", "--yes")
            except KeyboardInterrupt:
                pass
        code, out, err = self.sf("status", "--repair", "--yes")
        self.assertNotIn("recent put", out + err)
        self.assertNotIn(self.middle, self.files())
        self.assertEqual(len([x for x in self.writer.read_store().settings if x.obj["name"] == "lost"]), 1, "not recorded twice")


    # -- what the second review found -----------------------------------------------------------------------------------------------------------
    def test_a_delete_while_a_layer_is_lost_says_it_covers_what_that_layer_holds(self):
        self.lose(self.middle)
        self.ok("status", "--repair", "--yes")
        out = self.ok("delete", "docs", "--yes")
        self.assertIn("only a lost layer holds", out)

    def test_a_file_that_reads_on_the_second_look_proves_no_loss_for_the_others(self):
        self.machine.cache_dir = self.work / "meta"
        self.ok("status")
        newest = sorted(self.layers(), key=lambda k: k.rsplit("/", 1)[-1])[-1]
        self.lose(newest)
        self.files()[self.middle] = self.files()[self.middle][:-1]
        self.stub.touch(self.rid, self.middle)
        with patch.object(cli_status, "_still_unreadable", lambda writer, found: "it reads now"):
            _code, out, err = self.sf("status", "--repair", "--yes")
        self.assertIn("it reads now", out + err)
        self.assertEqual(self.recorded(), set())
        self.assertIn(self.middle, self.files())

    def test_a_layer_only_this_machine_remembers_is_marked_as_perhaps_removed_on_purpose(self):
        self.machine.cache_dir = self.work / "meta"
        self.ok("status")
        first, _middle, newest = sorted(self.layers(), key=lambda k: k.rsplit("/", 1)[-1])
        self.lose(first)          # the middle one is built on it: proved
        self.lose(newest)         # nothing is built on it: only this machine remembers it
        out = "".join(self.sf("status", "--repair", "--dry-run")[1:])
        self.assertEqual(out.count("removed it on purpose"), 1, out)

    def test_a_copy_of_a_recorded_layer_is_to_be_renamed_back(self):
        data, listed = self.lose(self.middle)
        self.ok("status", "--repair", "--yes")
        renamed = self.middle + " (SFConflict a@b 2026)"
        self.files()[renamed] = data
        self.stub.touch(self.rid, renamed)
        code, out, err = self.sf("status", "--repair", "--yes")
        self.assertIn("rename it back", out + err)
        self.assertNotIn("Delete it", out + err)

    def test_a_late_layer_is_not_said_to_be_absent(self):
        self.stub.clock = (self.stub.clock or 1000) + 400 * 86400
        self.stub.birth[(self.rid, self.middle)] = self.stub.clock
        self.stub.touch(self.rid, self.middle)
        code, out, err = self.sf("status", "--repair", "--yes")
        self.assertIn("listed too late to count", out + err)
        self.assertNotIn("is not there", out + err)

    def test_the_dry_run_records_no_more_than_the_real_run(self):
        self.files()[self.middle] = self.files()[self.middle][:-1]
        self.stub.touch(self.rid, self.middle)
        with patch.object(cli_status, "_still_unreadable", lambda writer, found: "it downloads short"):
            code, out, err = self.sf("status", "--repair", "--dry-run")
        self.assertNotIn("record 1 layer", out + err)

    # -- W313: a damaged layer nothing is built on -----------------------------------------------------------------------------------------------
    def test_a_damaged_newest_layer_is_recorded_so_what_it_named_is_not_freed(self):
        newest = sorted(self.layers(), key=lambda k: k.rsplit("/", 1)[-1])[-1]
        data, listed = self.files()[newest], self.stub.birth.get((self.rid, newest))
        self.files()[newest] = data[:-1]
        self.stub.touch(self.rid, newest)
        out = self.ok("status", "--repair", "--yes")
        self.assertIn("is damaged", out)
        self.assertIn("recent put", out)
        self.assertEqual(len(self.recorded()), 1)
        self.assertNotIn(newest, self.files())
        self.ok("delete", "docs", "--yes")
        self.stub.clock = (self.stub.clock or 1000) + 400 * 86400
        code, out, err = self.sf("free")
        self.assertNotEqual(code, 0, out + err)
        self.assertTrue(self.stored(b"two"), "what only the damaged layer named is still there")
        self.bring_back(newest, (data, listed))
        self.assertEqual(self.writer.read_store().lost_layers(), set())
        self.assertNotIn("recorded as lost", "".join(self.sf("ls")[1:]))

    # -- what the third review found: the repair deletes no layer it has not recorded --------------------------------------------------------------
    def newest(self) -> str:
        return sorted(self.layers(), key=lambda k: k.rsplit("/", 1)[-1])[-1]

    def damage(self, key: str) -> None:
        self.files()[key] = self.files()[key][:-1]
        self.stub.touch(self.rid, key)

    def test_a_damaged_pending_file_of_a_put_that_may_still_run_stays(self):
        """W353: the repair deleted it, ``free`` then deleted the objects under the put, and the put said stored."""
        key = f"{self.store.root}/pending/0000009999-{'a' * 64}"
        self.files()[key] = b"\x00 damaged"
        self.stub.touch(self.rid, key)
        out = self.sf("status", "--repair", "--yes")[1]
        self.assertIn("(a put may still be running under it: run this again after ", out)
        self.assertIn("nothing else to repair now", out)
        self.assertIn(key, self.files())
        self.stub.clock += 9 * 86400
        self.sf("status", "--repair", "--yes")
        self.assertNotIn(key, self.files())

    def test_a_layer_that_was_not_recorded_is_not_deleted(self):
        """The first look can be a short transfer: nothing is recorded then, so the file has to stay."""
        key = self.newest()
        self.damage(key)
        looks = iter(["it downloads short"])
        with patch.object(cli_status, "_still_unreadable", lambda writer, found: next(looks, "")):
            out = self.sf("status", "--repair", "--yes")[1]
        self.assertIn("(not recorded as lost: run `sfblob status --repair` again)", out)
        self.assertIn(key, self.files())
        self.ok("status", "--repair", "--yes")
        self.assertNotIn(key, self.files())
        self.assertEqual(len(self.recorded()), 1)

    def test_a_damaged_layer_with_a_copy_is_recorded_and_the_copy_is_to_be_renamed_back(self):
        key = self.newest()
        renamed = key + " (SFConflict a@b 2026)"
        self.files()[renamed] = self.files()[key]
        self.stub.touch(self.rid, renamed)
        self.damage(key)
        code, out, err = self.sf("status", "--repair", "--yes")
        self.assertIn("rename it back", out + err)
        self.assertNotIn("Delete it", out + err)
        self.assertEqual(len(self.recorded()), 1)

    def test_the_only_copy_of_a_newest_layer_is_not_to_be_deleted(self):
        """Nothing is built on it and no machine remembers it: it is still a record."""
        key = self.newest()
        self.files()[key + " (SFConflict a@b 2026)"] = self.files().pop(key)
        self.stub.touch(self.rid, key)
        code, out, err = self.sf("status", "--repair", "--yes")
        self.assertIn("rename it back", out + err)
        self.assertNotIn("Delete it", out + err)

    def test_a_damaged_layer_that_was_already_dismissed_is_just_deleted(self):
        key = self.newest()
        self.stub.clock = (self.stub.clock or 1000) + 400 * 86400
        self.stub.birth[(self.rid, key)] = self.stub.clock
        self.stub.touch(self.rid, key)
        self.assertIn("dismissed", self.ok("status", "--repair", "--yes"))
        self.damage(key)
        self.ok("status", "--repair", "--yes")
        self.assertNotIn(key, self.files())
        self.assertEqual(self.recorded(), set())

    def test_deleting_a_damaged_setting_says_it_may_have_recorded_a_loss(self):
        key = self.newest()
        self.damage(key)
        self.ok("status", "--repair", "--yes")
        setting = next(k for k in self.files() if "/settings/" in k and b'"lost"' in self.files()[k])
        self.damage(setting)
        self.assertIn("may have recorded a lost layer", self.ok("status", "--repair", "--yes"))

    def test_a_copy_of_a_layer_that_is_still_there_may_be_deleted(self):
        """Its original is at its own name (here dismissed), so there is nothing to rename it to."""
        key = self.newest()
        self.stub.clock = (self.stub.clock or 1000) + 400 * 86400
        self.stub.birth[(self.rid, key)] = self.stub.clock
        self.stub.touch(self.rid, key)
        self.ok("status", "--repair", "--yes")
        self.files()[key + " (SFConflict a@b 2026)"] = self.files()[key]
        self.stub.touch(self.rid, key)
        code, out, err = self.sf("status", "--repair", "--yes")
        self.assertIn("delete it in the library's web interface", out + err)
        self.assertNotIn("rename it back", out + err)

    def test_a_layer_left_alone_says_why_it_cannot_be_cleared(self):
        self.damage(self.newest())
        with patch.object(cli_status, "_still_unreadable", lambda writer, found: "it downloads short"):
            code, out, err = self.sf("status", "--repair", "--yes")
        self.assertIn("(it downloads short)", out)
        self.assertNotIn("run `sfblob status --repair` again", out)

    def undone(self) -> "list[str]":
        self.ok("delete", "only.txt", "--yes")
        self.ok("undo", "only.txt")
        return [k for k in self.files() if k.endswith(".undo")]

    def test_one_damaged_undo_record_loses_nothing(self):
        """W338: an undo is written twice, as two different files, so one damaged one needs nothing from the person, even after the undo window."""
        written = self.undone()
        self.assertEqual(len(written), 2, "an undo is written twice")
        first, second = written
        self.assertNotEqual(self.files()[first], self.files()[second], "identical files are one object on a Seafile server")
        self.damage(first)
        self.stub.clock = (self.stub.clock or 1000) + 400 * 86400
        self.ok("status", "--repair", "--yes")
        self.assertNotIn(first, self.files())
        self.ok("free")
        self.assertIn("only.txt", self.ok("ls"))
        self.assertTrue(self.stored(b"only in this layer"))

    def test_deleting_a_damaged_undo_says_the_delete_applies_again(self):
        for key in self.undone():
            self.damage(key)
        said = self.ok("status", "--repair", "--yes")
        self.assertIn("run `sfblob undo` again", said)
        self.assertIn("once its undo window has ended, restore this file", said)          # W354
        self.assertNotIn("only.txt", self.ok("ls"))          # the delete applies again
        self.ok("undo", "only.txt")                          # and the advised command cures it
        self.stub.clock = (self.stub.clock or 1000) + 400 * 86400
        self.sf("free")
        self.assertIn("only.txt", self.ok("ls"))
        self.assertTrue(self.stored(b"only in this layer"))


if __name__ == "__main__":
    unittest.main()
