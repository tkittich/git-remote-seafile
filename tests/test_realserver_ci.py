"""test_realserver_ci.py - The container-workflow driver's logic, without a container.

``tools/realserver_ci.py`` is CI glue whose failure modes (readiness polling,
token and library lifecycle) only otherwise surface on a real runner, which is
exactly where this project's history says things fail first.  These tests pin
the parts that need no server.
"""

from __future__ import annotations

import importlib.util
import sys
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

_ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("realserver_ci", _ROOT / "tools" / "realserver_ci.py")
assert _spec is not None and _spec.loader is not None
ci = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ci)


class _Resp:
    def __init__(self, status_code=200, text="", payload=None):
        self.status_code = status_code
        self.text = text
        self._payload = payload if payload is not None else {}

    def json(self):
        return self._payload


class _Session:
    def __init__(self, get_resp=None, post_resp=None):
        self._get = get_resp
        self._post = post_resp

    def get(self, url, headers=None, timeout=None):
        return self._get

    def post(self, url, data=None, headers=None, timeout=None):
        return self._post

    def delete(self, url, headers=None, timeout=None):
        return _Resp(200)


class TestRealserverCI(unittest.TestCase):
    def test_a_probe_result_near_the_nginx_limit_is_accepted_and_a_wild_one_is_not(self):
        hint = "Hint: git config seafile.gcmaxpackmib {}   (or raise the server's limit)"
        self.assertIsNone(ci.judge_upload_limit_run(1, hint.format(37), 48))
        self.assertIn("not near", ci.judge_upload_limit_run(1, hint.format(1), 48))
        self.assertIn("not near", ci.judge_upload_limit_run(1, hint.format(900), 48))

    def test_a_run_with_no_hint_or_the_wrong_exit_code_is_a_failure(self):
        hint = "Hint: git config seafile.gcmaxpackmib 37"
        self.assertIn("expected exit 1", ci.judge_upload_limit_run(0, hint, 48))
        self.assertIn("expected exit 1", ci.judge_upload_limit_run(1, "[ ok ] accepted", 48))

    def test_the_ping_loop_accepts_a_pong(self):
        with patch.object(ci.requests, "get", return_value=_Resp(200, "pong")):
            ci.wait_for_seahub(deadline=ci.time.monotonic() + 10)

    def test_the_ping_loop_fails_with_the_last_answer_after_the_budget(self):
        err = ci.requests.ConnectionError("connection refused")
        with patch.object(ci.requests, "get", side_effect=err):
            with patch.object(ci.time, "sleep"):
                with self.assertRaises(SystemExit) as ctx:
                    ci.wait_for_seahub(deadline=ci.time.monotonic() + 0.05)
        self.assertIn("did not become ready", str(ctx.exception))
        self.assertIn("connection refused", str(ctx.exception))

    def test_a_bad_auth_answer_exits_naming_the_failure(self):
        with self.assertRaises(SystemExit) as ctx:
            ci.auth_token(_Session(post_resp=_Resp(400, "invalid credentials")))
        self.assertIn("auth-token failed", str(ctx.exception))
        self.assertIn("invalid credentials", str(ctx.exception))

    def test_the_scratch_library_is_found_by_name_and_absent_is_none(self):
        session = _Session(get_resp=_Resp(payload=[
            {"name": "other", "id": "x"},
            {"name": "grs-ci-scratch", "id": "rid1"},
        ]))
        self.assertEqual(ci.find_library(session, "tok", "grs-ci-scratch"), "rid1")
        self.assertIsNone(ci.find_library(session, "tok", "absent"))

    def test_creating_a_library_returns_the_repo_id(self):
        session = _Session(post_resp=_Resp(200, payload={"repo_id": "rid2"}))
        self.assertEqual(ci.create_library(session, "tok", "grs-ci-scratch"), "rid2")

    def test_the_server_and_header_helpers_honor_their_inputs(self):
        self.assertEqual(ci._headers("t0k"), {"Authorization": "Token t0k"})
        with patch.dict("os.environ", {"GRS_CI_SEAFILE_SERVER": "http://box:1234/"}):
            self.assertEqual(ci._server(), "http://box:1234")
        self.assertEqual(ci._server(), "http://127.0.0.1")

    def test_the_second_account_is_named_by_the_id_its_own_info_gives(self):
        # One fake answers both POSTs (the account, then its token).
        session = _Session(get_resp=_Resp(200, payload={"email": "abc@auth.local"}),
                           post_resp=_Resp(200, payload={"token": "tok2"}))
        self.assertEqual(ci.create_second_user(session, "t0k"), ("abc@auth.local", "tok2"))

    def test_a_refused_second_account_exits_naming_the_answer(self):
        session = _Session(post_resp=_Resp(403, text="Permission denied."))
        with self.assertRaises(SystemExit) as caught:
            ci.create_second_user(session, "t0k")
        self.assertIn("HTTP 403", str(caught.exception))

    def test_the_server_line_names_the_edition_from_the_features_list(self):
        # The two answers measured on 13.0.29 (CE, and Pro with search on).
        self.assertEqual(
            ci.describe_server({"version": "13.0.29", "features": ["seafile-basic"]}),
            "Seafile Community Edition 13.0.29",
        )
        self.assertEqual(
            ci.describe_server(
                {"version": "13.0.29", "features": ["seafile-basic", "seafile-pro", "file-search"]}
            ),
            "Seafile Professional Edition 13.0.29",
        )
        self.assertIn("not an object", ci.describe_server(None))
        self.assertEqual(ci.describe_server({}), "Seafile Community Edition unknown version")

    def test_the_helper_home_carries_the_server_and_token_the_suite_strips_from_env(self):
        with tempfile.TemporaryDirectory() as parent:
            home = ci.helper_home(parent, "t0k")
            cfg = json.loads((Path(home) / ".git-seafile.json").read_text(encoding="utf-8"))
        self.assertEqual(cfg, {"server": "http://127.0.0.1", "token": "t0k"})


class SuiteCommandTests(unittest.TestCase):
    def test_the_default_run_is_the_whole_suite_with_the_library_opt_in(self):
        command, opt_ins = ci.suite_command(None)
        self.assertEqual(command[-2:], ["tests.test_realserver", "-v"])
        self.assertEqual(opt_ins, {"SEAFILE_TEST_ALLOW_LIBRARY_CREATE": "1"})

    def test_named_tests_replace_the_module_and_durations_are_asked_for_where_python_can(self):
        command, opt_ins = ci.suite_command(None, ("tests.test_realserver.A", "tests.test_realserver.B"), 5)
        self.assertEqual(command[-3:], ["tests.test_realserver.A", "tests.test_realserver.B", "-v"])
        self.assertEqual("--durations" in command, sys.version_info >= (3, 12))
        self.assertEqual(opt_ins, {"SEAFILE_TEST_ALLOW_LIBRARY_CREATE": "1"})

    def test_a_body_limit_runs_only_the_push_through_it(self):
        command, opt_ins = ci.suite_command(48)
        self.assertEqual(command[-2:], ["tests.test_realserver.ProxyBodyLimitTests", "-v"])
        self.assertEqual(opt_ins, {"SEAFILE_TEST_BODY_LIMIT_MIB": "48"})


if __name__ == "__main__":
    unittest.main()
