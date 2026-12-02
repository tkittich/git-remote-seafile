"""Cold record reads by zip task against a real server (round 29, slice 2a): N one-file layers put, then a cold ``read_store`` one by one and by zip, requests and seconds each.

Against a **throwaway** CI container (CE or Pro, ``tools/realserver_ci.py``; run ``tools/ci_unthrottle.py`` first).  ``ZIP_MIN`` is lowered to 2 so that a store of a few hundred layers (about
one to three a shard) still exercises the zip path; a real store of 2,000 layers has about eight a shard.  Also checks that both reads give the same records and that a third cold reader with the
cache the zip read filled makes no file requests.  ``python tools/probe_zip_read.py [N]``."""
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
from git_remote_seafile.blob import overlay_put as op  # noqa: E402
from git_remote_seafile.blob import store  # noqa: E402
from git_remote_seafile.blob.metacache import MetaCache  # noqa: E402
from git_remote_seafile.client import SeafileClient  # noqa: E402

os.environ.setdefault("NO_PROXY", "127.0.0.1")
N = int(sys.argv[1]) if len(sys.argv) > 1 else 300
op.ZIP_MIN = 2
session = requests.Session()
session.trust_env = False
token = ci.auth_token(session)
rid = ci.create_library(session, token, f"grs-zip-{int(time.time())}")
client = SeafileClient(server_url=ci._server(), token=token)
client.set_history_limit(rid, -1)
print("server:", ci.describe_server(session.get(f"{ci._server()}/api2/server-info/", timeout=10).json()), flush=True)
work = pathlib.Path(tempfile.mkdtemp(prefix="grs-zip-"))
ROOT = "/grs-zip"
bad = 0
counts: "dict[str, int]" = {"all": 0, "file": 0, "zip": 0, "dir": 0}
_send = requests.Session.send


def counting(self, request, **kw):  # type: ignore[no-untyped-def]
    url = request.url
    counts["all"] += 1
    for key, mark in (("file", "/file/?p="), ("zip", "/zip-task/"), ("dir", "/dir/?p=")):
        if mark in url:
            counts[key] += 1
    return _send(self, request, **kw)


requests.Session.send = counting  # type: ignore[method-assign]


def check(label: str, ok: bool, detail: object = "") -> None:
    global bad
    print(f"{time.strftime('%H:%M:%S')}  {'ok  ' if ok else 'FAIL'} {label}{(' (' + str(detail) + ')') if detail else ''}", flush=True)
    bad += 0 if ok else 1


st = store.Store(client, rid, ROOT, cache_mod.Cache(work / "cache"))
st.check_root(create=True)
w = op.OverlayWriter(st, "probe", now=time.time)
t0 = time.time()
for i in range(N):
    src = work / f"f{i}.txt"
    src.write_bytes(f"layer file {i} ".encode() * 20)
    op.OverlayWriter(st, "probe", now=time.time).put([op.FileSpec(f"d/f{i}.txt", src, 1)])
    if i % 50 == 49:
        print(f"      put {i + 1}/{N}  {time.time() - t0:.0f} s", flush=True)


def cold(zip_on: bool, cache: "MetaCache | None" = None) -> "tuple[object, dict[str, int], float]":
    op.ZIP_READS = zip_on
    cache = cache or MetaCache(":memory:", f"k{time.time_ns()}")
    for k in counts:
        counts[k] = 0
    t = time.time()
    got = op.OverlayWriter(st, "reader", now=time.time, cache=cache).read_store()
    return got, dict(counts), time.time() - t


single, sc, ss = cold(False)
print(f"      one by one: {sc}  {ss:.1f} s", flush=True)
cache = MetaCache(":memory:", "shared")
zipped, zc, zs = cold(True, cache)
print(f"      by zip    : {zc}  {zs:.1f} s", flush=True)
again, ac, az = cold(True, cache)
print(f"      cache warm: {ac}  {az:.1f} s", flush=True)
check("same records", {f[0]: f[2] for f in zipped.files} == {f[0]: f[2] for f in single.files}, f"{len(zipped.files)} files")
check("zip made fewer requests", zc["all"] < sc["all"], f"{zc['all']} against {sc['all']}")
check("a warm cache reads no file", ac["file"] == 0 and ac["zip"] == 0, ac)
ci.delete_library(session, token, rid)
print("scratch library deleted", flush=True)
sys.exit(1 if bad else 0)
