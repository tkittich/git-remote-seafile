"""The race probe (round 27; B6/D80's precondition in DECISIONS: "100 rename/DELETE races on a real server"): a housekeeper run in ``auto`` and a ``put`` of the same bytes at the same time.

Against a **throwaway** CI container (CE or Pro, ``tools/realserver_ci.py``).  Time is compressed as in ``probe_auto.py`` (drift 1 s).  ``N`` files (default 100) are put, deleted and left until their
objects are due.  Then, at once, thread A runs the housekeeper (it renames each due object to ``<sha>.gc-<run>``, re-reads, rescues what something names, deletes the rest) while thread B puts the
same files again one by one (each put names the object again).  Whatever interleaving the server gave, every file must be there afterwards with its exact bytes (``get`` hashes), ``status --verify``
must exit 0, and no tombstone may be left.  It counts how many objects the housekeeper freed anyway (a put that landed after its object's tombstone was deleted must have uploaded it again),
how many it rescued, and how many puts found a tombstone.  Repeat with ``python tools/probe_race.py N ROUNDS``.  Never point it at a real server."""
import hashlib
import io
import os
import pathlib
import sys
import tempfile
import threading
import time
from typing import Any

_HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parent))
sys.path.insert(0, str(_HERE))

import realserver_ci as ci  # noqa: E402
import requests  # noqa: E402

from git_remote_seafile.blob import cache as cache_mod  # noqa: E402
from git_remote_seafile.blob import overlay as ov  # noqa: E402
from git_remote_seafile.blob import overlay_cli, store  # noqa: E402
from git_remote_seafile.blob import overlay_gc as gc  # noqa: E402
from git_remote_seafile.blob import overlay_hk as hk  # noqa: E402
from git_remote_seafile.blob import settings as settings_mod  # noqa: E402
from git_remote_seafile.blob.metacache import MetaCache  # noqa: E402
from git_remote_seafile.client import SeafileClient  # noqa: E402

os.environ.setdefault("NO_PROXY", "127.0.0.1")
N = int(sys.argv[1]) if len(sys.argv) > 1 else 100
ROUNDS = int(sys.argv[2]) if len(sys.argv) > 2 else 3
session = requests.Session()
session.trust_env = False
token = ci.auth_token(session)
rid = ci.create_library(session, token, f"grs-race-{int(time.time())}")
client = SeafileClient(server_url=ci._server(), token=token)
print("server:", ci.describe_server(session.get(f"{ci._server()}/api2/server-info/", timeout=10).json()))
work = pathlib.Path(tempfile.mkdtemp(prefix="grs-race-"))
ROOT = "/grs-race"
_fates = ov.Store.fates
ov.Store.fates = lambda self, drift=0: _fates(self, drift=0)                   # type: ignore[method-assign,misc]
ov.DRIFT = settings_mod.DRIFT = 1
gc.BUDGET = 120
hk.DAY = 2


def open_store(_address: str) -> store.Store:
    return store.Store(client, rid, ROOT, cache_mod.Cache(work / "cache"))


def machine(label: str) -> overlay_cli.Machine:
    home = work / f"home-{label}"
    home.mkdir(exist_ok=True)
    return overlay_cli.Machine(home=str(home), config_dir=work / f"cfg-{label}", cache_dir=work / f"meta-{label}", cwd=lambda h=str(home): h, env={}, label=label, open_store=open_store)  # type: ignore[misc]


def sf(m: overlay_cli.Machine, *argv: str) -> "tuple[int, str, str]":
    out, err = io.StringIO(), io.StringIO()
    code = overlay_cli.run(list(argv), m, out, err)
    return code, out.getvalue(), err.getvalue()


bad = 0


def check(label: str, ok: bool, detail: object = "") -> None:
    global bad
    print(f"  {'ok  ' if ok else 'FAIL'} {label}{(' (' + str(detail) + ')') if detail else ''}", flush=True)
    bad += 0 if ok else 1


#: what **every** housekeeper of this process did, by thread: ``put`` and ``delete`` run one themselves, so counting the probe's own runs alone read "nothing was freed" when a put's run had freed it
EVERY: "list[tuple[str, int, int]]" = []
_report = hk.Housekeeper.report


def _counted(self: "hk.Housekeeper") -> "hk.Report":
    rep = _report(self)
    EVERY.append((threading.current_thread().name, len(rep.tombstoned), len(rep.deleted)))
    return rep


hk.Housekeeper.report = _counted                                                # type: ignore[method-assign]


def blob_names() -> "list[str]":
    out: "list[str]" = []
    for d in client.list_dir_checked(rid, f"{ROOT}/blobs", fresh=True) or []:
        if d.get("type") == "dir":
            out += [f"{d['name']}/{e.get('name')}" for e in (client.list_dir_checked(rid, f"{ROOT}/blobs/{d['name']}", fresh=True) or [])]
    return out


A, B = machine("A"), machine("B")
hk_cache = MetaCache(str(work / "meta-hk.sqlite"), "race-hk")                    # a housekeeper with a record cache, as the daily hook has one: without it every run reads every record again, which is what tripped the server's rate limit
address = f"seafile://{rid}{ROOT}"
st = open_store(address)
st.check_root(create=True)
st.lock()                                   # as ``init`` leaves a store it makes: without it nothing is freed (round 34)
for m in (A, B):
    code, out, err = sf(m, "init", address)
    check(f"init on {m.label}", code == 0, (out + err).strip()[:80])
w = overlay_cli.OverlayWriter(st, "drill", now=time.time)
def housekeeping(value: str, seq: int) -> None:
    w.write_record("setting", {"v": 1, "kind": "setting", "seq": seq, "nonce": f"{seq:016x}", "name": "housekeeping", "value": value, "machine": "drill"})
w.write_record("setting", {"v": 1, "kind": "setting", "seq": 1, "nonce": "6" * 16, "name": "wait", "value": 3, "machine": "drill"})
client.set_history_limit(rid, -1)

for rnd in range(ROUNDS):
    files = {f"race/r{rnd}/f{i}.txt": (f"round {rnd} file {i} ".encode() * 40) for i in range(N)}
    for rel, data in files.items():
        p = pathlib.Path(A.home) / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        pb = pathlib.Path(B.home) / rel
        pb.parent.mkdir(parents=True, exist_ok=True)
        pb.write_bytes(data)
    housekeeping("report-only", 2 * rnd + 1)                                    # nothing may be freed before the race: a run at the end of ``delete`` used up the due objects (rc7, Pro, round 2)
    check(f"round {rnd}: put {N} files", sf(A, "put", f"race/r{rnd}")[0] == 0)
    check(f"round {rnd}: delete them", sf(A, "delete", f"race/r{rnd}", "--yes")[0] == 0)
    time.sleep(6)                                                               # past the wait, the drift and the daily gate: every object is due
    housekeeping("auto", 2 * rnd + 2)
    outcome: "dict[str, Any]" = {"hk": []}
    gate = threading.Barrier(2)
    done = threading.Event()

    def run_hk() -> None:
        gate.wait()
        began = time.monotonic()
        while True:                                                             # runs back to back while the puts go on (a run the folder changed under refuses: that is the proved-root rule at work)
            hk_store = open_store(address)
            at = time.monotonic()
            rep = hk.Housekeeper(hk_store, "race-hk", local_now=time.time, writer=overlay_cli.OverlayWriter(hk_store, "race-hk", now=time.time, cache=hk_cache)).report()
            outcome["hk"].append((len(rep.tombstoned), len(rep.deleted), len(rep.rescued), rep.refused[:40], (rep.blocked_why or "")[:80], len(rep.due)))
            if len(outcome["hk"]) <= 12 or rep.tombstoned or rep.refused:           # what each run did: a round that freed nothing could not be explained without it
                print(f"      run {len(outcome['hk'])} at {time.monotonic() - began:.0f}s ({time.monotonic() - at:.1f}s): due {len(rep.due)}, tombstoned {len(rep.tombstoned)}, deleted {len(rep.deleted)}, "
                      f"puts done {len(outcome.get('done', []))}; refused={rep.refused[:160]!r}; notes={[n[:120] for n in rep.notes]}", flush=True)
            if done.is_set():
                break
            time.sleep(0.3)

    def run_puts() -> None:
        gate.wait()
        codes = []
        failed: "dict[str, str]" = {}                                           # what each failed put said: without it a failure cannot be told from a loss
        for rel in files:
            code, out, err = sf(B, "put", rel)
            codes.append(code)
            outcome.setdefault("done", []).append(rel)
            if code:
                failed[rel] = f"exit {code}: {(out + err).strip()[-600:]}"
            time.sleep(0.05 + (hash(rel) % 100) / 400)                          # 0.05 to 0.3 s between puts: the runs interleave with them
        outcome["failed"] = failed
        outcome["puts"] = codes
        done.set()

    del EVERY[:]
    ta, tb = threading.Thread(target=run_hk, name="probe-hk"), threading.Thread(target=run_puts, name="puts")
    ta.start()
    tb.start()
    ta.join()
    tb.join()
    runs = outcome["hk"]
    puts = outcome["puts"]
    tomb = sum(r[0] for r in runs)
    deleted = sum(r[1] for r in runs)
    rescued = sum(r[2] for r in runs)
    refused = sum(1 for r in runs if r[3])
    print("  first runs:", [(r[5], r[0], r[3] or r[4]) for r in runs[:3]], flush=True)
    print(f"  round {rnd}: {len(runs)} housekeeper runs: tombstoned {tomb}, deleted {deleted}, rescued {rescued}, refused {refused}; puts exit codes {sorted(set(puts))}", flush=True)
    failed_puts = outcome["failed"]
    inside = sum(t for who, t, _d in EVERY if who != "probe-hk")
    print(f"  round {rnd}: all housekeepers tombstoned {sum(t for _w, t, _d in EVERY)} ({inside} by the puts' own runs), deleted {sum(d for _w, _t, d in EVERY)}", flush=True)
    check(f"round {rnd}: the race happened (housekeepers tombstoned at least half the objects while the puts ran)", tomb + inside >= N // 2, f"{tomb + inside} of {N}")      # every round
    check(f"round {rnd}: every put exited 0", set(puts) == {0}, sorted(set(puts)))
    for rel, said in failed_puts.items():
        print(f"    failed put {rel}: {said}", flush=True)
    # whatever interleaved: every file must restore with its exact bytes
    dest = work / f"restore-{rnd}"
    code, out, err = sf(A, "get", f"race/r{rnd}", "-o", str(dest), "--overwrite")
    def restored(rel: str) -> "pathlib.Path | None":
        return next((c for c in (dest / rel, dest / pathlib.PurePosixPath(rel).relative_to("race"), dest / pathlib.PurePosixPath(rel).name, dest / f"r{rnd}" / pathlib.PurePosixPath(rel).name) if c.exists()), None)

    missing = []
    for rel, data in files.items():
        got = restored(rel)
        if got is None or hashlib.sha256(got.read_bytes()).hexdigest() != hashlib.sha256(data).hexdigest():
            missing.append(rel)
    check(f"round {rnd}: all {N} files restore with their exact bytes", code == 0 and not missing, f"exit {code}; {len(missing)} wrong or missing: {missing}")
    lost = [rel for rel in missing if rel not in failed_puts]
    check(f"round {rnd}: no file whose put exited 0 is wrong or missing (data loss)", not lost, lost)
    code, out, err = sf(A, "status", "--verify")
    check(f"round {rnd}: status --verify exits 0", code == 0, (out + err).strip().splitlines()[-1:] if code else "")
    # one more run settles what a killed or interleaved run left
    hk.Housekeeper(open_store(address), "race-hk2", local_now=time.time).report()
    tombs = [n for n in blob_names() if ".gc-" in n]
    check(f"round {rnd}: no tombstone is left after one more run", not tombs, tombs[:3])

ci.delete_library(session, token, rid)
print("scratch library deleted;", "ALL OK" if not bad else f"{bad} FAILED")
sys.exit(1 if bad else 0)
