"""The repairs of round 16 to the format (DESIGN_REVIEW_TRIAGE_R16.md J1 to J11, J17): each is a case a reviewer ran against the first freeze."""

from __future__ import annotations

import gzip
import json
import random
import unittest

from git_remote_seafile.blob import format_v1 as bf
from git_remote_seafile.blob import overlay as ov

H = "a" * 64
PEND = {"v": 1, "kind": "pending", "nonce": "0123456789abcdef", "seq": 12, "ttl": 100, "for": "put", "machine": "m", "objects": [H]}
LAYER = {"v": 1, "kind": "layer", "seq": 13, "parents": [], "expires": 6500, "machine": "m", "complete": [], "links": {"skipped": [], "followed": []},
         "tree": {"": {"mtime_ns": 0, "entries": [["a", "f", 1, 0, 0, H]]}}}


class TheRenewalIsNotACopy(unittest.TestCase):
    """J1: a renewal carries its own nonce, so it is its own record with its own listed time; a retried upload of the same write is still one record."""

    def test_two_writes_of_one_put_are_two_records_and_a_retry_is_one(self):
        first, renewal = PEND, dict(PEND, nonce="fedcba9876543210")
        p1, d1, _ = bf.encode("pending", first)
        p2, d2, _ = bf.encode("pending", renewal)
        self.assertNotEqual(p1, p2)
        st = ov.load([(p1, 1000, d1), (p2, 6400, d2), (p1 + " (1)", 1003, d1)])
        self.assertEqual(sorted(r.mtime for r in st.pending), [1000, 6400])
        lay_path, lay_data, _ = bf.encode("layer", LAYER)
        st = ov.load([(p1, 1000, d1), (p2, 6400, d2), (lay_path, 6499, lay_data)])
        self.assertEqual(st.keep_set(4701)[1], set())                   # the renewal still protects the object
        self.assertEqual(st.keep_set(4701)[0], {H})

    def test_the_same_machine_two_puts_do_not_share_a_pending_file(self):
        a, b = dict(PEND, nonce="1" * 16), dict(PEND, nonce="2" * 16)
        self.assertNotEqual(bf.encode("pending", a)[0], bf.encode("pending", b)[0])

    def test_a_nonce_is_required_on_pending_undo_and_delete(self):
        for kind, o in (("pending", PEND), ("delete", {"v": 1, "kind": "delete", "nonce": "1" * 16, "seq": 1, "wait": 5, "machine": "m", "path": "a", "layer": None}),
                        ("undo", {"v": 1, "kind": "undo", "nonce": "1" * 16, "seq": 1, "cancels": H, "paths": "all", "expires": 5, "machine": "m"})):
            bf.validate(o, kind)
            bad = {k: v for k, v in o.items() if k != "nonce"}
            with self.assertRaises(bf.FormatError):
                bf.validate(bad, kind)


class TheSettingNameParses(unittest.TestCase):
    def test_a_setting_with_hyphens_in_its_name_and_machine_round_trips(self):
        o = {"v": 1, "kind": "setting", "name": "pending-expiry", "value": 3600, "machine": "work-laptop"}
        path, data, rid = bf.encode("setting", o)
        self.assertEqual(path, "settings/" + rid)
        self.assertEqual(bf.decode(path, data)[1], o)
        st = ov.load([(path, 5, data)])
        self.assertEqual((len(st.settings), st.invalid_total()), (1, 0))


class TheDecoderIsTotal(unittest.TestCase):
    def refused(self, kind, o):
        with self.assertRaises(bf.FormatError):
            bf.encode(kind, o)

    def test_the_cases_reviewers_ran(self):
        tree = lambda e: dict(LAYER, tree={"": {"mtime_ns": 0, "entries": [e]}})           # noqa: E731
        self.refused("layer", tree(["\ud800", "f", 1, 0, 0, H]))                              # a lone surrogate
        self.refused("layer", dict(LAYER, complete=[1, "a"]))                                 # mixed types
        self.refused("layer", tree(["a", "f", 1, 0, True, H]))                                # x is an int, not true
        self.refused("pending", dict(PEND, seq=bf.MAX_SEQ + 1))
        self.refused("pending", dict(PEND, v=0))
        self.refused("pending", {k: v for k, v in PEND.items() if k != "machine"})
        self.refused("pending", dict(PEND, ttl=0))
        self.refused("pending", dict(PEND, ttl=bf.MAX_TTL + 1))
        self.refused("delete", {"v": 1, "kind": "delete", "nonce": "1" * 16, "seq": 1, "wait": bf.MAX_WAIT + 1, "machine": "m", "path": "a", "layer": None})
        self.refused("undo", {"v": 1, "kind": "undo", "nonce": "1" * 16, "seq": 1, "cancels": H, "paths": [], "expires": 5, "machine": "m"})
        self.refused("layer", dict(LAYER, links={"skipped": ["z", "b"], "followed": []}))     # unsorted
        self.refused("layer", dict(LAYER, tree={"": {"mtime_ns": 0, "entries": [["a", "f", 1, 0, 0, H]]}, "a": {"mtime_ns": 0, "entries": []}}))   # a file and a tree a
        bf.encode("layer", dict(LAYER, tree={"": {"mtime_ns": -5, "entries": [["a", "f", 1, -86400 * 10**9, 0, H]]}}))          # before 1970: stored

    def test_nan_is_not_json_and_a_second_gzip_member_is_refused(self):
        path, data, _ = bf.encode("pending", PEND)
        with self.assertRaises(bf.FormatError):
            bf.decode(path, data + data)
        o = dict(PEND, extra=float("nan"))
        with self.assertRaises(ValueError):
            bf.canon(o)
        body = bf.canon(PEND)[:-1] + b',"zz":NaN}'
        with self.assertRaises(bf.FormatError):
            bf.decode(path, gzip.compress(body))

    def test_a_padded_shard_and_an_oversized_seq_name_are_not_ours(self):
        _, _, rid = bf.encode("layer", LAYER)
        self.assertIsNone(bf.parse_path(f"layers/00/0000000013-{rid}"))
        self.assertIsNone(bf.parse_path(f"layers/0/10000000000-{rid}"))
        self.assertTrue(bf.is_ours("layers/7/anything") and not bf.is_ours("blobs/ab/x"))

    def test_any_json_value_decodes_or_raises_format_error_nothing_else(self):
        rnd = random.Random(11)
        atoms = [None, True, False, 0, 1, -1, 2**70, "a", "", "a/b", "\ud800", [], {}, H, 1.5]

        def gen(d=0):
            r = rnd.random()
            if d > 3 or r < 0.4:
                return rnd.choice(atoms)
            if r < 0.7:
                return [gen(d + 1) for _ in range(rnd.randrange(4))]
            return {rnd.choice(["v", "kind", "seq", "tree", "complete", "parents", "entries", "machine", "nonce", "paths", "objects", "links", "expires", "x"]): gen(d + 1)
                    for _ in range(rnd.randrange(6))}

        for kind in ("layer", "pending", "delete", "undo", "setting"):
            for _ in range(3000):
                o = gen()
                if isinstance(o, dict) and rnd.random() < 0.5:
                    o = dict(o, v=1, kind=kind)
                try:
                    bf.validate(o, kind)
                except bf.FormatError:
                    pass

    def test_a_valid_record_with_mutated_json_values_never_raises_out_of_load(self):
        rnd = random.Random(5)
        for kind, o in (("layer", LAYER), ("pending", PEND)):
            for _ in range(500):
                m = json.loads(json.dumps(o))
                key = rnd.choice(sorted(m))
                m[key] = rnd.choice([None, [], {}, "x", -1, [1, "a"], 2**80, "\ud800"])
                try:
                    path, data, _ = bf.encode(kind, m)
                except bf.FormatError:
                    continue
                ov.load([(path, 1, data)])


if __name__ == "__main__":
    unittest.main()
