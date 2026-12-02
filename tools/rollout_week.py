"""The report-only rollout week on a real server (round 27, triage E4; ``RELEASE_CHECKLIST_0.12.md`` section 6).

``GRS_ROLLOUT_LIBRARY=<name>`` is the scratch library; the login is the desktop client's (``SeafileClient()``), no token is handled here.  State, the machine's config and the log live in
``GRS_ROLLOUT_DIR`` (default ``~/grs-rollout-week-state``); nothing of that is in the repository.  One fresh ``grs-rollout-*`` folder of the library is used.

  start    put a small tree, set the wait to its minimum (2 hours), delete a few files; set the library's history to full (``-1``) so the guard does not block, remembering the old value
  daily    ``status`` (it runs the daily housekeeper in ``report-only``), then one put and one delete so that something is due every day, then ``status --verify``, then the **cold-cache
           measurement** (a fresh cache folder: ``ls`` and ``status``, then ``ls`` again warm: requests and seconds, one line each in ``measure.txt``; the number that decides whether the cache's
           stage 2, the ``zip-task`` cold fill, is ever built);
           a line that says ``brought back`` is a FAILURE (a run found an object that something still names).  In ``report-only`` nothing runs by itself (the daily run is for ``tombstone`` and ``auto``):
           what the week reads is the ``due to free now`` line that ``status`` computes
  finish   put the library's history back and delete the folder and the local files

The housekeeping mode is never changed here: it stays ``report-only``, so nothing is ever freed by this script.  Run it from a frozen copy of the code (the scheduled task does)."""
from __future__ import annotations

import io
import json
import os
import pathlib
import shutil
import sys
import tempfile
import time

_HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parent))

STATE_DIR = pathlib.Path(os.environ.get("GRS_ROLLOUT_DIR") or (pathlib.Path.home() / "grs-rollout-week-state"))
STATE_DIR.mkdir(parents=True, exist_ok=True)
os.environ["XDG_CONFIG_HOME"] = str(STATE_DIR / "config")               # this machine's list of stores is its own: the person's real one is untouched (code before appdirs.py reads this)
os.environ["GIT_REMOTE_SEAFILE_CONFIG_DIR"] = str(STATE_DIR / "config" / "sfblob")     # (code with appdirs.py reads this; the same folder, so both find the same store list)

from git_remote_seafile.blob import overlay_cli  # noqa: E402
from git_remote_seafile.client import SeafileClient  # noqa: E402

LIBRARY = os.environ.get("GRS_ROLLOUT_LIBRARY") or ""
STATE = STATE_DIR / "state.json"
LOG = STATE_DIR / "log.txt"
HOME = pathlib.Path.home()
LOCAL = HOME / "grs-rollout-week"                                       # the files live under the home, so their names are plain relative paths
os.chdir(HOME)                                                          # relative names in the log are relative to the home, whatever the scheduler's working folder


def log(text: str) -> None:
    with LOG.open("a", encoding="utf-8") as f:
        f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {text}\n")


def sf(*argv: str) -> "tuple[int, str]":
    out, err = io.StringIO(), io.StringIO()
    code = overlay_cli.run(list(argv), overlay_cli.machine_here(), out, err)
    text = (out.getvalue() + err.getvalue()).rstrip()
    log(f"$ sfblob {' '.join(argv)}  -> exit {code}\n" + "".join(f"    {line}\n" for line in text.splitlines()).rstrip("\n"))
    return code, text


def measure(argv: "list[str]", cache: pathlib.Path) -> "tuple[int, int, float]":
    """Run one command with *cache* as the record cache and count the HTTP requests it makes and the seconds it takes."""
    import requests
    real = requests.Session.request
    count = [0]

    def counted(self, *a, **k):
        count[0] += 1
        return real(self, *a, **k)

    machine = overlay_cli.machine_here()
    machine.cache_dir = cache
    requests.Session.request = counted  # type: ignore[method-assign]
    t0 = time.time()
    try:
        code = overlay_cli.run(argv, machine, io.StringIO(), io.StringIO())
    finally:
        requests.Session.request = real  # type: ignore[method-assign]
    return code, count[0], time.time() - t0


def cold_cache() -> None:
    """The cold-cache measurement: how much a machine that has never seen this store pays to look at it, and what the same look costs once it has a cache."""
    cold_ls = pathlib.Path(tempfile.mkdtemp(prefix="grs-cold-ls-"))          # round 28 (Gemini 6): each cold look has a cache of its own (a cold ls fills the record cache, so a cold status after it was warm on the records)
    cold_status = pathlib.Path(tempfile.mkdtemp(prefix="grs-cold-status-"))
    try:
        line = []
        for label, argv, cache in (("cold ls", ["ls"], cold_ls), ("cold status", ["status"], cold_status), ("warm ls", ["ls"], cold_ls), ("warm status", ["status"], cold_status)):
            code, requests_made, seconds = measure(argv, cache)
            line.append(f"{label}: {requests_made} requests, {seconds:.1f} s (exit {code})")
        text = "; ".join(line)
        log("MEASURE " + text)
        with (STATE_DIR / "measure.txt").open("a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d')} {text}" + chr(10))
    finally:
        shutil.rmtree(cold_ls, ignore_errors=True)
        shutil.rmtree(cold_status, ignore_errors=True)


def _library_id(client: SeafileClient) -> str:
    rows = client._json_or_none("/api2/repos/") or []
    return next(x["id"] for x in rows if x.get("name") == LIBRARY)


def _write(rel: str, data: bytes) -> None:
    p = LOCAL / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)


def start() -> int:
    if not LIBRARY:
        print("set GRS_ROLLOUT_LIBRARY")
        return 2
    if STATE.exists():
        print("already started:", STATE)
        return 2
    client = SeafileClient()
    rid = _library_id(client)
    old = client.get_history_limit(rid)
    folder = f"grs-rollout-{int(time.time())}"
    STATE.write_text(json.dumps({"library": LIBRARY, "rid": rid, "old_history": old, "folder": folder, "started": time.time(), "failures": []}), encoding="utf-8")
    client.set_history_limit(rid, -1)
    log(f"start: library {LIBRARY} history {old} -> -1; folder {folder}")
    bad = 0
    for i in range(10):
        _write(f"docs/f{i}.txt", f"file {i} ".encode() * (50 + 40 * i))
    _write("big/blob.bin", os.urandom(3 * 2 ** 20))
    for step in (("init", f"seafile://{LIBRARY}/{folder}"), ("config", "wait", "2h"), ("put", "grs-rollout-week")):
        code, _ = sf(*step)
        bad += code != 0
    for i in range(4):
        code, _ = sf("delete", f"grs-rollout-week/docs/f{i}.txt", "--yes")
        bad += code != 0
    code, text = sf("status")
    bad += code != 0
    print("started" if not bad else f"{bad} step(s) failed: see {LOG}")
    return 1 if bad else 0


def daily() -> int:
    if not STATE.exists():
        print("not started")
        return 2
    st = json.loads(STATE.read_text(encoding="utf-8"))
    day = int((time.time() - st["started"]) // 86400) + 1
    if st.get("last_day") == day:                                       # round 28 (DeepSeek R28-14): one run a day; a second run in the same day (a test run, a restart) is not another day's work
        log(f"---- day {day} already ran: skipped")
        return 0
    st["last_day"] = day
    STATE.write_text(json.dumps(st), encoding="utf-8")
    log(f"---- day {day}")
    failures: "list[str]" = []
    code, text = sf("status")
    if code != 0:
        failures.append(f"day {day}: status exit {code}")
    if "brought back" in text and "brought back 0" not in text:
        failures.append(f"day {day}: the housekeeper brought an object back: {text[-200:]}")
    _write(f"docs/day{day}.txt", f"day {day} ".encode() * (100 + day))
    code, text = sf("put", f"grs-rollout-week/docs/day{day}.txt")
    if code != 0:
        failures.append(f"day {day}: put exit {code}")
    victim = f"grs-rollout-week/docs/f{3 + day}.txt" if day <= 6 else f"grs-rollout-week/docs/day{day - 6}.txt"
    code, text = sf("delete", victim, "--yes")
    if code != 0:
        failures.append(f"day {day}: delete {victim} exit {code}")
    code, text = sf("status", "--verify")
    if code != 0:
        failures.append(f"day {day}: status --verify exit {code}")
    cold_cache()
    if failures:
        st["failures"] += failures
        STATE.write_text(json.dumps(st), encoding="utf-8")
        log("FAILURES: " + "; ".join(failures))
    if day >= 7:
        log("THE WEEK IS DONE: read log.txt, then run ``finish``")
    return 1 if failures else 0


def finish() -> int:
    st = json.loads(STATE.read_text(encoding="utf-8"))
    client = SeafileClient()
    if st["old_history"] is None:                                       # round 28 (Opus 4): the old value could not be read at the start: never guess it (0 is no history at all), leave the library at full history
        print("the library's history was unreadable at the start, so it is left at full history (-1): set it by hand if you want another value")
        log("finish: history left at -1 (its old value was never read)")
    else:
        client.set_history_limit(st["rid"], st["old_history"])
    client.delete_entry(st["rid"], "/" + st["folder"])
    import shutil
    shutil.rmtree(LOCAL, ignore_errors=True)
    log(f"finish: history back to {st['old_history']}; folder {st['folder']} deleted; failures so far: {len(st['failures'])}")
    STATE.rename(STATE.with_suffix(".done.json"))
    print("finished")
    return 0


if __name__ == "__main__":
    verbs = {"start": start, "daily": daily, "finish": finish}
    if len(sys.argv) != 2 or sys.argv[1] not in verbs:
        print(__doc__)
        sys.exit(2)
    sys.exit(verbs[sys.argv[1]]())
