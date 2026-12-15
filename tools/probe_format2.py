"""probe_format2.py - what the 0.12 format asks of a real Seafile, and the whole path through it, against a throwaway container.

    docker compose -f .github/seafile-ci.yml up -d          # CE or Pro, as for the real-server suite
    python tools/probe_format2.py                           # measurements, then upgrade/push/gc/repair end to end

Measures the requests the format-2 code relies on and that only the test server has answered so far (EDGE_CASES.md section 11):
an empty file as the marker, the folder rename `upgrade` uses, a server-side copy of many packs, and the log's write-once name.
Then runs real git and the helper through: a repository made by hand in the old format, `upgrade`, a push, `gc`, `repair`, `doctor`.
Everything happens in one scratch library of this container, which is deleted at the end.  Prints what happened; exits 1 on a surprise.
"""

from __future__ import annotations

import os
import sys
import tempfile
import time
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "tests"), str(ROOT / "tools")]

import realserver_ci as ci  # noqa: E402

from git_remote_seafile import fence2, repolog  # noqa: E402
from git_remote_seafile.client import SeafileClient  # noqa: E402

LIBRARY = "grs-f2-probe"
surprises: list[str] = []


def say(label: str, value: object) -> None:
    print(f"  {label}: {value}", flush=True)


def expect(label: str, ok: bool, detail: object = "") -> None:
    print(f"  [{'ok' if ok else 'SURPRISE'}] {label} {detail}", flush=True)
    if not ok:
        surprises.append(label)


def measure(client: SeafileClient, rid: str) -> None:
    print("== requests the format relies on")
    folder = "/probe"
    # 1. an empty file, as the marker
    client.upload_file(rid, folder, "empty-marker", b"", replace=False)
    listed = {e["name"]: e for e in client.list_dir(rid, folder, fresh=True)}
    expect("an empty file uploads and is listed", "empty-marker" in listed, f"size {listed.get('empty-marker', {}).get('size')}")
    body = client.get_file_bytes(rid, f"{folder}/empty-marker")
    say("reading it back gives", repr(body))
    client.upload_file(rid, folder, "empty-marker", b"", replace=False)
    names = sorted(e["name"] for e in client.list_dir(rid, folder, fresh=True))
    say("a second empty upload with replace=0 leaves", names)
    # 2. folder rename
    for n in range(3):
        client.upload_file(rid, "/probe/old-refs/heads", f"b{n}", f"{'a' * 40}\n".encode(), replace=False)
    client.rename_dir(rid, "/probe/old-refs", "old-refs.pre2-test")          # raises when the server refuses
    ok = True
    after = sorted(e["name"] for e in client.list_dir(rid, "/probe", fresh=True))
    expect("a folder is renamed in place", ok and "old-refs.pre2-test" in after and "old-refs" not in after, after)
    inner = sorted(e["name"] for e in client.list_dir(rid, "/probe/old-refs.pre2-test/heads", fresh=True))
    expect("its files came with it", inner == ["b0", "b1", "b2"], inner)
    client.upload_file(rid, "/probe/other/heads", "x", b"x", replace=False)
    try:
        client.rename_dir(rid, "/probe/other", "old-refs.pre2-test")
        taken = "accepted"
    except Exception as exc:  # noqa: BLE001 - what the server answers is the measurement
        taken = f"refused ({exc})"
    say("a rename onto a taken folder name answers", taken)
    say("the folders now", sorted(e["name"] for e in client.list_dir(rid, "/probe", fresh=True)))
    # 3. server-side copy of many files
    for n in range(120):
        client.upload_file(rid, "/probe/packs", f"pack-{n:03d}.pack", os.urandom(200 + n), replace=False)
    names = sorted(e["name"] for e in client.list_dir(rid, "/probe/packs", fresh=True))
    client.mkdir_p(rid, "/probe/packs2")
    started = time.time()
    for i in range(0, len(names), 50):
        client.copy_entries(rid, "/probe/packs", names[i:i + 50], "/probe/packs2")          # raises when refused
    done = [True]
    copied = {e["name"]: e["size"] for e in client.list_dir(rid, "/probe/packs2", fresh=True)}
    sources = {e["name"]: e["size"] for e in client.list_dir(rid, "/probe/packs", fresh=True)}
    expect("120 files copy in three calls, each at its size", all(done) and copied == sources, f"{time.time() - started:.1f}s")
    # 4. the log's write-once name
    folder_log = "/probe/log/0"
    client.upload_file(rid, folder_log, "0000000000", b"first", replace=False)
    client.upload_file(rid, folder_log, "0000000000", b"second", replace=False)
    plain = client.get_file_bytes(rid, f"{folder_log}/0000000000")
    expect("the plain name keeps the first writer's bytes", plain == b"first", repr(plain))
    say("the loser's copy", sorted(e["name"] for e in client.list_dir(rid, folder_log, fresh=True)))


def end_to_end(server: str, token: str, rid: str) -> None:
    from e2e_harness import make_helper_env, run_git, run_helper  # noqa: E402

    import format1  # noqa: E402

    print("== the whole path: old-format repository, upgrade, push, gc, repair, doctor")
    work = Path(tempfile.mkdtemp(prefix="grs-f2-"))
    env = make_helper_env(work / "bin", server, ROOT)
    env["SEAFILE_TOKEN"] = token
    env["SEAFILE_SERVER"] = server
    client = SeafileClient(server_url=server, token=token)
    url = f"seafile://{LIBRARY}/e2e"
    src = work / "src"
    run_git(["init", "-q", "-b", "main", str(src)], work, env)
    for name in ("a", "b"):
        (src / f"{name}.txt").write_text(f"{name}\n")
        run_git(["add", "."], src, env)
        run_git(["-c", "user.email=x@x", "-c", "user.name=x", "commit", "-qm", name], src, env)
        format1.push(client, rid, "/e2e", src, env, ["refs/heads/main"])
    run_git(["remote", "add", "origin", url], src, env)
    done = run_helper(["upgrade", url, "--yes"], src, env, check=False)
    print(done.stdout.strip(), done.stderr.strip()[-300:])
    expect("upgrade succeeds", done.returncode == 0)
    head = repolog.read_head(client, rid, "/e2e")
    expect("the log holds the branch", head is not None and "refs/heads/main" in head.state.refs)
    (src / "c.txt").write_text("c\n")
    run_git(["add", "."], src, env)
    run_git(["-c", "user.email=x@x", "-c", "user.name=x", "commit", "-qm", "c"], src, env)
    push = run_git(["push", "origin", "main"], src, env, check=False)
    expect("a push after the upgrade works", push.returncode == 0, push.stderr.strip()[-200:])
    clone = run_git(["clone", url, str(work / "clone")], work, env, check=False)
    expect("a clone works", clone.returncode == 0, clone.stderr.strip()[-200:])
    expect("the marker is a conflict-copy name and an empty file", f"/e2e/refs/heads/{fence2.MARKER_NAME}" in
           {f"/e2e/refs/heads/{e['name']}" for e in client.list_dir(rid, "/e2e/refs/heads", fresh=True)})
    doctor = run_helper(["doctor", url], work, env, check=False)
    print(doctor.stdout.strip())
    expect("doctor passes", doctor.returncode == 0 and "[FAIL]" not in doctor.stdout)
    gc = run_helper(["gc", url, "--full"], work, env, check=False)
    print(gc.stdout.strip(), gc.stderr.strip()[-200:])
    expect("gc --full runs", gc.returncode == 0)
    lost = repolog.read_head(client, rid, "/e2e").state.packs[-1].name
    client.delete_entry(rid, f"/e2e/objects/pack2/{lost}")
    repair = run_helper(["repair", url], src, env, check=False)
    print(repair.stdout.strip(), repair.stderr.strip()[-200:])
    expect("repair puts a lost pack back from the clone", repair.returncode == 0 and "Repaired" in repair.stdout)
    clone2 = run_git(["clone", url, str(work / "clone2")], work, env, check=False)
    expect("a clone after the repair works", clone2.returncode == 0)


def main() -> int:
    server = ci._server()
    ci.wait_for_seahub(time.monotonic() + ci.READINESS_BUDGET_SECONDS)
    session = requests.Session()
    ci.wait_for_admin(time.monotonic() + 120)
    token = ci.auth_token(session)
    print(ci.describe_server(session.get(f"{server}/api2/server-info/", timeout=30).json()))
    created = session.post(f"{server}/api2/repos/", headers=ci._headers(token), data={"name": LIBRARY}, timeout=60)
    rid = created.json().get("repo_id") if created.status_code in (200, 201) else None
    if not rid:
        print("could not create the scratch library:", created.status_code, created.text[:200])
        return 2
    client = SeafileClient(server_url=server, token=token)
    try:
        measure(client, rid)
        end_to_end(server, token, rid)
    finally:
        session.delete(f"{server}/api2/repos/{rid}/", headers=ci._headers(token), timeout=60)
    print("surprises:", surprises or "none")
    return 1 if surprises else 0


if __name__ == "__main__":
    sys.exit(main())
