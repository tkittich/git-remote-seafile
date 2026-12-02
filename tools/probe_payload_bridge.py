"""``sfblob migrate --from-payload-vault`` on a real server (round 27): the server-side copy of a vault's payload objects into an overlay store, in one library.

Against a **throwaway** CI container (CE or Pro, ``tools/realserver_ci.py``).  The vault is made by hand (objects uploaded to ``/vault/payload/objects/<xx>/<sha>``; the manifest is a stand-in for the
git read: the copy and the listings are what is new).  Checks: every object lands in ``blobs/`` at its size and nothing is left numbered (``<sha> (1)``); the layer names every file; each file
``get``s with its exact bytes; ``status --verify --deep`` exits 0; the vault still holds every object; a second run copies nothing; and the account's quota grew by the copy in full (or not:
printed).  Never point it at a real server."""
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
from git_remote_seafile.blob import cli as blob_cli  # noqa: E402
from git_remote_seafile.blob import overlay_cli, payload_view, store  # noqa: E402
from git_remote_seafile.client import SeafileClient  # noqa: E402

os.environ.setdefault("NO_PROXY", "127.0.0.1")
session = requests.Session()
session.trust_env = False
token = ci.auth_token(session)
rid = ci.create_library(session, token, f"grs-bridge-{int(time.time())}")
client = SeafileClient(server_url=ci._server(), token=token)
print("server:", ci.describe_server(session.get(f"{ci._server()}/api2/server-info/", timeout=10).json()))
work = pathlib.Path(tempfile.mkdtemp(prefix="grs-bridge-"))
VAULT, ROOT = "/vault", "/grs-bridge"
cache = cache_mod.Cache(work / "cache")
bad = 0


def check(label: str, ok: bool, detail: object = "") -> None:
    global bad
    print(f"{time.strftime('%H:%M:%S')}  {'ok  ' if ok else 'FAIL'} {label}{(' (' + str(detail) + ')') if detail else ''}", flush=True)
    bad += 0 if ok else 1


def usage() -> int:
    return int(session.get(f"{ci._server()}/api2/account/info/", headers=ci._headers(token), timeout=30).json().get("usage", -1))


files: "dict[str, bytes]" = {f"set/f{i}.bin": os.urandom(40_000 + i * 997) for i in range(40)}
files["big/one.bin"] = os.urandom(24 * 2 ** 20)
manifest: "dict[str, object]" = {"files": []}
for path, data in files.items():
    sha = hashlib.sha256(data).hexdigest()
    client.mkdir_p(rid, f"{VAULT}/payload/objects/{sha[:2]}")
    client.upload_file(rid, f"{VAULT}/payload/objects/{sha[:2]}", sha, data, replace=False)
    manifest["files"].append({"path": path, "size": len(data), "sha256": sha})  # type: ignore[attr-defined]
time.sleep(5)
before = usage()
blob_cli._manifest_of_vault = lambda url, rev: (manifest, 0)                     # type: ignore[assignment]


def open_store(_a: str) -> store.Store:
    return store.Store(client, rid, ROOT, cache)


m = overlay_cli.Machine(home=str(work / "home"), config_dir=work / "cfg", cwd=lambda: str(work / "home"), env={}, label="B", open_store=open_store,
                        open_vault=lambda url: payload_view.PayloadView(client, rid, VAULT, cache))
(work / "home").mkdir()


def sf(*argv: str) -> "tuple[int, str, str]":
    out, err = io.StringIO(), io.StringIO()
    code = overlay_cli.run(list(argv), m, out, err)
    return code, out.getvalue(), err.getvalue()


check("init", sf("init", f"seafile://{rid}{ROOT}")[0] == 0)
t0 = time.time()
code, out, err = sf("migrate", "--from-payload-vault", f"seafile://{rid}{VAULT}", "--name", "vault", "--yes")
check("migrate exits 0", code == 0, (out + err).strip()[-160:])
print(f"      {time.time() - t0:.1f} s for {len(files)} objects, {sum(map(len, files.values())) / 2 ** 20:.1f} MiB")
time.sleep(5)
grew = usage() - before
print(f"      quota grew by {grew / 2 ** 20:.1f} MiB for a copy of {sum(map(len, files.values())) / 2 ** 20:.1f} MiB")
landed = {}
for xx in {hashlib.sha256(d).hexdigest()[:2] for d in files.values()}:
    for e in client.list_dir_checked(rid, f"{ROOT}/blobs/{xx}", fresh=True) or []:
        landed[str(e.get("name"))] = int(e.get("size") or 0)
want = {hashlib.sha256(d).hexdigest(): len(d) for d in files.values()}
check("every object landed at its size, none numbered", landed == want, f"{len(landed)} of {len(want)}; extra {sorted(set(landed) - set(want))[:2]}")
dest = work / "restore"
code, out, err = sf("get", "payload/vault", "-o", str(dest) + "/")
check("get restores the tree", code == 0, (out + err).strip()[-120:])
wrong = [p for p, d in files.items() if not any(f.read_bytes() == d for f in [dest / "vault" / p, dest / p] if f.exists())]
check("every file has its exact bytes", not wrong, wrong[:3])
code, out, err = sf("status", "--verify", "--deep")
check("status --verify --deep exits 0", code == 0, (out + err).strip()[-120:])
kept = all(client.list_dir_checked(rid, f"{VAULT}/payload/objects/{h[:2]}", fresh=True) for h in want)
v = {str(e.get("name")) for h in want for e in (client.list_dir_checked(rid, f"{VAULT}/payload/objects/{h[:2]}", fresh=True) or [])}
check("the vault still holds every object", kept and set(want) <= v)
code, out, err = sf("migrate", "--from-payload-vault", f"seafile://{rid}{VAULT}", "--name", "vault", "--yes")
check("a second run copies nothing", code == 0 and "copied 0 objects" in out and "already there" in out, out.strip()[-120:])
ci.delete_library(session, token, rid)
print("scratch library deleted;", "ALL OK" if not bad else f"{bad} FAILED")
sys.exit(1 if bad else 0)
