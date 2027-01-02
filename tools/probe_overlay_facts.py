#!/usr/bin/env python3
"""Measurements for draft 10 (PROTOCOL.md F17 to F23): what a listed mtime is, against the Date header and the client's clock.

Throwaway CE container (tools/probe_proxy_compose.yml): server :8081, caching proxy :8088.  Standard library plus requests.
  M1  a file's listed mtime against the response Date headers and the client clock; monotone in write order?
  M2  does the upload API honour a client-supplied last_modify?
  M3  listing delay: right after an upload completes, does the same client's listing show the file? (direct, and through the proxy with a nonce)
  M4  an upload to a name that exists (replace=0), sequentially and from two threads at once
  M5  does a copy (file and folder) keep each file's mtime?   and a move?
  M6  the oid header at three levels
  M7  a 5,000 and a 10,000-entry folder: does a listing return all of them, and how long does it take?
  M9  Pro only: what a non-owner sees when a folder under layers/ is invisible to it (OVERLAY_DIRECT=http://127.0.0.1 OVERLAY_PROXY= for a Pro container on port 80)
  M8  the library's history limit, and a recovery drill: delete a file, find it in the trash, restore it
"""
import json
import os
import sys
import threading
import time
import uuid
from email.utils import parsedate_to_datetime
from urllib.parse import urlparse

import requests

DIRECT = os.environ.get("OVERLAY_DIRECT", "http://127.0.0.1:8081")
PROXY = os.environ.get("OVERLAY_PROXY", "http://127.0.0.1:8088")      # "" : no proxy (a Pro container on port 80)
OUT = {}


def epoch(date_header):
    return parsedate_to_datetime(date_header).timestamp()


class C:
    def __init__(self, base):
        self.base = base
        r = requests.post(f"{DIRECT}/api2/auth-token/", data={"username": "ci@grs.invalid", "password": "grs-ci-admin"}, timeout=60)
        self.token = r.json()["token"]
        self.h = {"Authorization": f"Token {self.token}"}

    def get(self, path, **kw):
        return requests.get(self.base + path, headers=self.h, timeout=120, **kw)

    def post(self, path, **kw):
        return requests.post(self.base + path, headers=self.h, timeout=120, **kw)

    def mkdir(self, repo, p):
        return self.post(f"/api2/repos/{repo}/dir/?p={p}", data={"operation": "mkdir", "create_parents": "true"})

    def link(self, repo, parent):
        u = self.get(f"/api2/repos/{repo}/upload-link/?p={parent}").json()
        pu = urlparse(u)
        return f"{self.base}{pu.path}"

    def upload(self, repo, parent, name, data, replace=0, last_modify=None, extra_files=()):
        fields = {"parent_dir": parent, "replace": str(replace)}
        if last_modify is not None:
            fields["last_modify"] = str(last_modify)
        files = [("file", (name, data))] + list(extra_files)
        t0 = time.time()
        r = requests.post(self.link(repo, parent) + "?ret-json=1", data=fields, files=files, headers=self.h, timeout=120)
        t1 = time.time()
        return r, t0, t1

    def ls(self, repo, p, nonce=False):
        extra = f"&_={uuid.uuid4().hex}" if nonce else ""
        r = self.get(f"/api2/repos/{repo}/dir/?p={p}{extra}")
        try:
            data = r.json()
        except ValueError:
            data = []
        return r, (data if isinstance(data, list) else [])


def new_repo(c, tag):
    r = c.post("/api2/repos/", data={"name": f"grs-facts-{tag}-{uuid.uuid4().hex[:6]}"})
    return r.json()["repo_id"]


def m1_m2_m3(c, label):
    repo = new_repo(c, "clock")
    c.mkdir(repo, "/m1")
    rows, missing_after_upload = [], 0
    for i in range(60):
        r, t0, t1 = c.upload(repo, "/m1", f"f{i:03d}", f"x{i}".encode())
        up_date = epoch(r.headers["Date"]) if "Date" in r.headers else None
        lr, ents = c.ls(repo, "/m1", nonce=True)
        l_date = epoch(lr.headers["Date"]) if "Date" in lr.headers else None
        ent = next((e for e in ents if e["name"] == f"f{i:03d}"), None)
        if ent is None:
            missing_after_upload += 1
        rows.append({"i": i, "client_before": t0, "client_after": t1, "upload_date": up_date, "list_date": l_date, "mtime": ent["mtime"] if ent else None})
        time.sleep(0.5)
    mt = [x["mtime"] for x in rows if x["mtime"] is not None]
    diffs_date = [x["mtime"] - x["upload_date"] for x in rows if x["mtime"] is not None and x["upload_date"] is not None]
    diffs_client = [x["mtime"] - x["client_after"] for x in rows if x["mtime"] is not None]
    diffs_list = [x["list_date"] - x["mtime"] for x in rows if x["mtime"] is not None and x["list_date"] is not None]
    OUT[f"M1_{label}"] = {
        "n": len(rows), "monotone_non_decreasing": all(b >= a for a, b in zip(mt, mt[1:])), "mtime_decreases": sum(1 for a, b in zip(mt, mt[1:]) if b < a),
        "mtime_minus_upload_Date": {"min": min(diffs_date), "max": max(diffs_date)} if diffs_date else None,
        "mtime_minus_client_clock_after_upload": {"min": min(diffs_client), "max": max(diffs_client)},
        "listing_Date_minus_mtime": {"min": min(diffs_list), "max": max(diffs_list)} if diffs_list else None,
        "missing_in_listing_right_after_upload": missing_after_upload, "sample": rows[:3]}
    # M2: last_modify honoured?
    r, t0, t1 = c.upload(repo, "/m1", "lm-past", b"p", last_modify=int(time.time()) - 600)
    r2, t2, t3 = c.upload(repo, "/m1", "lm-future", b"p", last_modify=int(time.time()) + 3600)
    _, ents = c.ls(repo, "/m1", nonce=True)
    now = time.time()
    OUT[f"M2_{label}"] = {"past_600s": next((now - e["mtime"] for e in ents if e["name"] == "lm-past"), None),
                          "future_3600s": next((e["mtime"] - now for e in ents if e["name"] == "lm-future"), None),
                          "status": [r.status_code, r2.status_code], "reply": (r.text[:80], r2.text[:80])}
    return repo


def m3_delay(c, label, nonce):
    repo = new_repo(c, "delay")
    c.mkdir(repo, "/d")
    miss = 0
    n = 100
    for i in range(n):
        c.upload(repo, "/d", f"g{i:03d}", b"y")
        _, ents = c.ls(repo, "/d", nonce=nonce)
        if not any(e["name"] == f"g{i:03d}" for e in ents):
            miss += 1
    OUT[f"M3_{label}_nonce{int(nonce)}"] = {"n": n, "not_listed_right_after": miss}


def m4(c):
    repo = new_repo(c, "names")
    c.mkdir(repo, "/p")
    r1, _, _ = c.upload(repo, "/p", "same", b"one", replace=0)
    r2, _, _ = c.upload(repo, "/p", "same", b"two", replace=0)
    _, ents = c.ls(repo, "/p", nonce=True)
    OUT["M4_sequential"] = {"names": sorted(e["name"] for e in ents), "replies": [r1.text[:60], r2.text[:60]]}
    results = []
    for trial in range(20):
        name = f"race{trial:02d}"
        out = [None, None]

        def go(k):
            r, _, _ = c.upload(repo, "/p", name, f"data{k}".encode(), replace=0)
            out[k] = (r.status_code, r.text[:50])
        ts = [threading.Thread(target=go, args=(k,)) for k in range(2)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        _, ents = c.ls(repo, "/p", nonce=True)
        results.append({"names": sorted(e["name"] for e in ents if e["name"].startswith(name)), "replies": out})
    kinds = {}
    for rr in results:
        kinds[str(rr["names"])] = kinds.get(str(rr["names"]), 0) + 1
    OUT["M4_two_at_once"] = {"name_sets": kinds, "example_replies": results[0]["replies"]}


def m5(c, repo):
    # copy a file and a folder within the library; compare mtimes
    _, before = c.ls(repo, "/m1", nonce=True)
    src = {e["name"]: e["mtime"] for e in before}
    time.sleep(3)
    r = c.post("/api/v2.1/repos/sync-batch-copy-item/", json={"src_repo_id": repo, "src_parent_dir": "/", "src_dirents": ["m1"],
                                                                 "dst_repo_id": repo, "dst_parent_dir": "/"})
    OUT["M5_copy_status"] = [r.status_code, r.text[:200]]
    _, root = c.ls(repo, "/", nonce=True)
    names = [e["name"] for e in root]
    copied = next((n for n in names if n.startswith("m1") and n != "m1"), None)
    if copied:
        _, ents = c.ls(repo, f"/{copied}", nonce=True)
        dst = {e["name"]: e["mtime"] for e in ents}
        same = sum(1 for k, v in dst.items() if src.get(k) == v)
        OUT["M5_folder_copy"] = {"copied_as": copied, "files": len(dst), "mtime_kept": same, "example": [(k, src.get(k), v) for k, v in list(dst.items())[:3]]}
    # move a file
    r = c.post(f"/api2/repos/{repo}/file/?p=/m1/f000", data={"operation": "rename", "newname": "f000-renamed"})
    _, ents = c.ls(repo, "/m1", nonce=True)
    new = next((e["mtime"] for e in ents if e["name"] == "f000-renamed"), None)
    OUT["M5_rename"] = {"status": r.status_code, "mtime_before": src.get("f000"), "mtime_after": new}


def m6(c):
    repo = new_repo(c, "oid")
    c.mkdir(repo, "/layers/0")
    c.upload(repo, "/layers/0", "x", b"1")
    r0, root = c.ls(repo, "/", nonce=True)
    r1, l1 = c.ls(repo, "/layers", nonce=True)
    r2, l2 = c.ls(repo, "/layers/0", nonce=True)
    OUT["M6_oid"] = {"root_oid_header": r0.headers.get("oid"), "layers_entry_id": next((e["id"] for e in root if e["name"] == "layers"), None),
                     "layers_oid_header": r1.headers.get("oid"), "zero_entry_id": next((e["id"] for e in l1 if e["name"] == "0"), None),
                     "zero_oid_header": r2.headers.get("oid")}
    OUT["M6_oid"]["chain_ok"] = (OUT["M6_oid"]["layers_entry_id"] == OUT["M6_oid"]["layers_oid_header"]
                                 and OUT["M6_oid"]["zero_entry_id"] == OUT["M6_oid"]["zero_oid_header"])


def m7(c):
    repo = new_repo(c, "big")
    c.mkdir(repo, "/big")
    t0 = time.time()
    total = 0
    for batch in range(0, 10000, 100):
        extras = [("file", (f"e{batch + k:05d}", b"z")) for k in range(1, 100)]
        r, _, _ = c.upload(repo, "/big", f"e{batch:05d}", b"z", extra_files=extras)
        if r.status_code != 200:
            OUT.setdefault("M7_upload_errors", []).append((batch, r.status_code, r.text[:80]))
            break
        total = batch + 100
        if total in (1000, 5000, 10000):
            s = time.time()
            lr, ents = c.ls(repo, "/big", nonce=True)
            OUT[f"M7_{total}"] = {"listed": len(ents), "seconds": round(time.time() - s, 2), "status": lr.status_code}
    OUT["M7_upload_seconds"] = round(time.time() - t0, 1)
    OUT["M7_uploaded"] = total


def m8(c):
    """The library's history limit and a recovery drill: delete a file, find it in the trash, restore it (the last net of the freeing gate)."""
    repo = new_repo(c, "drill")
    c.mkdir(repo, "/blobs/ab")
    c.upload(repo, "/blobs/ab", "OBJ", b"the bytes")
    time.sleep(1.2)
    r = c.get(f"/api2/repos/{repo}/history-limit/")
    OUT["M8_history_limit"] = [r.status_code, r.text[:80]]
    requests.delete(c.base + f"/api2/repos/{repo}/file/?p=/blobs/ab/OBJ", headers=c.h, timeout=60)
    items = c.get(f"/api/v2.1/repos/{repo}/trash/?path=/blobs/ab").json().get("data", [])
    OUT["M8_trash_items"] = [(i.get("obj_name"), i.get("size")) for i in items]
    if items:
        r = requests.put(c.base + f"/api2/repos/{repo}/file/revert/", headers=c.h, data={"commit_id": items[0]["commit_id"], "p": "/blobs/ab/OBJ"}, timeout=60)
        _, ents = c.ls(repo, "/blobs/ab", nonce=True)
        OUT["M8_restore"] = {"status": r.status_code, "listed_again": [(e["name"], e["size"]) for e in ents]}


def m9(c):
    """Pro only: a folder permission 'invisible' on layers/0: what does a non-owner see, and does the owner's guard (hidden_history_risk) rest on the right fact?"""
    repo = new_repo(c, "perm")
    c.mkdir(repo, "/layers/0")
    c.mkdir(repo, "/layers/1")
    c.upload(repo, "/layers/0", "live", b"1")
    second = ("second@grs.invalid", "grs-ci-second")
    requests.post(c.base + "/api/v2.1/admin/users/", headers=c.h, data={"email": second[0], "password": second[1], "name": "grs second"}, timeout=60)
    tok = requests.post(DIRECT + "/api2/auth-token/", data={"username": second[0], "password": second[1]}, timeout=60).json()["token"]
    info = requests.get(c.base + "/api2/account/info/", headers={"Authorization": f"Token {tok}"}, timeout=60).json()
    who = info.get("email", second[0])
    r1 = requests.put(c.base + f"/api2/repos/{repo}/dir/shared_items/", headers=c.h, params={"p": "/"},
                      data={"share_type": "user", "username": who, "permission": "rw"}, timeout=60)
    r2 = requests.post(c.base + f"/api2/repos/{repo}/user-folder-perm/", headers=c.h,
                       data={"user_email": who, "folder_path": "/layers/0", "permission": "invisible"}, timeout=60)
    h2 = {"Authorization": f"Token {tok}"}
    owner_ls = [e["name"] for e in c.ls(repo, "/layers", nonce=True)[1]]
    sec = requests.get(c.base + f"/api2/repos/{repo}/dir/?p=/layers&_={uuid.uuid4().hex}", headers=h2, timeout=60)
    sec_names = [e["name"] for e in sec.json()] if sec.status_code == 200 else sec.text[:100]
    inside = requests.get(c.base + f"/api2/repos/{repo}/dir/?p=/layers/0&_={uuid.uuid4().hex}", headers=h2, timeout=60)
    owner_oid = c.get(f"/api2/repos/{repo}/dir/?p=/layers&_={uuid.uuid4().hex}").headers.get("oid")
    OUT["M9_non_owner"] = {"share": r1.status_code, "perm": [r2.status_code, r2.text[:80]], "owner_sees": owner_ls, "second_sees": sec_names,
                           "second_inside_status": inside.status_code, "oid_owner": owner_oid, "oid_second": sec.headers.get("oid")}


def main():
    which = sys.argv[1:] or ["m1", "m3", "m4", "m5", "m6", "m7", "m8", "m9"]
    for base, label in [(b, l) for b, l in ((DIRECT, "direct"), (PROXY, "proxy")) if b]:
        c = C(base)
        if "m1" in which:
            repo = m1_m2_m3(c, label)
            if "m5" in which and label == "direct":
                m5(c, repo)
        if "m3" in which:
            m3_delay(c, label, nonce=True)
            if label == "proxy":
                m3_delay(c, label, nonce=False)
        if label == "direct":
            if "m4" in which:
                m4(c)
            if "m6" in which:
                m6(c)
            if "m7" in which:
                m7(c)
            if "m8" in which:
                m8(c)
            if "m9" in which and "pro" in json.dumps(requests.get(DIRECT + "/api2/server-info/", timeout=30).json()).lower():
                m9(c)
        print(json.dumps(OUT, indent=1, default=str), flush=True)
    with open("overlay_facts.json", "w") as out_fh:
        json.dump(OUT, out_fh, indent=1, default=str)


if __name__ == "__main__":
    main()
