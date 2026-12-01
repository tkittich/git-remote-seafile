"""What Seafile already offers that the blob tool could reuse instead of building (round 24 follow-up; run against the CI container only, CE or Pro: ``tools/realserver_ci.py``).

It makes one scratch library and asks, read-mostly: the quota an account reports; a library-scoped API token (``repo-api-tokens``) and what that token can do; the library's commit history (a head
commit lineage: can a restored library be told from a live one?); the trash and ``file/revert`` (a second way back for a deleted file); the activity feed (who did what); a share link (read access
without an account); folder permissions (Pro).  Every call prints its HTTP status and the keys of the answer, never a token."""
import json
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
s = requests.Session()
s.trust_env = False
admin = ci.auth_token(s)
H, srv = ci._headers, ci._server()
print("server:", ci.describe_server(s.get(f"{srv}/api2/server-info/", timeout=10).json()))
rid = ci.create_library(s, admin, f"grs-reuse-{int(time.time())}")
client = SeafileClient(server_url=srv, token=admin)
client.mkdir_p(rid, "/store")
client.upload_file(rid, "/store", "a.bin", b"first version", replace=False)


def call(label, method, path, **kw):
    headers = kw.pop("headers", H(admin))
    try:
        r = s.request(method, f"{srv}{path}", headers=headers, timeout=30, **kw)
    except requests.RequestException as exc:
        print(f"  {label}: {type(exc).__name__}")
        return None
    try:
        body = r.json()
    except ValueError:
        body = None
    keys = sorted(body.keys())[:12] if isinstance(body, dict) else (f"list of {len(body)}" if isinstance(body, list) else (r.text[:80].replace("\n", " ") if r.text else ""))
    print(f"  {label}: HTTP {r.status_code}  {keys}")
    return body


print("-- 1. quota (account/info)")
info = call("GET /api2/account/info/", "GET", "/api2/account/info/")
if isinstance(info, dict):
    print("     usage:", info.get("usage"), "total:", info.get("total"), "(-2 means no quota)")

print("-- 2. library-scoped API tokens")
made = call("POST repo-api-tokens (rw)", "POST", f"/api/v2.1/repos/{rid}/repo-api-tokens/", data={"app_name": "grs-probe", "permission": "rw"})
call("GET repo-api-tokens", "GET", f"/api/v2.1/repos/{rid}/repo-api-tokens/")
token = made.get("api_token") if isinstance(made, dict) else None
if token:
    th = {"Authorization": f"Token {token}"}
    call("via-repo-token repo-info", "GET", "/api/v2.1/via-repo-token/repo-info/", headers=th)
    call("via-repo-token dir", "GET", "/api/v2.1/via-repo-token/dir/", headers=th, params={"path": "/store"})
    call("via-repo-token upload-link", "GET", "/api/v2.1/via-repo-token/upload-link/", headers=th, params={"path": "/store"})
    call("the token against the ordinary API (should not work)", "GET", f"/api2/repos/{rid}/", headers=th)

print("-- 3. commit history (head lineage)")
head = call("GET /api2/repos/<id>/ (head_commit_id)", "GET", f"/api2/repos/{rid}/")
if isinstance(head, dict):
    print("     head_commit_id:", str(head.get("head_commit_id"))[:12])
hist = call("GET /api/v2.1/repos/<id>/history/", "GET", f"/api/v2.1/repos/{rid}/history/", params={"page": 1, "per_page": 5})
if isinstance(hist, dict):
    commits = hist.get("data") or hist.get("commits") or []
    print("     commits:", len(commits), "keys of one:", sorted(commits[0].keys())[:10] if commits else None)
call("GET /api2/repos/<id>/history/", "GET", f"/api2/repos/{rid}/history/")

print("-- 4. trash and file/revert")
client.upload_file(rid, "/store", "b.bin", b"to be deleted", replace=False)
call("DELETE /api2/repos/<id>/file/", "DELETE", f"/api2/repos/{rid}/file/", params={"p": "/store/b.bin"})
trash = call("GET trash", "GET", f"/api/v2.1/repos/{rid}/trash/", params={"path": "/store", "per_page": 5})
if isinstance(trash, dict):
    items = trash.get("data") or []
    print("     trash items:", len(items), "keys of one:", sorted(items[0].keys())[:10] if items else None)
    if items and items[0].get("commit_id"):
        rev = call("PUT file/revert (restore it)", "PUT", f"/api2/repos/{rid}/file/revert/", params={"p": "/store/b.bin"}, data={"commit_id": items[0]["commit_id"], "p": "/store/b.bin"})
        names = [e.get("name") for e in client.list_dir_checked(rid, "/store", fresh=True) or []]
        print("     after the revert /store holds:", names)

print("-- 5. activities (who did what)")
call("GET /api/v2.1/activities/", "GET", "/api/v2.1/activities/", params={"avatar_size": 24})
call("GET /api/v2.1/repos/<id>/ file-history", "GET", f"/api/v2.1/repos/{rid}/file/new_history/", params={"path": "/store/a.bin"})

print("-- 6. share links (read access without an account)")
link = call("POST share-links (download only)", "POST", "/api/v2.1/share-links/", data={"repo_id": rid, "path": "/store", "permissions": json.dumps({"can_edit": False, "can_download": True, "can_upload": False})})
tok = link.get("token") if isinstance(link, dict) else None
if tok:
    r = s.get(f"{srv}/d/{tok}/", timeout=30)
    print("  GET /d/<token>/ without any login: HTTP", r.status_code)
    call("GET share-links/<token>/dirents (no login)", "GET", f"/api/v2.1/share-links/{tok}/dirents/", headers={}, params={"path": "/"})
    call("DELETE the link", "DELETE", f"/api/v2.1/share-links/{tok}/")

print("-- 7. folder permissions (Pro)")
call("GET user-folder-perm", "GET", f"/api/v2.1/repos/{rid}/user-folder-perm/")
call("GET group-folder-perm", "GET", f"/api/v2.1/repos/{rid}/group-folder-perm/")
d = client.list_dir_checked(rid, "/store", fresh=True) or []
print("  a directory entry carries permission:", d[0].get("permission") if d else None)

requests.delete(f"{srv}/api2/repos/{rid}/", headers=H(admin), timeout=30)
print("scratch library deleted")
