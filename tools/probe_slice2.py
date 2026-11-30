"""A drill of housekeeping slice 2 against a **throwaway** Seafile container (127.0.0.1; the project's CI compose file, see ``tools/realserver_ci.py``).  Round 22: its first run found
that the re-read's clock check sent every tombstone back when a put landed a second after the run file.  It creates a scratch library, runs five scenarios (one run; the rescue; how the server
numbers a rename onto a taken name; a second run; a dead run adopted only once provably dead), prints what it saw and deletes the library.  Time is compressed (a delete record's wait is 0,
the drift is 0 in the fates, the budget is 3 s), so it needs no hours.  Never point it at a real server: ``GRS_CI_SEAFILE_SERVER`` and the admin account are the CI container's."""
import json
import os
import pathlib
import sys
import tempfile
import time

_HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parent))
sys.path.insert(0, str(_HERE))

import requests  # noqa: E402
import realserver_ci as ci  # noqa: E402

from git_remote_seafile.blob import cache as cache_mod  # noqa: E402
from git_remote_seafile.blob import overlay as ov  # noqa: E402
from git_remote_seafile.blob import overlay_gc as gc  # noqa: E402
from git_remote_seafile.blob import overlay_hk as hk  # noqa: E402
from git_remote_seafile.blob import overlay_put as op  # noqa: E402
from git_remote_seafile.blob import recover, store  # noqa: E402
from git_remote_seafile.client import SeafileClient  # noqa: E402

os.environ.setdefault("NO_PROXY", "127.0.0.1")
session = requests.Session()
session.trust_env = False
token = ci.auth_token(session)
rid = ci.create_library(session, token, f"grs-slice2-{int(time.time())}")
client = SeafileClient(server_url=ci._server(), token=token)
print("server:", ci.describe_server(session.get(f"{ci._server()}/api2/server-info/", timeout=10).json()))
print("library:", rid)

# one request log over the client's session
log: list = []
real_request = client.session.request


def logged(method, url, **kw):
    log.append((method, url))
    return real_request(method, url, **kw)


client.session.request = logged

work = pathlib.Path(tempfile.mkdtemp(prefix="grs-slice2-"))
cache = cache_mod.Cache(work / "cache")
ROOT = "/grs-slice2"
st = store.Store(client, rid, ROOT, cache)
st.check_root(create=True)

# time compression: the drill cannot wait wait+drift (hours); the fates are asked with no drift and a delete record's wait is 0
_fates = ov.Store.fates
ov.Store.fates = lambda self, drift=0: _fates(self, drift=0)                   # type: ignore[method-assign,assignment]
_slow = ov.Store.keep_set_slow
ov.Store.keep_set_slow = lambda self, now, drift=0: _slow(self, now, drift=0)  # type: ignore[method-assign,assignment]
ov.DRIFT = 1
gc.BUDGET = 3

now = lambda: time.time()  # noqa: E731
w = op.OverlayWriter(st, "drill", now=now)
w.write_record("setting", {"v": 1, "kind": "setting", "nonce": "5" * 16, "name": "housekeeping", "value": "tombstone", "machine": "drill"})


def put(name, data):
    p = work / name
    p.write_bytes(data)
    r = w.put([op.FileSpec(f"docs/{name}", p, 1)])
    assert r.stored, r.why
    return r.objects[0]


def delete(path, nonce):
    seq = w.read_store().next_seq()
    w.write_record("delete", {"v": 1, "kind": "delete", "nonce": nonce, "seq": seq, "wait": 0, "machine": "drill", "path": path, "layer": None})


def blobs():
    out = {}
    for e in client.list_dir_checked(rid, f"{ROOT}/blobs", fresh=True) or []:
        if e.get("type") == "dir":
            for f in client.list_dir_checked(rid, f"{ROOT}/blobs/{e['name']}", fresh=True) or []:
                out[f"{e['name']}/{f['name']}"] = f
    return out


h1, h2, h3 = put("a.txt", b"alpha"), put("b.txt", b"beta"), put("c.txt", b"gamma")
delete("docs/a.txt", "1" * 16)
delete("docs/b.txt", "2" * 16)
time.sleep(2)

# --- A: one run ------------------------------------------------------------------------------------------------------------------------------
renames = []
real_rename = client.rename_entry_result


def spy(repo, old, new, *a, **k):
    out = real_rename(repo, old, new, *a, **k)
    renames.append((old.rsplit("/", 1)[1][:12], new[-24:], out))
    return out


client.rename_entry_result = spy
housekeeper = hk.Housekeeper(st, "drill", local_now=now, writer=w)
log.clear()
r = housekeeper.report()
print("\nA. one run: decided=%s refused=%r due=%d tombstoned=%d rescued=%d adopted=%d dead=%s" % (r.decided, r.refused, len(r.due), len(r.tombstoned), len(r.rescued), len(r.adopted), r.dead))
print("   requests:", len(log), "notes:", r.notes)
for item in renames:
    print("   rename:", item)
names = blobs()
tomb = [n for n in names if recover.TOMBSTONE.match(n.split("/")[1])]
print("   blobs:", sorted(n.split("/")[1][:12] + ("..." + n.split("/")[1][64:] if len(n.split("/")[1]) > 64 else "") for n in names))
print("   tombstones:", len(tomb), "sizes kept:", {n.split("/")[1][:8]: names[n].get("size") for n in tomb})
done = client.get_file_bytes(rid, f"{ROOT}/gc/runs/{r.run}.done")
print("   done body:", json.loads(done))
assert set(r.tombstoned) == {h1, h2} and len(tomb) == 2 and h3 in {n.split("/")[1] for n in names}, "A failed"

# --- B: the rescue: a put names one of them after its tombstone ------------------------------------------------------------------------------------
h4 = put("d.txt", b"delta")
delete("docs/d.txt", "3" * 16)
time.sleep(2)
other = op.OverlayWriter(st, "other", now=now)
renames.clear()


def rename_then_put_names_it(repo, old, new, *a, **k):
    out = real_rename(repo, old, new, *a, **k)
    if h4 in old and ".gc-" in new:
        other.write_pending(9, [h4], 600)
    return out


client.rename_entry_result = rename_then_put_names_it
log.clear()
r2 = housekeeper.report()
client.rename_entry_result = spy
print("\nB. rescue: decided=%s tombstoned=%d rescued=%d requests=%d notes=%s" % (r2.decided, len(r2.tombstoned), len(r2.rescued), len(log), r2.notes))
names = blobs()
print("   d.txt object under its own name again:", f"{h4[:2]}/{h4}" in names, "| tombstones left:", [n for n in names if recover.TOMBSTONE.match(n.split("/")[1]) and h4 in n])
assert r2.rescued == [h4] and f"{h4[:2]}/{h4}" in names, "B failed"

# --- C: how the real server numbers a rename onto a taken name ------------------------------------------------------------------------------------
client.upload_file(rid, f"{ROOT}/scratch", "x.gc-run1", b"one", replace=False)
client.upload_file(rid, f"{ROOT}/scratch", "y", b"two", replace=False)
status, landed = real_rename(rid, f"{ROOT}/scratch/y", "x.gc-run1")
listing = sorted(e["name"] for e in client.list_dir_checked(rid, f"{ROOT}/scratch", fresh=True) or [])
print("\nC. rename onto a taken <sha>.gc-<run>-like name: answer", (status, landed), "listing", listing)
print("   TOMBSTONE parses the numbered name:", [bool(recover.TOMBSTONE.match(("a" * 64) + n[1:])) for n in listing if " (" in n])

# --- D: a second run: nothing due, nothing adopted ---------------------------------------------------------------------------------------------------
log.clear()
r3 = housekeeper.report()
print("\nD. second run: decided=%s due=%d tombstoned=%d rescued=%d adopted=%d requests=%d" % (r3.decided, len(r3.due), len(r3.tombstoned), len(r3.rescued), len(r3.adopted), len(log)))
print("   done body:", json.loads(client.get_file_bytes(rid, f"{ROOT}/gc/runs/{r3.run}.done")))

# --- E: a dead run (no done file) is adopted only when provably dead -----------------------------------------------------------------------------------
tomb_name = next(n for n in blobs() if recover.TOMBSTONE.match(n.split("/")[1]))
xx, leaf = tomb_name.split("/")
sha = leaf[:64]
dead = "d" * 16
client.upload_file(rid, f"{ROOT}/gc/runs", f"{dead}.json", b'{"run":"dddddddddddddddd","due":[],"mode":"tombstone"}', replace=False)
real_rename(rid, f"{ROOT}/blobs/{xx}/{leaf}", f"{sha}.gc-{dead}")
r4 = housekeeper.report()
print("\nE. dead run, run file just listed: adopted=%d (expected 0 inside the budget)" % len(r4.adopted))
time.sleep(gc.BUDGET + ov.DRIFT + 2)
r5 = housekeeper.report()
print("   after the budget: adopted=%d, rescued=%d, done body %s" % (len(r5.adopted), len(r5.rescued), json.loads(client.get_file_bytes(rid, f"{ROOT}/gc/runs/{r5.run}.done"))))
r6 = housekeeper.report()
print("   next run: adopted=%d (expected 0: the dead run is closed)" % len(r6.adopted))

# --- F: slice 3a, mode auto: a tombstone of a finished run a grace old is deleted by name; one whose object is named again is left --------------------------------------
from git_remote_seafile.blob import settings as settings_mod  # noqa: E402

time.sleep(2)                                                                    # the newer setting wins by listed time
w.write_record("setting", {"v": 1, "kind": "setting", "nonce": "7" * 16, "name": "housekeeping", "value": "auto", "machine": "drill"})
gc.GRACE = hk.GRACE = settings_mod.GRACE = 3
f1, f2 = put("f1.txt", b"foxtrot-one"), put("f2.txt", b"foxtrot-two")
delete("docs/f1.txt", "a" * 16)
delete("docs/f2.txt", "b" * 16)
time.sleep(2)
q = housekeeper.report()
print("\nF. auto, first run: decided=%s tombstoned=%d deleted=%d refused=%s notes=%s" % (q.decided, len(q.tombstoned), len(q.deleted), q.refused, q.notes))
f2_again = work / "f2again.txt"
f2_again.write_bytes(b"foxtrot-two")
w.put([op.FileSpec("docs/f2again.txt", f2_again, 1)])                           # f2's bytes are named again by a visible entry
time.sleep(gc.GRACE + 3)
q2 = housekeeper.report()
left = sorted(n for n in blobs() if ".gc-" in n)
print("   after the grace: decided=%s deleted=%d freed=%d refused=%s notes=%s" % (q2.decided, len(q2.deleted), q2.freed_bytes, q2.refused, q2.notes))
print("   deleted:", q2.deleted)
print("   tombstones left on the server:", left)
print("   f1 names:", [n for n in blobs() if n.split("/")[1].startswith(f1)], "| f2 names:", [n for n in blobs() if n.split("/")[1].startswith(f2)])

# --- G: slice 3b: the files of finished runs with nothing left go; an expired pending file is deleted by name ------------------------------------------------
def run_files():
    return sorted(e["name"] for e in client.list_dir_checked(rid, f"{ROOT}/gc/runs", fresh=True) or [])


def pending_files():
    return sorted(e["name"] for e in client.list_dir_checked(rid, f"{ROOT}/pending", fresh=True) or [])


w.write_pending(9999, ["c" * 64], 1)                                              # a put that never finished: ttl 1 s
before_runs, before_pending = run_files(), pending_files()
time.sleep(gc.GRACE + ov.DRIFT + 4)
g1 = housekeeper.report()
g2 = housekeeper.report()
print("\nG. run files before=%d after=%d; removed_runs=%s" % (len(before_runs), len(run_files()), [len(g1.removed_runs), len(g2.removed_runs)]))
print("   pending files before=%s after=%s; pending_deleted=%s notes=%s" % (before_pending, pending_files(), [len(g1.pending_deleted), len(g2.pending_deleted)], g1.notes + g2.notes))
print("   tombstones left:", sorted(n for n in blobs() if ".gc-" in n), "| runs left:", run_files())

# --- H: slice 3d (B4): a tombstone whose run left no file is adopted by the next sweep ----------------------------------------------------------------------------
time.sleep(gc.GRACE + 2)                                                         # the sweeps of the runs above are a grace old
h_orphan = put("orphan.txt", b"orphan-bytes")
delete("docs/orphan.txt", "c" * 16)
time.sleep(2)
r_o = housekeeper.report()
for leaf in (f"{r_o.run}.json", f"{r_o.run}.done"):                              # the run's two files are lost (what F-A and F-B did)
    client.delete_file_checked(rid, f"{ROOT}/gc/runs/{leaf}")
lost_name = next(n for n in blobs() if r_o.run in n)
time.sleep(gc.GRACE + 2)
r_s = housekeeper.report()
print("\nH. orphan: tombstoned=%d (run %s), files lost; sweep run: decided=%s orphans_adopted=%d refused=%s notes=%s" % (len(r_o.tombstoned), r_o.run[:8], r_s.decided, len(r_s.orphans_adopted), r_s.refused, r_s.notes))
print("   tombstone before:", lost_name.split("/")[1][-26:], "| after:", [n.split("/")[1][-26:] for n in blobs() if h_orphan[:12] in n])
print("   done body:", json.loads(client.get_file_bytes(rid, f"{ROOT}/gc/runs/{r_s.run}.done")))

# --- I: the commands on a real server: put, rm, get, delete, undo, status --verify, config -------------------------------------------------------------------
import io  # noqa: E402

from git_remote_seafile.blob import overlay_cli  # noqa: E402

cli_home = pathlib.Path(os.path.realpath(tempfile.mkdtemp(prefix="grs-cli-home-")))
cli_cfg = pathlib.Path(tempfile.mkdtemp(prefix="grs-cli-cfg-"))
state = {"cwd": str(cli_home)}
machine = overlay_cli.Machine(home=str(cli_home), config_dir=cli_cfg, cwd=lambda: state["cwd"], env={}, label="drill", open_store=lambda address: st, now=time.time,
                              confirm=lambda q: True)


def sf(*argv):
    out, err = io.StringIO(), io.StringIO()
    code = overlay_cli.run(list(argv), machine, out, err)
    return code, out.getvalue().strip(), err.getvalue().strip()


(cli_home / "docs").mkdir()
(cli_home / "docs" / "a.txt").write_bytes(b"cli bytes")
print("\nI. init:", sf("init", "seafile://drill/store")[:2])
print("   put:", sf("put", "docs/a.txt")[0], "|", sf("put", "docs/a.txt")[1].splitlines()[0])
(cli_home / "docs" / "a.txt").unlink()
code, out, err = sf("get", "docs/a.txt")
print("   get after rm:", code, "| restored:", (cli_home / "docs" / "a.txt").read_bytes() if (cli_home / "docs" / "a.txt").exists() else None, "|", out.splitlines()[-1])
code, out, err = sf("delete", "docs/a.txt", "--yes")
print("   delete:", code, "|", out.splitlines()[1] if len(out.splitlines()) > 1 else out)
code, out, err = sf("undo", "docs/a.txt")
print("   undo:", code, "|", out, err)
code, out, err = sf("status", "--verify")
print("   status --verify:", code)
for line in out.splitlines():
    print("     ", line)
print("   config:", sf("config")[1].replace(chr(10), " | "))

print("\nrequests by kind in the last run:", {k: sum(1 for m, _ in log if m == k) for k in ("GET", "POST", "DELETE")})
client.rename_entry_result = real_rename
requests.delete(f"{ci._server()}/api2/repos/{rid}/", headers={"Authorization": f"Token {token}"}, timeout=30)
print("scratch library deleted")
