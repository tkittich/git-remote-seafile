"""Round 27 (Gemini, DeepSeek): the CLI findings that were bugs, each with the stub run that showed it.  Run with ``unittest``, not pytest."""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import sys
import time
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_overlay_cli import ADDRESS, _Cli  # noqa: E402

from git_remote_seafile.blob import overlay_cli, overlay_session  # noqa: E402
from git_remote_seafile.blob import cli_common, cli_put  # noqa: E402
from git_remote_seafile.blob import overlay as ov, overlay_gc, overlay_hk as hk_mod, overlay_ops, overlay_put  # noqa: E402
from git_remote_seafile.blob.store import StoreError, StoreTransportError  # noqa: E402
from git_remote_seafile.client import SeafileAPIError, SeafileClient  # noqa: E402


class TheInit(_Cli):
    def test_store_names_the_store_and_a_taken_name_is_refused(self):
        self.ok("init", ADDRESS, "--store", "mine")
        self.assertEqual(list(overlay_session.load_config(self.machine)["stores"]), ["mine"])
        code, _o, err = self.sf("init", "seafile://lib/other", "--store", "mine")
        self.assertEqual(code, 1)
        self.assertIn("a store called 'mine' is already set up", err)

    def test_a_dry_run_writes_nothing(self):
        out = self.ok("init", ADDRESS, "--dry-run")
        self.assertIn("would be set up here", out)
        self.assertEqual(overlay_session.load_config(self.machine)["stores"], {})

    def test_dry_run_refusal_hint_matches_command(self):
        self.ok("init", ADDRESS)
        code_ls, _o, err_ls = self.sf("ls", "--dry-run")
        self.assertEqual(code_ls, 2)
        self.assertNotIn("due to be freed", err_ls)
        self.assertIn("without --dry-run", err_ls)
        code_free, _o2, err_free = self.sf("free", "--dry-run")
        self.assertEqual(code_free, 2)
        self.assertIn("due to be freed", err_free)

    def test_closed_stdin_and_ascii_stdout_do_not_crash(self):
        with patch.object(sys, "stdin", None):
            m = overlay_cli.machine_here()
            self.assertIsNone(m.confirm)
        import io
        buf = io.TextIOWrapper(io.BytesIO(), encoding="ascii")
        with patch.object(sys, "stdout", buf), patch.object(overlay_cli, "machine_here", return_value=self.machine):
            code = overlay_cli.main(["init", ADDRESS])
        self.assertEqual(code, 0)


class TheStatusAndRepair(_Cli):
    def setUp(self) -> None:
        super().setUp()
        self.ok("init", ADDRESS)

    def test_an_empty_store_is_not_told_it_is_not_an_overlay_store(self):
        code, out, err = self.sf("status")
        self.assertEqual(code, 0)
        self.assertNotIn("not an overlay store", out + err)

    def test_a_read_only_share_is_refused_by_repair_even_as_a_dry_run(self):
        self.write("a.txt")
        self.ok("put", "a.txt")
        self.stub.files[self.rid][f"{self.store.root}/layers/0/0000000001-{'a' * 64}"] = b"x"      # a v1 name with no valid body: ours, so repair reaches its write check (round 28: with a name that is not ours it answered "nothing to repair" first and the test passed for the wrong reason)

        def answer(path: str, **_kw):
            if path.startswith("/api2/server-info"):
                return {"features": []}
            if path.startswith("/api/v2.1/repos/"):
                return {"owner_email": "ci@grs.invalid", "permission": "r"}
            if path.startswith("/api2/repos/"):
                return {"owner": "share", "permission": "r"}
            return None

        self.store.client._json_or_none = answer                                    # type: ignore[method-assign]
        code, out, err = self.sf("status", "--repair", "--dry-run")
        self.assertNotIn("would delete", out)
        self.assertIn("read-only", err)

    def test_a_dry_run_forgets_nothing(self):
        self.machine.cache_dir = self.work / "meta"
        self.write("a.txt")
        self.ok("put", "a.txt")
        self.ok("status")
        memory = {p: p.read_bytes() for p in (self.work / "meta").rglob("*") if p.is_file()}
        self.assertTrue(memory)
        self.assertIn("would forget", self.ok("status", "--accept-revert", "--dry-run", "--yes"))
        self.assertEqual({p: p.read_bytes() for p in (self.work / "meta").rglob("*") if p.is_file()}, memory)
        self.ok("status", "--accept-revert", "--yes")
        self.assertNotEqual({p: p.read_bytes() for p in (self.work / "meta").rglob("*") if p.is_file()}, memory)


class NothingStuckIsCalledDone(_Cli):
    """The silent-failure scan of 2026-12-14, the rows still open on 2026-12-26."""

    def setUp(self) -> None:
        super().setUp()
        self.ok("init", ADDRESS)

    def test_free_that_doubts_its_own_keep_set_does_not_exit_0(self):
        self.write("a.txt")
        self.ok("put", "a.txt")
        with patch.object(ov.Store, "candidates_in_use", lambda _self, *a: ["ab" * 32]):
            code, out, err = self.sf("free")
        self.assertEqual(code, 1, out + err)
        self.assertNotIn("nothing is due", out.splitlines()[-1])

    def test_free_that_left_an_object_set_aside_does_not_exit_0(self):
        real = hk_mod.Housekeeper.free

        def free(hk):
            report = real(hk)
            report.unrescued = ["cd" * 32]
            return report

        with patch.object(hk_mod.Housekeeper, "free", free):
            code, out, err = self.sf("free")
        self.assertEqual(code, 1, out + err)
        self.assertIn("could not be brought back", out.splitlines()[-1])

    def test_free_does_not_fail_over_an_object_that_is_back_by_the_end(self):
        self.write("a.txt", b"alpha")
        self.ok("put", "a.txt")
        real, h = hk_mod.Housekeeper.free, hashlib.sha256(b"alpha").hexdigest()

        def free(hk):
            report = real(hk)
            report.unrescued = [h]          # stuck in this run; the object is under its name when ``free`` ends
            return report

        with patch.object(hk_mod.Housekeeper, "free", free):
            code, out, err = self.sf("free")
        self.assertEqual(code, 0, out + err)

    def test_a_deep_verify_reads_an_object_whose_hash_another_files_name_holds(self):
        y = hashlib.sha256(b"y" * 100).hexdigest()
        other = f"0-{y[:12]}.bin"          # listed before y.bin in no particular order: its problem line holds y's prefix
        self.write("y.bin", b"y" * 100)
        self.write(other, b"x" * 50)
        self.ok("put", "y.bin", other)
        files = self.stub.files[self.rid]
        x = hashlib.sha256(b"x" * 50).hexdigest()
        files[f"{self.store.root}/blobs/{x[:2]}/{x}"] = b"x" * 49          # a size problem for the file whose name holds the prefix
        files[f"{self.store.root}/blobs/{y[:2]}/{y}"] = b"z" * 100          # y: the right size, the wrong bytes
        self.stub.listing_cache.clear()
        code, out, err = self.sf("status", "--verify", "--deep")
        self.assertEqual(code, 1, out + err)
        self.assertIn("does not read back right", out + err)


class WhatIsSetAsideIsNotNothingDue(_Cli):
    """An object a run renamed aside still takes its space.  ``free`` judged its end by what is due, and what is set aside is no longer due: it said "nothing is due", exit 0."""

    def setUp(self) -> None:
        super().setUp()
        self.ok("init", ADDRESS)
        self.write("a.txt", b"alpha")
        self.write("b.txt", b"bravo")
        self.ok("put", "a.txt", "b.txt")
        self.ok("delete", "a.txt", "--yes")
        self.stub.clock += 40 * 86400
        self.sha = hashlib.sha256(b"alpha").hexdigest()
        self.folder = f"{self.store.root}/blobs/{self.sha[:2]}"

    def aside(self) -> "list[str]":
        return [k for k in self.stub.files[self.rid] if ".gc-" in k]

    def an_earlier_run_left_it(self) -> None:
        """A finished run whose delete was refused."""
        with patch.object(SeafileClient, "batch_delete_files", side_effect=SeafileAPIError("HTTP 403 (injected)")):
            self.assertEqual(self.sf("free")[0], 1)
        self.assertEqual(len(self.aside()), 1)

    def test_after_an_interrupted_run_free_says_what_is_still_there_and_when_it_goes(self):
        with patch.object(SeafileClient, "batch_delete_files", side_effect=KeyboardInterrupt):
            code, out, _err = self.sf("free")
        self.assertEqual(code, 130)
        self.assertIn("what a run had set aside is freed by a `sfblob free` in an hour or more", out)
        self.assertEqual(len(self.aside()), 1)
        out = self.ok("free")
        self.assertNotIn("nothing is due", out.splitlines()[-1])
        self.assertIn("1 object another run set aside is still there", out.splitlines()[-1])
        self.stub.clock += 3600 + 200          # what the line advises
        self.assertIn("freed 1 object ", self.ok("free").splitlines()[-1])
        self.assertEqual(self.aside(), [])

    def test_a_refused_rename_of_what_a_run_left_is_said_and_fails(self):
        self.an_earlier_run_left_it()
        with patch.object(SeafileClient, "rename_entry_result", side_effect=SeafileAPIError("HTTP 403 (injected)")):
            code, out, err = self.sf("free")
        self.assertEqual(code, 1, out + err)
        self.assertIn("1 object an earlier run set aside could not be freed", out.splitlines()[-1])
        self.assertIn("a rename was refused: HTTP 403 (injected)", err)
        self.assertIn("freed 1 object ", self.ok("free").splitlines()[-1])

    def test_a_folder_that_cannot_be_looked_at_is_not_an_empty_one(self):
        self.an_earlier_run_left_it()
        with patch.object(overlay_gc, "_sweep_listing", lambda *a: (None, True)):
            code, out, err = self.sf("free")
        self.assertEqual(code, 1, out + err)
        self.assertIn("could not be looked at", out.splitlines()[-1])
        self.assertEqual(len(self.aside()), 1)

    def test_a_run_with_no_time_left_for_it_is_not_done(self):
        self.an_earlier_run_left_it()
        with patch.object(overlay_gc, "BUDGET", -1):
            code, out, err = self.sf("free")
        self.assertEqual(code, 1, out + err)
        self.assertIn("could not be freed", out.splitlines()[-1])

    def test_a_pin_that_sends_it_back_is_not_done(self):
        self.an_earlier_run_left_it()
        real, calls = hk_mod.Housekeeper.pins_held, []

        def appears(hk, root):
            calls.append(1)
            return real(hk, root) if len(calls) == 1 else ["late"]          # listed only from the re-read on

        with patch.object(hk_mod.Housekeeper, "pins_held", appears):
            code, out, err = self.sf("free")
        self.assertEqual(code, 1, out + err)
        self.assertNotIn("nothing is due", out.splitlines()[-1])

    def test_what_another_machine_frees_meanwhile_is_no_failure(self):
        self.an_earlier_run_left_it()
        real, taken = SeafileClient.rename_entry_result, []

        def taken_first(client, repo_id, path, target):
            if ".gc-" in path and not taken:
                taken.append(self.stub.files[self.rid].pop(path))
            return real(client, repo_id, path, target)

        with patch.object(SeafileClient, "rename_entry_result", taken_first):
            out = self.ok("free")
        self.assertTrue(taken)
        self.assertIn("nothing is due", out.splitlines()[-1])

    def test_a_delete_that_could_not_be_confirmed_is_said(self):
        out = self.unconfirmed()          # the next run lists the folder and finds nothing left
        self.assertIn("in 2 runs; nothing is due", out)

    def test_an_unconfirmed_delete_of_what_a_run_left_is_looked_at_again(self):
        self.an_earlier_run_left_it()
        self.assertIn("in 2 runs; nothing is due", self.unconfirmed())

    def unconfirmed(self) -> str:
        real, sent = SeafileClient.batch_delete_files, []

        def delete(client, *a):
            sent.append(1)
            return real(client, *a)

        listing = SeafileClient.list_dir

        def no_answer(client, repo_id, path, **k):
            if sent and path == self.folder:
                raise SeafileAPIError("HTTP 500 (injected)")
            return listing(client, repo_id, path, **k)

        with patch.object(SeafileClient, "batch_delete_files", delete), patch.object(SeafileClient, "list_dir", no_answer):
            code, out, err = self.sf("free")
        self.assertEqual(code, 0, out + err)
        self.assertIn("1 delete was sent and could not be confirmed: HTTP 500 (injected)", err)
        return out

    def test_a_copy_that_differs_from_the_object_beside_it_is_said(self):
        self.an_earlier_run_left_it()
        self.ok("put", "a.txt")          # in use again, under its own name
        self.stub.files[self.rid][self.aside()[0]] = b"other bytes"
        self.stub.listing_cache.clear()
        code, out, err = self.sf("free")
        self.assertEqual(code, 0, out + err)          # kept on purpose: nothing a run could do
        self.assertIn("1 set-aside copy is kept: the object is listed under its own name beside it with other contents", err)
        self.ok("status", "--verify", "--deep")          # what the note advises

    def test_a_refused_rename_is_not_called_a_lack_of_time(self):
        with patch.object(SeafileClient, "rename_entry_result", side_effect=SeafileAPIError("HTTP 403 (injected)")):
            code, out, err = self.sf("free")
        self.assertEqual(code, 1, out + err)
        self.assertIn("a rename was refused: HTTP 403 (injected)", err)
        self.assertNotIn("time budget", err)


class ARecordThatIsWrittenIsSaid(_Cli):
    """The read after the write failed, and the command said only "HTTP 500": the delete stood, and its bytes would be freed after the wait."""

    def setUp(self) -> None:
        super().setUp()
        self.ok("init", ADDRESS)
        self.write("a.txt")
        self.ok("put", "a.txt")

    def unread(self, *argv: str):
        """A refusal of the server is exit 1; a lost connection stays 3, which a script takes for "run it again"."""
        for error, want in ((SeafileAPIError("HTTP 500 (injected)"), 1), (StoreTransportError("the connection was dropped (injected)"), 3)):
            with self.subTest(error), patch.object(overlay_ops, "proved_read", side_effect=error):
                code, out, err = self.sf(*argv)
                self.assertEqual(code, want, out + err)
                self.assertRegex(out + err, "(is|was) written")
            yield

    def test_a_delete(self):
        for _ in self.unread("delete", "a.txt", "--yes"):
            self.assertNotIn("a.txt", self.sf("ls")[1])
            self.ok("undo", "a.txt")

    def test_a_setting(self):
        for _ in self.unread("config", "wait", "3d"):
            self.assertIn("3", self.ok("config", "wait"))

    def test_an_undo(self):
        self.ok("delete", "a.txt", "--yes")
        for _ in self.unread("undo", "a.txt"):
            self.assertIn("a.txt", self.ok("ls"))
            self.ok("delete", "a.txt", "--yes")


class StagingThatCannotBeLookedAt(_Cli):
    def test_it_is_said_with_what_was_removed_before(self):
        self.ok("init", ADDRESS)
        self.write("a.txt")
        self.ok("put", "a.txt")
        for one in ("1", "2"):
            self.stub.files[self.rid][f"{self.store.root}/staging/{one * 64}/x"] = b"junk"
        self.stub.listing_cache.clear()
        real = SeafileClient.list_dir

        def list_dir(client, repo, path, *args, **kwargs):
            if path.endswith("/staging/" + "2" * 64):
                raise SeafileAPIError("HTTP 500 (injected)")
            return real(client, repo, path, *args, **kwargs)

        with patch.object(SeafileClient, "list_dir", list_dir):
            _code, out, err = self.sf("free")
        self.assertIn("removed 1 staging folder", out + err)
        self.assertIn("the staging folder could not be looked through (HTTP 500 (injected))", out + err)


class WhatWasWrittenBeforeARefusal(_Cli):
    """A command that writes several records and is refused half way says which are written: the error alone reads as "nothing was done"."""

    def setUp(self) -> None:
        super().setUp()
        self.ok("init", ADDRESS)
        for name in ("a.txt", "b.txt"):
            self.write(name, name.encode())
            self.ok("put", name)

    def refused(self, kind: str, nth: int, *argv: str) -> str:
        """*argv* with the *nth* record of *kind*, and each one after it, refused."""
        real, seen = overlay_put.OverlayWriter.write_record, [0]

        def write(writer, k, obj):
            seen[0] += k == kind
            if k == kind and seen[0] >= nth:
                raise StoreError("HTTP 500 (injected)")
            return real(writer, k, obj)

        with patch.object(overlay_put.OverlayWriter, "write_record", write):
            code, out, err = self.sf(*argv)
        self.assertEqual(code, 1, out + err)
        self.assertIn("HTTP 500 (injected)", err)
        return out + err

    def test_undo(self):
        self.ok("delete", "a.txt", "b.txt", "--yes")
        said = self.refused("undo", 3, "undo", "a.txt", "b.txt")          # two records for each name
        self.assertIn("undo written before this failed: a.txt", said)
        self.assertIn("whether b.txt was brought back is not known", said)
        self.assertEqual([x.split()[0] for x in self.ok("ls").split("\n") if x.strip()], ["a.txt"])

    def test_undo_whose_second_copy_failed_too(self):
        self.ok("delete", "a.txt", "b.txt", "--yes")
        said = self.refused("undo", 2, "undo", "a.txt", "b.txt")
        self.assertIn("the second copy of its undo could not be confirmed", said)

    def test_a_repair(self):
        files = self.stub.files[self.rid]
        for key in [k for k in files if "/layers/" in k]:
            files[key] = b"cut"
        self.stub.listing_cache.clear()
        self.assertIn("recorded 1 layer as lost", self.refused("setting", 2, "status", "--repair", "--yes"))
        self.assertIn("recorded 1 layer as lost", self.sf("status", "--repair", "--yes")[1])          # the other one


class ARecordThatLandedUnseen(_Cli):
    """The upload landed and the listing that looks for it failed: what was said about that record was false ("the rest is as it was")."""

    def setUp(self) -> None:
        super().setUp()
        self.ok("init", ADDRESS)
        for name in ("a.txt", "b.txt", "c.txt"):
            self.write(name, name.encode())
            self.ok("put", name)

    REFUSED, DROPPED = (SeafileAPIError("HTTP 500 (injected)"), 1), (StoreTransportError("the connection was dropped (injected)"), 3)

    def unseen(self, kind: str, nth: int, *argv: str, errors=(REFUSED, DROPPED)):
        """*argv* with the listing after the *nth* record of *kind* failing: refused by the server, then a lost connection.  Gives ``(exit code, said)`` for each."""
        real, entries = overlay_put.OverlayWriter.write_record, overlay_put.OverlayWriter._entries
        for error, want in errors:
            seen = [0, False]

            def write(writer, k, obj, seen=seen):
                seen[0] += k == kind
                seen[1] = k == kind and seen[0] == nth
                try:
                    return real(writer, k, obj)
                finally:
                    seen[1] = False

            def listed(writer, folder, seen=seen, error=error):
                if seen[1]:
                    raise error
                return entries(writer, folder)

            with self.subTest(error), patch.object(overlay_put.OverlayWriter, "write_record", write), patch.object(overlay_put.OverlayWriter, "_entries", listed):
                code, out, err = self.sf(*argv)
                self.assertEqual(code, want, out + err)
                yield out + err

    def names(self) -> "list[str]":
        return [x.split()[0] for x in self.ok("ls").split("\n") if x.strip()]

    def test_the_second_of_three_deletes(self):
        for said in self.unseen("delete", 2, "delete", "a.txt", "b.txt", "c.txt", "--yes"):
            self.assertEqual(self.names(), ["c.txt"], "b.txt is deleted too")
            self.assertIn("deleted before this failed: a.txt", said)
            self.assertIn("whether b.txt was deleted is not known", said)
            self.assertIn("not sent: c.txt", said)
            self.assertNotIn("as it was", said)
            self.ok("undo", "a.txt", "b.txt")

    def test_the_only_delete(self):
        for said in self.unseen("delete", 1, "delete", "a.txt", "--yes"):
            self.assertIn("whether a.txt was deleted is not known", said)
            self.assertNotIn("not sent", said)
            self.ok("undo", "a.txt")

    def test_the_second_of_three_undos(self):
        self.ok("delete", "a.txt", "b.txt", "c.txt", "--yes")
        for said in self.unseen("undo", 3, "undo", "a.txt", "b.txt", "c.txt"):          # two records for each name
            self.assertEqual(self.names(), ["a.txt", "b.txt"], "b.txt is back too")
            self.assertIn("undo written before this failed: a.txt", said)
            self.assertIn("whether b.txt was brought back is not known", said)
            self.assertIn("not sent: c.txt", said)
            self.assertNotIn("as it was", said)
            self.ok("delete", "a.txt", "b.txt", "--yes")

    def test_a_setting(self):
        for said in self.unseen("setting", 1, "config", "wait", "3d"):
            self.assertIn("whether wait was set is not known", said)

    def test_a_repair(self):
        files = self.stub.files[self.rid]
        for key in [k for k in files if "/layers/" in k]:
            files[key] = b"cut"
        self.stub.listing_cache.clear()
        (said,) = self.unseen("setting", 2, "status", "--repair", "--yes", "--json", errors=[self.REFUSED])
        document = json.loads(said)
        self.assertIn("  recorded 1 layer as lost", document.get("lines", []))
        self.assertRegex(" ".join(document.get("messages", [])), "whether layer [0-9a-f]{12} was recorded is not known")
        self.assertIn("recorded 1 layer as lost", self.sf("status", "--repair", "--yes")[1], "the second one is recorded already, and the third is left")

    def test_an_unreadable_file_whose_delete_was_not_answered(self):
        files = self.stub.files[self.rid]
        key = next(k for k in files if "/layers/" in k)
        files[key] = b"cut"
        self.stub.listing_cache.clear()
        real = SeafileClient.delete_file_checked

        def delete(client, *args):
            real(client, *args)
            raise SeafileAPIError("HTTP 500 (injected)")

        with patch.object(SeafileClient, "delete_file_checked", delete):
            _code, out, _err = self.sf("status", "--repair", "--yes")
        self.assertNotIn(key, files)
        self.assertNotIn("not deleted:", out)
        self.assertIn("not known to be deleted:", out)


class TheReplacedVersion(_Cli):
    def test_a_put_that_replaces_same_size_same_time_other_bytes_still_names_who_wrote_it(self):
        """Round 27 (Gemini 6.1, the sibling of A1): size and modification time agreed, the bytes did not, and the warning was skipped."""
        self.ok("init", ADDRESS)
        a = self.write("a.txt", b"alpha")
        self.ok("put", "a.txt")
        stamp = a.stat().st_mtime_ns
        a.write_bytes(b"omega")                                                     # the same five bytes long
        os.utime(a, ns=(stamp, stamp))
        real_modifier, real_me = cli_common._modifier_of, cli_common._me
        cli_common._modifier_of = cli_put._modifier_of = lambda store, layer: ("bob@x.invalid", "Bob", 1)         # type: ignore[assignment]
        cli_common._me = cli_put._me = lambda store: "alice@x.invalid"                                    # type: ignore[assignment]
        try:
            code, _o, err = self.sf("put", "a.txt")
        finally:
            cli_common._modifier_of, cli_common._me = real_modifier, real_me
            cli_put._me, cli_put._modifier_of = real_me, real_modifier      # type: ignore[assignment]
        self.assertEqual(code, 0, err)
        self.assertIn("written by Bob", err)


class TheLsOfAnUnknownName(_Cli):
    def test_the_hint_does_not_repeat_the_command_that_failed(self):
        self.ok("init", ADDRESS)
        self.write("a.txt", b"hello")
        self.ok("put", "a.txt")
        code, out, err = self.sf("ls", "nothing-here")
        self.assertEqual(code, 1)
        self.assertNotIn("sfblob ls nothing-here", out + err)
        self.assertIn("`sfblob ls` lists what is stored", out + err)


class TheDueLine(_Cli):
    def test_status_says_what_is_due_and_how_to_free_it(self):
        """Round 27 (Gemini Cut 2 #4, Opus 5a): the guide's rollout ("read what ``status`` says is due") had nothing to read."""
        self.ok("init", ADDRESS)
        self.stub.faults["keep_days"] = -1
        self.ok("config", "wait", "2h")
        self.write("a.txt", b"hello")
        self.ok("put", "a.txt")
        self.ok("delete", "a.txt", "--yes")
        self.assertNotIn("due to free", self.ok("status"), "inside the wait: nothing is due")
        self.stub.clock += 2 * 86400
        out = self.ok("status")
        self.assertIn("due to free now: 1 object (5 bytes): `sfblob free` frees them", out)


class TheJsonContract(_Cli):
    def test_ok_is_false_whenever_the_exit_code_is_not_zero(self):
        """Round 27 (Gemini Cut 2 #5): a script that checks ``.ok`` must not read a failed verify or a partial get as success."""
        import json
        self.ok("init", ADDRESS)
        self.write("a.txt", b"hello")
        code, out, _e = self.sf("put", "a.txt", "--json")
        self.assertEqual((code, json.loads(out)["ok"]), (0, True))
        self.stub.files[self.rid][f"{self.store.root}/layers/0/not-a-record"] = b"x"            # an unreadable record: status exits 1
        code, out, _e = self.sf("status", "--json")
        self.assertEqual(code, 1)
        self.assertIs(json.loads(out)["ok"], False)


class TheVerifySubset(_Cli):
    def test_the_parts_of_a_verify_cover_every_object_once_and_a_bad_part_is_refused(self):
        self.ok("init", ADDRESS)
        for i in range(12):
            self.write(f"f{i}.txt", f"file number {i}".encode())
        self.ok("put", ".")
        total = 0
        for k in range(1, 4):
            out = self.ok("status", "--verify", "--subset", f"{k}/3")
            self.assertIn(f"(part {k} of 3)", out)
            total += int(out.split("checked ")[1].split(" object")[0])
        self.assertEqual(total, 12, "three parts of three cover the twelve objects, each once")
        for bad in ("0/3", "4/3", "x", "3"):
            code, out, err = self.sf("status", "--verify", "--subset", bad)
            self.assertEqual(code, 1, bad)
            self.assertIn("K/N", out + err)
        code, out, err = self.sf("status", "--subset", "1/3")
        self.assertEqual(code, 1)


class TheRound28Cli(_Cli):
    def test_status_stops_saying_due_once_free_has_freed_the_object(self):
        """Round 28 (Gemini 4.3): the records say an object is due for ever; only what is still listed under its own name is."""
        self.ok("init", ADDRESS)
        self.stub.faults["keep_days"] = -1
        self.ok("config", "wait", "2h")
        self.write("a.txt", b"hello")
        self.ok("put", "a.txt")
        self.ok("delete", "a.txt", "--yes")
        self.stub.clock += 2 * 86400
        self.ok("free")
        self.assertNotIn("due to free", self.ok("status"))

    def test_a_non_owners_delete_does_not_promise_a_date(self):
        """Round 28 (DeepSeek R28-3): the history length is unknown to that account, so no run ever frees from it."""
        self.ok("init", ADDRESS)
        self.write("a.txt", b"hello")
        self.ok("put", "a.txt")
        self.store.client.get_history_limit = lambda repo: None           # type: ignore[method-assign]
        out = self.ok("delete", "a.txt", "--yes")
        self.assertIn("the bytes cannot be freed from this account yet", out)
        self.assertNotIn("space may come back from", out)

    def test_root_remove_dry_run_changes_nothing(self):
        self.write("work/x.txt", b"x")
        self.ok("root", "work", str(self.home / "work"))
        out = self.ok("root", "work", "--remove", "--dry-run")
        self.assertIn("would forget", out)
        self.assertIn("work", self.machine.roots.load())

    def test_status_shows_the_settings_and_the_object_cache_that_sfblob_cache_moves(self):
        import os
        old = os.environ.get("SFBLOB_CACHE")
        os.environ["SFBLOB_CACHE"] = str(self.work / "objects-here")
        self.addCleanup(lambda: os.environ.pop("SFBLOB_CACHE") if old is None else os.environ.__setitem__("SFBLOB_CACHE", old))
        for _set_up in (False, True):
            out = self.ok("status")
            self.assertIn("objects-here", out)
            self.assertIn(f"settings: {self.machine.config_dir}", out)
            self.ok("init", ADDRESS)

    def test_the_same_note_is_said_once(self):
        import io as _io
        err = _io.StringIO()
        p = overlay_cli.Printer(False, _io.StringIO(), err)
        p.note("Note: same")
        p.note("Note: same")
        p.note("Note: other")
        self.assertEqual(err.getvalue(), "Note: same\nNote: other\n")


class SeveralNamesIntoOneNewFolder(_Cli):
    def test_get_of_several_files_makes_the_folder(self):
        """All but the first were "would replace ... (the names differ only by case)": each file took the folder's name (the recovery drill, 2026-12-28)."""
        self.ok("init", ADDRESS)
        for name in ("a.txt", "b.txt"):
            self.write(name, name.encode())
        self.ok("put", "a.txt", "b.txt")
        self.ok("get", "a.txt", "b.txt", "-o", str(self.home / "new"))
        self.assertEqual({p.name: p.read_bytes() for p in (self.home / "new").iterdir()}, {"a.txt": b"a.txt", "b.txt": b"b.txt"})
        self.ok("get", "a.txt", "-o", str(self.home / "one.txt"))
        self.assertEqual((self.home / "one.txt").read_bytes(), b"a.txt")
        for more in ((), ("--dry-run",), ("--overwrite",)):          # a file of that name is there: the dry run passed, the real one ended in the system's own error
            code, out, err = self.sf("get", "a.txt", "b.txt", "-o", str(self.home / "one.txt"), *more)
            self.assertNotEqual(code, 0)
            self.assertIn("is a file, and what is asked for goes into a folder", out + err)
        self.assertEqual((self.home / "one.txt").read_bytes(), b"a.txt")

    def test_two_files_of_one_name_are_not_said_to_differ_by_case(self):
        self.ok("init", ADDRESS)
        for name in ("d/x.txt", "e/x.txt"):
            self.write(name, name.encode())
        self.ok("put", "d", "e")
        code, out, err = self.sf("get", "d/x.txt", "e/x.txt", "-o", str(self.home / "new"))
        self.assertNotEqual(code, 0)
        self.assertIn("both have the same name in that folder", out + err)
        self.assertNotIn("differ only by case", out + err)


class WhereToLook(_Cli):
    """What is wrong is named the way the web interface shows it, or the advice to restore it cannot be followed (the recovery drill, 2026-12-28)."""

    def setUp(self) -> None:
        super().setUp()
        self.ok("init", ADDRESS)
        self.write("a.txt", b"alpha")
        self.ok("put", "a.txt")

    def _stored(self, folder: str) -> str:
        files = next(iter(self.stub.files.values()))
        return next(p for p in sorted(files) if f"/{folder}/" in p)

    def test_the_partial_file_of_a_stopped_get_is_not_put_and_goes_with_a_later_get(self):
        """W639: a whole file under a name of ours in the person's folder: the next `put` stored it."""
        self.write("d/.sfblob-part-0123456789abcdef", b"alpha")
        self.write("d/b.txt", b"beta")
        self.assertIn("the temporary file of a `get`", self.ok("put", "d"))
        self.assertNotIn("sfblob-part", self.ok("ls", "d"))
        with patch("git_remote_seafile.git_util.time.time", return_value=time.time() + 2 * 86400):
            self.ok("get", "a.txt", "-o", str(self.home / "d" / "a.txt"))
        self.assertEqual(sorted(os.listdir(self.home / "d")), ["a.txt", "b.txt"])

    def test_a_missing_layer_is_named(self):
        self.write("b.txt", b"beta")
        self.ok("put", "b.txt")
        gone = self._stored("layers")
        del next(iter(self.stub.files.values()))[gone]
        self.stub.listing_cache.clear()
        code, out, err = self.sf("status")
        self.assertIn(gone.rpartition("-")[2][:12], out + err)
        self.assertIn("the end of a file name under layers/", out + err)

    def test_a_damaged_object_is_named(self):
        for damage in (b"alp", b"alphb"):
            path = self._stored("blobs")
            next(iter(self.stub.files.values()))[path] = damage
            self.stub.listing_cache.clear()
            code, out, err = self.sf("status", "--verify", "--deep")
            sha = path.rpartition("/")[2]
            self.assertIn(f"blobs/{sha[:2]}/{sha[:12]}", out + err)
            self.assertIn("from its history", out + err)
            self.assertEqual("put that file again" in out + err, len(damage) == 3)          # a put believes a listing: one of the right size is "already there"

    def _delete_folder(self, end: str) -> "dict[str, bytes]":
        self.stub.explicit_dirs = True
        self.addCleanup(setattr, self.stub, "explicit_dirs", False)
        files = next(iter(self.stub.files.values()))
        gone = {p: files.pop(p) for p in sorted(files) if f"/{end}/" in p}
        for dirs in self.stub.dirs.values():
            dirs.difference_update({d for d in dirs if f"{d}/".endswith(f"/{end}/") or f"/{end}/" in d})
        self.stub.listing_cache.clear()
        self.store.client._known_dirs.clear()          # each command is a process of its own
        return gone

    def test_a_put_does_not_make_a_deleted_folder_of_files_again(self):
        """It said "stored", and the library's trash did not list the deleted folder any more (review of the drill's fixes, 2026-12-28)."""
        files = next(iter(self.stub.files.values()))
        xx = self._stored("blobs").split("/")[-2]
        self.write("b.txt", self._beside(self._stored("blobs")))
        for end in ("blobs", f"blobs/{xx}"):
            gone = self._delete_folder(end)
            code, out, err = self.sf("put", "b.txt")
            self.assertNotEqual(code, 0)
            self.assertIn("was deleted, with 1 stored file(s) this put does not have: nothing was put", out + err)
            self.assertFalse([p for p in files if "/blobs/" in p])
            files.update(gone)          # as the trash puts it back
            self.stub.listing_cache.clear()
            self.ok("status", "--verify", "--deep")
        self.write("c.txt", b"elsewhere")
        self.ok("put", "c.txt")
        self._delete_folder(f"blobs/{xx}")
        self.write("d.txt", b"another folder")
        self.ok("put", "d.txt")          # nothing is hidden by it
        self.assertNotEqual(self.sf("put", "b.txt")[0], 0)
        self.ok("put", "a.txt", "b.txt")          # every file of the folder: it is mended
        self.ok("status", "--verify", "--deep")

    @staticmethod
    def _beside(stored: str) -> bytes:
        """Contents that are stored in the same folder."""
        return next(data for data in (f"beside {i}".encode() for i in range(100000)) if hashlib.sha256(data).hexdigest()[:2] == stored.split("/")[-2])

    def test_the_folder_gone_for_good_is_not_deleted_with_a_file_in_it(self):
        """W758: one wrong empty listing, and the person's file went with the folder, at exit 0."""
        from unittest.mock import patch
        from git_remote_seafile.client import SeafileClient
        folder = self._stored("blobs").partition("/blobs/")[0] + "/blobs/gone-for-good"
        files = next(iter(self.stub.files.values()))
        files[f"{folder}/mine.txt"] = b"mine"
        self.stub.listing_cache.clear()
        self.write("new.txt", b"new")
        real = SeafileClient.list_dir_checked
        for wrong in (False, True):
            with self.subTest(wrong=wrong), patch.object(SeafileClient, "list_dir_checked", lambda c, r, p="/", wrong=wrong, **k: [] if wrong and p.rstrip("/") == folder else real(c, r, p, **k)):
                code, out, err = self.sf("put", "new.txt")
                self.assertNotEqual(code, 0, out + err)
                self.assertIn("gone-for-good is not empty", out + err)
                self.assertEqual(files.get(f"{folder}/mine.txt"), b"mine")

    def test_the_folder_gone_for_good_that_one_listing_leaves_out_is_not_called_taken_away(self):
        """Check of W758: it stayed, and agreed to a deletion of months later."""
        root = self._stored("blobs").partition("/blobs/")[0]
        self.stub.explicit_dirs = True
        self.addCleanup(setattr, self.stub, "explicit_dirs", False)
        made = self.stub.dirs.setdefault(next(iter(self.stub.files)), set())
        made.add(f"{root}/blobs/gone-for-good")
        self.stub.listing_cache.clear()
        self.write("new.txt", b"new")
        real = SeafileClient.delete_empty_folder

        def short(client, repo, path):
            listed = client.list_dir
            with patch.object(client, "list_dir", lambda *a, **k: [e for e in listed(*a, **k) if e["name"] != "gone-for-good"]):
                return real(client, repo, path)

        with patch.object(SeafileClient, "delete_empty_folder", short):
            code, out, err = self.sf("put", "new.txt")
        self.assertNotEqual(code, 0, out + err)
        self.assertIn("whether it is gone is not known", out + err)
        self.assertNotIn("taken away", out + err)
        self.ok("put", "new.txt")
        self.assertNotIn(f"{root}/blobs/gone-for-good", made)

    def test_a_folder_that_is_gone_for_good_is_got_past_as_the_refusal_says(self):
        root = self._stored("blobs").partition("/blobs/")[0]
        beside = self._beside(self._stored("blobs"))
        self._delete_folder("blobs")
        for i in range(12):
            self.write(f"new/{i}.txt", f"beta {i}".encode())
        code, out, err = self.sf("put", "new")
        self.assertIn(f"make an empty folder named gone-for-good in {root}/blobs)", out + err)
        self.stub.dirs.setdefault(next(iter(self.stub.files)), set()).add(f"{root}/blobs/gone-for-good")
        self.ok("put", "new")          # at once, not one refusal for each folder below it (W635)
        self.write("later.txt", beside)
        self.ok("put", "later.txt")          # nor when a file first falls into one of them
        self.ok("get", "new", "-o", str(self.home / "out"))
        self.assertFalse([d for d in self.stub.dirs[next(iter(self.stub.files))] if "gone-for-good" in d])
        self.stub.dirs[next(iter(self.stub.files))].add(f"{root}/blobs/gone-for-good")          # one that nobody needs must not agree to a later deletion (review of W635)
        self.stub.listing_cache.clear()
        self.write("another.txt", b"beta 0")          # stored already, under another name
        code, out, err = self.sf("put", "another.txt")
        self.assertEqual(code, 0, out + err)
        self.assertIn("nothing was missing", out + err)
        self.assertFalse([d for d in self.stub.dirs[next(iter(self.stub.files))] if "gone-for-good" in d])
        self._delete_folder("blobs")          # it was said of the one before
        self.write("c.txt", b"gamma")
        self.assertNotEqual(self.sf("put", "c.txt")[0], 0)

    def test_an_empty_parent_is_not_somebody_saying_it_is_gone_for_good(self):
        """All that was in it may just have been deleted, and is in the trash."""
        root, beside = self._stored("blobs").partition("/blobs/")[0], self._beside(self._stored("blobs"))
        self._delete_folder("blobs")
        self.stub.dirs.setdefault(next(iter(self.stub.files)), set()).add(f"{root}/blobs")
        self.write("b.txt", beside)
        self.assertNotEqual(self.sf("put", "b.txt")[0], 0)

    def test_a_deleted_store_is_looked_for_in_the_trash(self):
        self.machine.cache_dir = self.work / "meta"          # what this machine remembers of the store
        self.ok("status")
        next(iter(self.stub.files.values())).clear()
        self.stub.listing_cache.clear()
        for command, words in (("status",), "look in the library's trash"), (("put", "a.txt"), "look in the library's trash"):
            code, out, err = self.sf(*command)
            self.assertNotEqual(code, 0)
            self.assertIn(words, out + err)


class TheFreeVerb(_Cli):
    def _deleted_folder(self, n: int) -> None:
        self.ok("init", ADDRESS)
        self.stub.faults["keep_days"] = -1
        self.ok("config", "wait", "2h")
        for i in range(n):
            self.write(f"big/f{i}.txt", f"file {i}".encode())
        self.ok("put", "big")
        self.ok("delete", "big", "--yes")
        self.stub.clock += 2 * 86400

    def _with_a_limit(self, n: int):
        from git_remote_seafile.blob import overlay_gc as gc
        real = gc.BATCH_OBJECTS
        gc.BATCH_OBJECTS = n
        self.addCleanup(setattr, gc, "BATCH_OBJECTS", real)

    def test_free_runs_housekeeping_until_nothing_is_due(self):
        self._deleted_folder(30)
        self._with_a_limit(10)
        code, out, err = self.sf("free")
        self.assertEqual(code, 0, out + err)
        self.assertIn("run 1: freed 10 objects", out)
        self.assertIn("freed 30 objects", out.splitlines()[-1])
        self.assertIn("nothing is due", out.splitlines()[-1])
        self.assertNotIn("due to free", self.ok("status"))

    def test_free_whose_every_delete_is_refused_stops_and_does_not_exit_0(self):
        """Round 12, F1: re-adopting its own leftovers counted as progress, so the loop ran until its time was up and exited 0 with nothing freed."""
        from unittest.mock import patch
        from git_remote_seafile.client import SeafileAPIError, SeafileClient
        self._deleted_folder(5)

        def refuse(self_, repo_id, parent, names):
            raise SeafileAPIError("HTTP 403 Forbidden: permission denied (injected)")

        with patch.object(SeafileClient, "batch_delete_files", refuse):
            code, out, err = self.sf("free")
        runs = [line for line in out.splitlines() if line.startswith("run ")]
        self.assertLess(len(runs), 6, out)
        self.assertEqual(code, 1, out + err)
        self.assertIn("freed 0 objects", out.splitlines()[-1])

    def test_free_that_made_progress_and_hit_its_time_with_a_delete_refused_does_not_exit_0(self):
        """Round 12, P5-14 (F1 survived): a run that freed something, was refused for the rest and then reached its time limit exited 0."""
        from unittest.mock import patch
        from git_remote_seafile.blob import overlay_hk as hk_mod
        from git_remote_seafile.client import SeafileAPIError, SeafileClient
        self._deleted_folder(5)
        real_delete = SeafileClient.batch_delete_files
        real_report = hk_mod.Housekeeper.free
        calls: list[int] = []

        def first_goes_the_rest_is_refused(self_, repo_id, parent, names):
            calls.append(1)
            if len(calls) == 1:
                return real_delete(self_, repo_id, parent, names)
            raise SeafileAPIError("HTTP 403 Forbidden: permission denied (injected)")

        def slow_report(hk):
            out = real_report(hk)
            self.stub.clock += 3700                                     # a run "took" more than the hour the limit allows
            return out

        with patch.object(SeafileClient, "batch_delete_files", first_goes_the_rest_is_refused), patch.object(hk_mod.Housekeeper, "free", slow_report):
            code, out, err = self.sf("free")
        self.assertGreaterEqual(len(calls), 2, "the refusal was not met")
        self.assertEqual(code, 1, out + err)

    def test_free_with_json_whose_hour_is_over_stops_after_one_run(self):
        import json
        self._deleted_folder(30)
        self._with_a_limit(10)
        from git_remote_seafile.blob import overlay_hk as hk_mod
        real_report = hk_mod.Housekeeper.free

        def slow_report(hk):
            out = real_report(hk)
            self.stub.clock += 3700                                     # a run "took" more than the hour the limit allows
            return out
        hk_mod.Housekeeper.free = slow_report                          # type: ignore[method-assign]
        self.addCleanup(setattr, hk_mod.Housekeeper, "free", real_report)
        code, out, err = self.sf("free", "--json")
        doc = json.loads(out)
        self.assertEqual(len(doc["runs"]), 1)
        self.assertIn("stopped after an hour", doc["stopped"])
        self.assertEqual(code, 0)
