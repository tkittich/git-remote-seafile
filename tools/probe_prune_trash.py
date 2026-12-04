"""Measurements M1 to M7 of review r46 against a **throwaway** container (CE or Pro): can the library trash be the quarantine of an automatic ``gc`` prune, and is its history a source of ref values?

    python tools/probe_prune_trash.py            # M1, M2, M4, M6, M7 (a minute or two)
    python tools/probe_prune_trash.py link       # M5: an upload link used after its lifetime, and a body held across it (over an hour)

It prints what the server did; it asserts nothing it has not seen.  Never point it at a real server."""
import os
import pathlib
import sys
import threading
import time

_HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parent))
sys.path.insert(0, str(_HERE))

import realserver_ci as ci  # noqa: E402
import requests  # noqa: E402

from git_remote_seafile.client import SeafileClient  # noqa: E402

os.environ.setdefault("NO_PROXY", "127.0.0.1,127.0.0.2")
srv = ci._server()
assert srv.startswith("http://127.0.0."), srv
session = requests.Session()
session.trust_env = False
token = ci.auth_token(session)
rid = ci.create_library(session, token, f"grs-prune-{int(time.time())}")
owner = SeafileClient(server_url=srv, token=token)
print("server:", ci.describe_server(session.get(f"{srv}/api2/server-info/", timeout=10).json()))


def api(method: str, path: str, tok: str = "", **kw):
    r = session.request(method, srv + path, headers=ci._headers(tok or token), timeout=60, **kw)
    try:
        return r.status_code, r.json()
    except ValueError:
        return r.status_code, r.text[:200]


def listing(folder: str) -> dict:
    code, data = api("GET", f"/api2/repos/{rid}/dir/", params={"p": folder})
    return {e["name"]: (e.get("id"), e.get("size")) for e in data} if code == 200 else {"<code>": code}


def trash(folder: str, tok: str = "", pages: int = 1) -> tuple:
    code, data = api("GET", f"/api/v2.1/repos/{rid}/trash/", tok, params={"path": folder, "per_page": 100, "page": 1})
    return code, (data.get("data", []) if isinstance(data, dict) else data)


def revert(folder: str, name: str, commit: str, tok: str = "") -> tuple:
    return api("PUT", f"/api2/repos/{rid}/file/revert/", tok, data={"p": f"{folder}/{name}", "commit_id": commit})


def commits(n: int = 25) -> list:
    code, data = api("GET", f"/api/v2.1/repos/{rid}/history/", params={"page": 1, "per_page": n})
    return data.get("data", []) if code == 200 else [("history", code, str(data)[:100])]


def put(folder: str, name: str, data: bytes, client=None) -> None:
    c = client or owner
    c.mkdir_p(rid, folder)
    c.upload_file(rid, folder, name, data, replace=True)


def main() -> None:
    pack = "/repo/objects/pack"
    print("-- M1/M6: deleted by api2 and by batch delete, then the trash at once")
    put(pack, "pack-a.pack", b"A" * 5000)
    put(pack, "pack-a.idx", b"a" * 100)
    put(pack, "pack-b.pack", b"B" * 7000)
    before = listing(pack)
    owner.delete_entry(rid, f"{pack}/pack-a.pack")
    started = time.monotonic()
    code, items = trash(pack)
    print(f"  api2 delete: trash {code} in {time.monotonic() - started:.2f}s:", [(i.get("obj_name"), i.get("size"), bool(i.get("commit_id"))) for i in items])
    code, got = api("DELETE", "/api/v2.1/repos/batch-delete-item/", json={"repo_id": rid, "parent_dir": pack, "dirents": ["pack-a.idx", "pack-b.pack"]})
    code, items = trash(pack)
    print("  batch delete:", [(i.get("obj_name"), i.get("size")) for i in items])
    for name in ("pack-a.pack", "pack-a.idx", "pack-b.pack"):
        item = next((i for i in items if i.get("obj_name") == name), None)
        if item is None:
            print("  NOT IN TRASH:", name)
            continue
        code, said = revert(pack, name, item["commit_id"])
        now = listing(pack).get(name)
        print(f"  revert {name}: {code}; same id and size: {now == before[name]}")

    print("-- M2: revert onto a taken name; revert when the folder is gone")
    owner.delete_entry(rid, f"{pack}/pack-a.pack")
    item = next(i for i in trash(pack)[1] if i["obj_name"] == "pack-a.pack")
    put(pack, "pack-a.pack", b"other bytes")
    code, said = revert(pack, "pack-a.pack", item["commit_id"])
    print(f"  taken name: {code} {str(said)[:80]}; now: {sorted((k, v[1]) for k, v in listing(pack).items())}")
    put("/gone/deep", "x.pack", b"X" * 300)
    owner.delete_entry(rid, "/gone/deep/x.pack")
    item = trash("/gone/deep")[1][0]
    api("DELETE", f"/api2/repos/{rid}/dir/", params={"p": "/gone"})
    code, said = revert("/gone/deep", "x.pack", item["commit_id"])
    print(f"  folder gone: {code} {str(said)[:80]}; now: {listing('/gone/deep')}")
    print("  the file's trash entry asked from the library root:", [i.get("obj_name") for i in trash("/")[1]][:8])

    print("-- M1b: a non-owner with a read-write share")
    second_id, second = ci.create_second_user(session, token)
    code, said = api("PUT", f"/api2/repos/{rid}/dir/shared_items/", params={"p": "/"}, data={"share_type": "user", "username": second_id, "permission": "rw"})
    print("  share:", code)
    owner.delete_entry(rid, f"{pack}/pack-a.idx")
    code, items = trash(pack, second)
    print("  non-owner trash:", code, [i.get("obj_name") for i in items][:5] if isinstance(items, list) else str(items)[:100])
    item = next((i for i in trash(pack)[1] if i["obj_name"] == "pack-a.idx"), None)
    code, said = revert(pack, "pack-a.idx", item["commit_id"], second)
    print("  non-owner revert:", code, str(said)[:80], "| listed:", "pack-a.idx" in listing(pack))
    print("  non-owner history-limit:", api("GET", f"/api2/repos/{rid}/history-limit/", second))
    print("  non-owner history:", api("GET", f"/api/v2.1/repos/{rid}/history/", second, params={"per_page": 2})[0])
    print("  owner history-limit:", api("GET", f"/api2/repos/{rid}/history-limit/"))

    print("-- M4: is every write by two writers a commit, and can an old ref value be read?")
    ref = "/repo/refs/heads"
    put(ref, "main", b"0" * 40 + b"\n")
    base = len(commits(100))

    def writer(tag: str) -> None:
        client = SeafileClient(server_url=srv, token=token)
        for n in range(5):
            client.upload_file(rid, ref, f"w-{tag}", f"{tag}{n}".encode() * 8, replace=True)

    threads = [threading.Thread(target=writer, args=(t,)) for t in "pq"]
    [t.start() for t in threads]
    [t.join() for t in threads]
    seen = commits(100)
    print(f"  10 concurrent writes: {len(seen) - base} new commits; a commit has keys {sorted(seen[0])[:12]}")
    print("  newest description:", str(seen[0].get("description"))[:90])
    put(ref, "main", b"1" * 40 + b"\n")
    put(ref, "main", b"2" * 40 + b"\n")
    code, data = api("GET", f"/api2/repos/{rid}/file/history/", params={"p": f"{ref}/main"})
    revs = data.get("commits", []) if isinstance(data, dict) else []
    print(f"  file history of an overwritten ref: {code}, {len(revs)} revisions; keys {sorted(revs[0])[:14] if revs else data}")

    def content(path: str, commit: str):
        code, link = api("GET", f"/api2/repos/{rid}/file/revision/", params={"p": path, "commit_id": commit})
        if code != 200:
            return code, str(link)[:80]
        return code, session.get(link, timeout=30).content[:12]

    for rev in revs[:3]:
        print("    revision", rev.get("id", "")[:8], content(f"{ref}/main", rev.get("id", "")))
    owner.delete_entry(rid, f"{ref}/main")
    items = trash(ref)[1]
    item = next((i for i in items if i["obj_name"] == "main"), None)
    print("  deleted ref in trash:", item is not None)
    if item:
        print("    content at the trash commit:", content(f"{ref}/main", item["commit_id"]))
        print("    file history of the deleted path:", api("GET", f"/api2/repos/{rid}/file/history/", params={"p": f"{ref}/main"})[0])

    print("-- M7: the trash after 150 more deletes")
    for n in range(150):
        put("/many", f"f{n}", b"x")
    for n in range(150):
        owner.delete_entry(rid, f"/many/f{n}")
    started = time.monotonic()
    code, data = api("GET", f"/api/v2.1/repos/{rid}/trash/", params={"path": "/many", "per_page": 100, "page": 1})
    print(f"  page 1: {code}, {len(data.get('data', []))} items, more={data.get('more')}, keys {sorted(data)} in {time.monotonic() - started:.2f}s")


def link_expiry() -> None:
    wait = int(os.environ.get("GRS_PROBE_LINK_WAIT", "3720"))
    folder = "/late"
    owner.mkdir_p(rid, folder)

    def link() -> str:
        return api("GET", f"/api2/repos/{rid}/upload-link/", params={"p": folder})[1]

    unused, held = link(), link()
    boundary = "grsprobe"
    head = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"parent_dir\"\r\n\r\n{folder}\r\n"
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"held\"\r\nContent-Type: application/octet-stream\r\n\r\n").encode()
    tail = f"\r\n--{boundary}--\r\n".encode()
    chunks = wait // 20

    def trickle():
        yield head
        for _ in range(chunks):
            time.sleep(20)
            yield b"x"
        yield tail

    class Body:
        def __iter__(self):
            return trickle()

        def __len__(self) -> int:
            return len(head) + chunks + len(tail)

    started = time.monotonic()
    try:
        r = session.post(held, data=Body(), headers={"Content-Type": f"multipart/form-data; boundary={boundary}"}, timeout=wait + 600)
        print(f"M5 held body ({time.monotonic() - started:.0f}s): {r.status_code} {r.text[:120]}")
    except requests.RequestException as exc:
        print(f"M5 held body ({time.monotonic() - started:.0f}s): the connection failed: {type(exc).__name__}")
    print("  listed:", listing(folder))
    r = session.post(unused, files={"file": ("after", b"y" * 10)}, data={"parent_dir": folder}, timeout=60)
    print(f"M5 a link first used {time.monotonic() - started:.0f}s after it was minted: {r.status_code} {r.text[:120]}")
    print("  listed:", listing(folder))


try:
    (link_expiry if sys.argv[1:] == ["link"] else main)()
finally:
    ci.delete_library(session, token, rid)
    print("scratch library deleted")
