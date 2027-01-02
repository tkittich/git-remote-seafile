"""The format v1 freeze (BLOB_FORMAT_V1.md): round trips, golden ids, the ` (1)` rule, and a fuzz of mutated files that must never raise anything but FormatError."""

from __future__ import annotations

import gzip
import hashlib
import json
import pathlib
import random
import unittest

from git_remote_seafile.blob import format_v1 as bf

H1, H2, H3 = "a" * 64, "b" * 64, "0123456789abcdef" * 4

LAYER = {"v": 1, "kind": "layer", "seq": 1234, "parents": [H1], "expires": 1795950000, "machine": "laptop",
         "complete": ["data/photos"], "links": {"skipped": [], "followed": ["data/link"]},
         "tree": {"data": {"mtime_ns": 5, "entries": [["notes.txt", "f", 12, 1700000000000000000, 0, H2], ["photos", "d"]]},
                  "data/photos": {"mtime_ns": 6, "entries": [["a.jpg", "f", 3, 1700000000000000001, 1, H3]]}}}
PENDING = {"v": 1, "kind": "pending", "nonce": "0123456789abcdef", "seq": 1234, "ttl": 21600, "machine": "laptop", "for": "put", "objects": sorted([H2, H3])}
DELETE = {"v": 1, "kind": "delete", "nonce": "00000000000000a1", "seq": 2000, "wait": 604800, "machine": "laptop", "path": "data/photos", "layer": None}
UNDO = {"v": 1, "kind": "undo", "nonce": "00000000000000b2", "seq": 2001, "cancels": H1, "paths": "all", "expires": 1795950000, "machine": "desk"}
SETTING = {"v": 1, "kind": "setting", "seq": 1, "nonce": "00000000000000c3", "name": "housekeeping", "value": "report-only", "machine": "laptop"}
SAMPLES = {"layer": LAYER, "pending": PENDING, "delete": DELETE, "undo": UNDO, "setting": SETTING}

# Golden ids are in tests/data_blob_format_v1_golden.json: a change to any of them is a change of the format (a new ``v``), never a refactor.


class RoundTrips(unittest.TestCase):
    def test_every_kind_round_trips_and_names_itself(self):
        for kind, o in SAMPLES.items():
            with self.subTest(kind):
                path, data, rid = bf.encode(kind, o)
                k2, o2, r2 = bf.decode(path, data)
                self.assertEqual((k2, o2, r2), (kind, o, rid))
                self.assertEqual(bf.parse_path(path)[0], kind)

    def test_the_id_does_not_depend_on_the_compression(self):
        path, data, rid = bf.encode("layer", LAYER)
        other = gzip.compress(bf.canon(LAYER), compresslevel=1, mtime=12345)
        self.assertNotEqual(data, other)
        self.assertEqual(bf.decode(path, other)[2], rid)

    def test_the_bytes_are_deterministic(self):
        self.assertEqual(bf.encode("layer", LAYER), bf.encode("layer", dict(reversed(list(LAYER.items())))))

    def test_golden_ids_are_pinned(self):
        ids = {k: bf.encode(k, o)[2] for k, o in SAMPLES.items()}
        golden = json.loads((pathlib.Path(__file__).resolve().parent / "data_blob_format_v1_golden.json").read_text(encoding="utf-8"))
        self.assertEqual(ids, golden)

    def test_a_layer_file_is_a_gzip_stream_and_a_delete_record_is_plain_ascii_json(self):
        self.assertEqual(bf.encode("layer", LAYER)[1][:2], b"\x1f\x8b")
        data = bf.encode("delete", DELETE)[1]
        self.assertEqual(json.loads(data.decode("ascii")), DELETE)
        self.assertNotIn(b" ", data)


class Unicode(unittest.TestCase):
    def test_non_ascii_names_are_escaped_and_sorted_by_utf8_bytes(self):
        o = json.loads(json.dumps(LAYER))
        o["tree"]["data"]["entries"] = [["café", "f", 1, 2, 0, H2], ["notes.txt", "f", 12, 3, 0, H2], ["photos", "d"], ["😀", "f", 1, 2, 0, H3]]
        path, data, _ = bf.encode("layer", o)
        body = gzip.decompress(data)
        self.assertTrue(body.isascii())
        self.assertIn(rb"\ud83d\ude00", body)
        self.assertEqual(bf.decode(path, data)[1], o)
        o["tree"]["data"]["entries"].sort(key=lambda e: e[0], reverse=True)
        with self.assertRaises(bf.FormatError):
            bf.validate(o, "layer")


class Names(unittest.TestCase):
    def test_paths(self):
        p, _, rid = bf.encode("layer", LAYER)
        self.assertEqual(p, f"layers/1/0000001234-{rid}")
        self.assertTrue(bf.encode("undo", UNDO)[0].endswith(".undo"))
        self.assertTrue(bf.encode("pending", PENDING)[0].startswith("pending/0000001234-"))
        self.assertEqual(bf.encode("setting", SETTING)[0], "settings/" + bf.record_id(SETTING))

    def test_trailing_newline_is_refused_in_paths_and_fields(self):
        p, _, rid = bf.encode("layer", LAYER)
        self.assertIsNone(bf.parse_path(p + "\n"))
        self.assertIsNone(bf.parse_path(f"settings/{rid}\n"))
        bad_setting = dict(SETTING, name="wait\n")
        with self.assertRaises(bf.FormatError):
            bf.validate(bad_setting, "setting")

    def test_a_server_copy_name_is_recognised_before_the_extension(self):
        p, _, rid = bf.encode("undo", UNDO)
        copy = p[:-len(".undo")] + " (1).undo"
        self.assertEqual(bf.parse_path(copy), ("undo", 2001, rid, 1))
        self.assertIsNone(bf.parse_path("deletes/2/0000001234-" + rid))            # the shard must be seq // 1000
        p2, _, r2 = bf.encode("layer", LAYER)
        self.assertEqual(bf.parse_path(p2 + " (2)")[3], 2)

    def test_a_copy_of_the_same_content_is_one_record_with_the_earliest_time(self):
        p, data, rid = bf.encode("layer", LAYER)
        got = bf.one_record([(p + " (1)", 105, data), (p, 100, data)])
        self.assertEqual((got[0], got[2], got[3]), ("layer", rid, 100))
        self.assertEqual(bf.one_record([(p + " (1)", 105, data)])[3], 105)           # the original is gone: the copy's time
        self.assertIsNone(bf.one_record([(p + " (1)", 105, data[:-3] + b"xyz")]))   # a copy of different content is ignored

    def test_a_file_whose_content_does_not_match_its_name_is_refused(self):
        p, data, _ = bf.encode("delete", DELETE)
        with self.assertRaises(bf.FormatError):
            bf.decode(p, data.replace(b"photos", b"photoz"))
        with self.assertRaises(bf.FormatError):
            bf.decode("layers/0/0000000001-" + H1, data)


class Validation(unittest.TestCase):
    def bad(self, kind, mutate):
        o = json.loads(json.dumps(SAMPLES[kind]))
        mutate(o)
        with self.assertRaises(bf.FormatError):
            bf.validate(o, kind)

    def test_layer_rules(self):
        self.bad("layer", lambda o: o["tree"]["data"]["entries"].reverse())                       # sorted by name
        self.bad("layer", lambda o: o["complete"].append(""))                                    # never the top
        self.bad("layer", lambda o: o["tree"].pop("data/photos"))                                # a folder entry needs its tree
        self.bad("layer", lambda o: o["tree"]["data"]["entries"][0].__setitem__(5, "xyz"))       # a hash is 64 hex
        self.bad("layer", lambda o: o["tree"]["data"]["entries"][0].__setitem__(0, "a/b"))       # a name has no slash
        self.bad("layer", lambda o: o.update(parents=[H2, H1]))                                  # parents sorted
        self.bad("layer", lambda o: o.update(seq=-1))
        self.bad("layer", lambda o: o.update(machine="a b"))

    def test_delete_undo_pending_setting_rules(self):
        self.bad("delete", lambda o: o.update(layer=H1))                                         # a path or a layer, not both
        self.bad("delete", lambda o: o.update(path=None))
        self.bad("delete", lambda o: o.update(path="../x"))
        self.bad("undo", lambda o: o.update(paths=["b", "a"]))
        self.bad("pending", lambda o: o.update(objects=[H2, H3]))
        self.bad("pending", lambda o: o.update(**{"for": "x"}))
        self.bad("setting", lambda o: o.update(name="Bad Name"))

    def test_a_later_format_is_too_new_not_corrupt(self):
        o = dict(DELETE, v=2)
        with self.assertRaises(bf.TooNew):
            bf.validate(o, "delete")
        with self.assertRaises(bf.TooNew):
            bf.validate(dict(DELETE, needs=["packs"]), "delete")
        bf.validate(dict(DELETE, extra_optional_field=1), "delete")                              # an unknown optional field is ignored


class WhyAFileIsRefused(unittest.TestCase):
    """Each check of ``decode`` alone: with one of them gone, a later one refuses for another reason or none does."""
    def test_each_reason_is_said(self):
        path, _data, rid = bf.encode("delete", DELETE)
        body = bf.canon(DELETE)
        layer_path, layer, _ = bf.encode("layer", LAYER)
        spaced = json.dumps(DELETE).encode("ascii")
        spaced_path = path.replace(rid, hashlib.sha256(spaced).hexdigest())
        for why, where, data in (("not a path of this format", "deletes/nothing", body), ("not in canonical form", spaced_path, spaced),
                                 ("does not hash to the id", path, bf.canon(dict(DELETE, wait=DELETE["wait"] + 1))),
                                 ("not exactly one complete gzip member", layer_path, layer + layer), ("not exactly one complete gzip member", layer_path, layer + b"x"),
                                 ("not exactly one complete gzip member", layer_path, layer[:-4])):
            with self.subTest(why, size=len(data)), self.assertRaisesRegex(bf.FormatError, why):
                bf.decode(where, data)


class Fuzz(unittest.TestCase):
    def test_a_mutated_file_is_refused_or_identical_and_never_crashes(self):
        rnd = random.Random(7)
        for kind, o in SAMPLES.items():
            path, data, _ = bf.encode(kind, o)
            for _ in range(400):
                b = bytearray(data)
                how = rnd.choice(("flip", "cut", "double", "drop", "junk"))
                if how == "flip" and b:
                    b[rnd.randrange(len(b))] ^= 1 << rnd.randrange(8)
                elif how == "cut" and b:
                    b = b[:rnd.randrange(len(b))]
                elif how == "double":
                    b = b + b
                elif how == "drop" and b:
                    del b[rnd.randrange(len(b))]
                else:
                    b = bytearray(rnd.randbytes(rnd.randrange(0, 50)))
                try:
                    got = bf.decode(path, bytes(b))
                except bf.FormatError:
                    continue
                self.assertEqual(got[1], o, f"{kind}: a mutated file decoded to something else ({how})")

    def test_a_gzip_bomb_is_refused(self):
        bomb = gzip.compress(b"0" * (bf.MAX_DECOMPRESSED + 10), compresslevel=1)
        with self.assertRaises(bf.FormatError):
            bf.inflate(bomb)

    def test_a_layer_over_the_cap_stops_the_writer(self):
        big = json.loads(json.dumps(LAYER))
        old = bf.MAX_COMPRESSED
        bf.MAX_COMPRESSED = 50
        try:
            with self.assertRaises(bf.FormatError):
                bf.encode("layer", big)
        finally:
            bf.MAX_COMPRESSED = old


class Scale(unittest.TestCase):
    def test_a_folder_at_or_under_a_file_of_the_same_layer_is_still_refused(self):
        h = "a" * 64
        for tree in ({"": {"mtime_ns": 1, "entries": [["a", "f", 1, 1, 0, h]]}, "a": {"mtime_ns": 1, "entries": []}},
                     {"": {"mtime_ns": 1, "entries": [["a", "f", 1, 1, 0, h], ["b", "d"]]}, "b": {"mtime_ns": 1, "entries": [["c", "d"]]}, "b/c": {"mtime_ns": 1, "entries": []}, "a": {"mtime_ns": 1, "entries": []}}):
            obj = {"v": 1, "kind": "layer", "seq": 1, "parents": [], "expires": 1800000000, "machine": "b", "complete": [], "links": {"skipped": [], "followed": []}, "tree": tree}
            with self.assertRaises(bf.FormatError):
                bf.encode("layer", obj)

    def test_a_layer_of_many_folders_and_files_is_validated_in_linear_time(self):
        """Round 21 (Gemini): the check 'no folder under a file of the same layer' compared every folder with every file (12 s for 100,000 files in 1,000 folders)."""
        import hashlib
        import time

        def cost(folders: int) -> float:
            """The least processor time of three runs: a limit in seconds failed on a CI machine that was measuring coverage (1.14 s for 1.0), so what is judged is how the time grows."""
            tree = {"": {"mtime_ns": 1, "entries": [[n, "d"] for n in sorted(f"d{d}" for d in range(folders))]}}
            for d in range(folders):
                tree[f"d{d}"] = {"mtime_ns": 1, "entries": [[f"f{i:04d}", "f", 10 + i, 1700000000000000000 + i, 0, hashlib.sha256(f"{d}-{i}".encode()).hexdigest()]
                                                           for i in range(100)]}
            obj = {"v": 1, "kind": "layer", "seq": 1, "parents": [], "expires": 1800000000, "machine": "b", "complete": [], "links": {"skipped": [], "followed": []}, "tree": tree}
            took = []
            for _ in range(3):
                t = time.process_time()
                path, data, _rid = bf.encode("layer", obj)
                bf.decode(path, data)
                took.append(time.process_time() - t)
            return min(took)

        small, large = cost(100), cost(400)
        self.assertLess(large / max(small, 0.02), 9.0, f"4 times the folders took {small:.2f} s, then {large:.2f} s: about 4 times is linear, about 13 the quadratic check")


if __name__ == "__main__":
    unittest.main()
