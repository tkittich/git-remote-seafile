#!/usr/bin/env python3
"""Cost of one small put under the overlay protocol (design section 4, rules 1 to 6), by the requests it makes, on a throwaway server (``OVERLAY_DIRECT``), and the
rate limit on file-link requests (HTTP 429 under concurrency).  Not the code: the requests the code will make, timed one by one."""
import os, sys, time
from concurrent.futures import ThreadPoolExecutor
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import probe_overlay_facts as of
from git_remote_seafile.blob import format_v1 as bf
import bench_format as bfm
import requests
from urllib.parse import urlparse


def main(n=20):
    c = of.C(of.DIRECT)
    repo = of.new_repo(c, "putcost")
    for d in ("/layers", "/layers/0", "/pending", "/deletes", "/blobs", "/blobs/ab"):
        c.mkdir(repo, d)
    parent, times = None, []
    for s in range(1, n + 1):
        t0 = time.time(); reqs = 0
        obj = bf.encode("pending", {"v": 1, "kind": "pending", "nonce": "00000000000000aa", "seq": s, "ttl": 21600, "machine": "bench", "for": "put", "objects": [bfm.h(s)]})
        c.upload(repo, "/pending", obj[0].split("/")[1], obj[1]); reqs += 2                        # link + post
        c.get(f"/api2/repos/{repo}/file/?p=/pending/{obj[0].split('/')[1]}&reuse=1"); reqs += 1    # read back (the link; the bytes are a 2nd request)
        requests.get(of.DIRECT + urlparse(c.get(f"/api2/repos/{repo}/file/?p=/pending/{obj[0].split('/')[1]}&reuse=1").json()).path); reqs += 2
        c.ls(repo, "/", nonce=True); c.ls(repo, "/pending", nonce=True); reqs += 2                 # the witness: root, then the folder
        c.ls(repo, "/blobs/ab", nonce=True); reqs += 1                                             # the presence check
        c.upload(repo, "/blobs/ab", bfm.h(s)[2:], b"x" * 100); reqs += 2                          # the data object
        lay = bf.encode("layer", bfm.small_layer(s, parent)); parent = lay[2]
        c.upload(repo, "/layers/0", lay[0].split("/")[2], lay[1]); reqs += 2
        c.ls(repo, "/layers/0", nonce=True); reqs += 1                                             # the layer listing (before expires)
        requests.delete(of.DIRECT + f"/api2/repos/{repo}/file/?p=/pending/{obj[0].split('/')[1]}", headers=c.h); reqs += 1
        times.append((time.time() - t0, reqs))
    print(f"one small put: {sum(t for t, _ in times) / n * 1000:.0f} ms and {times[0][1]} requests each (sequential, one machine, the layers folder at {n} files)")
    names = [e["name"] for e in c.ls(repo, "/layers/0", nonce=True)[1]] * 20
    for th in (1, 2, 4, 8):
        codes = []
        def rd(nm):
            codes.append(c.get(f"/api2/repos/{repo}/file/?p=/layers/0/{nm}&reuse=1").status_code)
        t = time.time()
        with ThreadPoolExecutor(th) as ex:
            list(ex.map(rd, names))
        print(f"{th} thread(s): {len(names)} file-link requests in {time.time() - t:.1f}s ({len(names) / (time.time() - t):.0f}/s); HTTP 429: {codes.count(429)}")


if __name__ == "__main__":
    main()
