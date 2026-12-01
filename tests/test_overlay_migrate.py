"""``sfblob migrate`` (git_remote_seafile/blob/overlay_migrate.py, BLOB_FOR_A_PERSON.md section 11): a 0.11 store, made with 0.11's own ``Store.put`` and ``pins.write``, becomes readable by the
overlay commands; additive, nothing uploaded again, nothing freed."""

from __future__ import annotations

import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_overlay_cli import ADDRESS, _Cli  # noqa: E402

from git_remote_seafile.blob import pins, refs  # noqa: E402


class _Old(_Cli):
    """A store as 0.11 left it: objects under ``blobs/``, pins naming some of them."""

    def setUp(self) -> None:
        super().setUp()
        self.ok("init", ADDRESS)

    def old_put(self, name: str, data: bytes) -> str:
        path = self.write(name, data, base=self.elsewhere)
        return self.store.put(path).ref.hex

    def blob_names(self) -> "list[str]":
        return sorted(k for k in self.stub.files.get(self.rid, {}) if "/blobs/" in k)


class TheMigration(_Old):
    def test_each_pin_and_what_no_pin_holds_become_names_and_nothing_is_uploaded_again(self):
        a, b, c = self.old_put("a.txt", b"alpha"), self.old_put("b.txt", b"bravo"), self.old_put("c.txt", b"loose")
        pins.write(self.store, "trip", [refs.parse("sha256:" + a), refs.parse("sha256:" + b)])
        before = self.blob_names()
        out = self.ok("migrate")
        self.assertIn("migrated 2 folders", out)
        self.assertEqual(self.blob_names(), before, "no object was uploaded, renamed or freed")
        listing = self.ok("ls", "migrated")
        self.assertIn("trip", listing)
        self.assertIn("_unpinned", listing)
        for h in (a, b):
            self.assertIn(f"sha256-{h[:12]}", self.ok("ls", "migrated/trip"))
        dest = self.work / "out"
        self.ok("get", "migrated/trip", "-o", str(dest))
        self.assertEqual(sorted(p.read_bytes() for p in dest.rglob("sha256-*")), [b"alpha", b"bravo"])
        self.assertTrue(any(c[:12] in line for line in self.ok("ls", "migrated/_unpinned").splitlines()))

    def test_the_pins_are_not_touched_so_a_0_11_client_still_works(self):
        a = self.old_put("a.txt", b"alpha")
        pins.write(self.store, "trip", [refs.parse("sha256:" + a)])
        self.ok("migrate")
        self.assertEqual(sorted(pins.read_all(self.store)), ["trip"])

    def test_a_record_file_names_the_files(self):
        a = self.old_put("a.txt", b"alpha")
        pins.write(self.store, "trip", [refs.parse("sha256:" + a)])
        record = self.work / "trip.record"
        record.write_text(f"photos/day1/a.txt\t5\tsha256:{a}\n", encoding="utf-8")
        out = self.ok("migrate", "--record", str(record))
        self.assertIn("1 named from a record", out)
        self.assertIn("a.txt", self.ok("ls", "migrated/trip/photos/day1"))

    def test_a_second_run_writes_nothing(self):
        a = self.old_put("a.txt", b"alpha")
        pins.write(self.store, "trip", [refs.parse("sha256:" + a)])
        self.ok("migrate")
        layers = len(self.writer.read_store().layers)
        out = self.ok("migrate")
        self.assertIn("migrated 0 folders", out)
        self.assertIn("1 folder already there", out)
        self.assertEqual(len(self.writer.read_store().layers), layers)

    def test_a_later_loose_object_is_added_and_the_earlier_ones_stay(self):
        a, c = self.old_put("a.txt", b"alpha"), self.old_put("c.txt", b"loose")
        pins.write(self.store, "trip", [refs.parse("sha256:" + a)])
        self.ok("migrate")
        d = self.old_put("d.txt", b"another loose one")             # a bare 0.11 put from another machine, after the first migration
        self.ok("migrate")
        listing = self.ok("ls", "migrated/_unpinned")
        for h in (c, d):
            self.assertIn(f"sha256-{h[:12]}", listing)

    def test_a_pin_that_names_a_missing_object_is_a_hole_and_the_rest_is_migrated(self):
        a = self.old_put("a.txt", b"alpha")
        pins.write(self.store, "trip", [refs.parse("sha256:" + a), refs.parse("sha256:" + "ab" * 32)])
        code, out, err = self.sf("migrate")
        self.assertEqual(code, 0, (out, err))
        self.assertIn("trip (1 object)", err)
        self.assertIn("1 file in all", out)

    def test_an_empty_pin_is_said_and_nothing_is_written_for_it(self):
        real = pins.read_all
        pins.read_all = lambda store, strict=False: {"nothing": []}                          # type: ignore[assignment]  # a pin folder with no pin file in it (0.11 never writes one; a person may; the stub does not list empty folders)
        try:
            code, out, err = self.sf("migrate")
        finally:
            pins.read_all = real                                                            # type: ignore[assignment]
        self.assertEqual(code, 0, (out, err))
        self.assertIn("Note: empty pins, nothing to name: nothing", err)

    def test_a_dry_run_writes_nothing(self):
        a = self.old_put("a.txt", b"alpha")
        pins.write(self.store, "trip", [refs.parse("sha256:" + a)])
        layers = len(self.writer.read_store().layers)
        out = self.ok("migrate", "--dry-run")
        self.assertIn("would migrate 1 folder", out)
        self.assertEqual(len(self.writer.read_store().layers), layers)

    def test_an_object_an_overlay_put_stored_is_not_called_unpinned(self):
        self.write("n.txt", b"overlay bytes")
        self.ok("put", "n.txt")
        a = self.old_put("a.txt", b"alpha")
        pins.write(self.store, "trip", [refs.parse("sha256:" + a)])
        code, out, err = self.sf("migrate", "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["folders"], 1, "only the pin: the object of the overlay put is named already")

    def test_init_says_a_store_with_pins_is_a_0_11_store(self):
        a = self.old_put("a.txt", b"alpha")
        pins.write(self.store, "trip", [refs.parse("sha256:" + a)])
        out = self.ok("init", "seafile://lib/other")
        self.assertIn("this is a 0.11 store (1 pin)", out)
        self.assertIn("sfblob migrate", out)

    def test_a_read_only_share_refuses_before_writing(self):
        a = self.old_put("a.txt", b"alpha")
        pins.write(self.store, "trip", [refs.parse("sha256:" + a)])
        def answer(path: str):
            if path.startswith("/api2/server-info"):
                return {"features": []}
            if path.startswith("/api/v2.1/repos/"):
                return {"owner_email": "ci@grs.invalid", "permission": "r"}
            if path.startswith("/api2/repos/"):
                return {"owner": "share", "permission": "r"}
            return None

        self.store.client._json_or_none = answer                                    # type: ignore[method-assign]
        layers = len(self.writer.read_store().layers)
        for argv in (("migrate",), ("migrate", "--dry-run")):
            code, _out, err = self.sf(*argv)
            self.assertEqual(code, 1, argv)
            self.assertIn("read-only", err)
        self.assertEqual(len(self.writer.read_store().layers), layers)
