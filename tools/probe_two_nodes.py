#!/usr/bin/env python3
"""Measurement M13 of round 15 (PROTOCOL.md F29): two Pro servers on one data volume, one database and one Redis (tools/probe_cluster_compose.yml; the image's
own cluster init crashes on 13.0.29, so this is not a supported cluster).  Node 1 on :8091, node 2 on :8092.

  M13a  a write on one node, a listing on the other at once (both directions), N times: how often is the new file missing, and for how long?
  M13b  the same for a directory created on one node and listed on the other; and the ``oid`` header each node gives for one folder
"""
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("OVERLAY_DIRECT", "http://127.0.0.1:8091")
os.environ["OVERLAY_PROXY"] = ""
import probe_overlay_facts as of

N1, N2 = "http://127.0.0.1:8091", "http://127.0.0.1:8092"


def trial(w, r, repo, tag, n):
    miss, delays = 0, []
    for i in range(n):
        name = f"{tag}{i}"
        w.upload(repo, "/s", name, b"x")
        t0 = time.time()
        seen = lambda: name in {e["name"] for e in r.ls(repo, "/s", nonce=True)[1]}
        if seen():
            continue
        miss += 1
        while time.time() - t0 < 20:
            time.sleep(0.05)
            if seen():
                delays.append(round(time.time() - t0, 2))
                break
        else:
            delays.append(None)
    return {"uploads": n, "missing_on_first_listing": miss, "seen_after_s": delays[:30]}


def main(n=150):
    a, b = of.C(N1), of.C(N2)
    repo = of.new_repo(a, "nodes")
    a.mkdir(repo, "/s")
    out = {}
    out["write node1, list node2"] = trial(a, b, repo, "a", n)
    out["write node2, list node1"] = trial(b, a, repo, "b", n)
    # folder oid on both nodes after a write
    a.upload(repo, "/s", "z", b"x")
    oa = a.get(f"/api2/repos/{repo}/dir/?p=/s&_=1").headers.get("oid")
    ob = b.get(f"/api2/repos/{repo}/dir/?p=/s&_=2").headers.get("oid")
    out["oid_same_on_both_nodes"] = [oa, ob, oa == ob]
    print(json.dumps(out, indent=1))


if __name__ == "__main__":
    main()
