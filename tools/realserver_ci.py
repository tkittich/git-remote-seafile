"""realserver_ci.py - Wait for a Seafile container, then run the real-server suite.

The container workflow (`.github/workflows/realserver.yml`) calls this rather
than inlining the steps in YAML: readiness, token, scratch-library lifecycle
and cleanup are logic with failure modes, and YAML is where those failure
modes go unseen.  Everything the suite needs -- a reachable server, a token,
a scratch library named ``grs-ci-scratch`` -- is set up here, torn down here,
and nothing outside that library is touched.

Against a manually started container (the compose file in `.github/`), the
same script runs locally: the server, admin credentials and library name are
overridable through ``GRS_CI_SEAFILE_SERVER``, ``GRS_CI_ADMIN_EMAIL`` and
``GRS_CI_ADMIN_PASSWORD``.

With ``--upload-limit-check MIB`` it does not run the suite: it runs
``git-remote-seafile doctor --upload-limit`` against a container whose nginx was
given ``client_max_body_size MIB`` (the workflow does that between the two runs)
and checks that the probe found a limit near it (ROADMAP S15).

With ``--body-limit-tests MIB`` it runs only ``ProxyBodyLimitTests``: a real ``git push`` bigger than
the proxy's limit must arrive whole, in smaller packs.  The default run opts in to the one test that
creates and deletes a whole library (``SEAFILE_TEST_ALLOW_LIBRARY_CREATE``), because this container is
thrown away.

Exit code is the suite's exit code; a readiness or setup failure exits
non-zero with the reason on stderr.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
LIBRARY = "grs-ci-scratch"
POLL_SECONDS = 5.0
#: First boot initializes MariaDB, then seahub, and the image pull itself is
#: part of this budget on a cold runner.  Ten minutes was the observed cost
#: with margin; this is the one knob that should be generous.
READINESS_BUDGET_SECONDS = 900.0


def _server() -> str:
    return os.environ.get("GRS_CI_SEAFILE_SERVER", "http://127.0.0.1").rstrip("/")


def _admin() -> tuple[str, str]:
    return (
        os.environ.get("GRS_CI_ADMIN_EMAIL", "ci@grs.invalid"),
        os.environ.get("GRS_CI_ADMIN_PASSWORD", "grs-ci-admin"),
    )


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Token {token}"}


def wait_for_seahub(deadline: float) -> None:
    """Poll ``/api2/ping/`` until seahub answers, or fail with the last answer.

    A first boot answers 502 from nginx while seahub initializes and refuses
    connections before nginx is up; both are "not yet", not "broken".
    """
    server = _server()
    last = "never polled"
    while time.monotonic() < deadline:
        try:
            resp = requests.get(f"{server}/api2/ping/", timeout=10)
            if resp.status_code == 200 and "pong" in resp.text:
                return
            last = f"HTTP {resp.status_code}: {resp.text[:120]}"
        except requests.RequestException as exc:
            last = str(exc)[:160]
        time.sleep(POLL_SECONDS)
    raise SystemExit(
        f"the Seafile container did not become ready within "
        f"{READINESS_BUDGET_SECONDS:.0f}s; last answer from {server}: {last}"
    )


def wait_for_admin(deadline: float) -> None:
    """Poll until the admin account can log in: seahub answers ping before a first boot has made it."""
    session = requests.Session()
    while True:
        try:
            auth_token(session)
            return
        except (SystemExit, requests.RequestException, ValueError):
            if time.monotonic() >= deadline:
                raise
        time.sleep(POLL_SECONDS)


def auth_token(session: requests.Session, account: tuple[str, str] | None = None) -> str:
    email, password = account or _admin()
    resp = session.post(
        f"{_server()}/api2/auth-token/",
        data={"username": email, "password": password},
        timeout=30,
    )
    if resp.status_code != 200:
        raise SystemExit(f"auth-token failed: HTTP {resp.status_code}: {resp.text[:200]}")
    token = str(resp.json().get("token", ""))
    if not token:
        raise SystemExit("auth-token answered 200 but carried no token")
    return token


def describe_server(info: object) -> str:
    """One line naming the edition and version from an ``/api2/server-info/`` answer.

    The workflow runs against ``13.0-latest``, a moving tag: the log has to say which release a
    result came from, and whether the image really was Pro (its ``features`` list names
    ``seafile-pro``; CE's does not).
    """
    if not isinstance(info, dict):
        return "Seafile (server-info answered something that is not an object)"
    features = info.get("features")
    pro = isinstance(features, list) and "seafile-pro" in features
    version = info.get("version")
    shown = version if isinstance(version, str) and version else "unknown version"
    return f"Seafile {'Professional' if pro else 'Community'} Edition {shown}"


#: The second account the shared-user tests act as.  Throwaway like the admin's: it exists only
#: in the runner's container.  Pro's trial allows three accounts; this is the second.
SECOND_ACCOUNT = ("second@grs.invalid", "grs-ci-second")


def create_second_user(session: requests.Session, token: str) -> tuple[str, str]:
    """Create the second account, and return its id (as the API spells it) and its token.

    The id comes from the account's own ``/api2/account/info/``: Seafile 13 may give an account
    an internal id (``...@auth.local``) other than the address it was created with, and sharing
    takes the id.  An account left by an earlier run on the same container is reused.
    """
    email, password = SECOND_ACCOUNT
    resp = session.post(
        f"{_server()}/api/v2.1/admin/users/",
        headers=_headers(token),
        data={"email": email, "password": password, "name": "grs second"},
        timeout=30,
    )
    if resp.status_code not in (200, 201) and "exist" not in resp.text.lower():
        raise SystemExit(f"creating the second account failed: HTTP {resp.status_code}: {resp.text[:200]}")
    second = auth_token(session, SECOND_ACCOUNT)
    info = session.get(f"{_server()}/api2/account/info/", headers=_headers(second), timeout=30)
    account_id = info.json().get("email") if info.status_code == 200 else None
    if not isinstance(account_id, str) or not account_id:
        raise SystemExit(f"the second account's info answered HTTP {info.status_code}: {info.text[:200]}")
    return account_id, second


def helper_home(parent: str, token: str) -> str:
    """A throwaway home whose ``.git-seafile.json`` names this server and token.

    The suite deliberately strips ``SEAFILE_SERVER``/``SEAFILE_TOKEN`` from the
    environment it gives ``git`` so the helper finds the server the way a user's
    does (the fifth dispatch failed three tests on exactly that: "Could not find
    Seafile credentials").  A home of its own, rather than the runner's, keeps a
    local run of this script from overwriting a developer's real config.
    """
    home = tempfile.mkdtemp(prefix="grs-ci-home-", dir=parent)
    path = Path(home) / ".git-seafile.json"
    path.write_text(json.dumps({"server": _server(), "token": token}), encoding="utf-8")
    try:
        path.chmod(0o600)
    except OSError:
        pass
    return home


def find_library(session: requests.Session, token: str, name: str) -> str | None:
    resp = session.get(f"{_server()}/api2/repos/", headers=_headers(token), timeout=30)
    if resp.status_code != 200:
        raise SystemExit(f"listing libraries failed: HTTP {resp.status_code}: {resp.text[:200]}")
    for entry in resp.json():
        if isinstance(entry, dict) and entry.get("name") == name:
            return str(entry.get("id", "")) or None
    return None


def create_library(session: requests.Session, token: str, name: str) -> str:
    resp = session.post(
        f"{_server()}/api2/repos/",
        headers=_headers(token),
        data={"name": name, "desc": "git-remote-seafile CI scratch"},
        timeout=30,
    )
    if resp.status_code not in (200, 201):
        raise SystemExit(f"creating the scratch library failed: HTTP {resp.status_code}: {resp.text[:200]}")
    repo_id = str(resp.json().get("repo_id", ""))
    if not repo_id:
        raise SystemExit("creating the scratch library answered without a repo_id")
    return repo_id


def share_library(session: requests.Session, token: str, repo_id: str, account_id: str, permission: str = "rw") -> None:
    """Share a library with another account (round 27 drill: a non-owner with a read-write share)."""
    resp = session.put(
        f"{_server()}/api2/repos/{repo_id}/dir/shared_items/",
        params={"p": "/"},
        headers=_headers(token),
        data={"share_type": "user", "username": account_id, "permission": permission},
        timeout=30,
    )
    if resp.status_code != 200:
        raise SystemExit(f"sharing the library with {account_id} answered HTTP {resp.status_code}: {resp.text[:200]}")


def create_group_library(session: requests.Session, token: str, member_id: str, name: str) -> str:
    """Pro only (round 27 drill): a department (group-owned) library the second account is a member of.  Returns its id."""
    h = _headers(token)
    g = session.post(f"{_server()}/api/v2.1/groups/", headers=h, data={"name": f"grs-drill-{int(time.time())}"}, timeout=30)
    if g.status_code not in (200, 201):
        raise SystemExit(f"creating a group answered HTTP {g.status_code}: {g.text[:200]}")
    gid = g.json().get("id")
    q = session.put(f"{_server()}/api/v2.1/admin/groups/{gid}/", headers=h, data={"quota": 1000}, timeout=30)           # a department library needs a group quota (Pro answers "No group quota." without one)
    if q.status_code not in (200, 201):
        raise SystemExit(f"setting the group's quota answered HTTP {q.status_code}: {q.text[:200]}")
    m = session.post(f"{_server()}/api/v2.1/groups/{gid}/members/", headers=h, data={"email": member_id}, timeout=30)
    if m.status_code not in (200, 201):
        raise SystemExit(f"adding {member_id} to the group answered HTTP {m.status_code}: {m.text[:200]}")
    lib = session.post(f"{_server()}/api/v2.1/groups/{gid}/group-owned-libraries/", headers=h, data={"name": name, "permission": "rw"}, timeout=30)
    if lib.status_code not in (200, 201):
        raise SystemExit(f"creating a group-owned library answered HTTP {lib.status_code}: {lib.text[:200]}")
    rid = str(lib.json().get("id") or lib.json().get("repo_id") or "")
    if not rid:
        raise SystemExit(f"the group-owned library answer has no id: {lib.text[:200]}")
    return rid


def delete_library(session: requests.Session, token: str, repo_id: str) -> None:
    resp = session.delete(f"{_server()}/api2/repos/{repo_id}/", headers=_headers(token), timeout=120)
    if resp.status_code not in (200, 404):
        sys.stderr.write(
            f"Warning: deleting the scratch library {repo_id} answered "
            f"HTTP {resp.status_code}; it may be left behind on the container "
            "(which is discarded with the runner).\n"
        )
        sys.stderr.flush()


def judge_upload_limit_run(returncode: int, output: str, limit_mib: int) -> str | None:
    """Why a ``doctor --upload-limit`` run did not find a limit of *limit_mib*, or None.

    The probe finds the largest body to within an eighth and the recommendation
    keeps a fifth in reserve, so the cap it prints lies between a quarter of the
    limit and the limit itself; anything else means the probe or the limit
    setting is broken.
    """
    found = re.search(r"git config seafile\.gcmaxpackmib (\d+)", output)
    if returncode != 1 or not found:
        return (f"expected exit 1 and a gcmaxpackmib hint under a {limit_mib} MiB body limit, "
                f"got exit {returncode}")
    cap = int(found.group(1))
    if not limit_mib // 4 <= cap <= limit_mib:
        return f"the recommended cap {cap} MiB is not near the {limit_mib} MiB limit"
    return None


def check_upload_limit(env: dict[str, str], limit_mib: int) -> int:
    proc = subprocess.run(
        [sys.executable, "-m", "git_remote_seafile", "doctor", f"seafile://{LIBRARY}/grs-doctor",
         "--upload-limit", "--max-mib", str(max(64, 2 * limit_mib))],
        cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=1800,
    )
    print(proc.stdout)
    sys.stderr.write(proc.stderr)
    why = judge_upload_limit_run(proc.returncode, proc.stdout, limit_mib)
    if why:
        sys.stderr.write(f"Error: {why}\n")
        return 1
    print(f"The probe found the {limit_mib} MiB body limit.")
    return 0


def suite_command(body_limit_mib: int | None, only: tuple[str, ...] = (), durations: int | None = None) -> tuple[list[str], dict[str, str]]:
    """The unittest invocation and the environment opt-ins for this run.

    The whole suite by default; with a body limit, only the push through it (the earlier run
    happens before the proxy is lowered, so that class skips there).  *only* names the tests to run instead of the whole module;
    *durations* lists that many slowest tests (Python 3.12 or newer; older ignores it).
    """
    if body_limit_mib is not None:
        return (
            [sys.executable, "-m", "unittest", "tests.test_realserver.ProxyBodyLimitTests", "-v"],
            {"SEAFILE_TEST_BODY_LIMIT_MIB": str(body_limit_mib)},
        )
    timing = ["--durations", str(durations)] if durations is not None and sys.version_info >= (3, 12) else []
    return (
        [sys.executable, "-m", "unittest", *timing, *(only or ("tests.test_realserver",)), "-v"],
        {"SEAFILE_TEST_ALLOW_LIBRARY_CREATE": "1"},
    )


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    body_limit = int(args[args.index("--body-limit-tests") + 1]) if "--body-limit-tests" in args else None
    limit_mib = int(args[args.index("--upload-limit-check") + 1]) if "--upload-limit-check" in args else None
    only = tuple(args[i + 1] for i, a in enumerate(args) if a == "--only")
    durations = int(args[args.index("--durations") + 1]) if "--durations" in args else None
    deadline = time.monotonic() + READINESS_BUDGET_SECONDS
    print(f"Waiting for {_server()} to come up (first boot takes minutes)...")
    sys.stdout.flush()
    wait_for_seahub(deadline)
    print("Seahub is up.")
    sys.stdout.flush()

    session = requests.Session()
    try:
        info: object = session.get(f"{_server()}/api2/server-info/", timeout=30).json()
    except (requests.RequestException, ValueError) as exc:
        info = None
        print(f"server-info could not be read: {exc}")
    print(f"Server: {describe_server(info)}.")
    sys.stdout.flush()
    token = auth_token(session)

    # Residue from an earlier failed run would make get_repo_id ambiguous;
    # the scratch library is the one thing this script owns, so it is
    # recreated rather than reused.
    stale = find_library(session, token, LIBRARY)
    if stale is not None:
        print(f"Removing scratch library {LIBRARY} left by an earlier run...")
        delete_library(session, token, stale)

    repo_id = create_library(session, token, LIBRARY)
    print(f"Scratch library {LIBRARY} is {repo_id}.")
    sys.stdout.flush()

    status = 1
    scratch = tempfile.TemporaryDirectory(prefix="grs-ci-")
    try:
        env = dict(os.environ)
        env["SEAFILE_SERVER"] = _server()
        env["SEAFILE_TOKEN"] = token
        env["SEAFILE_TEST_LIBRARY"] = LIBRARY
        home = helper_home(scratch.name, token)
        env["HOME"] = home
        env["USERPROFILE"] = home
        if limit_mib is not None:
            return check_upload_limit(env, limit_mib)
        # The suite is the same one a developer runs by hand; a failure here
        # is a finding about the server, not about this script.
        command, opt_ins = suite_command(body_limit, only, durations)
        env.update(opt_ins)
        if body_limit is None:
            second_id, second_token = create_second_user(session, token)
            env["SEAFILE_TEST_SECOND_EMAIL"] = second_id
            env["SEAFILE_TEST_SECOND_TOKEN"] = second_token
        proc = subprocess.run(command, cwd=str(ROOT), env=env)
        status = proc.returncode
    finally:
        delete_library(session, token, repo_id)
        scratch.cleanup()
    if status == 0:
        print("Real-server suite passed against the container.")
    return status


if __name__ == "__main__":
    raise SystemExit(main())
