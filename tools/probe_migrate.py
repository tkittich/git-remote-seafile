"""``sfblob migrate`` on a real server (round 26): a store made with 0.11's own ``Store.put`` and ``pins.write`` (two pinned files, one loose) is migrated; the view then names them under
``migrated/``, the bytes restore exactly, no object was uploaded or renamed, the pins are untouched, and a second run writes nothing.  ``GRS_AUTO_REAL=<library name>`` uses the desktop
client's login and one fresh ``grs-migrate-*`` folder of that library (deleted at the end); without it a throwaway CI container is used (``tools/realserver_ci.py``)."""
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
from git_remote_seafile.blob import overlay_cli, pins, refs, store  # noqa: E402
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
    rid = ci.create_library(session, token, f"grs-migrate-{int(time.time())}")
    client = SeafileClient(server_url=ci._server(), token=token)
    print("server:", ci.describe_server(session.get(f"{ci._server()}/api2/server-info/", timeout=10).json()))
work = pathlib.Path(tempfile.mkdtemp(prefix="grs-migrate-"))
ROOT = f"/grs-migrate-{int(time.time())}"
bad = 0


def check(label: str, ok: bool, detail: object = "") -> None:
    global bad
    print(f"  {'ok  ' if ok else 'FAIL'} {label}{(' (' + str(detail) + ')') if detail else ''}")
    bad += 0 if ok else 1


st = store.Store(client, rid, ROOT, cache_mod.Cache(work / "cache"))
st.check_root(create=True)
data = {"a.txt": b"alpha " * 100, "b.txt": b"bravo " * 100, "c.txt": b"loose " * 100}
hexes = {}
for n, body in data.items():
    p = work / "src" / n
    p.parent.mkdir(exist_ok=True)
    p.write_bytes(body)
    hexes[n] = st.put(p).ref.hex
pins.write(st, "trip", [refs.parse("sha256:" + hexes["a.txt"]), refs.parse("sha256:" + hexes["b.txt"])])


def blob_names() -> "list[str]":
    out: "list[str]" = []
    for d in client.list_dir_checked(rid, f"{ROOT}/blobs", fresh=True) or []:
        if d.get("type") == "dir":
            out += [f"{d['name']}/{e.get('name')}" for e in (client.list_dir_checked(rid, f"{ROOT}/blobs/{d['name']}", fresh=True) or [])]
    return sorted(out)


home = work / "home"
home.mkdir()
m = overlay_cli.Machine(home=str(home), config_dir=work / "cfg", cwd=lambda: str(home), env={}, label="drill", open_store=lambda _a: st)


def sf(*argv: str) -> "tuple[int, str, str]":
    out, err = io.StringIO(), io.StringIO()
    code = overlay_cli.run(list(argv), m, out, err)
    return code, out.getvalue(), err.getvalue()


address = f"seafile://{rid}{ROOT}"
code, out, err = sf("init", address)
check("init says it is a 0.11 store", code == 0 and "this is a 0.11 store (1 pin)" in out, out.strip()[-120:])
before, pins_before = blob_names(), sorted(pins.read_all(st))
code, out, err = sf("migrate", "--dry-run")
check("a dry run writes nothing", code == 0 and "would migrate 2 folders" in out, out.strip()[-100:])
code, out, err = sf("migrate")
check("migrate", code == 0 and "migrated 2 folders" in out, (out + err).strip()[-160:])
check("no object was uploaded, renamed or freed", blob_names() == before)
check("the pins are untouched", sorted(pins.read_all(st)) == pins_before)
dest = work / "restored"
code, out, err = sf("get", "migrated", "-o", str(dest))
files = sorted(dest.rglob("sha256-*"))
check("get restores every migrated file byte for byte", code == 0 and sorted(hashlib.sha256(f.read_bytes()).hexdigest() for f in files) == sorted(hexes.values()), (code, len(files), err.strip()[-100:]))
code, out, err = sf("migrate")
check("a second run writes nothing", code == 0 and "migrated 0 folders" in out and "2 folders already there" in out, out.strip()[-120:])
client.delete_entry(rid, ROOT)
if not REAL:
    requests.delete(f"{ci._server()}/api2/repos/{rid}/", headers=ci._headers(token), timeout=30)
print("scratch folder deleted;" if REAL else "scratch library deleted;", "ALL OK" if not bad else f"{bad} FAILED")
sys.exit(1 if bad else 0)
