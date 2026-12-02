"""Where the time of a batched ``put`` goes (BACKLOG 11d): N small files put into a new store, every request counted and timed by kind, then a second put of N more.

Throwaway CI container only (run ``tools/ci_unthrottle.py`` first).  ``python tools/probe_put_time.py [N]`` (default 600)."""
import io
import os
import pathlib
import re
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
rid = ci.create_library(session, token, f"grs-puttime-{int(time.time())}")
client = SeafileClient(server_url=ci._server(), token=token)
client.set_history_limit(rid, -1)
print("server:", ci.describe_server(session.get(f"{ci._server()}/api2/server-info/", timeout=10).json()), flush=True)
work = pathlib.Path(tempfile.mkdtemp(prefix="grs-puttime-"))
ROOT = "/grs-puttime"
stats: "dict[str, list[float]]" = {}
_send = requests.Session.send


def kind(method: str, url: str) -> str:
    path = re.sub(r"https?://[^/]+", "", url).split("&_=")[0]
    if "sync-batch-move" in path:
        return "move"
    if "upload-link" in path:
        return "upload link"
    if "/upload-api/" in path or "/upload/" in path:
        return "POST bytes"
    if "/dir/?p=" in path:
        what = "mkdir" if method == "POST" else ("delete dir" if method == "DELETE" else "list")
        folder = re.sub(r"%2F", "/", path.split("?p=")[1].split("&")[0])
        return f"{what} " + ("blobs/xx" if re.search(r"/blobs/[0-9a-f]{2}$", folder) else "blobs" if folder.endswith("/blobs") else "other")
    return f"{method} other"


def timed(self, request, **kw):  # type: ignore[no-untyped-def]
    t = time.perf_counter()
    try:
        return _send(self, request, **kw)
    finally:
        stats.setdefault(kind(request.method, request.url), []).append(time.perf_counter() - t)


home = work / "home"
home.mkdir()


def open_store(_a: str) -> store.Store:
    return store.Store(client, rid, ROOT, cache_mod.Cache(work / "cache"), verify_by_download=True)


m = overlay_cli.Machine(home=str(home), config_dir=work / "cfg", cache_dir=work / "meta", cwd=lambda: str(home), env={}, label="t", open_store=open_store)


def sf(*argv: str) -> int:
    out, err = io.StringIO(), io.StringIO()
    code = overlay_cli.run(list(argv), m, out, err)
    if code:
        print(out.getvalue(), err.getvalue())
    return code


address = f"seafile://{rid}{ROOT}"
open_store(address).check_root(create=True)
sf("init", address)
for round_, tag in enumerate(("first", "second")):
    src = home / tag
    src.mkdir()
    for i in range(N):
        (src / f"f{i}.txt").write_bytes(f"{tag} file {i} ".encode() * 8)
    stats.clear()
    requests.Session.send = timed  # type: ignore[method-assign]
    t = time.time()
    code = sf("put", tag)
    took = time.time() - t
    requests.Session.send = _send  # type: ignore[method-assign]
    total = sum(len(v) for v in stats.values())
    print(f"put {tag} ({N} files): {took:.1f} s, {total} requests, {sum(map(sum, stats.values())):.1f} s inside requests, exit {code}", flush=True)
    for k, v in sorted(stats.items(), key=lambda kv: -sum(kv[1])):
        print(f"      {k:22s} {len(v):5d} requests  {sum(v):6.1f} s  {1000 * sum(v) / len(v):5.0f} ms each", flush=True)
ci.delete_library(session, token, rid)
print("scratch library deleted", flush=True)
