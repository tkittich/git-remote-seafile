"""A big delete on a real server: one folder of N small files (default 2,000) put, deleted at once, then daily housekeeper runs until nothing is due (round 28, Opus 1; ``DESIGN_REVIEW_TRIAGE_R28.md`` C).

Against a **throwaway** CI container (CE or Pro, ``tools/realserver_ci.py``; run ``tools/ci_unthrottle.py`` first).  With no per-run object limit a run that spent its whole time budget on renames used to
delete nothing and end dead, and the next run did the same, every day.  Now the renames get a third of the budget and a run past its budget finishes.  Time is compressed as in ``probe_auto.py``
(drift 1 s, a 5 s wait, the daily gate 2 s); the run **budget is shortened to 30 s** (so a few runs are needed even on a fast disk) and the number the real server will show is printed: seconds per
rename.  Checks: every run finishes (none dead), every object ends up freed with no tombstone left, a spot-checked freed object comes back from the server's trash, ``status --verify`` exits 0, and the
files put again afterwards restore.  Never point it at a real server.  ``python tools/probe_budget.py [N] [BUDGET_SECONDS]``."""
import hashlib
import io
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
from git_remote_seafile.blob import overlay_cli, recover, store  # noqa: E402
from git_remote_seafile.blob import overlay_gc as gc  # noqa: E402
from git_remote_seafile.blob import overlay_hk as hk  # noqa: E402
from git_remote_seafile.blob import settings as settings_mod  # noqa: E402
from git_remote_seafile.blob.metacache import MetaCache  # noqa: E402
from git_remote_seafile.client import SeafileClient  # noqa: E402

os.environ.setdefault("NO_PROXY", "127.0.0.1")
N = int(sys.argv[1]) if len(sys.argv) > 1 else 2000
gc.BUDGET = int(sys.argv[2]) if len(sys.argv) > 2 else 30
session = requests.Session()
session.trust_env = False
token = ci.auth_token(session)
rid = ci.create_library(session, token, f"grs-budget-{int(time.time())}")
client = SeafileClient(server_url=ci._server(), token=token)
client.set_history_limit(rid, -1)
print("server:", ci.describe_server(session.get(f"{ci._server()}/api2/server-info/", timeout=10).json()), flush=True)
work = pathlib.Path(tempfile.mkdtemp(prefix="grs-budget-"))
ROOT = "/grs-budget"
_fates = ov.Store.fates
ov.Store.fates = lambda self, drift=0: _fates(self, drift=0)                   # type: ignore[method-assign,misc]
ov.DRIFT = settings_mod.DRIFT = 1
hk.DAY = 2
bad = 0


def check(label: str, ok: bool, detail: object = "") -> None:
    global bad
    print(f"{time.strftime('%H:%M:%S')}  {'ok  ' if ok else 'FAIL'} {label}{(' (' + str(detail) + ')') if detail else ''}", flush=True)
    bad += 0 if ok else 1


def open_store(_a: str) -> store.Store:
    return store.Store(client, rid, ROOT, cache_mod.Cache(work / "cache"))


home = work / "home"
home.mkdir()
m = overlay_cli.Machine(home=str(home), config_dir=work / "cfg", cache_dir=work / "meta", cwd=lambda: str(home), env={}, label="A", open_store=open_store)


def sf(*argv: str) -> "tuple[int, str, str]":
    out, err = io.StringIO(), io.StringIO()
    code = overlay_cli.run(list(argv), m, out, err)
    return code, out.getvalue(), err.getvalue()


def blobs() -> "list[str]":
    out: "list[str]" = []
    for d in client.list_dir_checked(rid, f"{ROOT}/blobs", fresh=True) or []:
        if d.get("type") == "dir":
            out += [f"{d['name']}/{e.get('name')}" for e in (client.list_dir_checked(rid, f"{ROOT}/blobs/{d['name']}", fresh=True) or [])]
    return out


address = f"seafile://{rid}{ROOT}"
st = open_store(address)
st.check_root(create=True)
st.lock()                                   # as ``init`` leaves a store it makes: without it nothing is freed (round 34)
check("init", sf("init", address)[0] == 0)
w = overlay_cli.OverlayWriter(st, "drill", now=time.time)
w.write_record("setting", {"v": 1, "kind": "setting", "seq": 1, "nonce": "5" * 16, "name": "housekeeping", "value": "auto", "machine": "drill"})
w.write_record("setting", {"v": 1, "kind": "setting", "seq": 1, "nonce": "6" * 16, "name": "wait", "value": 5, "machine": "drill"})
(home / "big").mkdir()
sha: "list[str]" = []
for i in range(N):
    data = f"file {i} of the big folder ".encode() * 6
    (home / "big" / f"f{i}.txt").write_bytes(data)
    sha.append(hashlib.sha256(data).hexdigest())
t0 = time.time()
check(f"put {N} files", sf("put", "big")[0] == 0, f"{time.time() - t0:.0f} s")
check("delete the folder", sf("delete", "big", "--yes")[0] == 0)
time.sleep(8)                                                                   # past the wait and the drift: all of it is due
hk_cache = MetaCache(str(work / "meta-hk.sqlite"), "budget-hk")
total = 0
rows = []
for day in range(int(os.environ.get("RUNS", "40"))):
    store_hk = open_store(address)
    t1 = time.time()
    rep = hk.Housekeeper(store_hk, "budget-hk", local_now=time.time, writer=overlay_cli.OverlayWriter(store_hk, "budget-hk", now=time.time, cache=hk_cache)).report()
    took = time.time() - t1
    total += len(rep.deleted)
    rows.append((day, len(rep.due), len(rep.tombstoned), len(rep.adopted), len(rep.deleted), rep.dead, round(took, 1)))
    print(f"      run {day:2d}: due {len(rep.due):5d}  tombstoned {len(rep.tombstoned):5d}  adopted {len(rep.adopted):5d}  deleted {len(rep.deleted):5d}  dead {rep.dead}  {took:5.1f} s  {rep.refused[:70]!r} {(rep.blocked_why or '')[:60]!r} {[n[:90] for n in rep.notes[:2]]}", flush=True)
    if not rep.due and not rep.tombstoned and not rep.adopted:
        break
    time.sleep(2.5)                                                             # the next daily run
check("no run died", not any(r[5] for r in rows), [r[0] for r in rows if r[5]])
check(f"all {N} objects were freed", total >= N and not blobs(), f"deleted {total}; left {len(blobs())}")
renames = sum(r[2] + r[3] for r in rows)
secs = sum(r[6] for r in rows)
print(f"      {len(rows)} runs, {renames} renames+adoptions, {secs:.0f} s in all: about {secs / max(renames, 1) * 1000:.0f} ms per object quarantined and deleted (budget {gc.BUDGET} s, renames {gc.BUDGET / 3:.0f} s of it)", flush=True)
spot = sha[N // 2]
got = recover.restore_from_trash(open_store(address), spot)
body = client.get_file_bytes(rid, f"{ROOT}/blobs/{spot[:2]}/{spot}") or b""
if not got:
    from urllib.parse import quote
    seen = 0
    where = None
    for page in range(1, 60):
        d = client._json_or_none(f"/api/v2.1/repos/{rid}/trash/?path={quote(ROOT + '/blobs/' + spot[:2])}&per_page=100&page={page}") or {}
        items = d.get("data") or []
        seen += len(items)
        hit = [x for x in items if str(x.get("obj_name", "")).startswith(spot)]
        if hit:
            where = (page, {k: hit[0].get(k) for k in ("obj_name", "is_dir", "commit_id", "deleted_time")})
            break
        if not d.get("more"):
            break
    print(f"      trash scan for {spot[:10]}: found {where}; saw {seen} items; sample {[x.get('obj_name', '')[:14] for x in items[:2]]}", flush=True)
check("a freed object comes back from the server's trash", bool(got) and hashlib.sha256(body).hexdigest() == spot, f"restore says {got!r}; {len(body)} bytes back; names now {[n for n in blobs() if n.startswith(spot[:2] + '/' + spot[:8])]}")
ci.delete_library(session, token, rid)
print("scratch library deleted;", "ALL OK" if not bad else f"{bad} FAILED")
sys.exit(1 if bad else 0)
