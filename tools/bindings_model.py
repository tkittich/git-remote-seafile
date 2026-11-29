#!/usr/bin/env python3
"""An exhaustive small model of stores, bindings and names (BLOB_BINDINGS_RULES.md, the round-trip rule; draft 9 section 3).

Stdlib only.  Grown from Gemini's round 13 bindings model, rebuilt around the one rule the maintainer chose (decision D8):

    a path's name must map back to the same path (``local(name(p)) == p``), or the tool refuses and says how to fix it.

A *binding* is (folder, prefix, store).  ``name(p)`` is the prefix of the **deepest** binding whose folder holds ``p``, then the place of
``p`` inside that folder.  ``local(store, n)`` is the folder of the binding of that store with the **longest** prefix that matches ``n``.
The model checks, over every set of up to three bindings of a small world (folders ``h``, ``h/a``, ``h/a/b``, ``h/ab``, ``h/e``,
``h/a/z``, ``e``; prefixes ``""``, ``a``, ``e``, ``a/b``; two stores) and every file and folder put in it:

  V0  no path has two deepest bindings (a tie: which store?)
  V1  a put that is accepted round-trips: ``local(store, name(p)) == p``  (the contract: put X then get X returns X)
  V2  the store a put goes to is the store of the deepest binding (computed here from the folders alone, not by the model's own rule)
  V3  a folder put that is accepted writes into **one** store, and every file in it round-trips
  V4  ``config map`` is complete for what exists when it runs: after the maps are accepted, no file that already exists is shadowed
      (a path that becomes shadowed because a folder is created later is the put's refusal, not a surprise at map time)
  V7  every refusal's hint works: following it is accepted, and the put then goes through (the maintainer: refusals must be usable)

``Cfg`` switches one rule off each (an ablation, as in tools/view_model.py); each must turn some check red.  Not modelled: Windows and
WSL paths to one disk (names depend only on the relative places, tested in tests/test_bindings_model.py), case-insensitive volumes
(a rule of the same shape; the model compares as given), a moved binding's count.

    python tools/bindings_model.py [DEPTH]          # depth 3 is the default, about a minute
"""

from __future__ import annotations

import itertools
import sys
from dataclasses import dataclass

F = ("h", "h/a", "h/a/b", "h/ab", "h/e", "h/a/z", "e")      # folders that may exist (every file probe is "<folder>/f")
PREFIXES = ("", "a", "e", "a/b")
STORES = ("S", "T")
FRESH = ("m1", "m2", "m3", "m4", "m5", "m6", "m7")           # prefixes no folder of the world is called: what a hint proposes
PROBES = tuple(f"{f}/f" for f in F)


@dataclass(frozen=True)
class Cfg:
    deepest: bool = True          # the deepest binding wins (False: the first one added)
    longest: bool = True          # a name goes to the longest matching prefix (False: the first one added)
    one_folder: bool = True       # a folder is bound once
    one_prefix: bool = True       # a prefix belongs to one folder per store
    map_check: bool = True        # config map refuses what would shadow an existing folder
    put_check: bool = True        # put refuses a path whose name does not map back
    stop_cross: bool = True       # a folder put stops at a child binding of another store
    boundary: bool = True         # a folder holds "h/a/b" but not "h/ab" when it is "h/a" (False: plain startswith)


@dataclass(frozen=True)
class B:
    folder: str
    prefix: str
    store: str


@dataclass(frozen=True)
class Refusal:
    reason: str           # outside | tie | shadowed | crosses | folder-twice | prefix-taken | shadow
    culprit: tuple = ()   # the bindings or folders the message names


def parent(p: str) -> str:
    return p.rsplit("/", 1)[0] if "/" in p else ""


def under(path: str, folder: str, cfg: Cfg) -> bool:
    return path == folder or (path.startswith(folder + "/") if cfg.boundary else path.startswith(folder))


def rel(path: str, folder: str) -> str:
    return path[len(folder):].lstrip("/")


def deepest(bs, path, cfg):
    held = [b for b in bs if under(path, b.folder, cfg)]
    if not held:
        return None
    if not cfg.deepest:
        return held[0]
    top = max(len(b.folder) for b in held)
    tied = [b for b in held if len(b.folder) == top]
    return tied[0] if len(tied) == 1 else "tie"


def name(b: B, path: str) -> str:
    r = rel(path, b.folder)
    return f"{b.prefix}/{r}" if b.prefix and r else (b.prefix or r)


def local(bs, store, n, cfg):
    """(binding, local path) that name ``n`` of ``store`` goes to, or None."""
    hits = []
    for b in bs:
        if b.store != store:
            continue
        if b.prefix == "":
            hits.append((b, n))
        elif n == b.prefix:
            hits.append((b, ""))
        elif n.startswith(b.prefix + "/"):
            hits.append((b, n[len(b.prefix) + 1:]))
    if not hits:
        return None
    b, rest = max(hits, key=lambda h: len(h[0].prefix)) if cfg.longest else hits[0]
    return b, (f"{b.folder}/{rest}" if rest else b.folder)


def claim_place(x: B, y: B):
    """The local folder that binding ``x`` gives to the name ``y.prefix`` (None if ``y.prefix`` is not inside ``x``'s names)."""
    if x.prefix == "":
        rest = y.prefix
    elif y.prefix == x.prefix:
        rest = ""
    elif y.prefix.startswith(x.prefix + "/"):
        rest = y.prefix[len(x.prefix) + 1:]
    else:
        return None
    return f"{x.folder}/{rest}" if rest else x.folder


def add(bs, new: B, dirs, cfg: Cfg):
    """``config map``: the new list of bindings, or a Refusal."""
    for b in bs:
        if cfg.one_folder and b.folder == new.folder:
            return Refusal("folder-twice", (b,))
        if b.store != new.store:
            continue
        if cfg.one_prefix and b.prefix == new.prefix:
            return Refusal("prefix-taken", (b,))
        if cfg.map_check:
            for x, y in ((b, new), (new, b)):
                place = claim_place(x, y)
                if place and place != y.folder and place in dirs:
                    return Refusal("shadow", (x, y, place))
    return bs + (new,)


def fresh_prefix(bs, new: B, dirs, cfg):
    """The prefix a hint proposes for ``new``: the first fresh one that ``config map`` accepts."""
    for p in FRESH:
        if not isinstance(add(bs, B(new.folder, p, new.store), dirs, cfg), Refusal):
            return p
    return None


def put_file(bs, q, cfg):
    b = deepest(bs, q, cfg)
    if b is None:
        return Refusal("outside")
    if b == "tie":
        return Refusal("tie")
    n = name(b, q)
    got = local(bs, b.store, n, cfg)
    if cfg.put_check and (got is None or got[1] != q):
        # every other binding of the store whose prefix starts the name and is longer than this one's: they all claim it
        claim = tuple(c for c in bs if c.store == b.store and c != b and len(c.prefix) > len(b.prefix)
                      and (n == c.prefix or n.startswith(c.prefix + "/")))
        return Refusal("shadowed", claim or ((got[0],) if got else (b,)))
    return (b.store, n, b)


def put_typed(bs, q, links, cfg):
    """``put PATH`` where PATH may be a symlink: refused, with the target as the hint (no ``--follow`` flag: one more option, and
    ``put link`` then deleting the link would leave ``get link`` with nothing to find)."""
    if q in links:
        return Refusal("symlink", (links[q],))
    return put_file(bs, q, cfg)


def put_folder(bs, f, dirs, cfg, exclude=(), universe=PROBES):
    """``put FOLDER``: every file under it, or a Refusal that names the folders in the way."""
    top = deepest(bs, f, cfg)
    if top is None:
        return Refusal("outside")
    if top == "tie":
        return Refusal("tie")
    files = [q for q in universe if under(q, f, cfg) and parent(q) in dirs and not any(under(q, x, cfg) for x in exclude)]
    in_the_way, out = [], []
    for q in files:
        b = deepest(bs, q, cfg)
        if b == "tie":
            return Refusal("tie")
        if b is None:
            return Refusal("outside")
        if b.store != top.store and cfg.stop_cross:
            in_the_way.append(parent(q))
            continue
        r = put_file(bs, q, cfg)
        if isinstance(r, Refusal):
            in_the_way.append(parent(q))
        else:
            out.append((q, r))
    if in_the_way:
        return Refusal("crosses" if any(deepest(bs, q, cfg) not in (None, "tie") and deepest(bs, q, cfg).store != top.store
                                          for q in files) else "shadowed", tuple(sorted(set(in_the_way))))
    return out


def needed_dirs(bs):
    """The smallest world a person could have when binding: the bound folders and their parents."""
    d = set()
    for b in bs:
        p = b.folder
        while p:
            d.add(p)
            p = parent(p)
    return {x for x in d if x in F}


def check(bs, dirs_at_map, cfg: Cfg):
    """Violations of one set of bindings (the maps were accepted while ``dirs_at_map`` existed; every folder exists when putting)."""
    bad = []
    everything = set(F)
    for q in PROBES:                                            # V4, V0
        if parent(q) not in dirs_at_map:
            continue
        b = deepest(bs, q, cfg)
        if b == "tie":
            bad.append(("V0", q))
        elif b is not None:
            got = local(bs, b.store, name(b, q), cfg)
            if got is None or got[1] != q:
                bad.append(("V4", q, "shadowed by", got[0] if got else None))
    for q in PROBES:                                            # V1
        r = put_file(bs, q, cfg)
        if isinstance(r, Refusal):
            if r.reason == "tie":
                bad.append(("V0", q))
            continue
        store, n, _ = r
        got = local(bs, store, n, cfg)
        if got is None or got[1] != q:
            bad.append(("V1", q, store, n, got))
        if store != true_store(bs, q):
            bad.append(("V2", q, store, "should be", true_store(bs, q)))
    for f in F:                                                 # V3
        r = put_folder(bs, f, everything, cfg)
        if isinstance(r, Refusal):
            continue
        if len({s for _, (s, _, _) in r}) > 1:
            bad.append(("V3", f, "stores", sorted({s for _, (s, _, _) in r})))
        for q, (s, n, _) in r:
            got = local(bs, s, n, cfg)
            if got is None or got[1] != q:
                bad.append(("V3", f, q, s, n, got))
    return bad


def hints_work(bs, dirs_at_map, cfg: Cfg):
    """V7: follow each refusal's hint and see that it is accepted and the put goes through."""
    bad = []
    everything = set(F)
    for q in PROBES:
        r = put_file(bs, q, cfg)
        if not isinstance(r, Refusal):
            continue
        if r.reason == "outside":
            store = bs[0].store if bs else STORES[0]
            folder = parent(q)
            p = fresh_prefix(bs, B(folder, "", store), everything, cfg)
            nb = add(bs, B(folder, p, store), everything, cfg) if p is not None else None
            if nb is None or isinstance(nb, Refusal) or isinstance(put_file(nb, q, cfg), Refusal):
                bad.append(("V7 outside", q, bs))
        elif r.reason == "shadowed":
            nb = tuple(x for x in bs if x not in r.culprit)       # the hint: one `config map` per claimant, each to a fresh prefix
            for c in r.culprit:
                p = fresh_prefix(nb, B(c.folder, "", c.store), everything, cfg)
                nb = add(nb, B(c.folder, p, c.store), everything, cfg) if p is not None else None
                if nb is None or isinstance(nb, Refusal):
                    break
            if nb is None or isinstance(nb, Refusal) or isinstance(put_file(nb, q, cfg), Refusal):
                bad.append(("V7 shadowed", q, r.culprit, bs))
    for f in F:
        r = put_folder(bs, f, everything, cfg)
        if isinstance(r, Refusal) and r.reason in ("crosses", "shadowed"):
            again = put_folder(bs, f, everything, cfg, exclude=r.culprit)
            if isinstance(again, Refusal):
                bad.append(("V7 folder", f, r.culprit))
    return bad


def true_store(bs, q):
    """The store of the binding with the longest folder that really holds ``q`` (the oracle; independent of Cfg)."""
    held = [b for b in bs if q == b.folder or q.startswith(b.folder + "/")]
    return max(held, key=lambda b: len(b.folder)).store if held else None


def triples():
    return [B(f, p, s) for f in F for p in PREFIXES for s in STORES]


def configs(depth):
    """Every set of up to ``depth`` bindings, built by ``config map`` in some order (an order-sensitive refusal is tried both ways at 2)."""
    ts = triples()
    yield ()
    for t in ts:
        yield (t,)
    if depth >= 2:
        for a, b in itertools.permutations(ts, 2):
            yield (a, b)
    if depth >= 3:
        for c in itertools.combinations(ts, 3):
            yield c


def search(depth, cfg: Cfg, hints=True):
    """Build each configuration with ``add`` under both worlds; return (violations by kind, accepted, refused)."""
    found, accepted, refused = {}, 0, 0
    for seq in configs(depth):
        for dirs in (set(F), None):
            bs, ok = (), True
            world = dirs if dirs is not None else needed_dirs(seq)      # the folders exist before the maps: a binding's folder always does
            for b in seq:
                d = world
                r = add(bs, b, d, cfg)
                if isinstance(r, Refusal):
                    ok = False
                    refused += 1
                    break
                bs = r
            if not ok or not bs:
                continue
            accepted += 1
            d0 = world
            for v in check(bs, d0, cfg) + (hints_work(bs, d0, cfg) if hints else []):
                found.setdefault(v[0], (bs, v))
    return found, accepted, refused


# Not an ablation: "a prefix belongs to one folder per store" is a special case of the shadow check (the same prefix gives each folder the
# other's place), so taking it away changes the message ("prefix taken": the clearer one) and no result.  Cfg.one_prefix keeps the message.


ABLATIONS = {
    "deepest_binding_does_not_win": Cfg(deepest=False),
    "longest_prefix_does_not_win": Cfg(longest=False),
    "a_folder_may_be_bound_twice": Cfg(one_folder=False),
    "config_map_does_not_look_for_shadowed_folders": Cfg(map_check=False),
    "put_does_not_check_the_round_trip": Cfg(put_check=False),
    "folder_put_does_not_stop_at_another_stores_binding": Cfg(stop_cross=False),
    "a_folder_holds_its_name_prefix_siblings": Cfg(boundary=False),
}


def main(argv) -> int:
    depth = int(argv[1]) if len(argv) > 1 else 3
    res, acc, ref = search(depth, Cfg())
    print(f"== all rules on, depth {depth}: {acc} accepted configurations, {ref} refused maps, violations: {sorted(res) or 'none'}")
    bad = 1 if res else 0
    for k, (bs, v) in res.items():
        print(f"   {k}: {v}   with {bs}")
    for n, cfg in ABLATIONS.items():
        r, _, _ = search(min(depth, 2), cfg)
        print(f"== without {n}: {'RED ' + ', '.join(sorted(r)) if r else 'GREEN (the model cannot see this rule)'}")
        bad |= 0 if r else 1
    return bad


if __name__ == "__main__":
    sys.exit(main(sys.argv))
