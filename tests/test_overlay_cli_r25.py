"""The last commands of the batch: ``--at``, ``ls PATH``/``--history``, ``init`` with no address, "already there", the put warnings.  Run with ``unittest``."""

from __future__ import annotations

import hashlib
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_overlay_cli import ADDRESS, _Cli  # noqa: E402

from git_remote_seafile.blob import overlay_cli  # noqa: E402
from git_remote_seafile.blob import cli_common, cli_put, placement  # noqa: E402
from git_remote_seafile.blob import overlay_session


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

    def test_ls_shows_time_and_what_deleting_frees(self):
        out = self.ok("ls", "a.txt")
        self.assertIn("deleting it frees", out)
        self.assertRegex(out, r"a\.txt  7 bytes  \d{4}-\d\d-\d\d")
        self.assertRegex(self.ok("ls"), r"a\.txt  7 bytes  \d{4}-\d\d-\d\d")
        self.assertNotIn("frees", self.ok("ls"), "said of what was named only")
        self.assertNotIn("frees", self.ok("ls", "a.txt", "--at", self.first[:8]), "a delete acts on what is there now")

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

    def test_a_put_whose_object_is_gone_from_the_server_stores_it_again(self):
        """It said "already there" from the names alone, and a person deletes the local copy after that."""
        self.write("a.txt", b"one")
        self.ok("put", "a.txt")
        sha = hashlib.sha256(b"one").hexdigest()
        gone = [k for k in self.stub.files[self.rid] if k.endswith("/" + sha)]
        self.assertEqual(len(gone), 1)
        del self.stub.files[self.rid][gone[0]]
        out = self.ok("put", "a.txt")
        self.assertNotIn("already there", out)
        self.assertEqual(self.stub.files[self.rid][gone[0]], b"one")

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

    def test_a_folder_put_says_which_stored_file_it_hides_because_it_left_it_out(self):
        """W167: under half of the folder, so the "hides N of M" warning is silent; the file is still on disk, so the person has no reason to think it went."""
        for i in range(4):
            self.write(f"d/f{i}.txt", b"x" * (i + 1))
        self.write("d/sub/deep.txt", b"deep")
        self.write("d/other/o.txt", b"o")
        self.write("d/gone.txt", b"g")
        self.ok("put", "d")
        (self.home / "d" / "gone.txt").unlink()                  # really gone: a folder put mirrors it, and that is not said file by file
        code, _o, err = self.sf("put", "d", "--exclude", "f0.txt", "--exclude", "sub")
        self.assertEqual(code, 0, err)
        self.assertIn("Warning: d/f0.txt, d/sub/deep.txt: stored before and now left out by --exclude, so this put hides them from the view", err)
        self.assertNotIn("gone.txt", err)
        self.assertNotIn("d/other", err)
        code, _o, err = self.sf("put", "d", "--exclude", "f0.txt", "--exclude", "sub")
        self.assertNotIn("stored before", err)                   # already hidden: nothing new to say

    def test_a_folder_put_says_a_stored_file_it_hides_because_it_is_now_a_link_or_another_root(self):
        import os
        self.write("d/keep.txt", b"k")
        self.write("d/a.txt", b"a")
        self.write("d/inner/b.txt", b"b")
        self.ok("put", "d")
        self.write("d/inner/.sfblob", b"# sfblob root v1\nroot: other\n")
        linked = True
        (self.home / "d" / "a.txt").unlink()
        try:
            os.symlink(self.home / "d" / "keep.txt", self.home / "d" / "a.txt")
        except (OSError, NotImplementedError):
            linked = False
            (self.home / "d" / "a.txt").write_bytes(b"a")
        code, _o, err = self.sf("put", "d")
        self.assertEqual(code, 0, err)
        self.assertIn("d/inner/b.txt: stored before and now under a folder that is its own root", err)
        if linked:
            self.assertIn("d/a.txt: stored before and now a symlink or not a regular file", err)

    def test_init_with_no_address_lists_the_libraries(self):
        m = overlay_cli.Machine(home=self.home, config_dir=self.home / "cfg", cache_dir=self.home / "c", libraries=lambda: ["Alpha", "Beta"])
        code, out, _e = self.sf("init", machine=m)
        self.assertEqual(code, 0)
        self.assertIn("Beta", out)
        self.assertIn("sfblob init seafile://LIBRARY/FOLDER", out)


class TheOpener(_Cli):
    def setUp(self) -> None:
        super().setUp()
        self.ok("init", ADDRESS)

    def test_a_put_of_many_replaced_files_asks_the_server_once_per_layer_not_once_per_path(self):
        for i in range(30):
            self.write(f"d/f{i}.txt", b"one")
        self.ok("put", "d")
        for i in range(30):
            self.write(f"d/f{i}.txt", b"changed!")
        calls: "list[str]" = []
        real = self.store._listing

        def counting(path, **k):
            calls.append(path)
            return real(path, **k)

        self.store._listing = counting                                              # type: ignore[method-assign]
        real_me = cli_common._me
        cli_common._me = cli_put._me = lambda store: "bob@auth.local"
        try:
            code, _o, err = self.sf("put", "d")
        finally:
            cli_common._me = cli_put._me = real_me
            self.store._listing = real                                              # type: ignore[method-assign]
        self.assertEqual(code, 0, err)
        self.assertIn(sum(1 for c in calls if "/layers" in c), range(1, 6), calls)

    def test_a_department_library_is_not_mine_and_is_called_by_its_name(self):
        def answer(path: str, **_kw):
            if path.startswith("/api2/server-info"):
                return {"features": []}
            if path.startswith("/api/v2.1/repos/"):
                return {"owner_email": "7@seafile_group", "owner_name": "Research", "permission": "rw"}
            if path.startswith("/api2/repos/"):
                return {"owner": "7@seafile_group", "permission": "rw"}
            return []

        self.store.client._json_or_none = answer                                    # type: ignore[method-assign]
        self.store._sfblob_access = None                                            # type: ignore[attr-defined]
        acc = overlay_cli.library_access(self.store)
        self.assertFalse(acc.mine)
        self.assertTrue(acc.group_owned)
        self.assertEqual(acc.owner, "Research")

    def test_a_pro_non_owner_is_told_that_a_listing_may_be_incomplete(self):
        self.write("a.txt")
        self.ok("put", "a.txt")
        self.store.client.hidden_history_risk = lambda repo, noun="refs", **_kw: "this account is not the owner and a folder permission may hide part of it"      # type: ignore[method-assign]
        code, _o, err = self.sf("ls")
        self.assertEqual(code, 0, err)
        self.assertIn("what is listed or restored here may be incomplete", err)
        code, _o, err = self.sf("put", "a.txt", "--dry-run")
        self.assertEqual(code, 1)
        self.assertIn("folder permission", err)

    def test_status_and_put_use_one_cache(self):
        self.write("a.txt")
        self.ok("put", "a.txt")
        self.machine.cache_dir = self.work / "meta"
        keys = []
        real = overlay_session.store_key

        def spy(*a):
            keys.append(a)
            return real(*a)

        overlay_session.store_key = spy                                                 # type: ignore[assignment]
        try:
            self.ok("status")
            self.ok("put", "a.txt")
        finally:
            overlay_session.store_key = real                                            # type: ignore[assignment]
        self.assertEqual(len({k[3] for k in keys}), 1, "every verb keys the cache by the same marker id")
        self.assertNotEqual(keys[0][3], "")


class TheClocks(_Cli):
    def test_verify_judges_by_the_stores_time_not_this_machines(self):
        self.ok("init", ADDRESS)
        self.write("a.txt", b"precious")
        self.ok("put", "a.txt")
        sha = next(iter(self.writer.read_store().view_entries().values()))[0]
        self.ok("delete", "a.txt", "--yes")
        self.stub.files[self.rid].pop(f"{self.store.root}/blobs/{sha[:2]}/{sha}")        # the object is lost while the delete is still inside its wait
        self.machine.now = lambda: 4_000_000_000                                         # this machine's clock is 30 years fast
        code, out, err = self.sf("status", "--verify")
        self.assertNotEqual(code, 0, out + err)
        self.assertIn("an object a layer names is not under its name and could not be brought back", out + err)


class TheUndoAnswer(_Cli):
    def test_undoing_a_layer_delete_says_when_a_path_delete_still_hides_the_file(self):
        self.ok("init", ADDRESS)
        self.write("a.txt", b"one")
        self.ok("put", "a.txt")
        layer = self.writer.read_store().layers[0].id
        self.ok("delete", "a.txt", "--yes")
        self.ok("delete", "--at", layer[:12], "--yes")
        code, out, err = self.sf("undo", "--at", layer[:12])
        self.assertNotEqual(code, 0, "nothing came back: it must not say back")
        self.assertNotIn("back: layer", out)
        self.assertIn("another delete may still hide it", err + out)


class TheGetNamesTheWriter(_Cli):
    def test_a_get_that_leaves_a_different_file_alone_says_who_wrote_the_stored_one(self):
        self.ok("init", ADDRESS)
        self.write("a.txt", b"stored")
        self.ok("put", "a.txt")
        self.write("a.txt", b"my own different bytes")
        real = self.store._listing

        def with_modifier(path, **k):
            listing = real(path, **k)
            if listing is not None and "/layers/" in path:
                for e in listing.entries:
                    e["modifier_email"], e["modifier_name"] = "alice-id@auth.local", "Alice"
            return listing

        self.store._listing = with_modifier                                            # type: ignore[method-assign]
        real_me = placement.account
        placement.account = lambda store: "alice-id@auth.local"                              # the stored file is this account's: it is restored in place, so the clash is met
        try:
            code, out, err = self.sf("get", "a.txt")
        finally:
            placement.account = real_me
            self.store._listing = real                                                 # type: ignore[method-assign]
        self.assertEqual(code, 4)
        self.assertIn("the stored version was written by Alice", out + err)


class TheMarkerStaysHome(_Cli):
    def test_a_roots_marker_is_never_stored(self):
        self.ok("init", ADDRESS)
        self.write("proj/a.txt", b"x")
        self.ok("root", "work", str(self.home / "proj"))
        self.ok("put", str(self.home / "proj"))
        self.assertEqual(sorted(self.writer.read_store().view_entries()), ["+work/a.txt"])

    def test_get_into_a_root_whose_folder_moved_does_not_recreate_the_old_path(self):
        import shutil
        self.ok("init", ADDRESS)
        self.write("proj/a.txt", b"x")
        self.ok("root", "work", str(self.home / "proj"))
        self.ok("put", str(self.home / "proj"))
        shutil.rmtree(self.home / "proj")
        code, _o, err = self.sf("get", "+work/a.txt")
        self.assertEqual(code, 1)
        self.assertIn("is not there", err)
        self.assertFalse((self.home / "proj").exists())



class NothingFreesByItself(_Cli):
    def test_put_delete_and_status_leave_what_is_due_and_free_removes_it(self):
        self.ok("init", ADDRESS)
        self.stub.faults["keep_days"] = -1
        self.ok("config", "wait", "2h")
        self.write("a.txt", b"hello")
        self.ok("put", "a.txt")
        key = next(k for k in self.stub.files[self.rid] if k.endswith("/" + hashlib.sha256(b"hello").hexdigest()))
        self.ok("delete", "a.txt", "--yes")
        self.stub.clock += 30 * 86400
        self.write("b.txt", b"other")
        self.ok("put", "b.txt")
        self.ok("delete", "b.txt", "--yes")
        self.ok("status")
        self.assertIn(key, self.stub.files[self.rid])
        self.ok("free")
        self.assertNotIn(key, self.stub.files[self.rid])


if __name__ == "__main__":
    unittest.main()
