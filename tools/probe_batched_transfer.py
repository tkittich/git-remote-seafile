"""Measurements for batched upload (DESIGN_BATCHED_TRANSFER section 11 E; round 29): commits per multi-part POST and per batch move, the shape of the answers (``ret-json``, ``replace``,
0-byte parts, a missing parent, a taken destination), the cost of N files into one flat staging folder and out to 256 fan-out folders, and what deleting a staging folder leaves in the trash.

Throwaway CI container only (run ``tools/ci_unthrottle.py`` first).  Prints facts, decides nothing.  ``python tools/probe_batched_transfer.py [FILES]`` (default 2000)."""
import hashlib
import json
import os
import sys
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(_HERE))
sys.path.insert(0, _HERE)

import realserver_ci as ci  # noqa: E402
import requests  # noqa: E402

from git_remote_seafile.client import SeafileClient  # noqa: E402

os.environ.setdefault("NO_PROXY", "127.0.0.1")
N = int(sys.argv[1]) if len(sys.argv) > 1 else 2000
session = requests.Session()
session.trust_env = False
token = ci.auth_token(session)
rid = ci.create_library(session, token, f"grs-batch-{int(time.time())}")
client = SeafileClient(server_url=ci._server(), token=token)
client.set_history_limit(rid, -1)
S = ci._server()
H = {"Authorization": f"Token {token}"}
print("server:", ci.describe_server(session.get(f"{S}/api2/server-info/", timeout=10).json()), flush=True)


def say(label: str, value: object) -> None:
    print(f"{time.strftime('%H:%M:%S')}  {label}: {value}", flush=True)


def commits() -> int:
    n, page = 0, 1
    while True:
        data = client._json_or_none(f"/api/v2.1/repos/{rid}/history/?page={page}&per_page=1000") or {}
        n += len(data.get("data") or [])
        if not data.get("more"):
            return n
        page += 1


def mkdir(path: str) -> None:
    client.mkdir_p(rid, path)


def link(folder: str) -> str:
    r = session.get(f"{S}/api2/repos/{rid}/upload-link/", params={"p": folder}, headers=H, timeout=30)
    return r.json().strip('"') if r.status_code == 200 else ""


def post(folder: str, parts: "list[tuple[str, bytes]]", *, ret_json: bool = False, replace: "str | None" = None, parent: "str | None" = None) -> requests.Response:
    url = link(folder)
    if not url:
        raise SystemExit("no upload link for " + folder)
    if ret_json:
        url += ("&" if "?" in url else "?") + "ret-json=1"
    data = {"parent_dir": parent if parent is not None else folder}
    if replace is not None:
        data["replace"] = replace
    return session.post(url, data=data, files=[("file", (n, d)) for n, d in parts], headers=H, timeout=300)


def body(i: int, size: int = 2048) -> bytes:
    return hashlib.sha256(str(i).encode()).hexdigest().encode() * (size // 64)


def listing(folder: str) -> "list[dict]":
    try:
        return list(client.list_dir(rid, folder, fresh=True))
    except Exception:  # noqa: BLE001 - a folder that is not there
        return []


def names(folder: str) -> "list[str]":
    return [e["name"] for e in listing(folder)]


def move(src: str, dirents: "list[str]", dst: str) -> requests.Response:
    return session.post(f"{S}/api/v2.1/repos/sync-batch-move-item/", json={"src_repo_id": rid, "src_parent_dir": src, "src_dirents": dirents, "dst_repo_id": rid, "dst_parent_dir": dst}, headers=H, timeout=300)


# 1. commits per multi-part POST
mkdir("/m1")
for k in (1, 10, 50, 80):
    before = commits()
    t = time.time()
    r = post("/m1", [(f"c{k}-{i}", body(1000 * k + i)) for i in range(k)])
    stored = len([n for n in names("/m1") if n.startswith(f"c{k}-")])
    say(f"POST of {k} files", f"HTTP {r.status_code} {r.text[:60]!r}  {time.time() - t:.2f} s  commits +{commits() - before}  stored {stored}")
# 2. the answer forms
r = post("/m1", [("rj-a", b"a"), ("rj-b", b"bb")], ret_json=True)
say("ret-json=1, two parts", f"HTTP {r.status_code} {r.text[:200]}")
r = post("/m1", [("rj-a", b"a2"), ("rj-c", b"c")], replace="0")
say("replace=0 with one name taken", f"HTTP {r.status_code} {r.text[:120]!r}  now {[(e['name'], e.get('size')) for e in listing('/m1') if e['name'].startswith('rj-')]}")
r = post("/m1", [("zero", b""), ("one", b"x")])
say("a 0-byte part beside a 1-byte one", f"HTTP {r.status_code} {r.text[:80]!r}  sizes {[(e['name'], e.get('size')) for e in listing('/m1') if e['name'] in ('zero', 'one')]}")
try:
    r = post("/m1", [("p", b"p")], parent="/does/not/exist")
    say("parent_dir that does not exist", f"HTTP {r.status_code} {r.text[:100]!r}")
except SystemExit as exc:
    say("parent_dir", exc)
r = post("/m1", [("dup", b"first"), ("dup", b"second")], replace="0")
say("the same name twice in one POST", f"HTTP {r.status_code} {r.text[:80]!r}  now {[(e['name'], e.get('size')) for e in listing('/m1') if e['name'].startswith('dup')]}")
# 3. a batch move
mkdir("/mv-src")
mkdir("/mv-dst")
post("/mv-src", [(f"m{i}", body(5000 + i)) for i in range(30)])
post("/mv-dst", [("m0", b"taken"), ("m1", b"taken")])
before = commits()
t = time.time()
r = move("/mv-src", [f"m{i}" for i in range(30)], "/mv-dst")
say("batch move of 30 names, two taken at the destination", f"HTTP {r.status_code} {r.text[:120]!r}  {time.time() - t:.2f} s  commits +{commits() - before}")
say("destination numbered copies", sorted(n for n in names("/mv-dst") if "(" in n))
say("source left", len(names("/mv-src")))
r = move("/mv-src", ["m5"], "/no-such-folder")
say("move to a destination that does not exist", f"HTTP {r.status_code} {r.text[:120]!r}")
# 4. N files: flat staging in, 256 folders out
mkdir("/stage")
objs = [(hashlib.sha256(body(i)).hexdigest(), body(i)) for i in range(N)]
before = commits()
t = time.time()
bad = 0
for i in range(0, N, 80):
    r = post("/stage", objs[i:i + 80], replace="0")
    bad += r.status_code != 200
say(f"{N} files into flat staging, 80 a POST", f"{time.time() - t:.1f} s  failures {bad}  commits +{commits() - before}  listed {len(names('/stage'))}")
groups: "dict[str, list[str]]" = {}
for h, _ in objs:
    groups.setdefault(h[:2], []).append(h)
for x in groups:
    mkdir(f"/blobs/{x}")
before = commits()
t = time.time()
bad = 0
for x, hs in groups.items():
    r = move("/stage", hs, f"/blobs/{x}")
    bad += r.status_code != 200
say(f"moved out to {len(groups)} fan-out folders", f"{time.time() - t:.1f} s  failures {bad}  commits +{commits() - before}  left in staging {len(names('/stage'))}")
# 5. what deleting a staging folder leaves in the trash
mkdir("/stage2")
for i in range(0, 400, 80):
    post("/stage2", [(f"s{j}", body(9000 + j)) for j in range(i, i + 80)])
t0 = client._json_or_none(f"/api/v2.1/repos/{rid}/trash/") or {}
before_items = len(t0.get("data") or [])
before = commits()
d = session.delete(f"{S}/api2/repos/{rid}/dir/", params={"p": "/stage2"}, headers=H, timeout=120)
t1 = client._json_or_none(f"/api/v2.1/repos/{rid}/trash/") or {}
first = json.dumps((t1.get("data") or [{}])[0])[:160]
say("DELETE of a staging folder of 400 files", f"HTTP {d.status_code}  commits +{commits() - before}  trash first chunk {before_items} -> {len(t1.get('data') or [])} entries  {first}")
ci.delete_library(session, token, rid)
say("scratch library deleted", "")
