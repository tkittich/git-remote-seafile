#!/usr/bin/env python3
r"""An exhaustive small model of stores, bindings and names (BLOB_BINDINGS_RULES.md, the round-trip rule; draft 11 section 3).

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
  V3b a folder put that is accepted emits only names under the folder's own name (``put ~/a`` never writes ``e/f`` because a child binding of
      the same store renames part of it: round 14, Gemini E4); a child binding of any store stops it
  V8  ``config map`` is **precise**: a shadow refusal for a place whose paths nobody would get the claimant's names for (a deeper binding holds them) is a
      defect; accepting it breaks none of V0 to V4 (round 14: Gemini E7 and GLM E4 counted 25 to 27% of the shadow refusals as harmless)
  V7  every refusal's hint works: following it is accepted, and the put then goes through (the maintainer: refusals must be usable)
  V7b a hint that moves a binding says how many stored names change place (round 14, GLM E7 and Gemini E8: ``config map E:\ edisk`` moved every
      stored ``e/...`` name onto the wrong disk without a word); a typed symlink's hint is followed through the binding check to a command that works

``Cfg`` switches one rule off each (an ablation, as in tools/view_model.py); each must turn some check red.  Not modelled: Windows and
WSL paths to one disk (names depend only on the relative places: a test shifts every folder under a new root and the names stay), and the
volume's own rules beyond the model (a folder's real case, short names).  **Case-insensitive disks are modelled** (``search_ci``: ``h`` and ``H``, ``h/a`` and
``H/A`` are one folder each, prefixes stay case-sensitive; V9 a spelling a binding holds refused as outside, V10 one disk folder bound twice;
``Cfg(fold=True)`` is the rule and compares as the disk does, ``fold=False`` goes red).  Also modelled
as functions with their own tests: ``move`` (``config map`` of a bound folder to the same store: how many stored names change place),
``rebind`` (the old drive is missing: offer the move), ``symlink_hint`` (the hint is followed to its end), ``config map`` over an existing *file*
(``files``) and the precise shadow check (a refusal only when the claimant would really get the paths).

    python tools/bindings_model.py [DEPTH]          # depth 3 is the default, about a minute
"""

from __future__ import annotations

import itertools
import sys
from dataclasses import dataclass, replace

F = ("h", "h/a", "h/a/b", "h/ab", "h/e", "h/a/z", "e")      # folders that may exist (every file probe is "<folder>/f")
PREFIXES = ("", "a", "e", "a/b")
STORES = ("S", "T")
CI = False                                                    # the disk is case-insensitive: ``h`` and ``H`` are one folder (the oracle's truth; see ``search_ci``)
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
    precise: bool = True          # config map refuses a shadowed place only if the claimant would really get the paths there (False: any place that exists)
    stop_child: bool = True       # a folder put stops at any child binding whose names leave the folder (False: only another store's)
    fold: bool = False            # the tool compares folders without case (a case-insensitive volume: the world ``CI`` below says whether the disk does)
    respell: bool = False         # the stored name uses the folder's own spelling, not the typed one (V11; only meaningful on a case-insensitive disk)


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


def _k(x: str, cfg: Cfg) -> str:
    return x.lower() if cfg.fold else x


def _eq(a: str, b: str) -> bool:
    """Are two spellings one place on the disk?  (The oracle: independent of ``Cfg``.)"""
    return a.lower() == b.lower() if CI else a == b


def under(path: str, folder: str, cfg: Cfg) -> bool:
    path, folder = _k(path, cfg), _k(folder, cfg)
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


def name(b: B, path: str, cfg: "Cfg | None" = None) -> str:
    r = rel(path, b.folder)
    if cfg is not None and cfg.respell and CI:
        r = r.lower()                 # the model's disk spells every folder in lower case: its own spelling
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


def add(bs, new: B, dirs, cfg: Cfg, files=frozenset()):
    """``config map``: the new list of bindings, or a Refusal.  ``files``: existing paths that are not folders (a file named like the place counts)."""
    for b in bs:
        if cfg.one_folder and _k(b.folder, cfg) == _k(new.folder, cfg):
            return Refusal("folder-twice", (b,))
        if b.store != new.store:
            continue
        if cfg.one_prefix and b.prefix == new.prefix:
            return Refusal("prefix-taken", (b,))
        if cfg.map_check:
            for x, y in ((b, new), (new, b)):
                place = claim_place(x, y)
                if place and _k(place, cfg) != _k(y.folder, cfg) and (_k(place, cfg) in {_k(d, cfg) for d in dirs | set(files)}):
                    if cfg.precise and deepest(bs + (new,), place, cfg) != x:
                        continue                     # a deeper binding holds the place: nothing there would get the claimant's names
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
    n = name(b, q, cfg)
    got = local(bs, b.store, n, cfg)
    if cfg.put_check and (got is None or not _eq(got[1], q)):
        # every other binding of the store whose prefix starts the name and is longer than this one's: they all claim it
        claim = tuple(c for c in bs if c.store == b.store and c != b and len(c.prefix) > len(b.prefix)
                      and (n == c.prefix or n.startswith(c.prefix + "/")))
        return Refusal("shadowed", claim or ((got[0],) if got else (b,)))
    return (b.store, n, b)


def put_typed(bs, q, links, cfg, follow=False):
    """``put PATH`` where PATH may be a symlink: refused, with the target as the hint; with ``--follow`` (decision D11) a followed link is **named from the
    link's own path** and goes through the round-trip check like any file (round 15, GLM E6); the link itself is never stored."""
    if q in links and not follow:
        return Refusal("symlink", (links[q],))
    return put_file(bs, q, cfg)


def put_folder(bs, f, dirs, cfg, exclude=(), universe=PROBES):
    """``put FOLDER``: every file under it, or a Refusal that names the folders in the way.  **The folder itself goes through the round-trip check first**:
    an empty folder whose name another binding claims would write a complete empty layer that hides everything stored under that name (round 15, Gemini E3)."""
    top = deepest(bs, f, cfg)
    if top is None:
        return Refusal("outside")
    if top == "tie":
        return Refusal("tie")
    own = put_file(bs, f, cfg)                                  # the folder as a path: its name must lead back to it
    if isinstance(own, Refusal) and own.reason == "shadowed":
        return Refusal("shadowed", own.culprit)                  # bindings (a claimant to move), not folders to exclude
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
        if b is not top and cfg.stop_child and not _stays_under(top, f, b, q):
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


def _stays_under(top, f, b, q):
    """Does a same-store child binding ``b`` leave ``q`` the name it would have had under the folder's own binding ``top``?  (Round 15, Gemini E2: comparing
    with the folder's name instead let ``put ~`` cross into a child that renames, because the home folder's own name is empty.)"""
    return name(b, q) == name(top, q)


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
            if got is None or not _eq(got[1], q):
                bad.append(("V4", q, "shadowed by", got[0] if got else None))
    if CI:
        for i, x in enumerate(bs):                              # V10: two bindings of one disk folder (the tool called them two folders)
            for y in bs[i + 1:]:
                if _eq(x.folder, y.folder):
                    bad.append(("V10", x, y))
    if CI:                                                      # V11: one disk file, one stored name (round 16, GLM E4: 512 of 3,088 configurations had two)
        for i, q1 in enumerate(PROBES):
            for q2 in PROBES[i + 1:]:
                if _eq(q1, q2):
                    r1, r2 = put_file(bs, q1, cfg), put_file(bs, q2, cfg)
                    if not isinstance(r1, Refusal) and not isinstance(r2, Refusal) and r1[1] != r2[1]:
                        bad.append(("V11", q1, q2, r1[1], r2[1]))
    for q in PROBES:                                            # V1
        r = put_file(bs, q, cfg)
        if isinstance(r, Refusal):
            if r.reason == "tie":
                bad.append(("V0", q))
            elif r.reason == "outside" and CI and true_store(bs, q) is not None:
                bad.append(("V9", q, "refused as outside, but a binding holds it"))      # a spelling of a bound folder is not "outside"
            continue
        store, n, _ = r
        got = local(bs, store, n, cfg)
        if got is None or not _eq(got[1], q):
            bad.append(("V1", q, store, n, got))
        if store != true_store(bs, q):
            bad.append(("V2", q, store, "should be", true_store(bs, q)))
    for f in F:                                                 # V3
        r = put_folder(bs, f, everything, cfg)
        if isinstance(r, Refusal):
            continue
        if len({s for _, (s, _, _) in r}) > 1:
            bad.append(("V3", f, "stores", sorted({s for _, (s, _, _) in r})))
        top = deepest(bs, f, cfg)
        for q, (s, n, b) in r:
            got = local(bs, s, n, cfg)
            if got is None or not _eq(got[1], q):
                bad.append(("V3", f, q, s, n, got))
            if top not in (None, "tie") and not _stays_under(top, f, b, q):
                bad.append(("V3b", f, q, n))
    return bad


def _independent_count(before, after, claimant):
    """How many names stored under ``claimant`` restore to another place after the hint: counted over every path of the world held by it."""
    return sum(1 for q in PROBES if under(q, claimant.folder, Cfg()) and deepest(before, q, Cfg()) == claimant
               and local(before, claimant.store, name(claimant, q), Cfg()) != local(after, claimant.store, name(claimant, q), Cfg()))


def hints_work(bs, dirs_at_map, cfg: Cfg):
    """V7: follow each refusal's hint and see that it is accepted and the put goes through; V7b: a hint that moves a binding states how many stored names
    change place, and that number is the true one."""
    bad = []
    everything = set(F)
    stores = {b.store for b in bs}

    def follow_claimants(claimants):
        nb = bs
        for c in claimants:                                      # one `config map` per claimant, one after the other, each to a prefix that works then
            rest = tuple(x for x in nb if x != c)
            p = fresh_prefix(rest, B(c.folder, "", c.store), everything, cfg)
            nb = add(rest, B(c.folder, p, c.store), everything, cfg) if p is not None else None
            if nb is None or isinstance(nb, Refusal):
                return None
        return nb

    for q in PROBES:
        r = put_file(bs, q, cfg)
        if not isinstance(r, Refusal):
            continue
        if r.reason == "outside":
            if len(stores) > 1:
                continue                                         # several stores: the tool stops and lists them, it never picks "the first"
            store = bs[0].store if bs else STORES[0]
            folder = parent(q)
            if folder in ("", "h") and not any(under(folder, b.folder, cfg) for b in bs) and folder == "":
                continue                                         # above every user folder: `--name` only (config map refuses it)
            p = fresh_prefix(bs, B(folder, "", store), everything, cfg)
            nb = add(bs, B(folder, p, store), everything, cfg) if p is not None else None
            if nb is None or isinstance(nb, Refusal) or isinstance(put_file(nb, q, cfg), Refusal):
                bad.append(("V7 outside", q, bs))
        elif r.reason == "shadowed":
            nb = follow_claimants(r.culprit)
            if nb is None or isinstance(put_file(nb, q, cfg), Refusal):
                bad.append(("V7 shadowed", q, r.culprit, bs))
            else:
                for c in r.culprit:
                    stated = moved_names(bs, nb, c.store, [name(c, p) for p in PROBES if under(p, c.folder, cfg) and deepest(bs, p, cfg) == c], cfg)
                    if stated != _independent_count(bs, nb, c):
                        bad.append(("V7b", q, c, stated))
    for f in F:
        r = put_folder(bs, f, everything, cfg)
        if not (isinstance(r, Refusal) and r.reason in ("crosses", "shadowed")):
            continue
        cur, excl = bs, ()                                       # follow the hints one after the other: each refusal has one, and the chain ends
        for _ in range(4):
            r = put_folder(cur, f, everything, cfg, exclude=excl)
            if not isinstance(r, Refusal):
                break
            if r.culprit and isinstance(r.culprit[0], B):        # the folder itself is shadowed: move the claimants (never `--exclude` the folder put)
                nb = cur
                for c in r.culprit:
                    rest = tuple(x for x in nb if x != c)
                    p = fresh_prefix(rest, B(c.folder, "", c.store), everything, cfg)
                    nb = add(rest, B(c.folder, p, c.store), everything, cfg) if p is not None else None
                    if nb is None or isinstance(nb, Refusal):
                        break
                if nb is None or isinstance(nb, Refusal):
                    break
                cur = nb
            elif f in r.culprit:
                bad.append(("V7 folder-self-exclude", f, r.culprit))
                break
            else:
                excl = tuple(excl) + tuple(r.culprit)
        else:
            bad.append(("V7 folder", f, r.culprit))
            continue
        if isinstance(r, Refusal):
            bad.append(("V7 folder", f, r.culprit))
    return bad


def moved_names(before, after, store, names, cfg):
    """How many of the stored ``names`` of ``store`` restore to a different local place after ``before`` becomes ``after``."""
    return sum(1 for n in names if local(before, store, n, cfg) != local(after, store, n, cfg) and local(before, store, n, cfg) is not None)


def move(bs, folder, prefix, dirs, cfg, stored=()):
    """``config map FOLDER PREFIX`` where FOLDER is already bound to the same store: a move.  Returns (new bindings, how many of the stored names
    change place) or a Refusal.  The count is what the message prints and the person confirms once (example 13)."""
    old = next((b for b in bs if b.folder == folder), None)
    if old is None:
        return Refusal("no-such-binding")
    rest = tuple(b for b in bs if b is not old)
    nb = add(rest, B(folder, prefix, old.store), dirs, cfg)
    if isinstance(nb, Refusal):
        return nb
    return nb, moved_names(bs, nb, old.store, stored, cfg)


def rebind(bs, folder, prefix, store, dirs, cfg, missing=()):
    """``config map F:\\ e`` while the old drive holding prefix ``e`` is missing from the disk: offer the move instead of ``prefix-taken``, **only if the
    move itself would be accepted** (round 15, Gemini E4: offering it unchecked created a tie or a shadow).  Returns ("move", old binding) or a Refusal
    or the plain ``add`` result."""
    holder = next((b for b in bs if b.store == store and b.prefix == prefix and b.folder in missing), None)
    if holder is not None:
        rest = tuple(b for b in bs if b != holder)
        nb = add(rest, B(folder, prefix, store), dirs, cfg)
        return nb if isinstance(nb, Refusal) else ("move", holder)
    return add(bs, B(folder, prefix, store), dirs, cfg)


def symlink_hint(bs, link, links, dirs, cfg):
    """The commands a typed symlink's hint ends in.  The chain is resolved with a visited set (a cycle is refused: ``None``); the target is put; if it is
    outside every binding the hint of that refusal in turn (a ``config map``, never above every user folder: then ``--name``); if it is shadowed, the
    claimants are named (``--name`` or rename).  With several stores the tool asks which: the list carries ``None`` for the store, never ``bs[0]``."""
    target, seen = link, set()
    while target in links:
        if target in seen:
            return None
        seen.add(target)
        target = links[target]
    bs = tuple(bs)
    r = put_file(bs, target, cfg)
    if not isinstance(r, Refusal):
        return [("put", target)]
    if r.reason == "outside":
        folder = parent(target)
        if folder == "":
            return [("name", target)]
        stores = {b.store for b in bs}
        store = next(iter(stores)) if len(stores) == 1 else None
        p = fresh_prefix(bs, B(folder, "", store or STORES[0]), dirs, cfg)
        nb = add(bs, B(folder, p, store or STORES[0]), dirs, cfg) if p else None
        if not nb or isinstance(nb, Refusal):
            return [("name", target)]
        return [("map", folder, p, store), ("put", target)]
    if r.reason == "shadowed":
        return [("name", target)]
    return None


def unmap(bs, folder, dirs, cfg, stored=()):
    """``config unmap FOLDER``: (the new bindings, how many of ``stored`` names restore somewhere else, the paths that become shadowed) or a Refusal.
    The message prints both and asks once (round 15, Gemini E5: unmapping a binding silently redirected stored names and could expose a shadowed folder)."""
    old = next((b for b in bs if b.folder == folder), None)
    if old is None:
        return Refusal("no-such-binding")
    nb = tuple(b for b in bs if b != old)
    exposed = [v for v in check(nb, dirs, cfg) if v[0] == "V4"] if nb else []
    return nb, moved_names(bs, nb, old.store, stored, cfg), exposed


def name_collisions(names, fold=False):
    """Groups of local names that have one stored name: NFC-equal (``cafe\u0301`` and ``caf\u00e9``), and with ``fold`` (a case-insensitive volume) case-equal
    too.  A put stops before the first upload when a group has two members (round 15, GLM E5)."""
    import unicodedata
    groups = {}
    for n in names:
        key = unicodedata.normalize("NFC", n)
        groups.setdefault(key.casefold() if fold else key, []).append(n)
    return [g for g in groups.values() if len(g) > 1]


def same_folder(ids, a, b):
    """Two paths are one folder when their (device, inode) are equal: ``realpath`` does not see a Linux bind mount (round 15, Gemini E8).
    ``ids`` maps a path to its (st_dev, st_ino)."""
    return ids.get(a) is not None and ids.get(a) == ids.get(b)


def true_store(bs, q):
    """The store of the binding with the longest folder that really holds ``q`` (the oracle; independent of Cfg)."""
    lo = (lambda x: x.lower()) if CI else (lambda x: x)
    held = [b for b in bs if lo(q) == lo(b.folder) or lo(q).startswith(lo(b.folder) + "/")]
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
                    if r.reason == "shadow":                       # V8: a refusal for something harmless is a defect (round 14: 25 to 27% were)
                        loose = replace(cfg, map_check=False)
                        nb = add(bs, b, d, loose)
                        if not isinstance(nb, Refusal) and not [v for v in check(nb, d, loose) if v[0] in ("V0", "V1", "V2", "V3", "V3b", "V4")]:
                            found.setdefault("V8", (bs, ("V8", b, "refused for nothing", r.culprit)))
                    break
                bs = r
            if not ok or not bs:
                continue
            accepted += 1
            d0 = world
            for v in check(bs, d0, cfg) + (hints_work(bs, d0, cfg) if hints else []):
                found.setdefault(v[0], (bs, v))
    return found, accepted, refused


def search_ci(depth, cfg: Cfg):
    """The same search in a **case-insensitive** world (round 15, Gemini and GLM: Windows and macOS): the folders ``h`` and ``H``, ``h/a`` and ``H/A`` are one
    folder each; prefixes are store names and stay case-sensitive (``a`` and ``A``).  Violations by kind, accepted, refused.  ``Cfg(fold=True)`` is the rule: a
    folder is compared without case, a bound folder is bound once however it is spelled, a path in another spelling is held by it."""
    global F, PROBES, PREFIXES, CI
    saved = (F, PROBES, PREFIXES, CI)
    F, PREFIXES, CI = ("h", "H", "h/a", "H/A", "e"), ("", "a", "A"), True
    PROBES = tuple(f"{f}/f" for f in F)
    try:
        return search(depth, cfg, hints=False)
    finally:
        F, PROBES, PREFIXES, CI = saved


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
    "config_map_refuses_every_existing_place_even_when_a_deeper_binding_holds_it": Cfg(precise=False),
    "a_folder_put_ignores_a_same_store_child_binding_that_renames": Cfg(stop_child=False),
}


def main(argv) -> int:
    depth = int(argv[1]) if len(argv) > 1 else 3
    res, acc, ref = search_ci(min(depth, 3), Cfg(fold=True, respell=True))
    print(f"== a case-insensitive disk, folding on: {acc} accepted, {ref} refused, violations: {sorted(res) or 'none'}")
    off, _, _ = search_ci(2, Cfg(fold=False))
    nr, _, _ = search_ci(2, Cfg(fold=True))
    print(f"== a case-insensitive disk, folding but the typed spelling stored: {'RED ' + ', '.join(sorted(nr)) if nr else 'GREEN (the model cannot see this rule)'}")
    print(f"== a case-insensitive disk, the tool compares as typed: {'RED ' + ', '.join(sorted(off)) if off else 'GREEN (the model cannot see this rule)'}")
    bad = (1 if res else 0) | (0 if off else 1) | (0 if "V11" in nr else 1)
    res, acc, ref = search(depth, Cfg())
    print(f"== all rules on, depth {depth}: {acc} accepted configurations, {ref} refused maps, violations: {sorted(res) or 'none'}")
    bad |= 1 if res else 0
    for k, (bs, v) in res.items():
        print(f"   {k}: {v}   with {bs}")
    for n, cfg in ABLATIONS.items():
        r, _, _ = search(min(depth, 2), cfg)
        print(f"== without {n}: {'RED ' + ', '.join(sorted(r)) if r else 'GREEN (the model cannot see this rule)'}")
        bad |= 0 if r else 1
    return bad


if __name__ == "__main__":
    sys.exit(main(sys.argv))
