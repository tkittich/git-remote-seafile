"""The server behaviours this project's safety rests on, written once and run twice.

Every check here is a **contract**: something the helper and the snapshot tool rely on, measured on a
real server (CE and Pro 13.0.x; ``EDGE_CASES.md`` SERVER rows, ``ROOT_CLASSES.md`` class F).  The stub
claims to behave this way; the real server is the judge.  So the same class runs

* against the stub, on every test run (``tests/test_contract.py``), and
* against the CE and Pro containers, in ``tests/test_realserver.py`` (``realserver.yml``).

A stub that drifts from the server fails the second run; a server release that changes a behaviour the
design rests on fails it too.  Each test names the EDGE_CASES row it backs.

A user of this class provides ``self.client`` (a ``SeafileClient``), ``self.rid`` and ``self.folder``
(a scratch folder, unique to the run, that exists).
"""

from __future__ import annotations

import threading
from typing import Any

from git_remote_seafile.client import SeafileAPIError, SeafileClient


class ServerContract:
    client: "object"
    rid: str
    folder: str

    # -- helpers ---------------------------------------------------------------
    def _names(self, sub: str) -> list[str]:
        return sorted(e["name"] for e in self.client.list_dir(self.rid, f"{self.folder}/{sub}"))  # type: ignore[attr-defined]

    def _put(self, sub: str, name: str, data: bytes, replace: bool = True) -> None:
        self.client.mkdir_p(self.rid, f"{self.folder}/{sub}")  # type: ignore[attr-defined]
        self.client.upload_file(self.rid, f"{self.folder}/{sub}", name, data, replace=replace)  # type: ignore[attr-defined]

    def _read(self, sub: str, name: str) -> str:
        return self.client.get_file_text(self.rid, f"{self.folder}/{sub}/{name}")  # type: ignore[attr-defined,no-any-return]

    # -- S1: a taken name is numbered, never refused ----------------------------
    def test_contract_a_rename_onto_a_taken_name_numbers_the_moved_file(self):
        """Seafile renames onto ``name (1)`` and answers success: nothing says whose bytes landed where."""
        self._put("rename", "taken", b"first")
        self._put("rename", "moving", b"second")
        self.client.rename_entry(self.rid, f"{self.folder}/rename/moving", "taken")  # type: ignore[attr-defined]
        self.assertEqual(self._names("rename"), ["taken", "taken (1)"])
        self.assertEqual(self._read("rename", "taken"), "first")
        self.assertEqual(self._read("rename", "taken (1)"), "second")

    def test_contract_a_rename_to_a_free_name_moves_the_file(self):
        self._put("rename-free", "moving", b"bytes")
        self.client.rename_entry(self.rid, f"{self.folder}/rename-free/moving", "free")  # type: ignore[attr-defined]
        self.assertEqual(self._names("rename-free"), ["free"])

    def test_contract_a_folder_renamed_or_moved_onto_a_taken_name_is_numbered(self):
        """F38, F39 (W514): ``repair`` and ``upgrade`` move whole folders, and a refusal was all the stub could answer."""
        ask: "Any" = self.client
        for how in ("rename", "move"):
            with self.subTest(how):
                sub = f"folder-{how}"
                self._put(f"{sub}/taken", "a", b"first")
                self._put(f"{sub}/moving" if how == "rename" else f"{sub}/stage/taken", "b", b"second")
                if how == "rename":
                    ask.rename_dir(self.rid, f"{self.folder}/{sub}/moving", "taken")
                else:
                    ask.move_entries(self.rid, f"{self.folder}/{sub}/stage", ["taken"], f"{self.folder}/{sub}")
                self.assertEqual([n for n in self._names(sub) if n != "stage"], ["taken", "taken (1)"])
                self.assertEqual((self._read(f"{sub}/taken", "a"), self._read(f"{sub}/taken (1)", "b")), ("first", "second"))

    # -- M9 / M10: replace=1 overwrites in one operation ------------------------
    def test_contract_an_upload_with_replace_overwrites_the_name_in_place(self):
        """The repair of a damaged object rests on this: one file, the new bytes, no numbered copy."""
        self._put("overwrite", "name", b"old content")
        self._put("overwrite", "name", b"new content, longer", replace=True)
        self.assertEqual(self._names("overwrite"), ["name"])
        self.assertEqual(self._read("overwrite", "name"), "new content, longer")
        entry = self.client.list_dir(self.rid, f"{self.folder}/overwrite")[0]  # type: ignore[attr-defined]
        self.assertEqual(entry["size"], len(b"new content, longer"))

    def test_contract_an_upload_without_replace_onto_a_taken_name_makes_a_numbered_copy(self):
        self._put("noreplace", "name", b"one")
        self._put("noreplace", "name", b"two", replace=False)
        self.assertEqual(self._names("noreplace"), ["name", "name (1)"])
        self.assertEqual(self._read("noreplace", "name"), "one")

    # -- listing facts -------------------------------------------------------------
    def test_contract_a_listing_reports_type_and_size(self):
        self._put("listing", "f.txt", b"abc")
        self._put("listing/sub", "inner", b"x")
        by_name = {e["name"]: e for e in self.client.list_dir(self.rid, f"{self.folder}/listing")}  # type: ignore[attr-defined]
        self.assertEqual((by_name["f.txt"]["type"], by_name["f.txt"]["size"]), ("file", 3))
        self.assertEqual(by_name["sub"]["type"], "dir")

    def test_contract_a_folders_id_is_its_contents_hash(self):
        """The view replace proves a folder is the one it built by this id (view_dirid.py, 12 of 12)."""
        self._put("dirid", "a", b"1")
        self._put("dirid", "b", b"2")
        first = next(e for e in self.client.list_dir(self.rid, self.folder) if e["name"] == "dirid")  # type: ignore[attr-defined]
        self.assertTrue(first.get("id"))
        again = next(e for e in self.client.list_dir(self.rid, self.folder) if e["name"] == "dirid")  # type: ignore[attr-defined]
        self.assertEqual(first["id"], again["id"])
        self._put("dirid", "c", b"3")
        changed = next(e for e in self.client.list_dir(self.rid, self.folder) if e["name"] == "dirid")  # type: ignore[attr-defined]
        self.assertNotEqual(first["id"], changed["id"])

    # -- deletes ---------------------------------------------------------------------
    def test_contract_an_empty_folder_has_the_id_of_nothing(self):
        """``gc`` deletes a leftover folder only on this id, for a listing that shows nothing may be a wrong answer (W754)."""
        def shown() -> object:
            return {e["name"]: e.get("id") for e in self.client.list_dir(self.rid, self.folder, fresh=True)}.get("empty-id")  # type: ignore[attr-defined]

        self.client.mkdir_p(self.rid, f"{self.folder}/empty-id")  # type: ignore[attr-defined]
        self.assertEqual(shown(), "0" * 40)  # type: ignore[attr-defined]
        self._put("empty-id", "a.txt", b"a")
        self.assertNotEqual(shown(), "0" * 40)  # type: ignore[attr-defined]
        self.client.delete_entry(self.rid, f"{self.folder}/empty-id/a.txt")  # type: ignore[attr-defined]
        self.assertEqual(shown(), "0" * 40)  # type: ignore[attr-defined]

    def test_contract_a_copy_of_a_folder_keeps_the_empty_folders_in_it(self):
        """``upgrade`` compares its backup copy with the original, folders too: one left out made every later upgrade refuse (release review 17)."""
        self._put("copied/full", "a.txt", b"a")
        self.client.mkdir_p(self.rid, f"{self.folder}/copied/empty/deeper")  # type: ignore[attr-defined]
        self.client.mkdir_p(self.rid, f"{self.folder}/copies")  # type: ignore[attr-defined]
        self.client.copy_entries(self.rid, self.folder, ["copied"], f"{self.folder}/copies")  # type: ignore[attr-defined]
        self.assertEqual(self._names("copies/copied"), ["empty", "full"])
        self.assertEqual(self._names("copies/copied/empty"), ["deeper"])
        self.assertEqual(self._read("copies/copied/full", "a.txt"), "a")

    def test_contract_a_delete_removes_a_file_and_a_folder_with_its_contents(self):
        self._put("delete/inner", "f", b"x")
        self._put("delete", "g", b"y")
        self.client.delete_entry(self.rid, f"{self.folder}/delete/g")  # type: ignore[attr-defined]
        self.assertEqual(self._names("delete"), ["inner"])
        self.client.delete_entry(self.rid, f"{self.folder}/delete/inner")  # type: ignore[attr-defined]
        self.assertEqual(self._names("delete"), [])

    def test_contract_a_delete_of_a_name_that_is_not_there_still_answers_success(self):
        """Why a ref is read before it is deleted: the answer cannot tell a delete from a no-op."""
        self.client.mkdir_p(self.rid, f"{self.folder}/delete-missing")  # type: ignore[attr-defined]
        self.client.delete_entry(self.rid, f"{self.folder}/delete-missing/never-was")  # type: ignore[attr-defined]

    # -- conditional update (what a ref update rests on) -------------------------------
    def test_contract_an_update_of_a_file_changed_since_the_head_keeps_the_other_value(self):
        """``update-api?head=``: refused as a conflict copy, answered 200 (EDGE_CASES R-rows, probe_cas)."""
        self._put("cas", "main", b"one\n")
        old = self.client.head_commit_id(self.rid)  # type: ignore[attr-defined]
        self.client.update_file(self.rid, f"{self.folder}/cas/main", b"two\n", head=old, read_timeout=60)  # type: ignore[attr-defined]
        self.assertEqual(self._read("cas", "main"), "two")
        self.client.update_file(self.rid, f"{self.folder}/cas/main", b"three\n", head=old, read_timeout=60)  # type: ignore[attr-defined]
        self.assertEqual(self._read("cas", "main"), "two")
        self.assertEqual(len([n for n in self._names("cas") if "SFConflict" in n]), 1, self._names("cas"))

    # -- update-api when the file is not what it was at the head (probe_cas2) ---------------
    def test_contract_an_update_of_a_file_deleted_since_the_head_creates_it_again(self):
        """Why a ref deleted by another client can come back (EDGE_CASES R-rows): nothing refuses this."""
        self._put("cas-gone", "main", b"one\n")
        head = self.client.head_commit_id(self.rid)  # type: ignore[attr-defined]
        self.client.delete_entry(self.rid, f"{self.folder}/cas-gone/main")  # type: ignore[attr-defined]
        self.client.update_file(self.rid, f"{self.folder}/cas-gone/main", b"two\n", head=head, read_timeout=60)  # type: ignore[attr-defined]
        self.assertEqual(self._read("cas-gone", "main"), "two")

    def test_contract_an_update_of_a_file_that_was_not_there_at_the_head_is_refused(self):
        self._put("cas-absent", "other", b"x\n")
        head = self.client.head_commit_id(self.rid)  # type: ignore[attr-defined]
        with self.assertRaises(SeafileAPIError):  # type: ignore[attr-defined]
            self.client.update_file(self.rid, f"{self.folder}/cas-absent/never", b"y\n", head=head, read_timeout=60)  # type: ignore[attr-defined]
        self.assertEqual(self._names("cas-absent"), ["other"])

    def test_contract_an_update_with_a_head_that_does_not_exist_changes_nothing(self):
        self._put("cas-bogus", "main", b"one\n")
        with self.assertRaises(SeafileAPIError):  # type: ignore[attr-defined]
            self.client.update_file(self.rid, f"{self.folder}/cas-bogus/main", b"two\n", head="0" * 40, read_timeout=60)  # type: ignore[attr-defined]
        self.assertEqual(self._read("cas-bogus", "main"), "one")

    # -- the dangerous one (haiwen/seafile#3130, M4) -------------------------------------
    def test_contract_an_upload_with_replace_onto_a_folder_takes_the_folder_and_its_contents(self):
        """Why every ``replace=1`` onto a name that may be a folder is checked first (``refuse_folder``, the
        repair's listing).  If a server release changes this, this test says so."""
        self._put("onto-folder/name", "precious", b"keep me")
        self.client.upload_file(self.rid, f"{self.folder}/onto-folder", "name", b"file", replace=True)  # type: ignore[attr-defined]
        entries = self.client.list_dir(self.rid, f"{self.folder}/onto-folder")  # type: ignore[attr-defined]
        self.assertEqual([(e["name"], e["type"]) for e in entries], [("name", "file")])

    # -- writers at once (M1) ----------------------------------------------------------------
    def test_contract_writers_overwriting_one_name_with_the_same_bytes_leave_those_bytes(self):
        """Two repairers of one damaged object (sizes under the chunk threshold)."""
        good = b"g" * 4096
        self._put("race", "name", b"damaged")
        for _round in range(5):
            clients = [SeafileClient(server_url=self.client.server_url, token=self.client.token) for _ in range(3)]  # type: ignore[attr-defined]
            errors: list[str] = []

            def write(client: SeafileClient, errors: list[str] = errors) -> None:
                try:
                    client.upload_file(self.rid, f"{self.folder}/race", "name", good, replace=True)
                except Exception as exc:
                    errors.append(str(exc))

            threads = [threading.Thread(target=write, args=(c,)) for c in clients]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            self.assertEqual(errors, [])
            self.assertEqual(self._read("race", "name"), good.decode())
            self.assertIn("name", self._names("race"))
