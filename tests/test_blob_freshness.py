"""The freshness proof for ``gc``'s reads (PROTOCOL.md I9 and section 10; STORE.md D6): the id chain and the witness.

The stub's ``listing_cache`` fault stands for a caching proxy in front of the server (1: keyed on the whole URL, 2: ignoring the
nonce); ``listing_ids`` makes it send the ``oid`` header and the entries' ids the way Seafile does.  Each test fails when the check it
names is removed.
"""

from __future__ import annotations

import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_blob_store import SHA, StoreCase  # noqa: E402

from git_remote_seafile.blob import freshness, pins, refs  # noqa: E402

REF = refs.full(f"sha256:{SHA}")
OTHER = refs.full("sha256:" + "ab" * 32)


def _fresh_root(store, witness=None):
    root = freshness._root(store)
    if witness is not None:
        freshness.require_shown(store, root, freshness.GC, lambda name: name == witness, f"the listing of the store's root is not proved fresh: no {witness}")
    return root


def read_all_verified(store, witness=None):
    """The pins, from listings proved fresh by the id chain (and, with *witness*, by the witness file), as ``free`` reads them."""
    view = freshness.pins_view(store, _fresh_root(store, witness))
    return {name: pins._read_pin_files(store, name, list(listing.entries)) for name, listing in sorted(view.items())}


class _WithAStore(StoreCase):
    def setUp(self) -> None:
        super().setUp()
        self.store.put(self.source)                         # the marker
        self.stub.faults["listing_ids"] = 1                 # Seafile sends the oid header and the entries' ids


class ARootThatShowsMyFile(_WithAStore):
    """``require_shown``, the one place that says "this root is newer than my write"."""

    def test_the_folder_must_show_it_at_every_depth(self):
        self.client.mkdir_p(self.store.repo_id, f"{self.store.root}/gc/runs")
        for folder in ("gc", "gc/runs"):
            self.client.upload_file(self.store.repo_id, f"{self.store.root}/{folder}", "mine", b"x", replace=False)
            root = _fresh_root(self.store)
            with self.subTest(folder):
                self.assertIn("mine", freshness.require_shown(self.store, root, folder, lambda n: n == "mine", "not shown").names())
                with self.assertRaisesRegex(freshness.NotFresh, "^not shown$"):
                    freshness.require_shown(self.store, root, folder, lambda n: n == "other", "not shown")

    def test_a_folder_that_is_not_there_shows_nothing(self):
        with self.assertRaises(freshness.NotFresh):
            freshness.require_shown(self.store, _fresh_root(self.store), "gc/none", lambda n: True, "not shown")

    def test_nobody_else_decides_it(self):
        import ast
        found = {}
        for path in pathlib.Path(freshness.__file__).parent.glob("*.py"):
            for function in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(function, ast.FunctionDef) and any(isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "names" for n in ast.walk(function)):
                    found.setdefault(path.name, set()).add(function.name)
        self.assertEqual(found, {
            "freshness.py": {"require_shown", "any_object_copy"},
            "overlay_gc.py": {"_runs_listed_now", "_sweep_staging"},          # read what is there; neither asks for a file of its own
            "overlay_put.py": {"_root_showing"},          # needs every folder on the way to a layer
        }, "use freshness.require_shown to see that a listing is newer than a write")


class ChainTests(_WithAStore):
    def test_an_honest_server_gives_the_same_pins_as_a_plain_read(self):
        pins.write(self.store, "keep", [REF])
        pins.write(self.store, "other", [OTHER])
        self.assertEqual(read_all_verified(self.store), pins.read_all(self.store))

    def test_a_store_with_no_pins_is_no_pins(self):
        self.assertEqual(read_all_verified(self.store), {})

    def test_a_server_that_sends_no_oid_header_fails_closed_and_says_which(self):
        pins.write(self.store, "keep", [REF])
        self.stub.faults["listing_ids"] = 0
        with self.assertRaises(freshness.NotFresh) as caught:
            read_all_verified(self.store)
        self.assertIn("no oid header", str(caught.exception))

    def test_a_pin_folder_that_was_listed_and_is_gone_stops_the_read(self):
        pins.write(self.store, "keep", [REF])
        real = self.store._listing

        def vanish(path: str, **kwargs):
            return None if path.endswith("/pins/keep") else real(path, **kwargs)

        self.store._listing = vanish        # type: ignore[method-assign]
        with self.assertRaises(freshness.NotFresh) as caught:
            read_all_verified(self.store)
        self.assertIn("is gone", str(caught.exception))

    def test_a_child_whose_oid_is_not_the_id_its_parent_gave_is_refused(self):
        # M6 (section 10): a stale child under a fresh parent
        pins.write(self.store, "keep", [REF])
        real = self.store._listing

        def stale_child(path: str, **kwargs):
            listing = real(path, **kwargs)
            if listing is not None and path.endswith("/pins/keep"):
                from git_remote_seafile.listing import Listing
                return Listing(listing.path, listing.entries, "0" * 40)          # the id of an older state of the folder
            return listing

        self.store._listing = stale_child   # type: ignore[method-assign]
        with self.assertRaises(freshness.NotFresh) as caught:
            read_all_verified(self.store)
        self.assertIn("not the folder", str(caught.exception))


class CachingProxyTests(_WithAStore):
    def test_a_cache_keyed_on_the_url_cannot_answer_a_nonced_listing_from_before_a_write(self):
        pins.write(self.store, "keep", [REF])
        self.stub.faults["listing_cache"] = 1
        first = read_all_verified(self.store)                 # warms the cache with every plain request; ours carry a nonce
        pins.write(self.store, "late", [OTHER])
        second = read_all_verified(self.store)
        self.assertEqual(set(first), {"keep"})
        self.assertEqual(set(second), {"keep", "late"})            # the new pin is seen: each nonce is a new URL

    def test_a_cache_that_ignores_the_nonce_is_caught_by_the_witness(self):
        pins.write(self.store, "keep", [REF])
        witness = freshness.write_witness(self.store, "run1")
        self.stub.faults["listing_cache"] = 2                      # the proxy is switched on now: its first answers are the real ones
        read_all_verified(self.store, witness)                # fills the cache
        pins.write(self.store, "late", [OTHER])
        witness2 = freshness.write_witness(self.store, "run2")     # written after the cache was filled
        with self.assertRaises(freshness.NotFresh) as caught:
            read_all_verified(self.store, witness2)
        self.assertIn("witness", str(caught.exception))

    def test_without_the_witness_a_consistently_stale_chain_is_not_detected_and_that_is_why_gc_writes_one(self):
        # The honest limit of the chain alone: every level stale together agrees with itself.  A read-only ``--plan`` has no witness.
        pins.write(self.store, "keep", [REF])
        self.stub.faults["listing_cache"] = 2
        read_all_verified(self.store)
        pins.write(self.store, "late", [OTHER])
        stale = read_all_verified(self.store)
        self.assertEqual(set(stale), {"keep"})                     # the new pin is missing and nothing noticed


class WitnessTests(_WithAStore):
    def test_the_witness_is_shown_by_an_honest_root(self):
        witness = freshness.write_witness(self.store, "run1")
        self.assertIn("run1", witness)
        root = _fresh_root(self.store, witness)
        self.assertIsNotNone(root.entry("gc"))

    def test_a_witness_that_is_not_in_the_listing_is_refused(self):
        with self.assertRaises(freshness.NotFresh):
            _fresh_root(self.store, "witness-never-written")


if __name__ == "__main__":
    unittest.main()
