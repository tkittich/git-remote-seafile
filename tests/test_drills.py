"""test_drills.py - tools/drills.py without a container: what it selects, and that the editions share nothing and get no stored login."""
from __future__ import annotations

import importlib.util
import tempfile
import unittest
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("drills", _ROOT / "tools" / "drills.py")
assert _spec is not None and _spec.loader is not None
drills = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(drills)

EVERYTHING = [drills.SUITE, *drills.PROBES]


class WhatRuns(unittest.TestCase):
    def test_documents_and_other_tests_reach_no_server(self):
        self.assertEqual(drills.select(["CHANGELOG.md", "tests/test_blob_names.py", "tools/gates.py"]), [])

    def test_a_blob_change_runs_the_blob_classes_and_the_probes(self):
        self.assertEqual(drills.select(["git_remote_seafile\\blob\\overlay_hk.py"]), [drills.BLOB_SUITE, *drills.PROBES])

    def test_the_shared_client_runs_everything(self):
        self.assertEqual(drills.select(["git_remote_seafile/client.py"]), EVERYTHING)

    def test_git_only_code_runs_the_suite_alone(self):
        self.assertEqual(drills.select(["git_remote_seafile/helper.py"]), [drills.SUITE, "upgrade_drill"])

    def test_the_suite_replaces_its_blob_part(self):
        self.assertEqual(drills.select(["git_remote_seafile/blob/store.py", "git_remote_seafile/helper.py"]), EVERYTHING)

    def test_the_harness_and_an_unplaced_package_file_run_everything(self):
        for path in ("tools/drills.py", ".github/seafile-ci.yml", "git_remote_seafile/some.data"):
            self.assertEqual(drills.select([path]), EVERYTHING, path)

    def test_a_probe_runs_itself(self):
        self.assertEqual(drills.select(["tools/probe_b1.py"]), ["probe_b1"])

    def test_every_listed_probe_exists(self):
        for name in drills.PROBES:
            self.assertTrue((_ROOT / "tools" / f"{name}.py").is_file(), name)

    def test_the_blob_classes_exist(self):
        text = (_ROOT / "tests" / "test_realserver.py").read_text(encoding="utf-8")
        for name in drills.BLOB_CLASSES:
            self.assertIn(f"class {name.rsplit('.', 1)[-1]}(", text)


class TheEditions(unittest.TestCase):
    def test_they_share_no_address_project_or_home_and_get_no_login(self):
        stored = {"PATH": "x", "SEAFILE_TOKEN": "secret", "SEAFILE_SERVER": "https://real", "GRS_AUTO_REAL": "lib"}
        with tempfile.TemporaryDirectory() as tmp:
            envs = [drills.environment(e, Path(tmp), stored) for e in ("ce", "pro")]
        for key in ("GRS_CI_SEAFILE_SERVER", "GRS_CI_PUBLISH", "COMPOSE_PROJECT_NAME", "GIT_REMOTE_SEAFILE_HOME"):
            self.assertNotEqual(envs[0][key], envs[1][key], key)
        for env in envs:
            for key in ("SEAFILE_TOKEN", "SEAFILE_SERVER", "GRS_AUTO_REAL"):
                self.assertNotIn(key, env)
        self.assertNotIn("SEAFILE_IMAGE", envs[0])
        self.assertIn("seafile-pro-mc", envs[1]["SEAFILE_IMAGE"])

    def test_a_quick_run_leaves_out_the_slow_parts_and_a_full_one_does_not(self):
        with tempfile.TemporaryDirectory() as tmp:
            quick, full = drills.environment("ce", Path(tmp), {}), drills.environment("ce", Path(tmp), {}, full=True)
        self.assertIn(drills.SKIP_LARGE, quick)
        self.assertNotIn(drills.SKIP_LARGE, full)
        self.assertIn(drills.SKIP_LARGE, (_ROOT / "tests" / "test_realserver.py").read_text(encoding="utf-8"))
        self.assertEqual(drills.command("probe_race")[-1], "1")
        self.assertEqual(drills.command("probe_race", full=True)[-1], "3")

    def test_the_compose_file_takes_the_address_and_keeps_its_default(self):
        compose = (_ROOT / ".github" / "seafile-ci.yml").read_text(encoding="utf-8")
        self.assertIn('"${GRS_CI_PUBLISH:-80:80}"', compose)
        self.assertIn("${GRS_CI_HOST:-127.0.0.1}", compose)


if __name__ == "__main__":
    unittest.main()
