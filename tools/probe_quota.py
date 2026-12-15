"""The quota drill (round 27, Opus 2.4; ``RELEASE_CHECKLIST_0.12.md`` section 3): does the account's quota come back when a file is deleted, or only when the library's history lets go of it?

The guide and the spec disagreed.  Against a **throwaway** CI container (CE or Pro, ``tools/realserver_ci.py``) the second account gets a small quota and two libraries of its own, one that keeps all
history (``-1``) and one that keeps none (``0``).  In each: upload a file of a few MiB, delete it, read the account's usage (``/api2/account/info/``), empty the library's trash, read it again.
It prints what it measured and asserts nothing about which way the server goes: the answer is the point.  Never point it at a real server."""
import os
import pathlib
import sys
import time

_HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parent))
sys.path.insert(0, str(_HERE))

import realserver_ci as ci  # noqa: E402
import requests  # noqa: E402

from git_remote_seafile.client import SeafileClient  # noqa: E402

os.environ.setdefault("NO_PROXY", "127.0.0.1")
session = requests.Session()
session.trust_env = False
admin = ci.auth_token(session)
srv = ci._server()
print("server:", ci.describe_server(session.get(f"{srv}/api2/server-info/", timeout=10).json()))
second_id, second_token = ci.create_second_user(session, admin)
r = session.put(f"{srv}/api/v2.1/admin/users/{second_id}/", headers=ci._headers(admin), data={"quota_total": 100}, timeout=30)       # MB
print("quota set to 100 MB:", r.status_code, r.text[:100])
client = SeafileClient(server_url=srv, token=second_token)
MIB = 1 << 20


def usage() -> "tuple[int, int]":
    info = session.get(f"{srv}/api2/account/info/", headers=ci._headers(second_token), timeout=30).json()
    return int(info.get("usage", -1)), int(info.get("total", -1))


def settle() -> None:
    time.sleep(8)                                                       # quota is counted by a background worker on some versions


def one(history: int) -> "dict[str, int]":
    rid = ci.create_library(session, second_token, f"grs-quota-h{history}-{int(time.time())}")
    client.set_history_limit(rid, history)          # raises when refused
    set_ok = True
    out = {"before": usage()[0]}
    data = os.urandom(8 * MIB)
    client.upload_file(rid, "/", "big.bin", data, replace=False)
    settle()
    out["uploaded"] = usage()[0]
    client.delete_file_checked(rid, "/big.bin")
    settle()
    out["deleted"] = usage()[0]
    t = session.delete(f"{srv}/api/v2.1/repos/{rid}/trash/", headers=ci._headers(second_token), data={"keep_days": 0}, timeout=60)
    settle()
    out["trash cleaned"] = usage()[0]
    print(f"\nhistory {history} (set: {set_ok}), trash clean answered HTTP {t.status_code}")
    for k, v in out.items():
        print(f"  {k:14s} {v / MIB:8.2f} MiB")
    ci.delete_library(session, second_token, rid)
    return out


full, none = one(-1), one(0)
grew = full["uploaded"] - full["before"]
print(f"\nupload grew the usage by {grew / MIB:.1f} MiB")
for label, o in (("full history", full), ("no history", none)):
    back = o["uploaded"] - o["deleted"]
    print(f"RESULT {label}: usage after the delete is {'back (' + format(back / MIB, '.1f') + ' MiB freed)' if back > MIB else 'NOT back (the file is held by history/trash)'}; "
          f"after cleaning the trash {(o['deleted'] - o['trash cleaned']) / MIB:.1f} MiB more freed")
