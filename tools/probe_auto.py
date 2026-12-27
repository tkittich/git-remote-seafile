"""The first real freeing run (round 25): the commands of two machines against a **throwaway** CI container (CE or Pro, see ``tools/realserver_ci.py``).

Time is compressed as in ``probe_b1.py`` (drift 1 s, a 5 s wait, the daily housekeeper at most every 2 s, so a "day" is about 3 s).  Each round two machines put, one puts a file nobody puts
again and the next round deletes it, one undoes a delete.  After every round the whole view is restored and hashed and ``status --verify`` must exit 0.  At the end: bytes were freed (the
one-off files), no tombstone is left under ``blobs/``, and a freed object comes back from the server's trash.  Never point it at a real server --
except the scratch library the user named for tests: ``GRS_AUTO_REAL=<library name>`` uses the desktop client's login, works in one fresh ``grs-auto-*`` folder of that library and deletes
that folder afterwards (the library itself is left alone).  ``GRS_AUTO_HISTORY=<days>`` sets the library's history length for the run and puts the old value back at the end (``-1`` is full history:
without it the history guard refuses to free anything, as it should in a library that keeps no history)."""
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
from git_remote_seafile.client import SeafileClient  # noqa: E402

os.environ.setdefault("NO_PROXY", "127.0.0.1")
ROUNDS = int(sys.argv[1]) if len(sys.argv) > 1 else 8
session = requests.Session()
session.trust_env = False
REAL = os.environ.get("GRS_AUTO_REAL")
if REAL:
    client = SeafileClient()
    rid = next(x["id"] for x in client._json_or_none("/api2/repos/") or [] if x.get("name") == REAL)
    print("server:", client.server_url, (client._json_or_none("/api2/server-info/") or {}).get("version"), "| library", REAL)
    token = ""
else:
    token = ci.auth_token(session)
    rid = ci.create_library(session, token, f"grs-auto-{int(time.time())}")
    client = SeafileClient(server_url=ci._server(), token=token)
    print("server:", ci.describe_server(session.get(f"{ci._server()}/api2/server-info/", timeout=10).json()))
    AS = os.environ.get("GRS_AUTO_AS")                                          # round 27 drill: the whole flow as the SECOND account: ``shared`` (a read-write share of the owner's library) or ``group`` (Pro: a department library)
    if AS in ("shared", "group"):
        second_id, second_token = ci.create_second_user(session, token)
        if AS == "shared":
            ci.share_library(session, token, rid, second_id, "rw")
        else:
            rid = ci.create_group_library(session, token, second_id, f"grs-auto-group-{int(time.time())}")
        client = SeafileClient(server_url=ci._server(), token=second_token)
        print(f"acting as the second account ({AS} library {rid[:8]}); its history limit reads", client.get_history_limit(rid))
OLD_HISTORY = client.get_history_limit(rid) if REAL else None
if REAL and os.environ.get("GRS_AUTO_HISTORY"):
    client.set_history_limit(rid, int(os.environ["GRS_AUTO_HISTORY"]))
    print("history", OLD_HISTORY, "->", os.environ["GRS_AUTO_HISTORY"])
work = pathlib.Path(tempfile.mkdtemp(prefix="grs-auto-"))
ROOT = f"/grs-auto-{int(time.time())}" if REAL else "/grs-auto"
_fates = ov.Store.fates
ov.Store.fates = lambda self, drift=0: _fates(self, drift=0)                   # type: ignore[method-assign,assignment]
ov.DRIFT = settings_mod.DRIFT = 1
gc.BUDGET = 3
hk.DAY = 2


def open_store(_address: str) -> store.Store:
    return store.Store(client, rid, ROOT, cache_mod.Cache(work / "cache"))


def machine(label: str) -> overlay_cli.Machine:
    home = work / f"home-{label}"
    home.mkdir(exist_ok=True)
    return overlay_cli.Machine(home=str(home), config_dir=work / f"cfg-{label}", cwd=lambda h=str(home): h, env={}, label=label, open_store=open_store)


def sf(m: overlay_cli.Machine, *argv: str) -> "tuple[int, str, str]":
    out, err = io.StringIO(), io.StringIO()
    code = overlay_cli.run(list(argv), m, out, err)
    return code, out.getvalue(), err.getvalue()


bad = 0


def check(label: str, ok: bool, detail: object = "") -> None:
    global bad
    print(f"  {'ok  ' if ok else 'FAIL'} {label}{(' (' + str(detail) + ')') if detail else ''}")
    bad += 0 if ok else 1


def blob_names() -> "list[str]":
    out: "list[str]" = []
    for d in client.list_dir_checked(rid, f"{ROOT}/blobs", fresh=True) or []:
        if d.get("type") == "dir":
            out += [f"{d['name']}/{e.get('name')}" for e in (client.list_dir_checked(rid, f"{ROOT}/blobs/{d['name']}", fresh=True) or [])]
    return out


A, B = machine("A"), machine("B")
address = f"seafile://{rid}{ROOT}"
st = open_store(address)
st.check_root(create=True)
st.lock()                                   # as ``init`` leaves a store it makes: without it nothing is freed (round 34)
for m in (A, B):
    code, out, err = sf(m, "init", address)
    check(f"init on {m.label}", code == 0, (out + err).strip()[:80])
_w = overlay_cli.OverlayWriter(st, "drill", now=time.time)                      # the commands take whole days: the settings are written as records, with the compressed values
_w.write_record("setting", {"v": 1, "kind": "setting", "seq": 1, "nonce": "6" * 16, "name": "wait", "value": 5, "machine": "drill"})
ever: "set[str]" = set()


def verify_view(round_no: int) -> None:
    stt = overlay_cli.OverlayWriter(open_store(address), "check", now=time.time).read_store()
    names = blob_names()
    ever.update(n.split("/", 1)[1].split(".gc-")[0] for n in names)
    dest = work / f"restore-{round_no}"
    code, out, err = sf(A, "get", "/", "-o", str(dest), "--overwrite")
    problems = [] if code == 0 else [f"get / exit {code}: {(out + err).strip()[-80:]}"]
    if code == 0:
        for path, (h, *_rest) in stt.view_entries().items():
            f = dest / path
            if not f.exists() or hashlib.sha256(f.read_bytes()).hexdigest() != h:
                problems.append(f"{path} missing or wrong bytes")
    vcode, vout, verr = sf(A, "status", "--verify")
    if vcode != 0:
        problems.append(f"status --verify exit {vcode}: {(vout + verr).strip()[-80:]}")
    check(f"round {round_no}: the view restores and verifies ({len(stt.view_entries())} files, {len(names)} names under blobs/)", not problems, problems[:3])


for r in range(ROUNDS):
    for m, rel in ((A, f"docs/a{r % 3}.txt"), (B, f"docs/b{r % 3}.txt")):
        f = pathlib.Path(m.home) / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(f"{m.label} round {r} ".encode() * (r + 20))
        code, out, err = sf(m, "put", rel)
        check(f"{m.label} put {rel}", code == 0, (out + err).strip()[:90] if code else "")
    if r % 2 == 0:
        f = pathlib.Path(A.home) / f"tmp/t{r}.txt"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(f"once {r} ".encode() * 80)
        check(f"A put tmp/t{r}.txt", sf(A, "put", f"tmp/t{r}.txt")[0] == 0)
    else:
        check(f"A delete tmp/t{r - 1}.txt", sf(A, "delete", f"tmp/t{r - 1}.txt", "--yes")[0] == 0)
    if r == 3:
        check("A delete docs/a0.txt", sf(A, "delete", "docs/a0.txt", "--yes")[0] == 0)
        code, out, err = sf(B, "undo", "docs/a0.txt")                           # inside the wait less the drift (5 - 1 s; since round 26 an undo record's window ends a drift before the free date): a later undo is refused, and that is the rule
        check("B undoes it", code == 0, (out + err).strip()[:90])
    verify_view(r)
    time.sleep(3)

for _ in range(2):                                                              # let the last waits pass, then a command that runs the daily housekeeper, then an explicit run
    time.sleep(3)
    f = pathlib.Path(A.home) / "docs/last.txt"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_bytes(os.urandom(64))
    sf(A, "put", "docs/last.txt")
for attempt in range(5):                                                        # a run past its budget (3 s here, 120 s in use) may leave what it set aside, says so, and the next run deletes it: on a busy machine that takes a second run
    rep = hk.Housekeeper(open_store(address), "drill", local_now=time.time).free()
    print("final explicit run:", "decided" if rep.decided else rep.refused, "| tombstoned", len(rep.tombstoned), "| adopted", len(rep.adopted), "| deleted", len(rep.deleted), "| notes", rep.notes)
    left = [n for n in blob_names() if ".gc-" in n]
    if not left:
        break
    check(f"run {attempt + 1} left {len(left)} set aside and said why", any("time budget" in n for n in rep.notes), rep.notes)
    time.sleep(3)
verify_view(ROUNDS)
names = blob_names()
tombs = [n for n in names if ".gc-" in n]
present = {n.split("/", 1)[1] for n in names if ".gc-" not in n}
freed = sorted(ever - present)
check("bytes were freed by the runs", len(freed) > 0, f"{len(freed)} of {len(ever)} objects")
check("no tombstone is left under blobs/", not tombs, tombs[:3])
if freed:
    ok = recover.restore_from_trash(st, freed[0])
    body = client.get_file_bytes(rid, f"{ROOT}/blobs/{freed[0][:2]}/{freed[0]}") or b""
    check("a freed object comes back from the server's trash with its own bytes", bool(ok) and hashlib.sha256(body).hexdigest() == freed[0])
if REAL:
    client.delete_entry(rid, ROOT)
    if os.environ.get("GRS_AUTO_HISTORY"):
        client.set_history_limit(rid, OLD_HISTORY if OLD_HISTORY is not None else 0)
        print("history restored to", OLD_HISTORY)
else:
    requests.delete(f"{ci._server()}/api2/repos/{rid}/", headers=ci._headers(token), timeout=30)
print("scratch folder deleted;" if REAL else "scratch library deleted;", "ALL OK" if not bad else f"{bad} FAILED")
sys.exit(1 if bad else 0)
