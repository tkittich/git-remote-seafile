"""``put`` of N small files against a real server (round 29, slice 3): one by one and by batch through staging, requests and seconds, then ``get`` back and compare.  Throwaway CI container only
(run ``tools/ci_unthrottle.py`` first).  The store reads uploads back as over plain http.  ``python tools/probe_batch_put.py [N]`` (default 600)."""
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
from git_remote_seafile.client import SeafileClient  # noqa: E402

os.environ.setdefault("NO_PROXY", "127.0.0.1")
N = int(sys.argv[1]) if len(sys.argv) > 1 else 600
session = requests.Session()
session.trust_env = False
token = ci.auth_token(session)
rid = ci.create_library(session, token, f"grs-batchput-{int(time.time())}")
client = SeafileClient(server_url=ci._server(), token=token)
client.set_history_limit(rid, -1)
print("server:", ci.describe_server(session.get(f"{ci._server()}/api2/server-info/", timeout=10).json()), flush=True)
work = pathlib.Path(tempfile.mkdtemp(prefix="grs-batchput-"))
ROOT = "/grs-batchput"
counts = {"all": 0, "file": 0, "zip": 0, "post": 0}
_send = requests.Session.send


def counting(self, request, **kw):  # type: ignore[no-untyped-def]
    counts["all"] += 1
    for key, mark in (("file", "/file/?p="), ("zip", "/zip-task/"), ("post", "/upload-api/")):
        if mark in request.url:
            counts[key] += 1
    return _send(self, request, **kw)


requests.Session.send = counting  # type: ignore[method-assign]
home = work / "home"
home.mkdir()


def machine(tag: str) -> "overlay_cli.Machine":
    def open_store(_a: str) -> store.Store:
        return store.Store(client, rid, ROOT, cache_mod.Cache(work / f"cache-{tag}"), verify_by_download=True)
    return overlay_cli.Machine(home=str(home), config_dir=work / f"cfg-{tag}", cache_dir=work / f"meta-{tag}", cwd=lambda: str(home), env={}, label=tag, open_store=open_store)


def sf(m: "overlay_cli.Machine", *argv: str) -> int:
    out, err = io.StringIO(), io.StringIO()
    code = overlay_cli.run(list(argv), m, out, err)
    if code:
        print(out.getvalue(), err.getvalue())
    return code


from git_remote_seafile.blob import batch_put  # noqa: E402

bad = 0
for label, on in (("one by one", False), ("by batch", True)):
    batch_put.ENABLED = on
    ROOT = f"/grs-batchput-{int(on)}"
    address = f"seafile://{rid}{ROOT}"
    tag = label.replace(" ", "")
    store.Store(client, rid, ROOT, cache_mod.Cache(work / f"cache-{tag}")).check_root(create=True)
    m = machine(tag)
    sf(m, "init", address)
    src = home / tag
    src.mkdir()
    for i in range(N):
        (src / f"f{i}.txt").write_bytes(f"{label} file {i} ".encode() * 8)
    for k in counts:
        counts[k] = 0
    t = time.time()
    code = sf(m, "put", tag)
    print(f"      put {label}: {counts}  {time.time() - t:.1f} s  exit {code}", flush=True)
    left = client.dir_exists(rid, f"{ROOT}/staging") and list(client.list_dir(rid, f"{ROOT}/staging", fresh=True))
    out = work / f"out-{tag}"
    code = sf(machine(tag + "2") if sf(machine(tag + "2"), "init", address) == 0 else m, "get", tag, "-o", str(out) + "/")
    ok = code == 0 and all((out / tag / f"f{i}.txt").read_bytes() == f"{label} file {i} ".encode() * 8 for i in range(N))
    print("ok  " if ok and not left else "FAIL", label, "files exact, nothing left in staging", flush=True)
    bad += 0 if ok and not left else 1
ci.delete_library(session, token, rid)
print("scratch library deleted", flush=True)
sys.exit(1 if bad else 0)
