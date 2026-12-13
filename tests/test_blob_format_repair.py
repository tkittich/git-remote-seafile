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
        o = {"v": 1, "kind": "setting", "seq": 1, "nonce": "00000000000000c4", "name": "pending-expiry", "value": 3600, "machine": "work-laptop"}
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


class TheRound17Repairs(unittest.TestCase):
    """DESIGN_REVIEW_TRIAGE_R17.md K5, K10, K11, K13, K14 and the claim from names (K3)."""

    def test_a_delete_record_without_one_of_its_two_keys_is_refused_by_every_door(self):
        base = {"v": 1, "kind": "delete", "nonce": "1" * 16, "seq": 1, "wait": 5, "machine": "m", "path": "a", "layer": None}
        bf.encode("delete", base)
        for gone in ("path", "layer"):
            bad = {k: v for k, v in base.items() if k != gone}
            if gone == "layer":
                bad["layer"] = None
                del bad["layer"]
            with self.assertRaises(bf.FormatError):
                bf.encode("delete", bad)
        # a hand-made file that omits the key is invalid for the reader too, and never reaches view() or keep_set()
        body = bf.canon({k: v for k, v in base.items() if k != "layer"})
        import hashlib
        rid = hashlib.sha256(body).hexdigest()
        st = ov.load([(f"deletes/0/0000000001-{rid}", 1, body)])
        self.assertEqual((st.deletes, st.invalid), ([], {"deletes": 1}))
        st.view()
        st.keep_set(10)

    def test_every_required_key_of_every_kind_is_required(self):
        samples = {
            "layer": LAYER, "pending": PEND,
            "delete": {"v": 1, "kind": "delete", "nonce": "1" * 16, "seq": 1, "wait": 5, "machine": "m", "path": "a", "layer": None},
            "undo": {"v": 1, "kind": "undo", "nonce": "1" * 16, "seq": 1, "cancels": H, "paths": "all", "expires": 5, "machine": "m"},
            "setting": {"v": 1, "kind": "setting", "seq": 1, "nonce": "1" * 16, "name": "wait", "value": 5, "machine": "m"},
        }
        for kind, o in samples.items():
            bf.encode(kind, o)
            for key in o:
                if key in ("needs",) or (kind == "undo" and key == "expires"):          # an undo's own `expires` is a writer's word no reader uses: optional (round 3, the format freeze)
                    continue
                bad = {k: v for k, v in o.items() if k != key}
                with self.assertRaises(bf.FormatError, msg=f"{kind} without {key}"):
                    bf.encode(kind, bad)

    def test_a_name_that_is_not_nfc_is_refused_by_encode_and_not_by_the_reader(self):
        nfd = "café"
        o = json.loads(json.dumps(LAYER))
        o["tree"][""]["entries"] = [[nfd, "f", 1, 0, 0, H]]
        with self.assertRaises(bf.FormatError):
            bf.encode("layer", o)
        o["tree"][""]["entries"] = [["café", "f", 1, 0, 0, H]]
        path, data, _ = bf.encode("layer", o)
        self.assertEqual(bf.decode(path, data)[1], o)

    def test_a_setting_written_again_with_the_same_value_is_a_new_record_and_the_newest_wins(self):
        def setting(value, nonce):
            return {"v": 1, "kind": "setting", "seq": 1, "nonce": nonce, "name": "wait", "value": value, "machine": "m"}
        a, b, c = (bf.encode("setting", setting(v, n)) for v, n in ((7, "a" * 16), (3, "b" * 16), (7, "c" * 16)))
        st = ov.load([(a[0], 100, a[1]), (b[0], 200, b[1]), (c[0], 300, c[1])])
        self.assertEqual(st.setting("wait").obj["value"], 7)
        self.assertEqual(st.setting("wait").mtime, 300)
        self.assertEqual(len(st.settings), 3)
        self.assertIsNone(st.setting("housekeeping"))
        tie = ov.load([(a[0], 100, a[1]), (b[0], 100, b[1])])
        self.assertEqual(tie.setting("wait").id, max(a[2], b[2]))               # one second: the larger id

    def test_the_claim_counts_the_seq_in_every_name_even_an_unreadable_file(self):
        path, data, _ = bf.encode("pending", PEND)
        st = ov.load([(path, 5, data[:-3] + b"zzz"), (f"layers/4/0000004321-{'a' * 64}", 5, b"junk")])
        self.assertEqual(st.invalid, {"pending": 1, "layers": 1})
        self.assertEqual(st.next_seq(), 4322)

    def test_the_verdict_before_the_run_file_needs_no_now(self):
        st = ov.load([])
        self.assertEqual(st.verdict(None), ("free", ""))
        path, data, _ = bf.encode("pending", PEND)
        bad = ov.load([(path, 5, data[:-3] + b"zzz")])
        self.assertEqual(bad.verdict(None)[0], "refuse")
