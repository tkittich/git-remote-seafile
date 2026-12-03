"""A seeded fuzzer of the format reader: whatever is under ``layers/``, ``pending/``, ``deletes/`` or ``settings/``, ``decode`` raises nothing but ``FormatError``, and ``load`` with what it
accepts never raises, neither then nor when the view, the keep set and the verdict are asked.  ``FORMAT_FUZZ=200000`` for a long run (default 3000)."""
from __future__ import annotations

import copy
import gzip
import hashlib
import os
import pathlib
import random
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from git_remote_seafile.blob import format_v1 as fmt  # noqa: E402
from git_remote_seafile.blob import overlay as ov  # noqa: E402

ROUNDS = int(os.environ.get("FORMAT_FUZZ", "3000"))
H = "ab" * 32
NOW = 1_800_000_000

SEEDS: "list[tuple[str, dict]]" = [
    ("layer", {"v": 1, "kind": "layer", "seq": 3, "machine": "m", "parents": [H], "expires": NOW, "complete": ["d"], "links": {"skipped": [], "followed": []},
               "tree": {"": {"mtime_ns": 0, "entries": [["a.txt", "f", 3, 5, 0, H], ["d", "d"]]}, "d": {"mtime_ns": 7, "entries": [["b", "f", 4, 5, 1, H]]}}}),
    ("pending", {"v": 1, "kind": "pending", "nonce": "a" * 16, "seq": 4, "ttl": 100, "for": "put", "machine": "m", "objects": [H]}),
    ("delete", {"v": 1, "kind": "delete", "nonce": "b" * 16, "seq": 5, "wait": 100, "machine": "m", "path": "d/b", "layer": None}),
    ("undo", {"v": 1, "kind": "undo", "nonce": "c" * 16, "seq": 6, "cancels": H, "paths": ["d/b"], "expires": NOW, "machine": "m"}),
    ("setting", {"v": 1, "kind": "setting", "seq": 1, "nonce": "d" * 16, "name": "wait", "value": 60, "machine": "m"}),
]

WEIRD: "list[object]" = [None, True, False, 0, 1, -1, 2 ** 63, 2 ** 70, -(2 ** 70), 1.5, "", "x", "..", "a/b", "\x00", "\ud800", "é", H, H.upper(), "f" * 4000, [], [[]], [None], {}, {"": {}},
                         {"mtime_ns": 0, "entries": []}, "d", "f", ["a", "f", 1, 1, 0, H], ["a", "d"]]


def _places(obj: object, path: "tuple" = ()) -> "list[tuple]":
    out = [path]
    if isinstance(obj, dict):
        for k, v in obj.items():
            out += _places(v, (*path, k))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            out += _places(v, (*path, i))
    return out


def mutate(rng: random.Random, obj: dict) -> object:
    out: object = copy.deepcopy(obj)
    for _ in range(rng.choice((1, 1, 1, 2, 3, 5))):
        where = rng.choice(_places(out))
        if not where:
            continue
        parent = out
        for k in where[:-1]:
            parent = parent[k]                                  # type: ignore[index]
        last, op = where[-1], rng.random()
        if op < 0.6:
            parent[last] = copy.deepcopy(rng.choice(WEIRD))     # type: ignore[index]
        elif op < 0.75:
            del parent[last]                                    # type: ignore[attr-defined]
        elif isinstance(parent, list):
            parent.insert(rng.randrange(len(parent) + 1), copy.deepcopy(parent[last]))
        else:
            parent[rng.choice(("x", "needs", "v", "tree", "path", ""))] = copy.deepcopy(rng.choice(WEIRD))      # type: ignore[index]
    return out


def stored(kind: str, obj: object, rng: random.Random) -> "tuple[str, bytes] | None":
    """The mutated object as a writer that checks nothing would store it: the right name for its bytes, so that the reader gets as far as the fields."""
    try:
        data = fmt.canon(obj)
    except (ValueError, TypeError, UnicodeError):
        return None
    rid = hashlib.sha256(data).hexdigest()
    good = next(o for k, o in SEEDS if k == kind)
    path = fmt.path_of(kind, good, rid)
    if kind in fmt.GZ:
        data = gzip.compress(data, mtime=0)
    if rng.random() < 0.2:                                       # and sometimes damaged bytes under that name
        cut = bytearray(data)
        for _ in range(rng.choice((1, 3, 20))):
            cut[rng.randrange(len(cut))] = rng.randrange(256)
        data = bytes(cut[: rng.randrange(len(cut) + 1)]) if rng.random() < 0.5 else bytes(cut)
    return path, data


class FormatReader(unittest.TestCase):
    def test_the_seeds_are_valid(self):
        for kind, obj in SEEDS:
            path, data, _rid = fmt.encode(kind, obj)
            self.assertEqual(fmt.decode(path, data)[0], kind)

    def test_nothing_but_a_format_error_comes_out_and_what_is_accepted_can_be_used(self):
        rng = random.Random(20261204)
        goods = [(fmt.encode(k, o)[0], 5, fmt.encode(k, o)[1]) for k, o in SEEDS]
        accepted = 0
        for i in range(ROUNDS):
            kind, seed = rng.choice(SEEDS)
            made = stored(kind, mutate(rng, seed), rng)
            if made is None:
                continue
            path, data = made
            with self.subTest(i=i, kind=kind):
                try:
                    fmt.decode(path, data)
                    accepted += 1
                except fmt.FormatError:
                    pass
                st = ov.load([*goods, (path, 6, data)])
                st.view_entries()
                st.keep_set(NOW)
                st.verdict(NOW)
                st.tips()
                if st.name_seq < fmt.MAX_SEQ - 1:
                    st.next_seq()
                st.setting("wait")
        self.assertGreater(accepted, ROUNDS // 100, "the mutations never reach an accepted record: the fuzzer fuzzes nothing")


if __name__ == "__main__":
    unittest.main()
