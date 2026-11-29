#!/usr/bin/env python3
"""Measurements of round 16 (PROTOCOL.md F32 to F36): the limits nobody had touched.  A throwaway CE or Pro server (``OVERLAY_DIRECT``).

  M14  zip-task: how many ``dirents=`` names fit in one GET (nginx's request-line limit), and what ``max_download_dir_size`` does to a bigger folder
  M15  a second account (not the owner), after a share: does a listing show another account's write at once?
  M16  several clients, one small upload a second each, for a minute: HTTP 429, latency tail, failures
  M17  ``history-limit`` of a library when the server's own ``[history] keep_days`` is set (run it after setting keep_days; this script only reads)
"""
import json
import os
import sys
import threading
import time
import uuid

import requests

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import probe_overlay_facts as of

OUT = {}


def m14(c):
    repo = of.new_repo(c, "zip")
    c.mkdir(repo, "/s")
    names = []
    for i in range(160):
        name = f"{i:064x}"
        c.upload(repo, "/s", name, b"x")
        names.append(name)
    ok_upto, first_bad = 0, None
    for n in (20, 60, 80, 90, 95, 100, 108, 120, 140, 160):
        q = "&".join(f"dirents={x}" for x in names[:n])
        r = c.get(f"/api/v2.1/repos/{repo}/zip-task/?parent_dir=/s&{q}")
        if r.status_code == 200:
            ok_upto = n
        elif first_bad is None:
            first_bad = (n, r.status_code, r.text[:60])
    OUT["M14_url"] = {"names_ok_up_to": ok_upto, "first_refusal": first_bad, "bytes_per_name": len("dirents=") + 64 + 1}
    # size limit: three 40 MB files
    repo2 = of.new_repo(c, "zipsize")
    c.mkdir(repo2, "/big")
    blob = os.urandom(1024 * 1024) * 40
    for i in range(3):
        c.upload(repo2, "/big", f"b{i}", blob)
    r = c.get(f"/api/v2.1/repos/{repo2}/zip-task/?parent_dir=/&dirents=big")
    OUT["M14_size_120MB"] = [r.status_code, r.text[:100]]
    for k in range(1, 3):
        q = "&".join(f"dirents=b{i}" for i in range(k))
        r = c.get(f"/api/v2.1/repos/{repo2}/zip-task/?parent_dir=/big&{q}")
        OUT[f"M14_size_{k * 40}MB"] = [r.status_code, r.text[:80]]


def m15(c):
    repo = of.new_repo(c, "second")
    c.mkdir(repo, "/s")
    second = ("second@grs.invalid", "grs-ci-second")
    requests.post(c.base + "/api/v2.1/admin/users/", headers=c.h, data={"email": second[0], "password": second[1], "name": "grs second"}, timeout=60)
    tok = requests.post(of.DIRECT + "/api2/auth-token/", data={"username": second[0], "password": second[1]}, timeout=60).json()["token"]
    h2 = {"Authorization": f"Token {tok}"}
    who = requests.get(c.base + "/api2/account/info/", headers=h2, timeout=60).json()["email"]          # the account's own login id, not the address it was made with
    r = requests.put(c.base + f"/api2/repos/{repo}/dir/shared_items/", headers=c.h, params={"p": "/"},
                     data={"share_type": "user", "username": who, "permission": "rw"}, timeout=60)
    missing = 0
    for i in range(100):
        c.upload(repo, "/s", f"f{i}", b"x")
        r2 = requests.get(c.base + f"/api2/repos/{repo}/dir/?p=/s&_={uuid.uuid4().hex}", headers=h2, timeout=60)
        names = {e["name"] for e in r2.json()} if r2.status_code == 200 else set()
        missing += f"f{i}" not in names
    OUT["M15_second_account"] = {"share_status": r.status_code, "uploads": 100, "missing_on_first_listing": missing}


def m16(c, clients=4, seconds=60):
    repo = of.new_repo(c, "rate")
    c.mkdir(repo, "/s")
    lat, errs = [], []

    def work(k):
        cl = of.C(of.DIRECT)
        t_end = time.time() + seconds
        i = 0
        while time.time() < t_end:
            t0 = time.time()
            try:
                r, _, _ = cl.upload(repo, "/s", f"c{k}-{i}", b"x")
                (lat.append(time.time() - t0) if r.status_code == 200 else errs.append(r.status_code))
            except Exception as e:                                   # a refused link request (429) raises in the helper
                errs.append(type(e).__name__)
            i += 1
            time.sleep(max(0, 1 - (time.time() - t0)))

    ts = [threading.Thread(target=work, args=(k,)) for k in range(clients)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    lat.sort()
    OUT["M16_small_puts"] = {"clients": clients, "seconds": seconds, "ok": len(lat), "errors": {str(e): errs.count(e) for e in set(errs)},
                             "median_ms": round(lat[len(lat) // 2] * 1000) if lat else None, "p99_ms": round(lat[int(len(lat) * 0.99) - 1] * 1000) if lat else None}


def m17(c):
    repo = of.new_repo(c, "hist")
    r = c.get(f"/api2/repos/{repo}/history-limit/")
    OUT["M17_history_limit"] = [r.status_code, r.text[:80]]


if __name__ == "__main__":
    which = sys.argv[1:] or ["m14", "m15", "m17", "m16"]
    c = of.C(of.DIRECT)
    for w in which:
        globals()[w](c)
    print(json.dumps(OUT, indent=1, default=str))
