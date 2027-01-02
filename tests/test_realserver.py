"""Opt-in tests against a **real** Seafile server.

Everything else in this suite validates the helper against a stub that encodes
the authors' beliefs about the server.  These tests are the check on those
beliefs.  They are skipped unless ``SEAFILE_TEST_LIBRARY`` names a library you
are happy to have scratch data written to::

    SEAFILE_TEST_LIBRARY=test python -m unittest tests.test_realserver -v

Credentials come from the usual places (the desktop client's ``accounts.db``,
``~/.git-seafile.json``, ``SEAFILE_SERVER`` + ``SEAFILE_TOKEN``).  Every test
works under one unique top-level folder, removed at the end; nothing else in the
library is read or written.

What they pin down is what the stub *cannot* predict:

* the API semantics the stub copies (``DELETE /file/`` removes directories,
  ``mkdir`` of an existing directory succeeds, a missing-file delete is 200);
* a full push / clone / fetch / delete / tail-merge / gc round trip, SHA-1 and
  SHA-256;
* the lock under real latency and real processes;
* the result that matters most: **concurrent same-path uploads silently produce
  ``(SFConflict ...)`` copies**, which is the reason the lock exists.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from urllib.parse import quote

try:
    from _helpers import remove_tree  # noqa: E402
except ImportError:  # run as ``python -m unittest tests.<module>``
    from tests._helpers import remove_tree  # noqa: E402

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))
sys.path.insert(0, str(_ROOT / "tests"))

from server_contract import ServerContract  # noqa: E402

_LIBRARY = os.environ.get("SEAFILE_TEST_LIBRARY", "").strip()


def _helper_env(tmp: Path, server_url: str, base: str) -> dict:
    """The environment for the helper processes a test starts: the same server as ``self.client``.

    The harness points the helper at a stub (``SEAFILE_SERVER``/``SEAFILE_TOKEN``), which is
    dropped here so the helper finds the real server the way a user's would.  When the run
    itself was given ``SEAFILE_SERVER``/``SEAFILE_TOKEN``, those are what the in-process client
    used, so they are passed on: dropping them sent the git-driven tests to whatever the
    config file or the desktop client's ``accounts.db`` names -- a different server from the
    one the test reads back from and cleans up (2026-11-06, caught before any push).
    """
    from e2e_harness import make_helper_env

    env = make_helper_env(tmp / "bin", server_url, _ROOT)
    for key in ("SEAFILE_SERVER", "SEAFILE_TOKEN", "SEAFILE_TEST_LOCK_SETTLE",
                "SEAFILE_SKIP_SAFETY_CHECKS"):
        env.pop(key, None)
    for key in ("SEAFILE_SERVER", "SEAFILE_TOKEN"):
        if os.environ.get(key, "").strip():
            env[key] = os.environ[key]
    _require_the_same_server(env, tmp, server_url)
    return env


def _helper(env: dict) -> list[str]:
    """The command that runs this checkout's helper, as the harness's shim does.  (A bare name would be looked up on the *parent's* PATH on Windows, where the shim is a shell script: an installed older version ran instead.)"""
    for folder in env.get("PATH", "").split(os.pathsep):
        launcher = Path(folder) / "_grs_launcher.py"
        if folder and launcher.is_file():
            return [sys.executable, str(launcher)]
    return ["git-remote-seafile"]


def _require_the_same_server(env: dict, tmp: Path, server_url: str) -> None:
    """Stop the class before any push unless a helper process finds ``server_url`` too.

    ``doctor`` with no URL names the server the helper authenticated with and writes nothing.  With a
    URL it uploads and deletes a probe -- on whichever server the helper found, which is the wrong one
    exactly when this guard fires (review 4f1cdd4, glm-5.3 G4.1).
    """
    proc = subprocess.run(
        [*_helper(env), "doctor"],
        cwd=str(tmp), env=env, capture_output=True, text=True, timeout=300,
    )
    lines = (proc.stdout + proc.stderr).strip().splitlines()
    first = next((line for line in lines if "logged in to" in line), "")
    if f"logged in to {server_url.rstrip('/')} as" not in first:
        raise RuntimeError(
            f"refusing to run: the helper processes would log in elsewhere than {server_url} "
            f"({first or (lines[0] if lines else 'doctor printed nothing')!r}); pass the same "
            "SEAFILE_SERVER and SEAFILE_TOKEN to both, or put them in the config file"
        )


def _server_info(client) -> dict:
    """``/api2/server-info/`` as a dict (``{}`` for anything else)."""
    info = client.session.get(f"{client.server_url}/api2/server-info/", timeout=60).json()
    return info if isinstance(info, dict) else {}


def _server_is_pro(client) -> bool:
    """Whether the server is Seafile Professional, from its own features list.

    A module function, not a method: ``SharedUserTests`` derives from the fixture,
    not from ``RealServerTests``, and a method on the latter is not there when the
    former's ``setUpClass`` runs -- which only a real-server run shows, since the
    tier skips everywhere else (the second realserver.yml run, both legs).
    """
    return "seafile-pro" in (_server_info(client).get("features") or [])


class EditionProbeTests(unittest.TestCase):
    """Runs without a server, so a broken probe shows before a dispatch does."""

    def _client(self, payload):
        from unittest.mock import MagicMock

        client = MagicMock()
        client.server_url = "https://seafile.example.com"
        client.session.get.return_value.json.return_value = payload
        return client

    def test_the_features_list_decides(self):
        self.assertTrue(_server_is_pro(self._client({"features": ["seafile-basic", "seafile-pro"]})))
        self.assertFalse(_server_is_pro(self._client({"features": ["seafile-basic"]})))
        self.assertFalse(_server_is_pro(self._client({})))
        self.assertFalse(_server_is_pro(self._client(["not", "a", "dict"])))

    def test_every_class_method_a_setup_calls_exists(self):
        # The slip this guards: setUpClass reached for a method of another class,
        # which nothing but a real-server run executes.  Every ``cls._name`` a
        # setUpClass/tearDownClass reads must be on the class, or assigned there.
        import ast
        import inspect
        import textwrap

        for cls in (RealServerTests, SharedUserTests, LibraryCreationTests, ProxyBodyLimitTests):
            for name in ("setUpClass", "tearDownClass"):
                if name not in vars(cls):
                    continue
                tree = ast.parse(textwrap.dedent(inspect.getsource(getattr(cls, name))))
                assigned = {
                    t.attr for n in ast.walk(tree) if isinstance(n, ast.Assign)
                    for t in n.targets if isinstance(t, ast.Attribute)
                }
                for node in ast.walk(tree):
                    if (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
                            and node.value.id == "cls" and node.attr.startswith("_")
                            and isinstance(node.ctx, ast.Load) and node.attr not in assigned):
                        self.assertTrue(hasattr(cls, node.attr),
                                        f"{cls.__name__}.{name} uses cls.{node.attr}, "
                                        "which the class does not have")


@unittest.skipUnless(_LIBRARY, "set SEAFILE_TEST_LIBRARY to a scratch library to run these")
class RealServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from git_remote_seafile.client import SeafileClient

        cls.client = SeafileClient()  # server and token from the usual sources
        cls.rid = cls.client.get_repo_id(_LIBRARY)
        cls.base = "grs-realserver-" + time.strftime("%Y%m%d%H%M%S") + f"-{os.getpid()}"
        cls.tmp = Path(tempfile.mkdtemp(prefix="grs-real-"))
        try:
            cls.env = _helper_env(cls.tmp, cls.client.server_url, cls.base)
        except BaseException:
            # unittest does not call tearDownClass when setUpClass raises.
            remove_tree(cls.tmp)
            raise

    @classmethod
    def tearDownClass(cls):
        url = (
            f"{cls.client.server_url}/api2/repos/{cls.rid}/file/"
            f"?p={quote('/' + cls.base, safe='/')}"
        )
        try:
            cls.client.session.delete(url, timeout=120)
        finally:
            remove_tree(cls.tmp)

    # -- helpers --------------------------------------------------------------
    def _git(self, args, cwd, check=True):
        p = subprocess.run(["git", *args], cwd=str(cwd), env=self.env,
                           capture_output=True, text=True, timeout=600)
        if check and p.returncode != 0:
            self.fail(f"git {' '.join(args)} rc={p.returncode}\n{p.stdout}\n{p.stderr}")
        return p

    def _repo(self, name, fmt="sha1"):
        path = self.tmp / name
        path.mkdir()
        self._git(["init", "-q", "-b", "main", f"--object-format={fmt}", "."], path)
        self._git(["config", "user.email", "t@t"], path)
        self._git(["config", "user.name", "T"], path)
        self._git(["config", "core.autocrlf", "false"], path)
        return path

    def _commit(self, repo, name, content, message):
        (repo / name).write_text(content)
        self._git(["add", "--", name], repo)
        self._git(["commit", "-q", "-m", message], repo)

    def _url(self, name):
        return f"seafile://{_LIBRARY}/{self.base}/{name}"

    def _api(self, method, kind, path, **kw):
        url = (f"{self.client.server_url}/api2/repos/{self.rid}/{kind}/"
               f"?p={quote(path, safe='/')}")
        return self.client.session.request(method, url, timeout=60, **kw)

    def _server_info(self) -> dict:
        return _server_info(self.client)

    def _is_pro(self) -> bool:
        return _server_is_pro(self.client)

    # -- API semantics the stub copies -----------------------------------------
    def test_api_semantics_the_stub_encodes(self):
        base = f"/{self.base}/api"
        self.client.mkdir_p(self.rid, base + "/a/b")
        self.assertEqual(
            self._api("POST", "dir", base + "/a/b", data={"operation": "mkdir"}).status_code, 201,
            "mkdir of an existing directory",
        )
        self.assertEqual(self._api("GET", "dir", base + "/missing").status_code, 404)

        self.client.upload_file(self.rid, base + "/a/b", "f.txt", b"x", replace=True)
        entry = self.client.list_dir(self.rid, base + "/a/b")[0]
        self.assertEqual((entry["name"], entry["type"], entry["size"]), ("f.txt", "file", 1))
        self.assertIsInstance(entry["mtime"], int)

        # /dir/ cannot delete a file; /file/ deletes files *and* directories.
        self.assertEqual(self._api("DELETE", "dir", base + "/a/b/f.txt").status_code, 404)
        self.assertEqual(self._api("DELETE", "file", base + "/a").status_code, 200)
        self.assertEqual(self.client.list_dir(self.rid, base + "/a"), [])
        # ... and a delete of something that is not there still answers 200,
        # which is why the helper reads a ref before deleting it.  Every delete the
        # helper makes is inside a folder that exists, where both editions say 200.
        self.assertEqual(self._api("DELETE", "file", base + "/gone.txt").status_code, 200)
        # Under a folder that is itself gone, Professional answers the way it answers a
        # file read there (issue 6): 403 one level down, a 500 page two levels down
        # (measured on 13.0.29); Community Edition still says 200.
        deep = self._api("DELETE", "file", base + "/a/b/f.txt").status_code
        self.assertEqual(deep, 500 if self._is_pro() else 200)

    def test_a_listing_of_more_than_a_thousand_entries_is_complete_and_unpaged(self):
        # The helper treats the array a listing returns as the whole directory.
        # The stub never truncates, so only a real server can say whether that
        # holds; 1,200 entries was complete on CE 13.0.28 (2026-10-28).
        from concurrent.futures import ThreadPoolExecutor

        many = f"/{self.base}/many"
        count = 1100
        self.client.mkdir_p(self.rid, many)
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(          # an upload that is not made raises
                lambda i: self.client.upload_file(self.rid, many, f"f{i:04d}.txt", b"x", replace=True),
                range(count),
            ))
        self.assertEqual(len(self.client.list_dir(self.rid, many)), count)
        # The endpoint ignores paging parameters rather than rejecting them, so
        # a reader that asked for "page 2" would get page 1 again.
        for query in ("&page=2", "&per_page=100&page=1"):
            url = (f"{self.client.server_url}/api2/repos/{self.rid}/dir/"
                   f"?p={quote(many, safe='/')}{query}")
            resp = self.client.session.get(url, timeout=60)
            self.assertEqual((resp.status_code, len(resp.json())), (200, count), query)

    # -- the round trip ----------------------------------------------------------
    def _round_trip(self, name, fmt):
        url = self._url(name)
        src = self._repo(f"src_{name}", fmt)
        self._git(["config", "seafile.gcthreshold", "3"], src)
        self._git(["remote", "add", "origin", url], src)
        for n in range(4):
            self._commit(src, f"f{n}.txt", f"{n}\n" * 40, f"c{n}")
            self._git(["push", "-q", "origin", "main"], src)

        dst = self.tmp / f"dst_{name}"
        self._git(["clone", "-q", url, str(dst)], self.tmp)
        self.assertEqual(self._git(["rev-list", "--count", "HEAD"], dst).stdout.strip(), "4")
        self.assertEqual(self._git(["fsck", "--no-dangling"], dst, check=False).returncode, 0)
        self.assertEqual(
            self._git(["rev-parse", "--show-object-format"], dst).stdout.strip(), fmt
        )

        # nested branch: create, list and delete (refs live in the log: no folder is made or left)
        self._git(["checkout", "-q", "-b", "feature/x"], src)
        self._commit(src, "x.txt", "x\n", "fx")
        self._git(["push", "-q", "origin", "feature/x"], src)
        refs = [l.split("\t")[1] for l in self._git(["ls-remote", url], self.tmp).stdout.splitlines()]
        self.assertIn("refs/heads/feature/x", refs)
        self._git(["push", "-q", "origin", ":feature/x"], src)
        refs = [l.split("\t")[1] for l in self._git(["ls-remote", url], self.tmp).stdout.splitlines()]
        self.assertNotIn("refs/heads/feature/x", refs)

        # fetch picks up a new commit from another clone
        self._git(["checkout", "-q", "main"], src)
        self._commit(src, "late2.txt", "late\n", "late2")
        self._git(["push", "-q", "origin", "main"], src)
        self._git(["pull", "-q", "--ff-only", "origin", "main"], dst)
        self.assertEqual(self._git(["rev-list", "--count", "HEAD"], dst).stdout.strip(), "5")

    def test_a_missing_folder_lists_as_404_and_its_files_read_as_absent(self):
        """What the issue 6 fix rests on, on the server itself.

        A file read under a missing folder is 404 on Community Edition and 403 (one level
        missing) or a 500 page (two or more) on Professional; the listing of the missing
        folder is 404 on both, at any depth.  The stub's ``pro_missing_parent`` fault copies
        the Pro answers; if a release changes them, this is the test that says so.
        """
        info = self._server_info()
        pro = self._is_pro()
        base = f"/{self.base}/missing-folder"
        self.client.mkdir_p(self.rid, base)
        for depth, folder in ((1, base + "/gone"), (2, base + "/gone/deeper")):
            with self.subTest(depth=depth):
                self.assertEqual(self._api("GET", "dir", folder).status_code, 404)
                status = self._api("GET", "file", folder + "/HEAD").status_code
                expected = (403 if depth == 1 else 500) if pro else 404
                self.assertEqual(
                    status, expected,
                    f"file read {depth} level(s) under a missing folder on "
                    f"{'Pro' if pro else 'CE'} {info.get('version')}",
                )
                self.assertIsNone(self.client.get_file_bytes(self.rid, folder + "/HEAD"))
        # A file that is missing from a folder that exists is a plain 404 on both.
        self.assertEqual(self._api("GET", "file", base + "/HEAD").status_code, 404)

    def test_round_trip_sha1(self):
        self._round_trip("rt_sha1", "sha1")

    def test_round_trip_sha256(self):
        self._round_trip("rt_sha256", "sha256")

    def _packs(self, name):
        """The packs the log names now (the folder also holds replaced packs until `gc` forgets them)."""
        from git_remote_seafile import repolog

        head = repolog.read_head(self.client, self.rid, f"/{self.base}/{name}")
        return sorted(p.name for p in head.state.packs)

    def _gc(self, repo, name, *args):
        p = subprocess.run([*_helper(self.env), "gc", self._url(name), *args], cwd=str(repo),
                           env=self.env, capture_output=True, text=True, timeout=600)
        if p.returncode != 0:
            self.fail(f"gc {args} rc={p.returncode}\n{p.stdout}\n{p.stderr}")
        return p.stdout + p.stderr

    def test_merge_and_full_gc_leave_a_repository_that_still_clones(self):
        """The two manual compactions on a real server, each followed by a clone that must be whole.

        A push leaves its own pack; plain ``gc`` merges the small ones at the threshold of 3,
        and ``gc --full`` rewrites everything into one.  After each the remote is cloned and
        checked, because a merge that deleted a pack too early shows up there.
        """
        name = "gc_manual"
        src = self._repo(f"src_{name}")
        self._git(["config", "seafile.gcthreshold", "3"], src)
        self._git(["remote", "add", "origin", self._url(name)], src)
        for n in range(5):
            self._commit(src, f"f{n}.txt", f"{n}\n" * 400, f"c{n}")
            self._git(["push", "-q", "origin", "main"], src)
        self.assertEqual(len(self._packs(name)), 5)

        def cloned(label, commits):
            dst = self.tmp / f"dst_{name}_{label}"
            self._git(["clone", "-q", self._url(name), str(dst)], self.tmp)
            self.assertEqual(self._git(["rev-list", "--count", "HEAD"], dst).stdout.strip(),
                             str(commits))
            self.assertEqual(self._git(["fsck", "--no-dangling"], dst, check=False).returncode, 0)

        out = self._gc(src, name)
        self.assertEqual(len(self._packs(name)), 1, out)
        cloned("merge", 5)

        for n in range(5, 7):
            self._commit(src, f"f{n}.txt", f"{n}\n" * 400, f"c{n}")
            self._git(["push", "-q", "origin", "main"], src)
        self.assertEqual(len(self._packs(name)), 3)
        out = self._gc(src, name)
        self.assertEqual(len(self._packs(name)), 1, out)
        cloned("merge2", 7)
        # A commit no branch reaches any more: `--full` sets it aside (kept a month) and the clone is still whole.
        self._git(["reset", "-q", "--hard", "HEAD~1"], src)
        self._git(["push", "-q", "--force", "origin", "main"], src)
        out = self._gc(src, name, "--full")
        self.assertIn("that no branch or tag reaches", out)
        self.assertEqual(len(self._packs(name)), 1, out)
        cloned("full", 6)
        names = [e["name"] for e in self.client.list_dir(self.rid, f"/{self.base}/{name}")]
        self.assertFalse([n for n in names if "SFConflict" in n], names)

    # -- concurrency ----------------------------------------------------------------
    def test_concurrent_pushers_through_the_log_leave_no_conflict_copies(self):
        url = self._url("fan")
        seed = self._repo("fan_seed")
        self._commit(seed, "a.txt", "seed\n", "seed")
        self._git(["remote", "add", "origin", url], seed)
        self._git(["push", "-q", "origin", "main"], seed)

        n = 5
        clones = []
        for i in range(n):
            d = self.tmp / f"fan_{i}"
            self._git(["clone", "-q", url, str(d)], self.tmp)
            self._git(["config", "user.email", "t@t"], d)
            self._git(["config", "user.name", "T"], d)
            self._git(["checkout", "-q", "-b", f"b{i}"], d)
            self._commit(d, f"n{i}.txt", f"{i}\n", f"b{i}")
            clones.append(d)

        codes: dict[int, int] = {}

        def push(i, d):
            p = subprocess.run(["git", "push", "origin", f"b{i}:b{i}"], cwd=str(d), env=self.env,
                               capture_output=True, text=True, timeout=600)
            codes[i] = p.returncode

        threads = [threading.Thread(target=push, args=(i, d)) for i, d in enumerate(clones)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(sorted(codes.values()), [0] * n, codes)
        listing = self._git(["ls-remote", url], self.tmp).stdout
        heads = [l.split("\t")[1].removeprefix("refs/heads/") for l in listing.splitlines() if "\trefs/heads/" in l]
        self.assertEqual(sorted(heads), sorted(["main"] + [f"b{i}" for i in range(n)]))
        names = [e["name"] for shard in self.client.list_dir(self.rid, f"/{self.base}/fan/log")
                 for e in self.client.list_dir(self.rid, f"/{self.base}/fan/log/{shard['name']}")]
        # The loser of a race for a number leaves its file beside the winner's as "<number> (1)" (measured, PROTOCOL F38): the log skips it.
        plain = sorted(x for x in names if "(" not in x)
        self.assertEqual(plain, [f"{n:010d}" for n in range(len(plain))], names)

    def test_concurrent_push_and_gc_preserve_every_commit(self):
        """Two-writer real-server probe: pushing new commits while gc2 compacts must keep every pushed commit intact."""
        from git_remote_seafile import gc2, repolog

        repo_name = "push_gc_race"
        url = self._url(repo_name)
        repo_path = f"/{self.base}/{repo_name}"
        seed = self._repo(repo_name)
        self._commit(seed, "a.txt", "0\n", "c0")
        self._git(["remote", "add", "origin", url], seed)
        self._git(["push", "-q", "origin", "main"], seed)

        done_pushing = threading.Event()
        push_errors: list[str] = []
        gc_errors: list[str] = []
        last_sha: list[str] = []

        def writer() -> None:
            try:
                for i in range(1, 4):
                    self._commit(seed, "a.txt", f"{i}\n", f"c{i}")
                    p = subprocess.run(["git", "push", "origin", "main"], cwd=str(seed), env=self.env,
                                       capture_output=True, text=True, timeout=600)
                    if p.returncode != 0:
                        push_errors.append(f"push {i} rc={p.returncode}: {p.stderr}")
                        return
                last_sha.append(self._git(["rev-parse", "HEAD"], seed).stdout.strip())
            except Exception as exc:  # noqa: BLE001
                push_errors.append(repr(exc))
            finally:
                done_pushing.set()

        def cleaner() -> None:
            while not done_pushing.is_set():
                try:
                    gc2.gc(self.client, self.rid, repo_path, threshold=2)
                except repolog.OutcomeUnknown:
                    pass
                except Exception as exc:  # noqa: BLE001
                    gc_errors.append(repr(exc))
                    return

        tw = threading.Thread(target=writer)
        tg = threading.Thread(target=cleaner)
        tw.start()
        tg.start()
        tw.join()
        tg.join()

        self.assertEqual(push_errors, [], push_errors)
        self.assertEqual(gc_errors, [], gc_errors)
        self.assertEqual(len(last_sha), 1)
        fresh = self.tmp / f"{repo_name}_clone"
        self._git(["clone", "-q", url, str(fresh)], self.tmp)
        self.assertEqual(self._git(["rev-parse", "HEAD"], fresh).stdout.strip(), last_sha[0])
        self._git(["fsck", "--full"], fresh)

    def test_concurrent_same_path_uploads_report_success_and_leave_conflict_copies(self):
        """The reason the lock exists, observed rather than assumed."""
        from git_remote_seafile.client import SeafileClient

        base = f"/{self.base}/race"
        self.client.mkdir_p(self.rid, base)
        results: dict[int, str] = {}

        def writer(i):
            try:
                SeafileClient(server_url=self.client.server_url).upload_file(
                    self.rid, base, "ref", f"writer-{i}\n".encode(), replace=True
                )
                results[i] = "ok"
            except Exception as ex:  # noqa: BLE001
                results[i] = f"ERR {ex}"

        threads = [threading.Thread(target=writer, args=(i,)) for i in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(set(results.values()), {"ok"}, results)
        names = [e["name"] for e in self.client.list_dir(self.rid, base)]
        self.assertIn("ref", names)
        copies = [n for n in names if "SFConflict" in n]
        self.assertTrue(
            copies,
            "expected Seafile to keep conflict copies of simultaneous writes; if this server no "
            "longer does, the lock's reason to exist has changed -- update DESIGN.md section 3.3",
        )
        final = self.client.get_file_bytes(self.rid, base + "/ref")
        self.assertTrue(final.startswith(b"writer-"))

    def test_conflict_copies_of_a_dotted_ref_name_are_recognised(self):
        """Measured: Seafile names the loser ``<name> (SFConflict <user> <date>).<last ext>``.

        0.9.1 listed "the conflict-copy warning missed refs with a dot" as fixed
        on the strength of two reviews' inference; this is the measurement, and
        it is why ``conflict_copies_of`` has to match whatever the server does.
        """
        from git_remote_seafile.client import SeafileClient
        from git_remote_seafile.refs import conflict_copies_of

        base = f"/{self.base}/dotted"
        self.client.mkdir_p(self.rid, base)

        def writer(i):
            SeafileClient(server_url=self.client.server_url).upload_file(
                self.rid, base, "v1.0.0", f"w{i}\n".encode(), replace=True
            )

        threads = [threading.Thread(target=writer, args=(i,)) for i in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        entries = self.client.list_dir(self.rid, base)
        copies = [e["name"] for e in entries if "SFConflict" in e["name"]]
        self.assertTrue(copies, "no conflict copies were produced")
        self.assertEqual(sorted(conflict_copies_of(entries, "v1.0.0")), sorted(copies))

    def test_the_conflict_walk_finds_the_copies_a_real_server_made(self):
        """The doctor's conflict walk against the real thing (ROADMAP S14)."""
        from git_remote_seafile import diagnose

        race = f"/{self.base}/doctor-race"
        self.client.mkdir_p(self.rid, race)
        from git_remote_seafile.client import SeafileClient

        def writer(i):
            SeafileClient(server_url=self.client.server_url).upload_file(
                self.rid, race, "main", f"w{i}\n".encode(), replace=True
            )

        threads = [threading.Thread(target=writer, args=(i,)) for i in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        found, _capped = diagnose.find_conflict_copies(self.client, self.rid, race)
        self.assertTrue(found, "no conflict copy was found under a directory that has them")
        self.assertTrue(all("SFConflict" in name for name in found), found)

    def test_the_snapshot_tools_link_probe_measures_and_leaves_nothing_behind(self):
        """``probe_link`` uploads four 8 MiB files (one, then three at once) and deletes them.

        The stub cannot say what a real upload costs or whether a delete leaves a
        trace.  Measured here: the rates are positive and in the neighbourhood of
        what DESIGN/PAYLOAD record (one stream ~32 MiB/s, three ~53 MiB/s on the
        authors' server -- a different link may differ), the store is reported as
        not in use, and the probe's directory listing is empty afterwards.
        """
        sys.path.insert(0, str(_ROOT / "tools"))
        import seafile_snapshot as snap

        remote = self._url("probe-vault")
        result = snap.probe_link(remote)
        self.assertIsNotNone(result, "the probe could not run against the real server")
        self.assertFalse(result["in_use"])
        self.assertGreater(result["single"], 0)
        self.assertGreater(result["upload"], 0)
        left = self.client.list_dir(self.rid, f"/{self.base}/probe-vault/payload2")
        self.assertEqual([e["name"] for e in left], [], "the probe left files behind")
        print(f"\nprobe: one stream {result['single']:.1f} MiB/s, "
              f"{snap._PROBE_STREAMS} at once {result['upload']:.1f} MiB/s -> "
              f"cut-off {snap.tuned_ratio(48.0, result['upload'], result['single']):.2f} "
              "at 48 MiB/s deflate")

        # a store that already holds an object is reported as in use, uploading nothing
        self.client.mkdir_p(self.rid, f"/{self.base}/probe-vault/payload2/ab")
        again = snap.probe_link(remote)
        self.assertEqual(again, {"in_use": True})

    # -- the snapshot tool's payload store ----------------------------------------
    def _snap(self, *argv):
        """``git seafile-snapshot`` in-process, finding the helper and the server as a user's would."""
        from unittest.mock import patch

        sys.path.insert(0, str(_ROOT / "tools"))
        import seafile_snapshot as snap

        with patch.dict(os.environ, self.env):
            return snap.main([str(a) for a in argv])

    def _objects(self, name):
        """Every payload object the vault ``name`` holds on the server, as ``{sha: size}``."""
        root = f"/{self.base}/{name}/payload2"
        found = {}
        for sub in self.client.list_dir(self.rid, root):
            for entry in self.client.list_dir(self.rid, f"{root}/{sub['name']}"):
                found[entry["name"]] = entry["size"]
        return found

    @staticmethod
    def _tree(root):
        import hashlib

        return {
            p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(root.rglob("*"))
            if p.is_file() and not {".git", ".seafile-payload"} & set(p.relative_to(root).parts)
        }

    def _payload_source(self, name):
        src = self.tmp / name
        (src / "sub").mkdir(parents=True)
        (src / ".gitignore").write_bytes(b"*.bin\n")
        (src / "small.txt").write_bytes(b"small\n")
        big = os.urandom(3 * 1024 * 1024)
        (src / "big1.bin").write_bytes(big)
        (src / "sub" / "same-as-big1.bin").write_bytes(big)     # one object, two paths
        (src / "sub" / "big2.bin").write_bytes(os.urandom(5 * 1024 * 1024))
        self._git(["init", "-q", "-b", "main", "."], src)
        self._git(["config", "user.email", "t@t"], src)
        self._git(["config", "user.name", "T"], src)
        self._git(["add", ".gitignore", "small.txt"], src)
        self._git(["commit", "-q", "-m", "init"], src)
        return src

    def test_a_payload_snapshot_restores_byte_for_byte_and_is_found_whole_by_verify(self):
        """Payload mode against the real server: the object store, the manifest, a restore.

        What the stub cannot say is whether 3-5 MiB bodies, two-level object
        directories and the git push of the manifest behave the same on the
        real thing.  Two paths with one content must be one object.
        """
        src = self._payload_source("payload_src")
        vault, remote = self.tmp / "payload_vault", self._url("pvault")
        self._git(["init", "-q", str(vault)], self.tmp)
        self._git(["symbolic-ref", "HEAD", "refs/heads/snapshot"], vault)
        self._git(["config", "snapshot.payload", "1000000"], vault)
        args = (src, "--vault", vault, "--remote", remote)
        self.assertEqual(self._snap(*args), 0)
        stored = self._objects("pvault")
        self.assertEqual(len(stored), 2, stored)
        self.assertEqual(sorted(stored.values()), [3 * 1024 * 1024, 5 * 1024 * 1024])

        into = self.tmp / "payload_restored"
        self.assertEqual(self._snap("restore", "--remote", remote, "--into", into), 0)
        self.assertEqual(self._tree(into), self._tree(src))
        self.assertEqual(self._snap("payload", "verify", "all", "--remote", remote), 0)

        # An unchanged payload uploads nothing: a second run adds no object.
        (src / "small.txt").write_bytes(b"changed\n")
        self.assertEqual(self._snap(*args), 0)
        self.assertEqual(self._objects("pvault"), stored)
        again = self.tmp / "payload_restored_again"
        self.assertEqual(self._snap("restore", "--remote", remote, "--into", again), 0)
        self.assertEqual((again / "small.txt").read_bytes(), b"changed\n")

    def test_payload_gc_takes_the_unreferenced_object_out_of_use_and_gc_deletes_it_a_month_later(self):
        """The cleanup is one log entry that deletes nothing; `gc` deletes the file a month later (on the server's time).

        The scratch library is the only place this may run (AGENTS.md).  The month is moved forward in the test: `gc2.forget` takes the time as an
        argument, which is all waiting is."""
        import hashlib

        from git_remote_seafile import gc2, payload2, repolog

        src = self._payload_source("gc_src")
        vault, remote = self.tmp / "gc_vault", self._url("gcvault")
        self._git(["init", "-q", str(vault)], self.tmp)
        self._git(["symbolic-ref", "HEAD", "refs/heads/snapshot"], vault)
        self._git(["config", "snapshot.payload", "1000000"], vault)
        self.assertEqual(self._snap(
            src, "--vault", vault, "--remote", remote), 0)
        kept = self._objects("gcvault")
        self.assertEqual(len(kept), 2)

        # An object the repository's index lists and no snapshot names.
        repo = f"/{self.base}/gcvault"
        orphan = os.urandom(2048)
        sha = hashlib.sha256(orphan).hexdigest()
        name = f"{sha}-0-0badc0de"
        folder = f"{repo}/payload2/{sha[:2]}"
        self.client.mkdir_p(self.rid, folder)
        self.client.upload_file(self.rid, folder, name, orphan, replace=False)
        listed = payload2.write_index(self.client, self.rid, repo, 0, [name])
        repolog.commit(self.client, self.rid, repo, lambda state: repolog.State(**{**state.__dict__, "indexes": state.indexes + (listed,)}), started_from=None)

        gc = ("payload", "gc", "--remote", remote, "--payload-delete", "--vault", str(vault))

        def names():
            return [e["name"] for e in self.client.list_dir(self.rid, folder)]

        self.assertEqual(self._snap(*gc), 0)
        self.assertIn(name, names(), "the cleanup deletes nothing: the file stays until `gc` forgets it")
        report = gc2.Report()
        gc2.forget(self.client, self.rid, repo, report, now=self.client.get_server_time() + 10 * 86400)
        self.assertIn(name, names(), "ten days is not a month")
        gc2.forget(self.client, self.rid, repo, report, now=self.client.get_server_time() + 31 * 86400)
        self.assertNotIn(name, names())
        self.assertEqual(self._objects("gcvault"), kept)

        # A referenced object taken out of use by hand: a restore reads the retired copy.
        used = sorted(kept)[0]
        used_sha = used.split("-")[0]
        head = repolog.read_head(self.client, self.rid, repo)
        listing = payload2.read_listing(self.client, self.rid, repo, head.state.indexes)
        others = sorted({n for ns in listing.names.values() for n in ns} - {used})
        from git_remote_seafile import lists2
        index = payload2.write_index(self.client, self.rid, repo, head.top + 1, others)
        removed = lists2.write_list(self.client, self.rid, repo, "removed", head.top + 1, [f"payload2/{used_sha[:2]}/{used}"])
        repolog.commit(self.client, self.rid, repo, lambda state: repolog.State(**{**state.__dict__, "indexes": (index,),
                       "retired": state.retired + (repolog.Retired(removed[0], removed[1], "removed", head.top + 1),)}), started_from=None)
        into = self.tmp / "gc_restored"
        self.assertEqual(self._snap("restore", "--remote", remote, "--into", into), 0)
        self.assertEqual(self._tree(into), self._tree(src))


class _RealServerFixture(unittest.TestCase):
    """The credentials, a scratch folder and a helper environment; no tests of its own.

    ``RealServerTests`` defines tests and so may not be a base class (the parallel
    runner schedules by class and would run them twice).  The classes below need the
    same few lines and add their own gates.
    """

    @classmethod
    def setUpClass(cls):
        from git_remote_seafile.client import SeafileClient

        cls.client = SeafileClient()
        cls.rid = cls.client.get_repo_id(_LIBRARY)
        cls.base = "grs-realserver-" + time.strftime("%Y%m%d%H%M%S") + f"-{os.getpid()}"
        cls.tmp = Path(tempfile.mkdtemp(prefix="grs-real-"))
        try:
            cls.env = _helper_env(cls.tmp, cls.client.server_url, cls.base)
        except BaseException:
            # unittest does not call tearDownClass when setUpClass raises.
            remove_tree(cls.tmp)
            raise

    @classmethod
    def tearDownClass(cls):
        url = (
            f"{cls.client.server_url}/api2/repos/{cls.rid}/file/"
            f"?p={quote('/' + cls.base, safe='/')}"
        )
        try:
            cls.client.session.delete(url, timeout=120)
        finally:
            remove_tree(cls.tmp)

    def _git(self, args, cwd, check=True):
        p = subprocess.run(["git", *args], cwd=str(cwd), env=self.env,
                           capture_output=True, text=True, timeout=1800)
        if check and p.returncode != 0:
            self.fail(f"git {' '.join(args)} rc={p.returncode}\n{p.stdout}\n{p.stderr}")
        return p


@unittest.skipUnless(_LIBRARY, "set SEAFILE_TEST_LIBRARY to a scratch library to run against a real server")
class ServerContractTests(ServerContract, _RealServerFixture):
    """``tests/server_contract.py`` against the real server: the promises the stub makes (ROOT_CLASSES.md class F)."""

    def setUp(self):
        self.folder = f"/{self.base}/contract-{os.urandom(3).hex()}"
        self.client.mkdir_p(self.rid, self.folder)


@unittest.skipUnless(
    _LIBRARY and os.environ.get("SEAFILE_TEST_ALLOW_LIBRARY_CREATE") == "1",
    "set SEAFILE_TEST_LIBRARY and SEAFILE_TEST_ALLOW_LIBRARY_CREATE=1: this test creates and deletes a "
    "whole library on the account, which the other tests (one folder in a scratch library) never do",
)
class LibraryCreationTests(_RealServerFixture):
    """``doctor --create-library`` against a real server, and the cleanup of what it made.

    The container workflow sets the opt-in (the container is thrown away). Against a server
    that holds anything real, the delete below is guarded to the one library this test
    created: its name must carry the test's prefix and be unique, and it may hold nothing
    but the empty probe folder doctor wrote.
    """

    PREFIX = "grs-create-"

    def _libraries_named(self, name):
        resp = self.client.session.get(f"{self.client.server_url}/api2/repos/", timeout=60)
        self.assertEqual(resp.status_code, 200, resp.text[:200])
        return [r for r in resp.json() if isinstance(r, dict) and r.get("name") == name]

    def _delete_only_what_this_test_created(self, name):
        if not name.startswith(self.PREFIX) or len(name) != len(self.PREFIX) + 8:
            self.fail(f"refusing to delete a library called {name!r}")
        found = self._libraries_named(name)
        if not found:
            return
        self.assertEqual(len(found), 1, f"{len(found)} libraries are called {name!r}; deleting none")
        rid = found[0]["id"]
        top = {e.get("name") for e in self.client.list_dir(rid, "/")}
        self.assertLessEqual(top, {"probe"}, f"{name!r} holds {top}, which this test did not put there")
        self.client.session.delete(f"{self.client.server_url}/api2/repos/{rid}/", timeout=120)

    def test_doctor_create_library_makes_an_unencrypted_library_with_a_short_history(self):
        import secrets

        from e2e_harness import run_helper

        name = self.PREFIX + secrets.token_hex(4)
        self.addCleanup(self._delete_only_what_this_test_created, name)
        proc = run_helper(["doctor", f"seafile://{name}/probe", "--create-library"],
                          self.tmp, self.env, check=False)
        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 0, output)
        self.assertIn(f"created library '{name}', keeping 30 days of history", output)
        self.assertIn("can write and delete", output)

        found = self._libraries_named(name)
        self.assertEqual(len(found), 1)
        self.assertFalse(found[0].get("encrypted"), "the library must be unencrypted")
        self.assertEqual(self.client.get_history_limit(found[0]["id"]), 30)

        # A second run finds it and does not create another.
        again = run_helper(["doctor", f"seafile://{name}/probe", "--create-library"],
                           self.tmp, self.env, check=False)
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertNotIn("created library", again.stdout)
        self.assertEqual(len(self._libraries_named(name)), 1)

    def test_the_cleanup_refuses_a_library_it_did_not_create(self):
        with self.assertRaises(AssertionError):
            self._delete_only_what_this_test_created("Documents")
        with self.assertRaises(AssertionError):
            self._delete_only_what_this_test_created(self.PREFIX + "toolongforthis")


@unittest.skipUnless(
    _LIBRARY and os.environ.get("SEAFILE_TEST_BODY_LIMIT_MIB"),
    "set SEAFILE_TEST_LIBRARY and SEAFILE_TEST_BODY_LIMIT_MIB to the proxy's client_max_body_size "
    "(the container workflow does, after lowering nginx's)",
)
class ProxyBodyLimitTests(_RealServerFixture):
    """A real ``git push`` through a real proxy's request-size limit (the 0.9.19 pack split).

    The stub's ``max_upload`` fault answers 413 the way nginx does; this is the check that a
    real nginx in front of a real Seafile agrees: the push is refused, rebuilt in smaller
    packs, and arrives whole.
    """

    MIB = 1024 * 1024

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.limit = int(os.environ["SEAFILE_TEST_BODY_LIMIT_MIB"]) * cls.MIB

    def _repo(self, name):
        path = self.tmp / name
        path.mkdir()
        self._git(["init", "-q", "-b", "main", "."], path)
        self._git(["config", "user.email", "t@t"], path)
        self._git(["config", "user.name", "T"], path)
        self._git(["config", "core.autocrlf", "false"], path)
        return path

    def _add_random(self, repo, prefix, count, size):
        import hashlib

        made = {}
        for n in range(count):
            data = os.urandom(size)
            name = f"{prefix}{n}.bin"
            (repo / name).write_bytes(data)
            made[name] = hashlib.sha256(data).hexdigest()
            self._git(["add", "--", name], repo)
        self._git(["commit", "-q", "-m", f"add {prefix}"], repo)
        return made

    def _pack_sizes(self, name):
        listing = self.client.list_dir(self.rid, f"/{self.base}/{name}/objects/pack2")
        return {e["name"]: e["size"] for e in listing if e.get("name", "").endswith(".pack")}

    def test_a_push_larger_than_the_proxy_limit_arrives_whole_in_smaller_packs(self):
        import hashlib

        name = "split"
        repo = self._repo("src_split")
        # Twice the limit in incompressible bytes: one pack of it cannot get through.
        count = 6
        size = int(self.limit * 2 / count)
        made = self._add_random(repo, "big", count, size)
        self._git(["remote", "add", "origin", f"seafile://{_LIBRARY}/{self.base}/{name}"], repo)

        proc = self._git(["push", "-u", "origin", "main"], repo)
        # Kept in the log: which refusal a real nginx produces (a 413, or a closed connection)
        # decides whether the working cap is remembered, and a pass says neither.
        sys.stderr.write("\n--- push stderr ---\n" + proc.stderr + "--- end ---\n")

        self.assertIn("the server refused an upload of", proc.stderr)
        self.assertIn("Notice: this push went through in packs of at most", proc.stderr)
        sizes = self._pack_sizes(name)
        self.assertGreaterEqual(len(sizes), 2, sizes)
        self.assertTrue(all(sz <= self.limit for sz in sizes.values()),
                        f"a pack larger than the proxy limit ({self.limit}) is on the server: {sizes}")

        dst = self.tmp / "clone_split"
        self._git(["clone", f"seafile://{_LIBRARY}/{self.base}/{name}", str(dst)], self.tmp)
        for fname, digest in made.items():
            self.assertEqual(hashlib.sha256((dst / fname).read_bytes()).hexdigest(), digest, fname)

        # After an explicit 413 the working cap is kept, and the next push starts from it.
        remembered = self._git(["config", "--local", "--get", "seafile.gcmaxpackmib"], repo, check=False)
        if remembered.returncode == 0:
            self.assertLess(int(remembered.stdout.strip()) * self.MIB, self.limit + 1)
            self._add_random(repo, "more", 3, size)
            second = self._git(["push", "origin", "main"], repo)
            self.assertNotIn("refused an upload", second.stderr)


_SECOND_TOKEN = os.environ.get("SEAFILE_TEST_SECOND_TOKEN", "").strip()
_SECOND_EMAIL = os.environ.get("SEAFILE_TEST_SECOND_EMAIL", "").strip()


@unittest.skipUnless(
    _LIBRARY and _SECOND_TOKEN and _SECOND_EMAIL,
    "set SEAFILE_TEST_LIBRARY, SEAFILE_TEST_SECOND_TOKEN and SEAFILE_TEST_SECOND_EMAIL (a second "
    "account on the same server; the container workflow creates one)",
)
class SharedUserTests(_RealServerFixture):
    """A second account: sub-folder permissions, groups, and two first pushes at once.

    The scratch library is shared with the second account read-write (unless it already is,
    in which case the share is left as found), and on Professional each folder under
    ``<base>/rules`` gets one folder permission (``/api2/repos/<id>/user-folder-perm/``, a
    Pro feature; a share of the sub-folder with a lesser permission does *not* restrict a
    user who has the library read-write, measured on Pro 13.0.29).  On Seafile Pro a file read under a missing folder answers 403
    whatever the permissions (issue 6), so these are the cases where "missing" and "denied"
    look alike from the file read and only the listing tells them apart: a push must work
    where the rules allow it and fail loudly, naming the 403, where they do not.

    The group cases create a group, a library and (on Pro) a department, so they also need
    ``SEAFILE_TEST_ALLOW_LIBRARY_CREATE=1``; everything they make is removed.
    """

    RULES = ("r", "rw", "preview", "cloud-edit", "invisible")

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env2 = dict(cls.env)
        cls.env2["SEAFILE_SERVER"] = cls.client.server_url
        cls.env2["SEAFILE_TOKEN"] = _SECOND_TOKEN
        cls._rules: list[str] = []
        # Folder permissions are a Pro feature.  Ask the edition rather than read
        # the endpoint's status: CE 13.0 answers it 403 "Permission denied.", the
        # same body as a real refusal (measured in the CE container, first run of
        # realserver.yml), so a status cannot tell "no such feature" from "denied".
        cls._rules_supported = _server_is_pro(cls.client)
        cls._made_library_share = False
        try:
            existing = cls._admin("GET", f"/api2/repos/{cls.rid}/dir/shared_items/",
                                  params={"p": "/", "share_type": "user"})
            shared = existing.status_code == 200 and any(
                (s.get("user_info") or {}).get("name") == _SECOND_EMAIL for s in existing.json()
            )
            if not shared:
                cls._share("/", "rw")
                cls._made_library_share = True
            for perm in cls.RULES + ("none",):
                folder = f"/{cls.base}/rules/{perm}"
                cls.client.mkdir_p(cls.rid, folder)
                if perm != "none" and cls._rules_supported:
                    cls._rule(folder, perm)
            _require_the_same_server(cls.env2, cls.tmp, cls.client.server_url)
        except BaseException:
            cls.tearDownClass()
            raise

    @classmethod
    def tearDownClass(cls):
        try:
            for folder in getattr(cls, "_rules", []):
                cls._admin("DELETE", f"/api2/repos/{cls.rid}/user-folder-perm/",
                           data={"user_email": _SECOND_EMAIL, "folder_path": folder})
            if getattr(cls, "_made_library_share", False):
                cls._admin("DELETE", f"/api2/repos/{cls.rid}/dir/shared_items/",
                           params={"p": "/", "share_type": "user", "username": _SECOND_EMAIL})
        finally:
            super().tearDownClass()

    # -- helpers --------------------------------------------------------------
    @classmethod
    def _admin(cls, method, path, **kw):
        return cls.client.session.request(method, cls.client.server_url + path, timeout=120, **kw)

    @classmethod
    def _share(cls, path, permission, repo_id=None):
        resp = cls._admin(
            "PUT", f"/api2/repos/{repo_id or cls.rid}/dir/shared_items/", params={"p": path},
            data={"share_type": "user", "username": _SECOND_EMAIL, "permission": permission},
        )
        if resp.status_code != 200 or resp.json().get("failed"):
            raise AssertionError(f"sharing {path} as {permission!r} failed: {resp.status_code} "
                                 f"{resp.text[:300]}")

    @classmethod
    def _rule(cls, folder, permission):
        """A folder permission for the second account (Pro only; setUpClass asks the edition).

        A 404 is still read as "no folder permissions here", for a server whose
        features list says Pro but whose route is missing."""
        resp = cls._admin("POST", f"/api2/repos/{cls.rid}/user-folder-perm/",
                          data={"user_email": _SECOND_EMAIL, "folder_path": folder,
                                "permission": permission})
        if resp.status_code == 404:
            cls._rules_supported = False
            return
        if resp.status_code != 200 or resp.json().get("failed"):
            raise AssertionError(f"folder permission {permission!r} on {folder} failed: "
                                 f"{resp.status_code} {resp.text[:300]}")
        cls._rules.append(folder)

    def _new_repo(self, name, content):
        path = self.tmp / name
        path.mkdir()
        for args in (["init", "-q", "-b", "main", "."], ["config", "user.email", "t@t"],
                     ["config", "user.name", "T"], ["config", "core.autocrlf", "false"]):
            self._git(args, path)
        (path / "a.txt").write_text(content)
        self._git(["add", "a.txt"], path)
        self._git(["commit", "-q", "-m", content.strip()], path)
        return path

    def _as(self, env, args, cwd):
        return subprocess.run(["git", *args], cwd=str(cwd), env=env, capture_output=True,
                              text=True, timeout=1800)

    def _round_trip(self, env, url, tag):
        """First push, clone, second push, fetch: the whole first-use path for one account."""
        src = self._new_repo(f"src_{tag}", f"{tag}\n")
        push = self._as(env, ["push", url, "main"], src)
        self.assertEqual(push.returncode, 0, f"{tag}: first push\n{push.stdout}{push.stderr}")
        dst = self.tmp / f"clone_{tag}"
        clone = self._as(env, ["clone", "-q", url, str(dst)], self.tmp)
        self.assertEqual(clone.returncode, 0, f"{tag}: clone\n{clone.stderr}")
        (src / "b.txt").write_text("two\n")
        self._git(["add", "b.txt"], src)
        self._git(["commit", "-q", "-m", "two"], src)
        second = self._as(env, ["push", url, "main"], src)
        self.assertEqual(second.returncode, 0, f"{tag}: second push\n{second.stderr}")
        fetch = self._as(env, ["pull", "-q", "--ff-only", url, "main"], dst)
        self.assertEqual(fetch.returncode, 0, f"{tag}: pull\n{fetch.stderr}")
        self.assertTrue((dst / "b.txt").is_file(), tag)

    # -- tests ----------------------------------------------------------------
    def test_measure_what_an_invisible_rule_shows_the_account(self):
        """ROADMAP B2, a measurement: does a Pro ``invisible`` folder rule hide the folder
        from the account's listing of its parent?  If it does, a ``gc`` or
        ``--payload-delete`` by that account would read refs under it as absent; the
        answer decides whether those refuse for an account that is not the owner.
        It records what the server does (the ``MEASURED`` line in the log) and fails only
        on an answer that is neither of the two shapes the decision is written for."""
        if not self._rules_supported:
            self.skipTest("no folder permissions on this server (user-folder-perm is Pro only)")
        from git_remote_seafile.client import SeafileAPIError, SeafileClient

        second = SeafileClient(server_url=self.client.server_url, token=_SECOND_TOKEN)
        parent = f"/{self.base}/rules"
        listed = sorted(str(e.get("name")) for e in second.list_dir(self.rid, parent))
        try:
            inside = f"lists ({len(second.list_dir(self.rid, parent + '/invisible'))} entries)"
        except SeafileAPIError as ex:
            inside = f"refused ({str(ex)[:120]})"
        hidden = "invisible" not in listed
        print(f"\nMEASURED (B2, {self._edition()}): the parent listing "
              f"{'omits' if hidden else 'shows'} the invisible folder; the folder itself {inside}; "
              f"the account sees {listed}", flush=True)
        self.assertIn("rw", listed, "the account must see a folder it may write")
        # The refusal B2 led to rests on the server naming the library's owner
        # (``/api2/repos/<id>/``) and the account: the owner is not at risk, the
        # second account is.
        self.assertIsNone(self.client.hidden_history_risk(self.rid))
        self.assertIn("is not the library's owner", second.hidden_history_risk(self.rid) or "")
        if not hidden:
            self.assertTrue(inside.startswith("refused"),
                            "an invisible folder that is listed must at least refuse its contents")

    @classmethod
    def _edition(cls) -> str:
        info = _server_info(cls.client)
        return f"{'Pro' if _server_is_pro(cls.client) else 'CE'} {info.get('version', '?')}"

    def test_a_shared_user_pushes_where_the_rules_allow_and_is_refused_loudly_elsewhere(self):
        if not self._rules_supported:
            self.skipTest("no folder permissions on this server (user-folder-perm is Pro only)")
        for perm in self.RULES + ("none",):
            with self.subTest(rule=perm):
                url = f"seafile://{_LIBRARY}/{self.base}/rules/{perm}/grs/repo"
                if perm in ("rw", "none"):
                    self._round_trip(self.env2, url, f"rule_{perm.replace('-', '_')}")
                    continue
                src = self._new_repo(f"src_denied_{perm.replace('-', '_')}", f"{perm}\n")
                push = self._as(self.env2, ["push", url, "main"], src)
                out = push.stdout + push.stderr
                self.assertNotEqual(push.returncode, 0, f"{perm}: the push must be refused\n{out}")
                self.assertIn("HTTP 403", out, f"{perm}: the refusal must name the server's answer")
                self.assertIn("This account may not", out,
                              f"{perm}: the refusal must point at the permissions, not the lock")
                listed = self.client.list_dir(self.rid, f"/{self.base}/rules/{perm}")
                self.assertNotIn("grs", [e["name"] for e in listed],
                                 f"{perm}: a refused push must leave nothing in the folder")

    def test_a_shared_user_reading_a_repository_under_a_rule_never_gets_an_empty_one(self):
        """The read side of the rules.  The owner pushes into every rule folder; the second
        account then clones it.  What each rule lets it read is recorded (``MEASURED``); the
        invariant is the issue-6 shape on the read path: a refusal must never come back as
        success with an empty repository (a "missing" answer read as "nothing there"), and a
        clone that does succeed holds the owner's commit.  Where the rule allows reading but
        not writing (``r``), a push by the second account is refused and moves no ref."""
        if not self._rules_supported:
            self.skipTest("no folder permissions on this server (user-folder-perm is Pro only)")
        seen = []
        for perm in self.RULES + ("none",):
            with self.subTest(rule=perm):
                tag = perm.replace("-", "_")
                url = f"seafile://{_LIBRARY}/{self.base}/rules/{perm}/grs-read/repo"
                src = self._new_repo(f"src_read_{tag}", f"read {perm}\n")
                pushed = self._as(self.env, ["push", url, "main"], src)
                self.assertEqual(pushed.returncode, 0, f"{perm}: the owner's push\n{pushed.stderr}")
                tip = self._git(["rev-parse", "HEAD"], src).stdout.strip()
                dst = self.tmp / f"read_clone_{tag}"
                clone = self._as(self.env2, ["clone", "-q", url, str(dst)], self.tmp)
                out = clone.stdout + clone.stderr
                seen.append(f"{perm}={'ok' if clone.returncode == 0 else 'refused'}")
                self.assertNotIn("empty repository", out,
                                 f"{perm}: a refused read came back as an empty repository\n{out}")
                if clone.returncode == 0:
                    self.assertEqual(self._git(["rev-parse", "HEAD"], dst).stdout.strip(), tip, perm)
                else:
                    self.assertTrue("HTTP 403" in out or "HTTP 404" in out or "denied" in out.lower(),
                                    f"{perm}: the refusal must name the server's answer\n{out}")
                if perm == "r" and clone.returncode == 0:
                    (dst / "b.txt").write_text("two\n")
                    self._git(["add", "b.txt"], dst)
                    self._git(["-c", "user.email=t@t", "-c", "user.name=T", "commit", "-q", "-m", "two"], dst)
                    refused = self._as(self.env2, ["push", "origin", "main"], dst)
                    self.assertNotEqual(refused.returncode, 0, refused.stdout + refused.stderr)
                    self.assertIn("HTTP 403", refused.stdout + refused.stderr)
                    heads = self._git(["ls-remote", url], self.tmp).stdout
                    self.assertIn(tip, heads, "a refused push moved the ref")
        print(f"\nMEASURED (read rules, {self._edition()}): a second account's clone: {', '.join(seen)}",
              flush=True)

    def test_two_accounts_pushing_first_to_one_new_path_leave_one_history_and_no_copies(self):
        from git_remote_seafile import fence2, numbering

        for rnd in range(3):
            with self.subTest(round=rnd):
                path = f"{self.base}/race{rnd}/repo"
                url = f"seafile://{_LIBRARY}/{path}"
                repos = {"owner": (self.env, self._new_repo(f"race{rnd}_owner", f"owner {rnd}\n")),
                         "second": (self.env2, self._new_repo(f"race{rnd}_second", f"second {rnd}\n"))}
                results: dict[str, subprocess.CompletedProcess] = {}

                def push(who, env, repo, url=url, results=results):
                    results[who] = self._as(env, ["push", url, "main"], repo)

                threads = [threading.Thread(target=push, args=(w, e, r)) for w, (e, r) in repos.items()]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()
                codes = {w: p.returncode for w, p in results.items()}
                self.assertEqual(sorted(codes.values()), [0, 1],
                                 f"exactly one first push wins: {codes}\n" +
                                 "\n".join(p.stderr for p in results.values()))
                loser = next(p for p in results.values() if p.returncode)
                self.assertIn("rejected", loser.stdout + loser.stderr)
                dst = self.tmp / f"race{rnd}_clone"
                self._git(["clone", "-q", url, str(dst)], self.tmp)
                self._git(["fsck", "--strict"], dst)
                # Inside the repository no copy may stay: its folders are the helper's
                # own, so a copy of one is removed.
                names = [e["name"] for e in self.client.list_dir(self.rid, "/" + path)]
                # Two first pushers that make the folder `log` at the same moment leave `log (1)`: nobody's name, and it must hold nothing
                # (the loser's entry goes to the plain `log`, where it is read back).  It is clutter, not damage (EDGE_CASES.md section 11).
                copies = [n for n in names if " (" in n or "SFConflict" in n]
                for copy in copies:
                    if numbering.is_numbered_copy(fence2.LOCK_FILE, copy):
                        # Both pushers write the fixed lock file that keeps older versions out, and Seafile numbers the second (W192).
                        # Nothing reads the copy; it is accepted only with exactly those bytes.
                        self.assertEqual(self.client.get_file_bytes(self.rid, f"/{path}/{copy}"), fence2.LOCK_BODY, f"{copy} is not the lock file's twin: {names}")
                        continue
                    if not numbering.is_numbered_copy(".git-lock.d", copy):
                        self.assertRegex(copy, r"^(log|objects|lists2|payload2|refs) \(\d+\)$", f"a copy of something that is not a folder of the log: {names}")
                    self.assertEqual(self.client.list_dir(self.rid, f"/{path}/{copy}"), [], f"{copy} holds files")
                # Above it the folders are the ones a person named (`repo`, `race<N>`),
                # and a copy of one is named and left, not removed (the maintainer's
                # review of 0fca23d).  A simultaneous mkdir leaves `repo (1)` in
                # `race<N>` and `race<N> (1)` in the base, which a listing of the
                # repository alone never sees (review 4f1cdd4, glm-5.3 G4.2): each such
                # copy must be empty and named in a push's warning.
                # Only this round's folders: the base also holds the copies an earlier
                # round left and named (round 1 found round 0's `race0 (1)`, Pro, the
                # third realserver.yml run).
                said = "".join(p.stderr for p in results.values())
                for folder, made in ((f"{self.base}/race{rnd}", "repo"), (self.base, f"race{rnd}")):
                    for entry in self.client.list_dir(self.rid, "/" + folder):
                        name = entry["name"]
                        self.assertNotIn("SFConflict", name, f"/{folder}: {name}")
                        if not name.startswith(f"{made} ("):
                            continue
                        copy = f"/{folder}/{name}"
                        self.assertEqual(self.client.list_dir(self.rid, copy), [],
                                         f"{copy} is not empty")
                        self.assertIn(copy, said, f"{copy} was left without a warning")

    def _require_library_create(self):
        if os.environ.get("SEAFILE_TEST_ALLOW_LIBRARY_CREATE") != "1":
            self.skipTest("creates a group and a library: set SEAFILE_TEST_ALLOW_LIBRARY_CREATE=1")

    def _new_group(self, name):
        resp = self._admin("POST", "/api/v2.1/groups/", data={"name": name})
        self.assertEqual(resp.status_code, 201, resp.text[:300])
        gid = resp.json()["id"]
        self.addCleanup(self._admin, "DELETE", f"/api/v2.1/groups/{gid}/")
        resp = self._admin("POST", f"/api/v2.1/groups/{gid}/members/", data={"email": _SECOND_EMAIL})
        self.assertEqual(resp.status_code, 201, resp.text[:300])
        return gid

    def test_a_library_shared_to_a_group_works_for_a_member(self):
        import secrets

        self._require_library_create()
        name = "grs-group-" + secrets.token_hex(4)
        gid = self._new_group(name)
        resp = self._admin("POST", "/api2/repos/", data={"name": name})
        self.assertEqual(resp.status_code, 200, resp.text[:300])
        repo_id = resp.json()["repo_id"]
        self.addCleanup(self._admin, "DELETE", f"/api2/repos/{repo_id}/")
        resp = self._admin("PUT", f"/api2/repos/{repo_id}/dir/shared_items/", params={"p": "/"},
                           data={"share_type": "group", "group_id": str(gid), "permission": "rw"})
        self.assertEqual(resp.status_code, 200, resp.text[:300])
        self.assertFalse(resp.json().get("failed"), resp.text[:300])
        self._round_trip(self.env2, f"seafile://{name}/deep/repo", "group_shared")

    def _measure_group_owner(self, repo_id: str) -> None:
        """ROADMAP Z22/Z36, a measurement: what ``owner`` a group-owned library reports to a member
        and to the admin who made it, and what the owner guard says to each.  Records the
        ``MEASURED`` line and never fails: the reviewers' value for it was never read from a server."""
        from git_remote_seafile.client import SeafileClient

        try:
            second = SeafileClient(server_url=self.client.server_url, token=_SECOND_TOKEN)
            as_member = (second._json_or_none(f"/api2/repos/{repo_id}/") or {}).get("owner")
            as_admin = (self.client._json_or_none(f"/api2/repos/{repo_id}/") or {}).get("owner")
            print(f"\nMEASURED (Z22/Z36, {self._edition()}): a group-owned library's owner reads "
                  f"{as_member!r} to a member and {as_admin!r} to the admin who made it; the guard "
                  f"says member: {second.hidden_history_risk(repo_id)!r}; admin: "
                  f"{self.client.hidden_history_risk(repo_id)!r}", flush=True)
        except Exception as ex:  # a measurement, not an assertion
            print(f"\nMEASURED (Z22/Z36): could not read it ({type(ex).__name__}: {str(ex)[:160]})", flush=True)

    def _measure_owner_fields(self, label: str, repo_id: str) -> None:
        """ROADMAP Z22, a measurement: what tells a group-owned library from one that is only shared?

        ``/api2/repos/<id>/`` answers ``owner: "share"`` to *every* account that is not the owner
        (the owner reads ``"self"``), so that field cannot.  Prints every key naming an owner or a
        group in the v2.1 detail and in the account's repo list, as the member and as the admin;
        never fails."""
        from git_remote_seafile.client import SeafileClient

        def wanted(info: object) -> dict:
            if not isinstance(info, dict):
                return {"unreadable": repr(info)[:80]}
            return {k: v for k, v in info.items() if "owner" in k or "group" in k or k == "type"}

        try:
            second = SeafileClient(server_url=self.client.server_url, token=_SECOND_TOKEN)
            for who, client in (("member", second), ("admin", self.client)):
                detail = client._json_or_none(f"/api/v2.1/repos/{repo_id}/")
                listing = client._json_or_none("/api/v2.1/repos/?type=mine") or {}
                shared = client._json_or_none("/api/v2.1/repos/?type=shared") or {}
                entries = [r for part in (listing, shared) if isinstance(part, dict)
                           for r in (part.get("repos") or []) if isinstance(r, dict) and r.get("repo_id") == repo_id]
                print(f"\nMEASURED (Z22, {self._edition()}): {label} library, as {who}: v2.1 detail "
                      f"{wanted(detail)}; in the account's repo lists {[wanted(e) for e in entries]}", flush=True)
        except Exception as ex:  # a measurement, not an assertion
            print(f"\nMEASURED (Z22): {label}: could not read it ({type(ex).__name__}: {str(ex)[:160]})", flush=True)

    def test_measure_a_delete_of_a_parent_that_holds_an_invisible_child(self):
        """ROADMAP Z29, a measurement: ``_prune_empty_ref_parents`` deletes a parent it sees as empty.
        A Pro non-owner sees a folder as empty when its only child is ``invisible`` to them; does
        a ``DELETE`` of that parent take the hidden child with it?  Skipping the prune leaves
        folders the refs listing reads as failures, so the answer decides which risk to take.
        Records the ``MEASURED`` line; fails only if the fixture itself cannot be built."""
        if not self._rules_supported:
            self.skipTest("no folder permissions on this server (user-folder-perm is Pro only)")
        from git_remote_seafile.client import SeafileClient

        parent, hidden = f"/{self.base}/z29", f"/{self.base}/z29/hidden"
        self.client.mkdir_p(self.rid, hidden)
        self.client.upload_file(self.rid, hidden, "secret.txt", b"kept?\n", replace=True)
        self._rule(hidden, "invisible")
        second = SeafileClient(server_url=self.client.server_url, token=_SECOND_TOKEN)
        seen = sorted(str(e.get("name")) for e in second.list_dir(self.rid, parent))
        try:
            deleted = second.delete_entry(self.rid, parent)
            outcome = f"answered {deleted!r}"
        except Exception as ex:
            outcome = f"raised {type(ex).__name__}: {str(ex)[:100]}"
        after = sorted(str(e.get("name")) for e in self.client.list_dir(self.rid, hidden)) \
            if self.client.dir_exists(self.rid, hidden) else "gone"
        print(f"\nMEASURED (Z29, {self._edition()}): the non-owner lists {seen} under the parent; "
              f"DELETE of the parent {outcome}; the hidden folder afterwards: {after}", flush=True)

    def test_measure_the_mtime_a_listing_reports_for_an_upload(self):
        """ROADMAP Z36 (Z14), a measurement: is a listed ``mtime`` assigned by the server's clock,
        and how far is it from this machine's?  The placement probe sweep skips a listed
        ``mtime`` of 0 or less on that assumption.  Records the ``MEASURED`` line."""
        import time as _time

        folder = f"/{self.base}/z36"
        self.client.mkdir_p(self.rid, folder)
        before = _time.time()
        self.client.upload_file(self.rid, folder, "probe.txt", b"x\n", replace=True)
        after = _time.time()
        listed = next((e for e in self.client.list_dir(self.rid, folder) if e.get("name") == "probe.txt"), {})
        mtime = listed.get("mtime")
        verdict = ("not listed" if not isinstance(mtime, (int, float)) else
                   f"{mtime - after:+.1f} s from this machine's clock after the upload "
                   f"(window {after - before:.1f} s)")
        print(f"\nMEASURED (Z36, {self._edition()}): the listed mtime of a fresh upload is {mtime!r}: {verdict}",
              flush=True)

    def test_a_group_owned_library_works_for_a_member_and_the_owner(self):
        """Group-owned libraries live in departments, a Professional feature: skipped on CE."""
        import secrets

        self._require_library_create()
        name = "grs-dept-" + secrets.token_hex(4)
        resp = self._admin("POST", "/api/v2.1/admin/address-book/groups/",
                           data={"group_name": name, "group_owner": "system admin",
                                 "parent_group": "-1"})
        if resp.status_code != 200:
            self.skipTest(f"no departments on this server (HTTP {resp.status_code}): Pro only")
        did = resp.json()["id"]
        self.addCleanup(self._admin, "DELETE", f"/api/v2.1/admin/address-book/groups/{did}/")
        owner = self._admin("GET", "/api2/account/info/").json()["email"]
        for email in (owner, _SECOND_EMAIL):
            resp = self._admin("POST", f"/api/v2.1/admin/groups/{did}/members/", data={"email": email})
            self.assertEqual(resp.status_code, 200, resp.text[:300])
        resp = self._admin("PUT", f"/api/v2.1/admin/groups/{did}/members/{owner}/",
                           data={"is_admin": "true"})
        self.assertEqual(resp.status_code, 200, resp.text[:300])
        # The field is ``name``: ``repo_name`` answers 400 "name invalid." (Pro 13.0.29).
        resp = self._admin("POST", f"/api/v2.1/groups/{did}/group-owned-libraries/",
                           data={"name": name, "permission": "rw"})
        self.assertEqual(resp.status_code, 200, resp.text[:300])
        repo_id = resp.json()["id"]
        # Cleanups run last-in first-out: the library goes before its department.
        self.addCleanup(self._admin, "DELETE",
                        f"/api/v2.1/groups/{did}/group-owned-libraries/{repo_id}/")
        self._measure_group_owner(repo_id)
        # Measured on Pro 13.0.29 (ROADMAP Z22): /api2/repos/<id>/ says "share" to every non-owner,
        # and the v2.1 detail names a group library's owner as <id>@seafile_group, the same to a
        # member and to the admin who made it.  The guard must say "group" to both.
        from git_remote_seafile.client import SeafileClient

        for who, client in (("member", SeafileClient(server_url=self.client.server_url, token=_SECOND_TOKEN)),
                            ("admin", self.client)):
            self.assertIn("owned by a group", client.hidden_history_risk(repo_id) or "", who)
        self._measure_owner_fields("group-owned", repo_id)
        self._measure_owner_fields("shared user-owned", self.rid)
        self._round_trip(self.env2, f"seafile://{name}/repo", "dept_member")
        self._round_trip(self.env, f"seafile://{name}/deep/repo", "dept_owner")


@unittest.skipUnless(_LIBRARY, "set SEAFILE_TEST_LIBRARY to a scratch library to run these")
@unittest.skipIf(os.environ.get("GRS_CI_SKIP_LARGE_LISTING"), "left out of a quick drill run: tools/drills.py --full runs them")
class LargeListingTests(_RealServerFixture):
    """ROADMAP S1 / Z36: is a directory listing complete above 5,000 entries?

    ``list_dir`` sends no paging parameter and takes the returned array as the whole folder
    (paging parameters are ignored, measured to 1,200 entries).  A server that caps a listing
    would make every consumer that decides from one (a refs walk, ``gc``'s pack list) see a
    folder short and say nothing.  Records what the server answers; the assertion below is
    the invariant, and a red here is a data-loss-class finding, not a flake.
    """

    COUNT = 5100
    WRITERS = 6

    def test_a_listing_holds_every_entry_of_a_large_folder(self):
        from concurrent.futures import ThreadPoolExecutor

        from git_remote_seafile.client import SeafileAPIError

        folder = f"/{self.base}/s1-large"
        self.client.mkdir_p(self.rid, folder)
        names = [f"e{n:05d}" for n in range(self.COUNT)]

        def put(name: str) -> None:
            # 5,100 uploads from six threads can trip the server's rate limiter (Pro 13.0.29 answered 429 once, in the
            # release run of 0.11, after the client's own three retries): the test is about the listing, so it waits
            # the throttle out and tries again instead of failing on the load it makes itself.
            for attempt in range(6):
                try:
                    self.client.upload_file(self.rid, folder, name, b"x", replace=True)
                    return
                except SeafileAPIError as exc:
                    # 429 is the throttle; a bare 500 "Internal error" came once under the same load (Pro 13.0.29, 2026-12-12).
                    if not ("429" in str(exc) or "HTTP 500" in str(exc)) or attempt == 5:
                        raise
                    time.sleep(1.0 + attempt)

        started = time.time()
        with ThreadPoolExecutor(max_workers=self.WRITERS) as pool:
            list(pool.map(put, names))
        wrote = time.time() - started
        listed = self.client.list_dir(self.rid, folder)
        got = sorted(str(e.get("name")) for e in listed if isinstance(e, dict))
        missing = sorted(set(names) - set(got))
        print(f"\nMEASURED (S1, {self._edition_label()}): wrote {self.COUNT} files in {wrote:.0f} s; "
              f"one list_dir answered {len(got)} entries; missing {len(missing)}"
              f"{' (first: ' + missing[0] + ', last: ' + missing[-1] + ')' if missing else ''}", flush=True)
        self.assertEqual(len(got), len(set(got)), "the listing repeats a name")
        self.assertEqual(missing, [], f"the listing is short: {len(got)} of {self.COUNT} entries")

    def test_a_listing_holds_every_subfolder_of_a_large_folder(self):
        # ROADMAP AA18: the shape of refs/heads/ with thousands of nested branches.
        from concurrent.futures import ThreadPoolExecutor

        folder = f"/{self.base}/aa18-dirs"
        self.client.mkdir_p(self.rid, folder)
        names = [f"d{n:05d}" for n in range(self.COUNT)]

        throttled = []

        def make(name: str) -> None:
            # The first container run of this test was stopped at about 650 folders by HTTP 429
            # ("Request was throttled", CE and Pro 13.0.29): mkdir_p is four requests a folder
            # and a POST is never retried.  Wait out the throttle and count it (ROADMAP AA23).
            for _ in range(30):
                try:
                    self.client.mkdir_p(self.rid, f"{folder}/{name}")
                    return
                except Exception as ex:  # SeafileAPIError
                    if "HTTP 429" not in str(ex):
                        raise
                    throttled.append(name)
                    time.sleep(2)
            self.fail(f"still throttled after a minute at {name}")

        started = time.time()
        with ThreadPoolExecutor(max_workers=3) as pool:
            list(pool.map(make, names))
        wrote = time.time() - started
        listed = self.client.list_dir(self.rid, folder)
        got = sorted(str(e.get("name")) for e in listed if isinstance(e, dict) and e.get("type") == "dir")
        missing = sorted(set(names) - set(got))
        print(f"\nMEASURED (AA18, {self._edition_label()}): made {self.COUNT} subfolders in {wrote:.0f} s "
              f"({len(throttled)} requests throttled and waited out); "
              f"one list_dir answered {len(got)} folders; missing {len(missing)}", flush=True)
        extras = sorted(set(got) - set(names))
        print(f"MEASURED (AA18, {self._edition_label()}): {len(extras)} folder(s) beyond the {self.COUNT} "
              f"asked for (a retried mkdir that had been applied leaves 'name (1)'): {extras[:3]}", flush=True)
        for _ in range(30):   # the throttle window must not spill into the next test: ask until answered
            try:
                self.client.list_dir(self.rid, folder)
                break
            except Exception:  # SeafileAPIError while the window lasts
                time.sleep(2)
        self.assertEqual(extras, [], "a retried mkdir left a duplicate (AA23: mkdir is create-or-duplicate)")
        self.assertEqual(len(got), len(set(got)), "the listing repeats a name")
        self.assertEqual(missing, [], f"the listing is short: {len(got)} of {self.COUNT} folders")

    @unittest.skipUnless(os.environ.get("SEAFILE_TEST_LARGE") == "1",
                         "set SEAFILE_TEST_LARGE=1: 10,500 uploads take about as long as the 5,100 test, twice")
    def test_a_listing_holds_every_entry_above_ten_thousand_files(self):
        # ROADMAP AA18: 5,100 was complete; ten thousand is the next round number a cap could sit at.
        from concurrent.futures import ThreadPoolExecutor

        folder = f"/{self.base}/aa18-files"
        self.client.mkdir_p(self.rid, folder)
        names = [f"e{n:05d}" for n in range(10500)]
        with ThreadPoolExecutor(max_workers=self.WRITERS) as pool:
            list(pool.map(lambda n: self.client.upload_file(self.rid, folder, n, b"x", replace=True), names))
        got = {str(e.get("name")) for e in self.client.list_dir(self.rid, folder) if isinstance(e, dict)}
        print(f"\nMEASURED (AA18, {self._edition_label()}): one list_dir answered {len(got)} of 10500 files",
              flush=True)
        self.assertEqual(sorted(set(names) - got), [], f"the listing is short: {len(got)} of 10500")

    @classmethod
    def _edition_label(cls) -> str:
        info = _server_info(cls.client)
        return f"{'Pro' if _server_is_pro(cls.client) else 'CE'} {info.get('version', '?')}"


@unittest.skipUnless(_LIBRARY, "set SEAFILE_TEST_LIBRARY to a scratch library to run these")
class UpgradeRealServerTests(_RealServerFixture):
    """``upgrade`` against a real server (PLAN 4: the folder rename, a server-side copy of many packs, an empty marker file).

    The stub models these requests from measurements; this is the first run of the upgrade's own steps on CE and Pro."""

    PACKS = 55

    def _run(self, args, cwd):
        done = subprocess.run(["git", *args], cwd=str(cwd), env=self.env, capture_output=True, text=True, timeout=600)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout.strip()

    def test_a_repository_of_many_packs_is_upgraded_and_clones_back_whole(self):
        import format1
        from git_remote_seafile import doctor2, fence2, repolog, upgrade2

        repo = f"/{self.base}/upgraded"
        src = self.tmp / "upg_src"
        src.mkdir()
        self._run(["init", "-q", "-b", "main", "."], src)
        self._run(["config", "user.email", "t@t"], src)
        self._run(["config", "user.name", "T"], src)
        for n in range(self.PACKS):                         # one pack a push, as the old helper made them
            (src / f"f{n}.txt").write_text(f"{n}\n" * 50)
            self._run(["add", "--", f"f{n}.txt"], src)
            self._run(["commit", "-q", "-m", f"c{n}"], src)
            format1.push(self.client, self.rid, repo, src, self.env, ["refs/heads/main"])
        tip = self._run(["rev-parse", "main"], src)
        said: list[str] = []
        started = time.monotonic()
        result = upgrade2.upgrade(self.client, self.rid, repo, say=said.append)
        took = time.monotonic() - started
        print(f"\nMEASURED (upgrade, {'Pro' if _server_is_pro(self.client) else 'CE'} {_server_info(self.client).get('version', '?')}): {self.PACKS} packs upgraded in {took:.1f} s; {len(said)} steps said")
        self.assertIn("Upgraded", result)
        head = repolog.read_head(self.client, self.rid, repo)
        self.assertEqual((head.seq, head.state.refs), (0, {"refs/heads/main": tip}))
        names = {e["name"] for e in self.client.list_dir(self.rid, repo, fresh=True)}
        self.assertTrue([n for n in names if n.startswith("refs.pre2-")], "the folder rename left the old refs under their new name")
        marker = self.client.list_dir(self.rid, f"{repo}/refs/heads", fresh=True)
        self.assertEqual([e["name"] for e in marker], [fence2.MARKER_NAME], "the empty marker is the only thing under refs/")
        packs2 = [e for e in self.client.list_dir(self.rid, f"{repo}/objects/pack2", fresh=True) if e["name"].endswith(".pack")]
        self.assertGreaterEqual(len(packs2), self.PACKS, "every pack was copied inside the library")
        self.assertEqual(doctor2.check(self.client, self.rid, repo) and [t for lvl, t in doctor2.check(self.client, self.rid, repo) if lvl == "FAIL"], [])
        dst = self.tmp / "upg_clone"
        self._run(["clone", "-q", f"seafile://{_LIBRARY}{repo}", str(dst)], self.tmp)
        self.assertEqual(self._run(["rev-parse", "HEAD"], dst), tip)
        self.assertEqual(self._run(["fsck", "--full"], dst), "")
        again = upgrade2.upgrade(self.client, self.rid, repo, say=lambda text: None)
        self.assertIn("already in format 2", again)


@unittest.skipUnless(_LIBRARY, "set SEAFILE_TEST_LIBRARY to a scratch library to run these")
class BlobStoreRealServerTests(_RealServerFixture):
    """The file store against a real server (CE and Pro): what the stub cannot say.

    One store folder under the run's scratch folder; every command runs in-process with the run's own server and token.
    """

    def setUp(self):
        from git_remote_seafile.blob import overlay_cli

        self.work = Path(tempfile.mkdtemp(prefix="grs-blob-real-"))
        self.addCleanup(remove_tree, self.work)
        self.home = self.work / "home"
        self.home.mkdir()
        self.address = f"seafile://{self.client.server_url}/{_LIBRARY}/{self.base}/blob-{self.id().rsplit('.', 1)[-1][:40]}"
        self.cli = overlay_cli
        self.machine = overlay_cli.Machine(home=str(self.home), config_dir=self.work / "cfg", cwd=lambda: str(self.home),
                                           env={}, label="real")

    def sf(self, *args):
        import io
        out, err = io.StringIO(), io.StringIO()
        code = self.cli.run(list(args), self.machine, out, err)
        if code != 0:
            self.fail(f"sfblob {' '.join(args)} -> {code}\n{out.getvalue()}\n{err.getvalue()}")
        return out.getvalue()

    def test_a_file_is_put_fetched_deleted_brought_back_and_fetched_by_its_hash(self):
        import hashlib
        data = os.urandom(200_000)
        (self.home / "docs").mkdir()
        source = self.home / "docs" / "a.bin"
        source.write_bytes(data)
        self.sf("init", self.address)
        self.sf("put", "docs")
        self.assertIn("already there", self.sf("put", "docs"))
        source.unlink()
        self.sf("get", "docs/a.bin")
        self.assertEqual(source.read_bytes(), data)
        self.sf("delete", "docs/a.bin", "--yes")
        self.sf("undo", "docs/a.bin")
        self.assertIn("a.bin", self.sf("ls", "docs"))
        self.sf("get", f"sha256:{hashlib.sha256(data).hexdigest()}", "-o", "by-hash.bin")
        self.assertEqual((self.home / "by-hash.bin").read_bytes(), data)
        self.sf("status", "--verify", "--deep")


if __name__ == "__main__":
    unittest.main()
