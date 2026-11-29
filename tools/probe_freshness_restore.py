#!/usr/bin/env python3
"""Measurements 2 and 3 of round 15 (PROTOCOL.md F1b, F26, F27).  Throwaway container (tools/probe_proxy_compose.yml): server :8081, caching proxy :8088.

  M10  cross-client listing freshness: client A (one token) uploads a file, client B (a second login: another token) lists at once, N times, directly and
       through the proxy with and without a cache-busting nonce.  How often is the new file missing, and for how long?
  M11  a restore keeps mtime?  A folder of files is deleted and restored from the trash (``PUT /dir/revert/``); and the library is reverted to an earlier
       commit by every endpoint that exists; the listed mtimes before and after are compared.
"""
import json
import os
import sys
import time
import uuid

import requests

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import probe_overlay_facts as of

OUT = {}


def second_client(base):
    r = requests.post(f"{of.DIRECT}/api2/auth-token/", data={"username": "ci@grs.invalid", "password": "grs-ci-admin"}, timeout=60)
    c = of.C(base)
    c.token = r.json()["token"]
    c.h = {"Authorization": f"Token {c.token}", "User-Agent": "grs-second-client"}
    return c


def m10(n=150):
    for base, label, nonce in ((of.DIRECT, "direct", True), (of.PROXY, "proxy_nonce", True), (of.PROXY, "proxy_plain", False)):
        if not base:
            continue
        a, b = of.C(base), second_client(base)
        repo = of.new_repo(a, "fresh")
        a.mkdir(repo, "/s")
        missing, first_seen = 0, []
        for i in range(n):
            a.upload(repo, "/s", f"f{i}", b"x")
            t0 = time.time()
            _, ents = b.ls(repo, "/s", nonce=nonce)
            if f"f{i}" in {e["name"] for e in ents}:
                continue
            missing += 1
            for k in range(1, 400):
                time.sleep(0.05)
                _, ents = b.ls(repo, "/s", nonce=True)
                if f"f{i}" in {e["name"] for e in ents}:
                    first_seen.append(round(time.time() - t0, 2))
                    break
        OUT[f"M10_{label}"] = {"uploads": n, "missing_on_first_listing": missing, "seen_after_s": first_seen[:20]}
        print(label, OUT[f"M10_{label}"], flush=True)


def mt(c, repo, p):
    return {e["name"]: e["mtime"] for e in c.ls(repo, p, nonce=True)[1]}


def m11():
    c = of.C(of.DIRECT)
    repo = of.new_repo(c, "restore")
    c.mkdir(repo, "/keep/sub")
    for i in range(4):
        c.upload(repo, "/keep", f"k{i}", b"x" * (i + 1))
        time.sleep(1.1)
    before = mt(c, repo, "/keep")
    time.sleep(3)
    # a folder delete and its restore from the trash
    r = requests.delete(c.base + f"/api2/repos/{repo}/dir/?p=/keep", headers=c.h, timeout=60)
    items = c.get(f"/api/v2.1/repos/{repo}/trash/?path=/").json().get("data", [])
    OUT["M11_trash_items"] = [(i.get("obj_name"), i.get("is_dir"), i.get("commit_id", "")[:8]) for i in items]
    folder = next((i for i in items if i.get("obj_name") == "keep"), None)
    if folder:
        r = requests.put(c.base + f"/api2/repos/{repo}/dir/revert/", headers=c.h, data={"commit_id": folder["commit_id"], "p": "/keep"}, timeout=60)
        OUT["M11_dir_revert"] = {"status": r.status_code, "text": r.text[:80]}
        after = mt(c, repo, "/keep")
        OUT["M11_dir_restore_mtimes"] = {"before": before, "after": after, "kept": {k: before.get(k) == v for k, v in after.items()}, "now": int(time.time())}
    # a whole-library revert to a commit before the delete: every endpoint that might exist
    hist = c.get(f"/api/v2.1/repos/{repo}/history/").json()
    commits = hist.get("data", hist) if isinstance(hist, dict) else hist
    OUT["M11_history_rows"] = len(commits) if isinstance(commits, list) else str(hist)[:100]
    if isinstance(commits, list) and len(commits) > 2:
        target = commits[-2].get("commit_id") or commits[-2].get("id")
        tries = {}
        for how, url in (("POST api/v2.1 repos/ID/commits/C/revert/", f"/api/v2.1/repos/{repo}/commits/{target}/revert/"),
                         ("POST api2 repos/ID/commits/C/revert/", f"/api2/repos/{repo}/commits/{target}/revert/"),
                         ("POST api2 repos/ID/revert/", f"/api2/repos/{repo}/revert/"),
                         ("POST api/v2.1 repos/ID/revert/", f"/api/v2.1/repos/{repo}/revert/")):
            r = requests.post(c.base + url, headers=c.h, data={"commit_id": target}, timeout=60)
            tries[how] = [r.status_code, r.text[:60]]
            if r.status_code < 300:
                break
        OUT["M11_library_revert_tries"] = tries
        OUT["M11_after_library_revert"] = mt(c, repo, "/keep")


if __name__ == "__main__":
    which = sys.argv[1:] or ["m10", "m11"]
    if "m10" in which:
        m10()
    if "m11" in which:
        m11()
    print(json.dumps(OUT, indent=1, default=str))
