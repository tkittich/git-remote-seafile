#!/usr/bin/env python3
"""The parents model (BLOB_FOR_A_PERSON.md draft 11, section 5 rule 1; Gemini, round 15, adopted): ``--at ID`` is the closure of a layer's parents.

**Draft 11: ``parents`` = the minimal DAG tips of the valid landed layers at the last ``seq`` claim, ignoring delete records; ``--at ID`` walks through
deleted layers, then applies the live delete records; a renewal or a re-pend that keeps its ``seq`` keeps its parents.**  Round 15 extended claims.

Tests by execution (Part 2, items 1-4):

Tests by execution:
1. Parent DAG under delete --at ID / undo --at ID:
   - tips-only vs all-landed parents
   - walking through deleted layers vs filtering deleted layers before walk
   - recording parents ignoring delete records vs skipping deleted layers
2. Extended multi-machine model with parents (3 concurrent long puts; folder
   completeness + rule 4; delete/undo interleaved; renewal and re-pend;
   --at DATE vs --at ID divergence; ablation of refreshing parents on renewal).
3. "Already there" (rule 6) split into hash -> list -> pend -> land, comparing
   write, guarded (witnessed), stale (unwitnessed), and rule6 (unguarded).
4. Cost measurement of parents (all-landed vs tips-only) and closure walk at
   10,000 layers and 1,000 concurrent layers.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import time
import zlib


# ---------------------------------------------------------------------------
# 1. Parent DAG under delete --at ID and undo --at ID
# ---------------------------------------------------------------------------

def test_deleted_parent_dag():
    print("== 1. Deleted parent DAG (L1 -> L2 -> L3) ==")
    # L1: complete d/ {d/x: 1, d/y: 1}; L2: complete d/ {d/x: 2}; L3: partial {a: 3}
    # Step A: L1 lands, L2 lands, L3 lands. Then delete --at L2.
    def closure(layers, root, gone, walk_deleted):
        inc, todo = set(), [root]
        while todo:
            n = todo.pop()
            if n in inc:
                continue
            if not walk_deleted and n in gone:
                continue
            inc.add(n)
            todo.extend(layers[n]["parents"])
        return {n for n in inc if n not in gone}

    def eval_view(layers, inc):
        # seq order: L1=1, L2=2, L3=3
        out = {}
        for p in ("d/x", "d/y", "a"):
            cov = [n for n in inc if p in layers[n]["files"]
                   or any(p.startswith(c + "/") for c in layers[n]["complete"])]
            if cov:
                top = max(cov, key=lambda n: layers[n]["seq"])
                if p in layers[top]["files"]:
                    out[p] = layers[top]["files"][p]
        return out

    # Scenario A: L1 -> L2 -> L3, then delete --at L2
    for mode, p3 in (("tips-only", ("L2",)), ("all-landed", ("L1", "L2"))):
        layers = {
            "L1": {"seq": 1, "parents": (), "files": {"d/x": 1, "d/y": 1}, "complete": ("d",)},
            "L2": {"seq": 2, "parents": ("L1",), "files": {"d/x": 2}, "complete": ("d",)},
            "L3": {"seq": 3, "parents": p3, "files": {"a": 3}, "complete": ()},
        }
        live = eval_view(layers, {"L1", "L3"})
        for walk_del in (False, True):
            inc = closure(layers, "L3", {"L2"}, walk_deleted=walk_del)
            got = eval_view(layers, inc)
            ok = "OK" if got == live else f"BROKEN (lost ancestors! got={got}, live={live})"
            print(f"   {mode:10s} walk_deleted={str(walk_del):5s}: inc={sorted(inc)} view={got} -> {ok}")

    # Scenario B: L1 lands, L2 lands, delete --at L2, L3 lands, undo --at L2
    for par_ign_del in (False, True):
        # If L3 ignores delete records when picking tips, L3.parents = ("L2",).
        # If L3 skips deleted layers, L3.parents = ("L1",).
        p3 = ("L2",) if par_ign_del else ("L1",)
        layers = {
            "L1": {"seq": 1, "parents": (), "files": {"d/x": 1, "d/y": 1}, "complete": ("d",)},
            "L2": {"seq": 2, "parents": ("L1",), "files": {"d/x": 2}, "complete": ("d",)},
            "L3": {"seq": 3, "parents": p3, "files": {"a": 3}, "complete": ()},
        }
        # After undo --at L2, gone is empty
        inc = closure(layers, "L3", set(), walk_deleted=True)
        got = eval_view(layers, inc)
        live = eval_view(layers, {"L1", "L2", "L3"})
        ok = "OK" if got == live else f"BROKEN after undo --at L2 (got={got}, live={live})"
        print(f"   parents_ignore_deletes={str(par_ign_del):5s} after undo: inc={sorted(inc)} -> {ok}")


# ---------------------------------------------------------------------------
# 2. Extended multi-machine claims model (parents, tips, deletes, completeness,
#    renewal/re-pend, 3 long puts, --at DATE vs --at ID)
# ---------------------------------------------------------------------------

def run_extended_claims(mode="tips", refresh_on_renew=False, with_delete=False,
                        with_repend=False, three_long=False):
    """Exhaustive interleaving of concurrent puts with parents."""
    # Puts:
    #   P1: complete folder d/ with {d/x: P1}
    #   P2: partial {d/x: P2, d/y: P2}
    #   P3 (or S): file {d: P3} (rule 4 clash!) or partial {d/y: S}
    if three_long:
        names = ("P1", "P2", "P3")
        longs = ("P1", "P2", "P3")
        files_of = {"P1": ("d/x",), "P2": ("d/x", "d/y"), "P3": ("d",)}
        comp_of = {"P1": ("d",), "P2": (), "P3": ()}
    else:
        names = ("P1", "P2", "S")
        longs = ("P1", "P2")
        files_of = {"P1": ("d/x",), "P2": ("d/x", "d/y"), "S": ("d",)}
        comp_of = {"P1": ("d",), "P2": (), "S": ()}

    # State: per actor -> (ph, seq, landed_t, seen_all, parents_tips, parents_all, renewed)
    # ph: 0 idle, 1 listed, 2 pending, 4 landed, 5 expired (for repend)
    # del_state: None | (seq, active_bool) for delete d/x
    bad = {}
    stats = {"states": 0, "pairs": 0, "date_vs_id_diff": 0}
    first_date_diff = [None]

    def listed_files(st, drec):
        fs = [(n, v[1], "Q" if v[0] == 2 else "L") for n, v in st.items() if v[0] in (2, 4)]
        if drec is not None:
            fs.append(("DEL", drec[0], "D"))
        return fs

    def compute_tips(st, landed_names):
        # Minimal DAG tips: landed layers not in any other landed layer's parents
        referenced = set()
        for n in landed_names:
            referenced.update(st[n][4])
        return frozenset(n for n in landed_names if n not in referenced)

    def do_list(st, drec):
        fs = listed_files(st, drec)
        nseq = max([f[1] for f in fs] + [0]) + 1
        seen = frozenset((f[0], f[1]) for f in fs)
        landed = frozenset(f[0] for f in fs if f[2] == "L")
        tips = compute_tips(st, landed)
        return nseq, seen, tips, landed

    def closure(st, o, use_tips=True):
        inc, todo = set(), [o]
        idx = 4 if use_tips else 5
        while todo:
            n = todo.pop()
            if n in inc:
                continue
            inc.add(n)
            todo.extend(st[n][idx])
        return inc

    def eval_view(st, inc, rank, drec):
        # Apply live delete of d/x (hides d/x in layers older than drec)
        dseq = drec[0] if (drec is not None and drec[1]) else None
        key = lambda n: (st[n][1], rank[n])

        def layer_files(n):
            fs = files_of[n]
            if dseq is not None and st[n][1] < dseq:
                fs = tuple(p for p in fs if p != "d/x")
            return fs

        def covers(n, p):
            if any(p == c or p.startswith(c + "/") for c in comp_of[n]):
                return True
            for q in layer_files(n):
                if p == q or p.startswith(q + "/") or q.startswith(p + "/"):
                    return True
            return False

        out = {}
        for p in ("d", "d/x", "d/y"):
            cov = [n for n in inc if covers(n, p)]
            if cov:
                top = max(cov, key=key)
                if p in layer_files(top):
                    out[p] = top
        return out

    def check(st, drec, trail, snap_at_land):
        stats["states"] += 1
        landed = [n for n, v in st.items() if v[0] == 4]
        # Structural check: parent.seq < child.seq, and tips closure == all closure
        for o in landed:
            for p in st[o][4]:
                if st[p][1] >= st[o][1]:
                    bad.setdefault("parent_seq_inversion", (trail, o, st[o][1], p, st[p][1]))
            if closure(st, o, True) != closure(st, o, False):
                bad.setdefault("tips_vs_all_mismatch", (trail, o, closure(st, o, True), closure(st, o, False)))

        if not landed:
            return
        for perm in itertools.permutations(range(len(names))):
            rank = dict(zip(names, perm))
            stats["pairs"] += 1
            for o in landed:
                inc_now = closure(st, o, mode == "tips")
                v_now = eval_view(st, inc_now, rank, drec)
                # Tree invariant (rule 4)
                if "d" in v_now and ("d/x" in v_now or "d/y" in v_now):
                    bad.setdefault("tree", (trail, rank, o, v_now))
                # Stability: compare with the closure captured at the moment o landed,
                # evaluated under the SAME current delete record drec
                inc_then = snap_at_land[o]
                v_then = eval_view(st, inc_then, rank, drec)
                if v_then != v_now:
                    bad.setdefault("atid_drift", (trail, rank, o, v_then, v_now))
                # Self-visibility: if o put p and drec does not hide p in o,
                # --at o MUST show o for p!
                dseq = drec[0] if (drec is not None and drec[1]) else None
                for p in files_of[o]:
                    if p == "d/x" and dseq is not None and st[o][1] < dseq:
                        continue
                    if v_now.get(p) != o:
                        bad.setdefault("self_shadowed_by_parent", (trail, rank, o, p, v_now))
                # Compare --at ID vs --at DATE (at o's own listed time)
                inc_date = {n for n in landed if st[n][2] <= st[o][2]}
                v_date = eval_view(st, inc_date, rank, drec)
                if v_date != v_now:
                    stats["date_vs_id_diff"] += 1
                    if first_date_diff[0] is None:
                        first_date_diff[0] = (list(trail), o, v_now, v_date)
            # Causality: if a saw b at a's last claim, a > b
            for a in landed:
                for b in landed:
                    if a != b and (b, st[b][1]) in st[a][3] and (st[a][1], rank[a]) <= (st[b][1], rank[b]):
                        bad.setdefault("saw", (trail, rank, a, b))

    def go(st, drec, trail, clock, snap_at_land, del_used, undo_used):
        check(st, drec, trail, snap_at_land)
        # Actions
        for p in longs:
            ph, seq, lt, seen, tips, pall, ren = st[p]
            if ph == 0:
                nseq, nseen, ntips, npall = do_list(st, drec)
                ns = dict(st); ns[p] = (1, nseq, None, nseen, ntips, npall, ren)
                go(ns, drec, trail + [f"{p}.L"], clock + 1, snap_at_land, del_used, undo_used)
            elif ph == 1:
                ns = dict(st); ns[p] = (2, seq, None, seen, tips, pall, ren)
                go(ns, drec, trail + [f"{p}.W"], clock + 1, snap_at_land, del_used, undo_used)
            elif ph == 2:
                # Land
                ns = dict(st); ns[p] = (4, seq, clock, seen, tips, pall, ren)
                sn = dict(snap_at_land); sn[p] = closure(ns, p, mode == "tips")
                go(ns, drec, trail + [f"{p}.E"], clock + 1, sn, del_used, undo_used)
                # Optional: buggy renewal that refreshes parents without changing seq
                if refresh_on_renew and not ren and p == "P1":
                    _, _, ntips, npall = do_list(st, drec)
                    if ntips != tips:
                        ns = dict(st); ns[p] = (2, seq, None, seen, ntips, npall, True)
                        go(ns, drec, trail + [f"{p}.RENEW_BAD"], clock + 1, snap_at_land, del_used, undo_used)
                # Optional: expiry + re-pend (only P1, once)
                if with_repend and not ren and p == "P1":
                    ns = dict(st); ns[p] = (5, seq, None, seen, tips, pall, True)
                    go(ns, drec, trail + [f"{p}.EXP"], clock + 1, snap_at_land, del_used, undo_used)
            elif ph == 5:
                # Re-pend: keep seq & parents if no listed file >= seq; else claim new seq & parents
                fs = listed_files(st, drec)
                if any(f[1] >= seq for f in fs):
                    nseq, nseen, ntips, npall = do_list(st, drec)
                    ns = dict(st); ns[p] = (2, nseq, None, nseen, ntips, npall, True)
                    go(ns, drec, trail + [f"{p}.RP_NEW"], clock + 1, snap_at_land, del_used, undo_used)
                else:
                    ns = dict(st); ns[p] = (2, seq, None, seen, tips, pall, True)
                    go(ns, drec, trail + [f"{p}.RP_KEEP"], clock + 1, snap_at_land, del_used, undo_used)

        if not three_long and st["S"][0] == 0:
            nseq, nseen, ntips, npall = do_list(st, drec)
            ns = dict(st); ns["S"] = (4, nseq, clock, nseen, ntips, npall, False)
            sn = dict(snap_at_land); sn["S"] = closure(ns, "S", mode == "tips")
            go(ns, drec, trail + ["S.now"], clock + 1, sn, del_used, undo_used)

        if with_delete and not del_used:
            nseq, _, _, _ = do_list(st, drec)
            go(st, (nseq, True), trail + ["DEL(d/x)"], clock + 1, snap_at_land, True, undo_used)
        if with_delete and drec is not None and drec[1] and not undo_used:
            go(st, (drec[0], False), trail + ["UNDO(d/x)"], clock + 1, snap_at_land, del_used, True)

    init_st = {n: (0, 0, None, frozenset(), frozenset(), frozenset(), False) for n in names}
    go(init_st, None, [], 0, {}, False, False)
    return bad, stats, first_date_diff[0]


# ---------------------------------------------------------------------------
# 3. "Already there" (rule 6) with hash -> list -> pend -> land windows
# ---------------------------------------------------------------------------

def run_already_there_windows(rule, depth=5):
    """Split long put into hash (H) -> list (L) -> write pending (W) -> land (E).

    Checks two oracles once nothing is in flight:
      - hash_order: content of the last put that started hashing
      - claim_order: content of the last put that claimed/checked (excludes puts
        that were still hashing before claiming, which race even under `write`)
    """
    bad_hash, bad_claim = [], []

    def view(layers):
        # (seq, id_rank, content). Use tie-break favoring the long put (worst case!)
        return max(layers)[2] if layers else None

    def go(layers, long_p, hash_hist, claim_hist, trail, d):
        # long_p: None | ("H", content) | ("L", seq, content) | ("W", seq, content)
        if long_p is None:
            v = view(layers)
            if hash_hist and v != hash_hist[-1]:
                bad_hash.append((trail, v, hash_hist[-1]))
            if claim_hist and v != claim_hist[-1]:
                bad_claim.append((trail, v, claim_hist[-1]))
            if (hash_hist and v != hash_hist[-1]) and (claim_hist and v != claim_hist[-1]):
                return
        if d == 0:
            return

        listed_pend = long_p if (long_p and long_p[0] == "W") else None
        nseq = max([s for s, _, _ in layers] + ([listed_pend[1]] if listed_pend else []) + [0]) + 1

        # Short put of A or B
        for c in ("A", "B"):
            v = view(layers)
            # Rule variants:
            #   write: always write a layer
            #   guarded: skip if view==c and no pending listed (witnessed)
            #   stale: skip if view==c (stale listing misses pending!)
            can_skip = (
                (rule == "guarded" and v == c and listed_pend is None)
                or (rule == "stale" and v == c)
            )
            if can_skip:
                go(layers, long_p, hash_hist + [c], claim_hist + [c],
                   trail + [f"put {c} (already there)"], d - 1)
            else:
                # Short put gets id_rank=0; long put gets id_rank=1 (worst-case tie!)
                go(layers + [(nseq, 0, c)], long_p, hash_hist + [c], claim_hist + [c],
                   trail + [f"put {c}"], d - 1)

        # Long put steps
        if long_p is None:
            for c in ("A", "B"):
                go(layers, ("H", c), hash_hist + [c], claim_hist, trail + [f"long.H {c}"], d - 1)
        elif long_p[0] == "H":
            _, c = long_p
            go(layers, ("L", nseq, c), hash_hist, claim_hist + [c], trail + [f"long.L(seq={nseq})"], d - 1)
        elif long_p[0] == "L":
            _, s, c = long_p
            go(layers, ("W", s, c), hash_hist, claim_hist, trail + [f"long.W(seq={s})"], d - 1)
        elif long_p[0] == "W":
            _, s, c = long_p
            go(layers + [(s, 1, c)], None, hash_hist, claim_hist, trail + [f"long.E(seq={s},{c})"], d - 1)

    go([], None, [], [], [], depth)
    return bad_hash, bad_claim


# ---------------------------------------------------------------------------
# 4. Size & closure cost of parents
# ---------------------------------------------------------------------------

def measure_parents_cost():
    print("== 4. Size and closure cost of parents ==")
    # Realistic 64-hex SHA-256 IDs (incompressible hex)
    ids = [hashlib.sha256(f"layer-{i}".encode()).hexdigest() for i in range(10000)]

    # (a) 1,000 concurrent layers -> next put has 1,000 parents
    p1000 = json.dumps(ids[:1000]).encode()
    z1000 = zlib.compress(p1000)
    print(f"   1,000 parents (1,000 concurrent tips): raw={len(p1000):,} B ({len(p1000)/1024:.1f} KiB), "
          f"zlib={len(z1000):,} B ({len(z1000)/1024:.1f} KiB)")

    # (b) 10,000 sequential layers: all-landed vs tips-only
    p10k = json.dumps(ids).encode()
    z10k = zlib.compress(p10k)
    # Cumulative across 10,000 layers: sum_{k=0..9999} k * 68 bytes (raw), ~35 B/hash zlib
    total_all_raw = (10000 * 9999 // 2) * 68
    total_all_zlib = int((10000 * 9999 // 2) * (len(z10k) / 10000))
    total_tips = 9999 * 68
    print(f"   10,000th layer if ALL landed stored: raw={len(p10k):,} B ({len(p10k)/1024:.1f} KiB), "
          f"zlib={len(z10k):,} B ({len(z10k)/1024:.1f} KiB); cumulative 10k layers raw={total_all_raw/(1024**3):.2f} GiB, "
          f"zlib~{total_all_zlib/(1024**3):.2f} GiB")
    print(f"   10,000 sequential layers if TIPS-only: 1 parent/layer = 68 B; cumulative raw={total_tips/1024:.1f} KiB")

    # (c) Closure walk time over 10,000-node DAG (chain + 1,000 concurrent tips at end)
    dag = {ids[0]: ()}
    for i in range(1, 9000):
        dag[ids[i]] = (ids[i - 1],)
    for i in range(9000, 9999):
        dag[ids[i]] = (ids[8999],)
    dag[ids[9999]] = tuple(ids[9000:9999])
    t0 = time.perf_counter()
    inc, todo = set(), [ids[9999]]
    while todo:
        n = todo.pop()
        if n in inc:
            continue
        inc.add(n)
        todo.extend(dag[n])
    dt_ms = (time.perf_counter() - t0) * 1000
    print(f"   Closure walk over 10,000 layers (9k chain + 999 concurrent tips): {len(inc)} nodes in {dt_ms:.2f} ms")


def main():
    test_deleted_parent_dag()

    print("\n== 2. Extended multi-machine claims model ==")
    configs = [
        ("tips + completeness + rule4", dict(mode="tips")),
        ("tips + delete/undo", dict(mode="tips", with_delete=True)),
        ("tips + repend (draft 10 rule)", dict(mode="tips", with_repend=True)),
        ("ABLATION: refresh parents on renewal", dict(mode="tips", refresh_on_renew=True)),
        ("tips + 3 concurrent long puts", dict(mode="tips", three_long=True)),
    ]
    for label, kw in configs:
        bad, st, diff = run_extended_claims(**kw)
        print(f"   {label}: {st['states']} states, {st['pairs']} pairs, violations={sorted(bad) or 'none'}, "
              f"date!=id pairs={st['date_vs_id_diff']}")
        for k, v in sorted(bad.items()):
            print(f"      VIOLATION {k}: {v}")
        if diff and label.startswith("tips + completeness"):
            print(f"      shortest date!=id: trail={diff[0]} layer={diff[1]} --at ID={diff[2]} vs --at DATE={diff[3]}")

    print("\n== 3. 'Already there' (rule 6) with split hash/list/pend windows (depth 6) ==")
    res_at = {}
    for rule in ("write", "guarded", "stale"):
        bh, bc = run_already_there_windows(rule, depth=6)
        res_at[rule] = (bh, bc)
        sh = min(bh, key=lambda x: len(x[0])) if bh else None
        sc = min(bc, key=lambda x: len(x[0])) if bc else None
        print(f"   rule={rule:7s}: vs_hash_order={len(bh):4d} (shortest={sh})")
        print(f"                vs_claim_order={len(bc):4d} (shortest={sc})")
    # Show trails where guarded fails vs claim_order specifically via '(already there)'
    at_only_guarded = [x for x in res_at["guarded"][1] if any("already there" in s for s in x[0])]
    at_only_stale = [x for x in res_at["stale"][1] if any("already there" in s for s in x[0])]
    print(f"   guarded claim-order failures involving '(already there)': {len(at_only_guarded)}; shortest={min(at_only_guarded, key=lambda x: len(x[0])) if at_only_guarded else None}")
    print(f"   stale   claim-order failures involving '(already there)': {len(at_only_stale)}; shortest={min(at_only_stale, key=lambda x: len(x[0])) if at_only_stale else None}")

    print()
    measure_parents_cost()


if __name__ == "__main__":
    main()
