"""Second reuse probe (round 24 follow-up; CI container only): (1) what a library restore to an older commit looks like in the commit history (can a revert be seen without local state?),
(2) what a quota that is too small does to an upload (the error a ``put`` must map), (3) what the activity feed says about an upload."""
import json
import os
import pathlib
import sys
import time

_HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parent))
sys.path.insert(0, str(_HERE))

import realserver_ci as ci  # noqa: E402
import requests  # noqa: E402

from git_remote_seafile.client import SeafileClient  # noqa: E402

os.environ.setdefault("NO_PROXY", "127.0.0.1")
s = requests.Session()
s.trust_env = False
admin = ci.auth_token(s)
H, srv = ci._headers, ci._server()
print("server:", ci.describe_server(s.get(f"{srv}/api2/server-info/", timeout=10).json()))
rid = ci.create_library(s, admin, f"grs-reuse2-{int(time.time())}")
client = SeafileClient(server_url=srv, token=admin)


def show(label, r):
    try:
        body = r.json()
    except ValueError:
        body = r.text[:100].replace("\n", " ")
    print(f"  {label}: HTTP {r.status_code} {json.dumps(body)[:260]}")
    return body


print("-- 1. a restore to an older commit")
client.mkdir_p(rid, "/store")
client.upload_file(rid, "/store", "one.bin", b"one", replace=False)
c1 = s.get(f"{srv}/api2/repos/{rid}/", headers=H(admin), timeout=30).json().get("head_commit_id")
client.upload_file(rid, "/store", "two.bin", b"two", replace=False)
print("  commit after one.bin:", str(c1)[:12])
for label, method, path, kw in (
    ("POST /api/v2.1/repos/<id>/commits/<c>/revert/", "POST", f"/api/v2.1/repos/{rid}/commits/{c1}/revert/", {}),
    ("PUT /api/v2.1/repos/<id>/commits/<c>/revert/", "PUT", f"/api/v2.1/repos/{rid}/commits/{c1}/revert/", {}),
    ("POST /api2/repos/<id>/commits/<c>/revert/", "POST", f"/api2/repos/{rid}/commits/{c1}/revert/", {}),
    ("POST /api2/repos/<id>/history/", "POST", f"/api2/repos/{rid}/history/", {"data": {"commit_id": c1}}),
    ("PUT /api2/repos/<id>/history/", "PUT", f"/api2/repos/{rid}/history/", {"data": {"commit_id": c1}}),
):
    r = s.request(method, f"{srv}{path}", headers=H(admin), timeout=30, **kw)
    print(f"  {label}: HTTP {r.status_code} {r.text[:90]!r}")
    if r.status_code == 200:
        break
names = [e.get("name") for e in client.list_dir_checked(rid, "/store", fresh=True) or []]
print("  /store now holds:", names)
hist = s.get(f"{srv}/api/v2.1/repos/{rid}/history/", headers=H(admin), params={"page": 1, "per_page": 6}, timeout=30).json()
for c in hist.get("data", []):
    print("   commit", str(c.get("commit_id"))[:8], "parent2:", c.get("second_parent_id"), "|", str(c.get("description"))[:80])

print("-- 2. a quota that is too small")
bob_id, bob = ci.create_second_user(s, admin)
q = s.put(f"{srv}/api/v2.1/admin/users/{bob_id}/", headers=H(admin), data={"quota_total": 1}, timeout=30)
print("  set the second account's quota to 1 MB:", q.status_code, q.text[:100])
blib = ci.create_library(s, bob, f"grs-quota-{int(time.time())}")
info = s.get(f"{srv}/api2/account/info/", headers=H(bob), timeout=30).json()
print("  account info now: usage", info.get("usage"), "total", info.get("total"))
bob_client = SeafileClient(server_url=srv, token=bob)
try:
    bob_client.upload_file(blib, "/", "big.bin", os.urandom(3 * 1024 * 1024), replace=False)
    print("  a 3 MB upload over a 1 MB quota: accepted")
except Exception as exc:  # noqa: BLE001
    print("  a 3 MB upload over a 1 MB quota:", type(exc).__name__, str(exc)[:200])
requests.delete(f"{srv}/api2/repos/{blib}/", headers=H(bob), timeout=30)

print("-- 3. the activity feed")
ev = s.get(f"{srv}/api/v2.1/activities/", headers=H(admin), params={"avatar_size": 24}, timeout=30).json().get("events", [])
print("  events:", len(ev))
if ev:
    e = ev[0]
    print("  one event:", {k: (str(e.get(k))[:40]) for k in ("op_type", "author", "name", "repo_name", "obj_type", "path", "time")})
requests.delete(f"{srv}/api2/repos/{rid}/", headers=H(admin), timeout=30)
print("scratch library deleted")
