"""The trash route of ``recover.restore_from_trash`` against a **throwaway** Seafile container (round 25, A2; the CI compose file, see ``tools/realserver_ci.py``; CE or Pro).

The stub says the route works; this is the real server's answer.  It makes a scratch library and a store with three objects, then:

  A. housekeeping's own move: an object is renamed to ``<sha>.gc-<run>`` and the **tombstone is deleted** (what slice 3a does a grace later); the server's trash must hold it under the
     tombstone's name, ``restore_from_trash`` must bring the bytes back under ``<sha>``, and ``status --verify``-style hashing must agree.
  B. an object a put deleted as damaged (deleted under its own name): the trash holds it as ``<sha>`` and ``restore_from_trash`` must **not** bring it back.
  C. a tombstone whose bytes are not the object's: restored under its own name, hashed, **left as a tombstone**.
  D. the history guard: ``last_revert`` reads the library's commit history through the real endpoint and finds no restore; a library restore (to an older commit) is then found.

Never point it at a real server: ``GRS_CI_SEAFILE_SERVER`` and the admin account are the CI container's."""
import hashlib
import os
import pathlib
import sys
import tempfile
import time

_HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parent))
sys.path.insert(0, str(_HERE))

import realserver_ci as ci  # noqa: E402
import requests  # noqa: E402

from git_remote_seafile.blob import cache as cache_mod  # noqa: E402
from git_remote_seafile.blob import overlay_hk as hk  # noqa: E402
from git_remote_seafile.blob import recover, store  # noqa: E402
from git_remote_seafile.client import SeafileClient  # noqa: E402

os.environ.setdefault("NO_PROXY", "127.0.0.1")
session = requests.Session()
session.trust_env = False
token = ci.auth_token(session)
H, srv = ci._headers, ci._server()
rid = ci.create_library(session, token, f"grs-trash-{int(time.time())}")
client = SeafileClient(server_url=srv, token=token)
print("server:", ci.describe_server(session.get(f"{srv}/api2/server-info/", timeout=10).json()))

work = pathlib.Path(tempfile.mkdtemp(prefix="grs-trash-"))
ROOT = "/grs-trash"
st = store.Store(client, rid, ROOT, cache_mod.Cache(work / "cache"))
st.check_root(create=True)
st.lock()                                   # as ``init`` leaves a store it makes: without it nothing is freed (round 34)


def put_object(data: bytes) -> str:
    sha = hashlib.sha256(data).hexdigest()
    client.mkdir_p(rid, f"{ROOT}/blobs/{sha[:2]}")
    client.upload_file(rid, f"{ROOT}/blobs/{sha[:2]}", sha, data, replace=False)
    return sha


def names(sha: str) -> "list[str]":
    return sorted(str(e.get("name")) for e in (client.list_dir_checked(rid, f"{ROOT}/blobs/{sha[:2]}", fresh=True) or []))


def trash(sha: str) -> "list[str]":
    data = client._json_or_none(f"/api/v2.1/repos/{rid}/trash/?path={ROOT}/blobs/{sha[:2]}&per_page=100&page=1")
    return sorted(str(i.get("obj_name")) for i in (data or {}).get("data", []))


bad = 0


def check(label: str, ok: bool, detail: str = "") -> None:
    global bad
    print(f"  {'ok  ' if ok else 'FAIL'} {label}{(' (' + detail + ')') if detail else ''}")
    bad += 0 if ok else 1


print("-- A. a tombstone housekeeping deleted comes back from the server's trash")
a = put_object(b"alpha " * 100)
tomb = f"{a}.gc-0123456789abcdef"
client.rename_entry_result(rid, f"{ROOT}/blobs/{a[:2]}/{a}", tomb)
client.delete_file_checked(rid, f"{ROOT}/blobs/{a[:2]}/{tomb}")
print("   folder now:", names(a), "| trash:", [t[:12] + t[64:] for t in trash(a)])
check("the trash holds the tombstone under its own name", tomb in trash(a))
got = recover.restore_from_trash(st, a)
check("restore_from_trash says yes", got)
check("the object is listed under its own name, no tombstone left", names(a) == [a], str(names(a)))
body = client.get_file_bytes(rid, f"{ROOT}/blobs/{a[:2]}/{a}") or b""
check("its bytes hash to the name", hashlib.sha256(body).hexdigest() == a)

print("-- B. an object deleted under its own name (a put deleted it as damaged) is never brought back")
b = put_object(b"beta " * 100)
client.delete_file_checked(rid, f"{ROOT}/blobs/{b[:2]}/{b}")
check("the trash holds it as <sha>", b in trash(b), str(trash(b))[:80])
check("restore_from_trash says no", not recover.restore_from_trash(st, b))
check("nothing is listed", names(b) == [], str(names(b)))

print("-- C. a tombstone whose bytes are not the object's stays a tombstone")
c_sha = hashlib.sha256(b"gamma " * 100).hexdigest()
client.mkdir_p(rid, f"{ROOT}/blobs/{c_sha[:2]}")
wrong = f"{c_sha}.gc-fedcba9876543210"
client.upload_file(rid, f"{ROOT}/blobs/{c_sha[:2]}", wrong, b"not gamma", replace=False)
client.delete_file_checked(rid, f"{ROOT}/blobs/{c_sha[:2]}/{wrong}")
check("restore_from_trash says no", not recover.restore_from_trash(st, c_sha))
check("it is not under <sha>", c_sha not in names(c_sha), str(names(c_sha)))

print("-- D. the library history")
try:
    before = hk.last_revert(client, rid)
    check("last_revert reads the real history and finds no restore", before is None, str(before))
except hk.HistoryUnanswered as exc:
    check("last_revert reads the real history", False, str(exc))
commits = client._json_or_none(f"/api/v2.1/repos/{rid}/history/?page=1&per_page=100") or {}
print("   commits on page 1:", len(commits.get("data", [])), "| more:", commits.get("more"))
older = (commits.get("data") or [{}])[-1].get("commit_id")
if older:
    for method, path in (("POST", f"/api/v2.1/repos/{rid}/commits/{older}/revert/"), ("PUT", f"/api2/repos/{rid}/history/")):
        r = session.request(method, f"{srv}{path}", headers=H(token), data={"commit_id": older}, timeout=30)
        print(f"   {method} {path.split('/repos/')[1][37:] or path}: HTTP {r.status_code}")
        if r.status_code == 200:
            break
    after = hk.last_revert(client, rid)
    check("a library restore is found", after is not None, str(after))

requests.delete(f"{srv}/api2/repos/{rid}/", headers=H(token), timeout=30)
print("scratch library deleted;", "ALL OK" if not bad else f"{bad} FAILED")
sys.exit(1 if bad else 0)
