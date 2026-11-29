#!/usr/bin/env python3
"""Performance of the frozen format (BLOB_FORMAT_V1.md) before any code: what a cold start, a put, a delete and a keep-set walk cost at store sizes that matter.

  local   encode/decode time and bytes for many small layers (a one-file put each) and for fewer large ones; the cold view (every layer decoded and folded);
          the keep set; delete records applied.  Pure Python, the reference module: an upper bound for the real code.
  server  (needs a throwaway CE or Pro: OVERLAY_DIRECT) upload N layer files and M delete records into sharded folders; time the listing of the layers and of
          every shard, and a cold read of all of them with 1 and 8 threads.

    python tools/bench_format.py local [N_SMALL] [N_BIG]
    python tools/bench_format.py server [N] [M]
"""
import hashlib
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from git_remote_seafile.blob import format_v1 as bf


def h(i):
    return hashlib.sha256(str(i).encode()).hexdigest()


def small_layer(seq, parent):
    return {"v": 1, "kind": "layer", "seq": seq, "parents": [parent] if parent else [], "expires": 1800000000, "machine": "bench",
            "complete": [], "links": {"skipped": [], "followed": []},
            "tree": {f"d{seq % 50}": {"mtime_ns": 1, "entries": [[f"f{seq}.bin", "f", 1000 + seq, 1700000000000000000 + seq, 0, h(seq)]]}}}


def big_layer(seq, files, parent):
    entries = [[f"file{i:06d}.dat", "f", 5000 + i, 1700000000000000000 + i, 0, h(seq * 10_000_000 + i)] for i in range(files)]
    return {"v": 1, "kind": "layer", "seq": seq, "parents": [parent] if parent else [], "expires": 1800000000, "machine": "bench",
            "complete": [f"proj{seq}"], "links": {"skipped": [], "followed": []}, "tree": {f"proj{seq}": {"mtime_ns": 1, "entries": entries}}}


def view(layers):
    """The newest entry per path: (seq, id) order, a later layer wins (the fold the real view does, without deletes)."""
    out = {}
    for seq, rid, o in sorted(layers, key=lambda x: (x[0], x[1])):
        for folder, node in o["tree"].items():
            for e in node["entries"]:
                if e[1] == "f":
                    out[f"{folder}/{e[0]}" if folder else e[0]] = e[5]
    return out


def local(n_small=10000, n_big=20, files=5000):
    t = time.time()
    enc, parent, total = [], None, 0
    for s in range(1, n_small + 1):
        o = small_layer(s, parent)
        path, data, rid = bf.encode("layer", o)
        enc.append((path, data)); total += len(data); parent = rid
    t_enc = time.time() - t
    t = time.time()
    dec = [bf.decode(p, d) for p, d in enc]
    t_dec = time.time() - t
    t = time.time()
    v = view([(o["seq"], rid, o) for _, o, rid in dec])
    t_view = time.time() - t
    print(f"{n_small} one-file layers: {total / 1e6:.1f} MB stored ({total // n_small} B each); encode {t_enc:.1f}s ({t_enc / n_small * 1000:.2f} ms each); "
          f"decode all {t_dec:.1f}s; fold the view {t_view:.2f}s ({len(v)} paths)")
    t = time.time()
    keep = set()
    for _, o, _ in dec:
        for node in o["tree"].values():
            for e in node["entries"]:
                if e[1] == "f":
                    keep.add(e[5])
    print(f"  keep set over all layers: {time.time() - t:.2f}s ({len(keep)} objects)")
    t = time.time()
    enc2, total, parent = [], 0, None
    for s in range(1, n_big + 1):
        path, data, rid = bf.encode("layer", big_layer(s, files, parent))
        enc2.append((path, data)); total += len(data); parent = rid
    t_enc = time.time() - t
    t = time.time()
    dec2 = [bf.decode(p, d) for p, d in enc2]
    t_dec = time.time() - t
    t = time.time()
    v2 = view([(o["seq"], rid, o) for _, o, rid in dec2])
    print(f"{n_big} layers of {files} files ({n_big * files} entries): {total / 1e6:.1f} MB stored; encode {t_enc:.1f}s; decode all {t_dec:.1f}s; fold {time.time() - t:.1f}s ({len(v2)} paths)")
    one = big_layer(1, 100_000, None)
    t = time.time(); path, data, rid = bf.encode("layer", one); te = time.time() - t
    t = time.time(); bf.decode(path, data); td = time.time() - t
    print(f"one layer of 100,000 files: {len(data) / 2**20:.1f} MiB stored; encode {te:.2f}s; decode {td:.2f}s")
    pend = {"v": 1, "kind": "pending", "nonce": "00000000000000aa", "seq": 1, "ttl": 21600, "machine": "bench", "for": "put", "objects": sorted(h(i) for i in range(100_000))}
    t = time.time(); path, data, rid = bf.encode("pending", pend); te = time.time() - t
    print(f"one pending file of 100,000 objects: {len(data) / 2**20:.1f} MiB; encode {te:.2f}s")
    t = time.time()
    dels = []
    for s in range(1, 10001):
        dels.append(bf.encode("delete", {"v": 1, "kind": "delete", "nonce": "00000000000000aa", "seq": s, "wait": 604800, "machine": "bench", "path": f"d{s % 50}/f{s}.bin", "layer": None}))
    print(f"10,000 delete records: {sum(len(d[1]) for d in dels) / 1e3:.0f} kB total ({len(dels[0][1])} B each); encode {time.time() - t:.2f}s")


def server(n=3000, m=1000):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    import probe_overlay_facts as of
    c = of.C(of.DIRECT)
    repo = of.new_repo(c, "bench")
    for d in ("/layers", "/deletes"):
        c.mkdir(repo, d)
    shards = {s // 1000 for s in range(1, n + 1)}
    for s in shards:
        c.mkdir(repo, f"/layers/{s}")
    msh = {s // 1000 for s in range(1, m + 1)}
    for s in msh:
        c.mkdir(repo, f"/deletes/{s}")
    parent = None
    files = []
    for s in range(1, n + 1):
        path, data, rid = bf.encode("layer", small_layer(s, parent))
        files.append((path, data)); parent = rid
    dfiles = [bf.encode("delete", {"v": 1, "kind": "delete", "nonce": "00000000000000aa", "seq": s, "wait": 604800, "machine": "bench", "path": f"d{s % 50}/f{s}.bin", "layer": None})[:2] for s in range(1, m + 1)]
    local_c = threading.local()

    def up(item):
        path, data = item
        cl = getattr(local_c, "c", None) or of.C(of.DIRECT)
        local_c.c = cl
        folder, name = "/" + path.rsplit("/", 1)[0], path.rsplit("/", 1)[1]
        r, _, _ = cl.upload(repo, folder, name, data)
        return r.status_code

    t = time.time()
    with ThreadPoolExecutor(8) as ex:
        codes = list(ex.map(up, files + dfiles))
    print(f"uploaded {n} layers and {m} delete records with 8 threads in {time.time() - t:.0f}s ({(time.time() - t) / (n + m) * 1000:.0f} ms per file); failures {sum(1 for x in codes if x != 200)}")
    t = time.time()
    tops = c.ls(repo, "/layers", nonce=True)[1]
    print(f"list layers/ ({len(tops)} shards): {time.time() - t:.3f}s")
    t = time.time(); total = 0
    for s in sorted(shards):
        total += len(c.ls(repo, f"/layers/{s}", nonce=True)[1])
    print(f"list all {len(shards)} shards ({total} layers): {time.time() - t:.2f}s")
    t = time.time()
    last = c.ls(repo, f"/layers/{max(shards)}", nonce=True)[1]
    print(f"list the newest shard only ({len(last)} files): {time.time() - t:.3f}s")
    names = [(f"/layers/{s}", e["name"]) for s in sorted(shards) for e in c.ls(repo, f"/layers/{s}", nonce=True)[1]]

    errors = []

    def rd(item):
        folder, name = item
        cl = getattr(local_c, "c", None) or of.C(of.DIRECT)
        local_c.c = cl
        r = cl.get(f"/api2/repos/{repo}/file/?p={folder}/{name}&reuse=1")
        import requests
        from urllib.parse import urlparse
        if r.status_code != 200:
            errors.append(r.status_code)
            return 0
        return len(requests.get(of.DIRECT + urlparse(r.json()).path, timeout=60).content)

    for th in (1, 8):
        sub = names[:600] if th == 1 else names
        t = time.time()
        with ThreadPoolExecutor(th) as ex:
            sizes = list(ex.map(rd, sub))
        dt = time.time() - t
        print(f"cold read of {len(sub)} layers with {th} thread(s): {dt:.1f}s ({dt / len(sub) * 1000:.0f} ms each); {sum(sizes) / 1e6:.2f} MB; request errors {len(errors)} {sorted(set(errors))}")
    t = time.time()
    dl = sum(len(c.ls(repo, f"/deletes/{s}", nonce=True)[1]) for s in msh)
    print(f"list the delete shards ({dl} records): {time.time() - t:.2f}s")


if __name__ == "__main__":
    if sys.argv[1] == "local":
        local(*(int(x) for x in sys.argv[2:4]))
    else:
        server(*(int(x) for x in sys.argv[2:4]))
