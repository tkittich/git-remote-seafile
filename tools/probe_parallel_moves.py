"""May the mkdirs and the batch moves of a batched put run a few at a time (BACKLOG 11d)?  For each number of workers, several trials: make 256 folders under one parent concurrently, then move 600 files
out of **one** staging folder into them, one request a folder, concurrently.  Every trial is checked for what concurrency could break: numbered folders ``xx (1)``, numbered files, files lost,
files left behind, answers other than 200, and 200s that moved nothing (F9).  A second part moves into the **same** folders from two staging folders at once (two writers).

Throwaway CI container only (run ``tools/ci_unthrottle.py`` first).  ``python tools/probe_parallel_moves.py [TRIALS]`` (default 3)."""
import hashlib
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(_HERE))
sys.path.insert(0, _HERE)

import realserver_ci as ci  # noqa: E402
import requests  # noqa: E402

from git_remote_seafile.client import SeafileClient  # noqa: E402

os.environ.setdefault("NO_PROXY", "127.0.0.1")
TRIALS = int(sys.argv[1]) if len(sys.argv) > 1 else 3
session = requests.Session()
session.trust_env = False
token = ci.auth_token(session)
rid = ci.create_library(session, token, f"grs-par-{int(time.time())}")
client = SeafileClient(server_url=ci._server(), token=token)
client.set_history_limit(rid, -1)
S = ci._server()
H = {"Authorization": f"Token {token}"}
print("server:", ci.describe_server(session.get(f"{S}/api2/server-info/", timeout=10).json()), flush=True)
local = threading.local()


def http() -> requests.Session:
    if not hasattr(local, "s"):
        local.s = requests.Session()
        local.s.trust_env = False
    return local.s


def mkdir(path: str) -> int:
    return http().post(f"{S}/api2/repos/{rid}/dir/", params={"p": path}, data={"operation": "mkdir"}, headers=H, timeout=120).status_code


def move(src: str, names: "list[str]", dst: str) -> int:
    return http().post(f"{S}/api/v2.1/repos/sync-batch-move-item/", json={"src_repo_id": rid, "src_parent_dir": src, "src_dirents": names, "dst_repo_id": rid, "dst_parent_dir": dst},
                       headers=H, timeout=120).status_code


def upload(folder: str, parts: "list[tuple[str, bytes]]") -> None:
    for i in range(0, len(parts), 80):
        assert client.upload_parts(rid, folder, parts[i:i + 80])


def names(folder: str) -> "list[str]":
    return [str(e["name"]) for e in client.list_dir(rid, folder, fresh=True)]


def objects(tag: str, n: int) -> "list[tuple[str, bytes]]":
    out = []
    for i in range(n):
        body = f"{tag} {i} ".encode() * 20
        out.append((hashlib.sha256(body).hexdigest(), body))
    return out


def grouped(items: "list[tuple[str, bytes]]") -> "dict[str, list[str]]":
    g: "dict[str, list[str]]" = {}
    for h, _ in items:
        g.setdefault(h[:2], []).append(h)
    return g


client.mkdir_p(rid, "/p")
bad_total = 0
for workers in (1, 2, 4, 8):
    mk_t, mv_t, problems = [], [], []
    for trial in range(TRIALS):
        base = f"/p/w{workers}t{trial}"
        client.mkdir_p(rid, f"{base}/blobs")
        client.mkdir_p(rid, f"{base}/staging")
        items = objects(f"w{workers}t{trial}", 600)
        upload(f"{base}/staging", items)
        g = grouped(items)
        with ThreadPoolExecutor(workers) as pool:
            t = time.time()
            codes = list(pool.map(lambda x: mkdir(f"{base}/blobs/{x}"), sorted(g)))
            mk_t.append(time.time() - t)
            t = time.time()
            codes += list(pool.map(lambda x: move(f"{base}/staging", g[x], f"{base}/blobs/{x}"), sorted(g)))
            mv_t.append(time.time() - t)
        folders = names(f"{base}/blobs")
        numbered_dirs = [f for f in folders if "(" in f]
        missing = numbered_files = 0
        for x, hs in g.items():
            got = names(f"{base}/blobs/{x}") if x in folders else []
            missing += len(set(hs) - set(got))
            numbered_files += sum("(" in n for n in got)
        left = len(names(f"{base}/staging"))
        found = {"bad answers": sum(c not in (200, 201) for c in codes), "numbered folders": len(numbered_dirs), "folders missing": len(set(g) - set(folders)),
                 "files missing": missing, "numbered files": numbered_files, "left in staging": left}
        if any(found.values()):
            problems.append(found)
    bad_total += len(problems) if workers <= 4 else 0
    print(f"workers {workers}: {len(g)} mkdirs {sum(mk_t) / len(mk_t):5.1f} s, {len(g)} moves {sum(mv_t) / len(mv_t):5.1f} s (mean of {TRIALS}); trials with a problem: {len(problems)} {problems[:3]}",
          flush=True)
# two writers: two staging folders into the same destination folders, which already exist
for workers in (1, 4):
    problems = []
    for trial in range(TRIALS):
        base = f"/p/two{workers}t{trial}"
        client.mkdir_p(rid, f"{base}/blobs")
        sets = [objects(f"two{workers}t{trial}-{w}", 300) for w in (0, 1)]
        for w, items in enumerate(sets):
            client.mkdir_p(rid, f"{base}/staging{w}")
            upload(f"{base}/staging{w}", items)
        g0, g1 = grouped(sets[0]), grouped(sets[1])
        for x in sorted(set(g0) | set(g1)):
            mkdir(f"{base}/blobs/{x}")

        def writer(w: int, g: "dict[str, list[str]]", base: str = base) -> "list[int]":
            with ThreadPoolExecutor(workers) as pool:
                return list(pool.map(lambda x: move(f"{base}/staging{w}", g[x], f"{base}/blobs/{x}"), sorted(g)))

        with ThreadPoolExecutor(2) as pair:
            codes = [c for f in (pair.submit(writer, 0, g0), pair.submit(writer, 1, g1)) for c in f.result()]
        missing = numbered = 0
        for x in sorted(set(g0) | set(g1)):
            got = names(f"{base}/blobs/{x}")
            missing += len(set(g0.get(x, []) + g1.get(x, [])) - set(got))
            numbered += sum("(" in n for n in got)
        found = {"bad answers": sum(c != 200 for c in codes), "files missing": missing, "numbered files": numbered, "left": len(names(f"{base}/staging0")) + len(names(f"{base}/staging1"))}
        if any(found.values()):
            problems.append(found)
    print(f"two writers, {workers} workers each: trials with a problem: {len(problems)} {problems[:3]}", flush=True)
ci.delete_library(session, token, rid)
print("scratch library deleted", flush=True)
