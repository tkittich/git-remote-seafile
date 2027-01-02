"""Declarative registries for stored server prefixes (Class M) and persistent state flags (Class T)."""

from __future__ import annotations

import importlib
import unittest

#: Every top-level folder or marker written in a Seafile library mapped to (owner, collector_or_purpose).
STORAGE_PREFIXES: dict[str, tuple[str, str]] = {
    "log": ("git_remote_seafile.repolog", "git_remote_seafile.gc2:gc"),
    "objects": ("git_remote_seafile.packs", "git_remote_seafile.gc2:gc"),
    "lists2": ("git_remote_seafile.lists2", "git_remote_seafile.gc2:gc"),
    "payload2": ("git_remote_seafile.payload2", "git_remote_seafile.gc2:gc"),
    "refs": ("git_remote_seafile.refs", "git_remote_seafile.upgrade2:upgrade"),
    ".git-lock.d": ("git_remote_seafile.fence2", "git_remote_seafile.fence2:put_ticket"),
    ".git-lock.json": ("git_remote_seafile.fence2", "git_remote_seafile.fence2:take_lock_file"),
    "blobs": ("git_remote_seafile.blob.store", "git_remote_seafile.blob.overlay_hk:Housekeeper"),
    "layers": ("git_remote_seafile.blob.format_v1", "git_remote_seafile.blob.overlay_hk:Housekeeper"),
    "pending": ("git_remote_seafile.blob.format_v1", "git_remote_seafile.blob.overlay_hk:Housekeeper"),
    "deletes": ("git_remote_seafile.blob.format_v1", "git_remote_seafile.blob.overlay_hk:Housekeeper"),
    "settings": ("git_remote_seafile.blob.format_v1", "git_remote_seafile.blob.settings:refusal"),
    "grs-tmp": ("git_remote_seafile.client_files", "git_remote_seafile.gc2:gc"),
}

#: Every persistent state flag/list in log entries or local state mapped to (setter, clearer_or_None).
PERSISTENT_FLAGS: dict[str, tuple[str, str | None]] = {
    "broken": ("git_remote_seafile.repolog", "git_remote_seafile.repair2:repair"),
    "lost": ("git_remote_seafile.payload2", None),  # open in PLAN_0.13x: cleared when no branch needs hash
    "seen": ("git_remote_seafile.repolog", "git_remote_seafile.remote2:accept_rollback"),
    "taken_in": ("git_remote_seafile.upgrade2", "git_remote_seafile.gc2:gc"),
}


class LifecycleRegistryTests(unittest.TestCase):
    def test_storage_prefixes_name_real_modules_and_collectors(self) -> None:
        for prefix, (owner_mod, collector_spec) in STORAGE_PREFIXES.items():
            with self.subTest(prefix=prefix):
                importlib.import_module(owner_mod)
                mod_name, _, attr = collector_spec.partition(":")
                mod = importlib.import_module(mod_name)
                self.assertTrue(hasattr(mod, attr), f"{collector_spec} missing for {prefix}")

    def test_persistent_flags_name_real_setters_and_clearers(self) -> None:
        for flag, (setter_mod, clearer_spec) in PERSISTENT_FLAGS.items():
            with self.subTest(flag=flag):
                importlib.import_module(setter_mod)
                if clearer_spec is not None:
                    mod_name, _, attr = clearer_spec.partition(":")
                    mod = importlib.import_module(mod_name)
                    self.assertTrue(hasattr(mod, attr), f"{clearer_spec} missing for {flag}")


if __name__ == "__main__":
    unittest.main()
