"""``get`` of N small files by zip against a real server (round 29, slice 2b): N files put as one tree, then ``get`` with a cold object cache one by one and by zip: requests and seconds.

Throwaway CI container only (run ``tools/ci_unthrottle.py`` first).  ``python tools/probe_zip_get.py [N]`` (default 600)."""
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
from git_remote_seafile.blob import overlay_cli, store  # noqa: E402
from git_remote_seafile.blob import store as store_mod  # noqa: E402
from git_remote_seafile.client import SeafileClient  # noqa: E402

os.environ.setdefault("NO_PROXY", "127.0.0.1")
N = int(sys.argv[1]) if len(sys.argv) > 1 else 600
session = requests.Session()
session.trust_env = False
token = ci.auth_token(session)
rid = ci.create_library(session, token, f"grs-zipget-{int(time.time())}")
client = SeafileClient(server_url=ci._server(), token=token)
client.set_history_limit(rid, -1)
print("server:", ci.describe_server(session.get(f"{ci._server()}/api2/server-info/", timeout=10).json()), flush=True)
work = pathlib.Path(tempfile.mkdtemp(prefix="grs-zipget-"))
ROOT = "/grs-zipget"
counts = {"all": 0, "file": 0, "zip": 0}
_send = requests.Session.send


def counting(self, request, **kw):  # type: ignore[no-untyped-def]
    counts["all"] += 1
    for key, mark in (("file", "/file/?p="), ("zip", "/zip-task/")):
        if mark in request.url:
            counts[key] += 1
    return _send(self, request, **kw)


requests.Session.send = counting  # type: ignore[method-assign]
home = work / "home"
home.mkdir()


def machine(tag: str) -> "overlay_cli.Machine":
    def open_store(_a: str) -> store.Store:
        return store.Store(client, rid, ROOT, cache_mod.Cache(work / f"cache-{tag}"))
    return overlay_cli.Machine(home=str(home), config_dir=work / f"cfg-{tag}", cache_dir=work / f"meta-{tag}", cwd=lambda: str(home), env={}, label=tag, open_store=open_store)


def sf(m: "overlay_cli.Machine", *argv: str) -> int:
    out, err = io.StringIO(), io.StringIO()
    code = overlay_cli.run(list(argv), m, out, err)
    if code:
        print(out.getvalue(), err.getvalue())
    return code


address = f"seafile://{rid}{ROOT}"
a = machine("a")
store.Store(client, rid, ROOT, cache_mod.Cache(work / "cache-a")).check_root(create=True)
sf(a, "init", address)
(home / "tree").mkdir()
for i in range(N):
    (home / "tree" / f"f{i}.txt").write_bytes(f"file {i} of the tree ".encode() * 8)
t0 = time.time()
print("put", sf(a, "put", "tree"), f"{time.time() - t0:.0f} s", flush=True)
bad = 0
for label, minimum in (("one by one", 10**9), ("by zip", 2)):
    store_mod.PREFETCH_MIN = minimum
    m = machine(label.replace(" ", ""))
    sf(m, "init", address)
    for k in counts:
        counts[k] = 0
    t = time.time()
    code = sf(m, "get", "tree", "-o", str(work / f"out-{minimum}") + "/")
    print(f"      {label}: {counts}  {time.time() - t:.1f} s  exit {code}", flush=True)
    got = sorted(p.name for p in (work / f"out-{minimum}" / "tree").iterdir()) if code == 0 else []
    ok = len(got) == N and all((work / f"out-{minimum}" / "tree" / f"f{i}.txt").read_bytes() == f"file {i} of the tree ".encode() * 8 for i in range(N))
    print("ok  " if ok else "FAIL", label, "files exact", flush=True)
    bad += 0 if ok else 1
ci.delete_library(session, token, rid)
print("scratch library deleted", flush=True)
sys.exit(1 if bad else 0)
