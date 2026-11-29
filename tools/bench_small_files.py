#!/usr/bin/env python3
"""Small files (design section 8): the gate measurements, on a throwaway server (``OVERLAY_DIRECT``).

  1  batched upload: objects grouped by fan-out folder ``blobs/<xx>``, several ``file`` parts in one POST, against one POST per object
  2  get of N small files: a link request and a GET per object (1 and 8 threads), against **one zip task per fan-out folder naming the objects it needs**
     (``GET /api/v2.1/repos/<id>/zip-task/?parent_dir=/blobs/<xx>&dirents=<name>&dirents=<name>``, then ``GET /seafhttp/zip/<token>``)

    python tools/bench_small_files.py [N] [BYTES]
"""
import hashlib, io, os, sys, threading, time, zipfile
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse
import requests
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import probe_overlay_facts as of


def main(n=5000, size=2048):
    c = of.C(of.DIRECT)
    repo = of.new_repo(c, "small")
    c.mkdir(repo, "/blobs")
    objs = {}
    for i in range(n):
        data = hashlib.sha256(str(i).encode()).digest() * (size // 32)
        objs[hashlib.sha256(data).hexdigest()] = data
    groups = {}
    for sha, data in objs.items():
        groups.setdefault(sha[:2], []).append((sha, data))
    for xx in groups:
        c.mkdir(repo, f"/blobs/{xx}")
    tl = threading.local()

    def client():
        if not hasattr(tl, "c"):
            tl.c = of.C(of.DIRECT)
        return tl.c

    def post_group(item):
        xx, items = item
        cl = client()
        r, _, _ = cl.upload(repo, f"/blobs/{xx}", items[0][0], items[0][1], extra_files=[("file", (s, d)) for s, d in items[1:]])
        return r.status_code, len(items)

    t = time.time()
    with ThreadPoolExecutor(8) as ex:
        res = list(ex.map(post_group, groups.items()))
    dt = time.time() - t
    ok = sum(k for code, k in res if code == 200)
    listed = sum(len(c.ls(repo, f"/blobs/{xx}", nonce=True)[1]) for xx in groups)
    print(f"1 batched upload: {n} objects of {size} B in {len(groups)} POSTs, 8 threads: {dt:.1f}s ({n / dt:.0f} files/s); answered ok for {ok}; listed {listed}")
    # one object per POST for comparison (a sample)
    sample = list(objs.items())[:300]
    c2 = of.C(of.DIRECT)
    r2 = of.new_repo(c2, "small1"); c2.mkdir(r2, "/blobs"); [c2.mkdir(r2, f"/blobs/{sha[:2]}") for sha, _ in sample]
    t = time.time()
    with ThreadPoolExecutor(8) as ex:
        list(ex.map(lambda it: client().upload(r2, f"/blobs/{it[0][:2]}", it[0], it[1]), sample))
    dt1 = time.time() - t
    print(f"  one POST per object, 8 threads: {len(sample)} in {dt1:.1f}s ({len(sample) / dt1:.0f} files/s)")
    names = [(f"/blobs/{xx}", sha) for xx, items in groups.items() for sha, _ in items]

    def get_one(it):
        folder, sha = it
        r = client().get(f"/api2/repos/{repo}/file/?p={folder}/{sha}&reuse=1")
        if r.status_code != 200:
            return -r.status_code
        return len(requests.get(of.DIRECT + urlparse(r.json()).path, timeout=60).content)

    for th, sub in ((1, names[:300]), (8, names[:2000])):
        t = time.time()
        with ThreadPoolExecutor(th) as ex:
            sizes = list(ex.map(get_one, sub))
        dt = time.time() - t
        bad = [s for s in sizes if s <= 0]
        print(f"2 get one by one, {th} thread(s): {len(sub)} objects in {dt:.1f}s ({len(sub) / dt:.0f} files/s); failures {len(bad)} {sorted(set(bad))[:3]}")

    def zip_group(item):
        xx, items = item
        cl = client()
        q = "&".join(f"dirents={s}" for s, _ in items)
        r = cl.get(f"/api/v2.1/repos/{repo}/zip-task/?parent_dir=/blobs/{xx}&{q}")
        tok = r.json().get("zip_token")
        for _ in range(100):
            p = requests.get(of.DIRECT + f"/api/v2.1/query-zip-progress/?token={tok}", headers=cl.h).json()
            if p.get("total") and p.get("zipped") == p.get("total"):
                break
            time.sleep(0.05)
        z = requests.get(of.DIRECT + f"/seafhttp/zip/{tok}", timeout=300)
        zf = zipfile.ZipFile(io.BytesIO(z.content))
        got = {nm.rsplit("/", 1)[-1]: zf.read(nm) for nm in zf.namelist()}
        return sum(1 for s, d in items if hashlib.sha256(got.get(s, b"")).hexdigest() == s)

    for th in (1, 8):
        t = time.time()
        with ThreadPoolExecutor(th) as ex:
            okc = sum(ex.map(zip_group, groups.items()))
        dt = time.time() - t
        print(f"2 get by zip, one task per fan-out folder, {th} thread(s): {okc} of {n} objects proved in {dt:.1f}s ({n / dt:.0f} files/s, {len(groups)} zip tasks)")


if __name__ == "__main__":
    main(*(int(x) for x in sys.argv[1:3]))
