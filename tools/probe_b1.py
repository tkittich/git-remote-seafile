"""B1 on a real server (round 25; a **throwaway** CI container, CE or Pro, see ``tools/realserver_ci.py``): an ``auto`` run tombstones a due object and deletes the tombstone in the same run;
the object is then gone from ``blobs/``, the server's trash holds the tombstone, and ``restore_from_trash`` brings the exact bytes back.  Time is compressed as in ``probe_slice2.py``."""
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
from git_remote_seafile.blob import overlay as ov  # noqa: E402
from git_remote_seafile.blob import overlay_gc as gc  # noqa: E402
from git_remote_seafile.blob import overlay_hk as hk  # noqa: E402
from git_remote_seafile.blob import overlay_put as op  # noqa: E402
from git_remote_seafile.blob import recover, store  # noqa: E402
from git_remote_seafile.client import SeafileClient  # noqa: E402

os.environ.setdefault("NO_PROXY", "127.0.0.1")
session = requests.Session()
session.trust_env = False
token = ci.auth_token(session)
rid = ci.create_library(session, token, f"grs-b1-{int(time.time())}")
client = SeafileClient(server_url=ci._server(), token=token)
print("server:", ci.describe_server(session.get(f"{ci._server()}/api2/server-info/", timeout=10).json()))
work = pathlib.Path(tempfile.mkdtemp(prefix="grs-b1-"))
ROOT = "/grs-b1"
st = store.Store(client, rid, ROOT, cache_mod.Cache(work / "cache"))
st.check_root(create=True)
_fates = ov.Store.fates
ov.Store.fates = lambda self, drift=0: _fates(self, drift=0)                   # type: ignore[method-assign,assignment]
_slow = ov.Store.keep_set_slow
ov.Store.keep_set_slow = lambda self, now, drift=0: _slow(self, now, drift=0)  # type: ignore[method-assign,assignment]
ov.DRIFT = 1
gc.BUDGET = 3
w = op.OverlayWriter(st, "drill", now=time.time)
w.write_record("setting", {"v": 1, "kind": "setting", "nonce": "5" * 16, "name": "housekeeping", "value": "auto", "machine": "drill"})
data = b"precious bytes " * 50
f = work / "a.txt"
f.write_bytes(data)
r = w.put([op.FileSpec("docs/a.txt", f, 1)])
sha = r.objects[0]
seq = w.read_store().next_seq()
w.write_record("delete", {"v": 1, "kind": "delete", "nonce": "1" * 16, "seq": seq, "wait": 0, "machine": "drill", "path": "docs/a.txt", "layer": None})
time.sleep(2)
bad = 0


def check(label, ok, detail=""):
    global bad
    print(f"  {'ok  ' if ok else 'FAIL'} {label}{(' (' + str(detail) + ')') if detail else ''}")
    bad += 0 if ok else 1


def listed():
    return sorted(str(e.get("name")) for e in (client.list_dir_checked(rid, f"{ROOT}/blobs/{sha[:2]}", fresh=True) or []))


rep = hk.Housekeeper(st, "drill", local_now=time.time, writer=w).report()
print("run:", "decided" if rep.decided else rep.refused, "| tombstoned", len(rep.tombstoned), "| deleted", rep.deleted, "| notes", rep.notes)
check("the run tombstoned the object and deleted the tombstone in the same run", rep.tombstoned == [sha] and rep.deleted == [f"{sha}.gc-{rep.run}"], rep.deleted)
check("blobs/ holds nothing of it", listed() == [], listed())
trash = client._json_or_none(f"/api/v2.1/repos/{rid}/trash/?path={ROOT}/blobs/{sha[:2]}&per_page=100") or {}
check("the server's trash holds the tombstone", f"{sha}.gc-{rep.run}" in [i.get("obj_name") for i in trash.get("data", [])])
check("restore_from_trash brings it back", recover.restore_from_trash(st, sha))
body = client.get_file_bytes(rid, f"{ROOT}/blobs/{sha[:2]}/{sha}") or b""
check("its bytes hash to the name", hashlib.sha256(body).hexdigest() == sha)
requests.delete(f"{ci._server()}/api2/repos/{rid}/", headers=ci._headers(token), timeout=30)
print("scratch library deleted;", "ALL OK" if not bad else f"{bad} FAILED")
sys.exit(1 if bad else 0)
