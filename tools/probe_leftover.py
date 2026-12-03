"""ONE on a real server (round 26): what a ``tombstone`` run left is adopted and deleted by the next ``auto`` run, with no grace; the server's trash brings the bytes back.

A ``tombstone`` run renames a due object and stops; the setting is then changed to ``auto`` and the next run adopts the tombstone (a rename to its own suffix), re-reads, and deletes it by exact
name.  Time is compressed as in ``probe_auto.py`` (drift 1 s).  ``GRS_AUTO_REAL=<library>`` uses the desktop client's login and a fresh ``grs-leftover-*`` folder (deleted at the end), with
``GRS_AUTO_HISTORY=-1`` for the run (the old value is put back); otherwise a throwaway CI container is used (``tools/realserver_ci.py``)."""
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
REAL = os.environ.get("GRS_AUTO_REAL")
if REAL:
    client = SeafileClient()
    rid = next(x["id"] for x in client._json_or_none("/api2/repos/") or [] if x.get("name") == REAL)
    print("server:", client.server_url, (client._json_or_none("/api2/server-info/") or {}).get("version"), "| library", REAL)
else:
    token = ci.auth_token(session)
    rid = ci.create_library(session, token, f"grs-leftover-{int(time.time())}")
    client = SeafileClient(server_url=ci._server(), token=token)
    print("server:", ci.describe_server(session.get(f"{ci._server()}/api2/server-info/", timeout=10).json()))
old_history = client.get_history_limit(rid) if REAL else None
if REAL and os.environ.get("GRS_AUTO_HISTORY"):
    client.set_history_limit(rid, int(os.environ["GRS_AUTO_HISTORY"]))
work = pathlib.Path(tempfile.mkdtemp(prefix="grs-leftover-"))
ROOT = f"/grs-leftover-{int(time.time())}" if REAL else "/grs-leftover"
st = store.Store(client, rid, ROOT, cache_mod.Cache(work / "cache"))
st.check_root(create=True)
st.lock()                                   # as ``init`` leaves a store it makes: without it nothing is freed (round 34)
_fates = ov.Store.fates
ov.Store.fates = lambda self, drift=0: _fates(self, drift=0)                   # type: ignore[method-assign,assignment]
ov.DRIFT = 1
gc.BUDGET = 3
w = op.OverlayWriter(st, "drill", now=time.time)
bad = 0


def check(label, ok, detail=""):
    global bad
    print(f"  {'ok  ' if ok else 'FAIL'} {label}{(' (' + str(detail) + ')') if detail else ''}")
    bad += 0 if ok else 1


def setting(n, name, value):
    w.write_record("setting", {"v": 1, "kind": "setting", "seq": 1, "nonce": str(n) * 16, "name": name, "value": value, "machine": "drill"})


def listed(sha):
    return sorted(str(e.get("name")) for e in (client.list_dir_checked(rid, f"{ROOT}/blobs/{sha[:2]}", fresh=True) or []))


setting(5, "housekeeping", "tombstone")
data = b"leftover bytes " * 50
f = work / "a.txt"
f.write_bytes(data)
sha = w.put([op.FileSpec("docs/a.txt", f, 1)]).objects[0]
seq = w.read_store().next_seq()
w.write_record("delete", {"v": 1, "kind": "delete", "nonce": "1" * 16, "seq": seq, "wait": 0, "machine": "drill", "path": "docs/a.txt", "layer": None})
time.sleep(2)
first = hk.Housekeeper(st, "drill", local_now=time.time, writer=w).report()
check("the tombstone run renamed the object and deleted nothing", first.tombstoned == [sha] and first.deleted == [], (first.tombstoned, first.deleted, first.notes))
check("only the tombstone is left in blobs/", listed(sha) == [f"{sha}.gc-{first.run}00"], listed(sha))
time.sleep(2)
setting(6, "housekeeping", "auto")
time.sleep(2)
second = hk.Housekeeper(st, "drill", local_now=time.time, writer=w).report()
check("the next auto run adopted it", second.adopted == [sha], (second.adopted, second.notes, second.refused))
check("and deleted it, by its own suffix, in the same run", second.deleted == [f"{sha}.gc-{second.run}00"], second.deleted)
check("blobs/ holds nothing of it", listed(sha) == [], listed(sha))
check("the first run's files are gone (adopted to the last tombstone)", first.run not in __import__("git_remote_seafile.blob.runs", fromlist=["runs"]).runs(st))
check("restore_from_trash brings the exact bytes back", recover.restore_from_trash(st, sha))
body = client.get_file_bytes(rid, f"{ROOT}/blobs/{sha[:2]}/{sha}") or b""
check("they hash to the name", hashlib.sha256(body).hexdigest() == sha)
if REAL:
    client.delete_entry(rid, ROOT)
    if os.environ.get("GRS_AUTO_HISTORY"):
        client.set_history_limit(rid, old_history if old_history is not None else 0)
else:
    requests.delete(f"{ci._server()}/api2/repos/{rid}/", headers=ci._headers(token), timeout=30)
print("scratch folder deleted;" if REAL else "scratch library deleted;", "ALL OK" if not bad else f"{bad} FAILED")
sys.exit(1 if bad else 0)
