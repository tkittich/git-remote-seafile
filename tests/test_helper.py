"""test_helper.py - Remote-helper protocol tests: list, push, fetch, staging."""

from __future__ import annotations

import ast
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import DEFAULT, MagicMock, patch

try:
    # top-level import under `unittest discover tests` and the parallel runner
    from _helpers import make_helper
except ImportError:  # package-style: python -m unittest tests.test_helper
    from tests._helpers import make_helper

from git_remote_seafile import git_util
from git_remote_seafile.client import SeafileAPIError, SeafilePermanentError
from git_remote_seafile.safety import SafetyError, check_preflight_safety
from git_remote_seafile.git_util import GitError


def setUpModule():
    # cmd_push consults the *ambient* repository's shallowness; the checkout
    # on POSIX CI reads as shallow there (every unpatched cmd_push test hit
    # the refusal on the 2026-10-26 run, across two worker processes), and
    # these unit tests' subject is the protocol behaviour over a MOCKED
    # server, not the checkout.  Pinned False for every test that does not
    # say otherwise; the dedicated shallow-refusal test patches True locally
    # and still wins.
    patcher = patch("git_remote_seafile.helper.is_shallow_repository", return_value=False)
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)
    # The same for the tracking refs cmd_list consults on an empty remote (ROADMAP
    # B1): run from this checkout, "origin" tracks real branches.
    tracking = patch("git_remote_seafile.helper.remote_tracking_refs", return_value=[])
    tracking.start()
    unittest.addModuleCleanup(tracking.stop)


def mock_client():
    """A MagicMock client whose ``HEAD``, which the helper reads as bytes, is what the test says through ``get_file_text``; every other download is ``get_file_bytes`` as the test set it."""
    client = MagicMock()

    def get_file_bytes(repo_id, path, max_bytes=None):
        if not path.endswith("/HEAD"):
            return DEFAULT
        text = client.get_file_text(repo_id, path)
        return None if text is None else text.encode()

    client.get_file_bytes.side_effect = get_file_bytes
    return client


class CheckoutStallWarningTests(unittest.TestCase):
    def _warn(self, nbytes, *, os_name="nt", autocrlf="true"):
        import io
        from unittest.mock import patch

        from git_remote_seafile import helper as helper_mod

        err = io.StringIO()
        with patch.object(helper_mod.os, "name", os_name),              patch.object(helper_mod, "get_git_config", return_value=autocrlf),              patch("sys.stderr", err):
            helper_mod._warn_if_checkout_may_stall(nbytes)
        return err.getvalue()

    def test_a_4_gib_pack_on_windows_with_autocrlf_warns(self):
        out = self._warn(5 * 1024**3)
        self.assertIn("core.autocrlf=false", out)
        self.assertIn("5.0 GiB", out)

    def test_it_stays_quiet_when_it_cannot_matter(self):
        self.assertEqual(self._warn(3 * 1024**3), "")
        self.assertEqual(self._warn(5 * 1024**3, os_name="posix"), "")
        self.assertEqual(self._warn(5 * 1024**3, autocrlf="false"), "")
        self.assertEqual(self._warn(5 * 1024**3, autocrlf="input"), "")


def _pack_dir_shows_uploads(client):
    """A ``list_dir`` that lists the pack files the helper uploaded, at their sizes.

    The push now proves its packs landed before it writes a ref, so a fixture
    has to model a remote that kept what it was sent.  Any other directory
    lists empty.
    """

    def listing(repo_id, path):
        if "objects/pack" not in path:
            return []
        out = []
        for call in client.upload_file.call_args_list:
            name, content = call.args[2], call.args[3]
            if not (name.endswith(".pack") or name.endswith(".idx")):
                continue
            size = len(content) if isinstance(content, (bytes, bytearray)) else content.stat().st_size
            out.append({"name": name, "size": size})
        return out

    return listing


class TestRemoteHelper(unittest.TestCase):
    def test_capabilities(self):
        h = make_helper()
        out = io.StringIO()
        with patch("sys.stdout", out):
            h.cmd_capabilities()
        lines = out.getvalue().splitlines()
        self.assertIn("push", lines)
        self.assertIn("fetch", lines)
        self.assertIn("option", lines)
        self.assertIn("object-format", lines)

    def test_object_format_negotiation(self):
        h = make_helper()
        # Git sends 'option object-format true'
        out = io.StringIO()
        with patch("sys.stdin", io.StringIO("option object-format true\n")), patch("sys.stdout", out):
            h.run()
        self.assertEqual(out.getvalue(), "ok\n")

        # gitremote-helpers(7) also documents an explicit algorithm pin.  The
        # helper cannot enforce one -- it detects the format from the refs --
        # so accepting and advertising the real format lets git's own check
        # catch a genuine mismatch instead of failing operations that would
        # have worked.
        out = io.StringIO()
        with patch("sys.stdin", io.StringIO("option object-format sha1\n")), patch("sys.stdout", out):
            h.run()
        self.assertEqual(out.getvalue(), "ok\n")
        out = io.StringIO()
        with patch("sys.stdin", io.StringIO("option object-format sha256\n")), patch("sys.stdout", out):
            h.run()
        self.assertEqual(out.getvalue(), "ok\n")

        # Git 2.34 to 2.36 send it with no value, and exit 128 silently on
        # anything but "ok" (issue 7).
        out = io.StringIO()
        with patch("sys.stdin", io.StringIO("option object-format\n")), patch("sys.stdout", out):
            h.run()
        self.assertEqual(out.getvalue(), "ok\n")

        # Unsupported option replies 'unsupported\n'
        out = io.StringIO()
        with patch("sys.stdin", io.StringIO("option unknown-opt value\n")), patch("sys.stdout", out):
            h.run()
        self.assertEqual(out.getvalue(), "unsupported\n")

    def test_dry_run_option_is_accepted(self):
        """The reply that makes `git push --dry-run` possible at all.

        Git sends ``option dry-run true`` and *dies* on "unsupported" --
        "helper seafile does not support dry-run", exit 128 -- before it writes
        a single push command, so a helper that refuses this option cannot be
        dry-run at all.
        """
        h = make_helper()
        out = io.StringIO()
        with patch("sys.stdin", io.StringIO("option dry-run true\n")), patch("sys.stdout", out):
            h.run()
        self.assertEqual(out.getvalue(), "ok\n")
        self.assertTrue(h.dry_run)

    def test_dry_run_option_false_clears_the_flag(self):
        """The value is honoured rather than assumed, so the flag cannot latch."""
        h = make_helper()
        h.dry_run = True
        out = io.StringIO()
        with patch("sys.stdin", io.StringIO("option dry-run false\n")), patch("sys.stdout", out):
            h.run()
        self.assertEqual(out.getvalue(), "ok\n")
        self.assertFalse(h.dry_run)

    def test_unknown_command_fails_loudly_on_stderr_and_stops(self):
        """An unrecognized top-level command must fail loudly, not reply with an empty no-op line.

        The failure belongs on stderr and must end the loop:
        "error unsupported" on stdout is not a line git's helper
        reader recognizes, so writing it and continuing to read commands
        left the protocol in an undefined state.  GitError propagating out
        of run() is what makes the helper exit non-zero.
        """
        h = make_helper()
        out = io.StringIO()
        err = io.StringIO()
        with patch("sys.stdin", io.StringIO("frobnicate\n")), \
                patch("sys.stdout", out), patch("sys.stderr", err):
            with self.assertRaises(GitError) as ctx:
                h.run()
        self.assertIn("frobnicate", str(ctx.exception))
        self.assertIn("unsupported helper command", err.getvalue())
        # Nothing fake went onto the protocol stream for git to misparse.
        self.assertEqual(out.getvalue(), "")

    def test_cmd_list_detects_sha256_format(self):
        h = make_helper()
        h.client = mock_client()
        h.repo_id = "repo1"
        h.repo_path = "/git-repo"
        h._refs_cache = {}

        sha256_hash = "f" * 64
        h.client.list_dir.side_effect = lambda repo_id, path: (
            [{"type": "file", "name": "main"}] if "heads" in path else []
        )
        h.client.get_file_text.return_value = sha256_hash

        out = io.StringIO()
        with patch("sys.stdout", out):
            h.cmd_list()

        output = out.getvalue()
        self.assertIn(":object-format sha256\n", output)
        self.assertIn(f"{sha256_hash} refs/heads/main\n", output)

    def test_detect_object_format_uses_refs_only(self):
        """Format comes from the ref SHAs, with no remote/local fallback.

        The pack-name and ``rev-parse --show-object-format`` fallbacks were
        unreachable from the only call site (refs are always 40 or 64 hex), so
        they were removed rather than left to read as a live safety net.
        """
        h = make_helper()
        h.client = mock_client()
        h.repo_id = "repo1"
        h.repo_path = "/git-repo"

        self.assertEqual(h._detect_remote_object_format([("refs/heads/main", "a" * 40)]), "sha1")
        self.assertEqual(h._detect_remote_object_format([("refs/heads/main", "b" * 64)]), "sha256")
        h.client.list_dir.assert_not_called()

    def test_cmd_list_refs(self):
        h = make_helper()
        h.client = mock_client()
        h.repo_id = "repo1"
        h.repo_path = "/git-repo"
        h._refs_cache = {}

        # Mock heads, tags, and HEAD
        h.client.list_dir.side_effect = lambda repo_id, path: (
            [{"type": "file", "name": "main"}, {"type": "file", "name": "feature"}]
            if "heads" in path
            else [{"type": "file", "name": "v1.0"}]
            if "tags" in path
            else []
        )
        sha_main = "a" * 40
        sha_feat = "b" * 40
        sha_tag = "c" * 40
        h.client.get_file_text.side_effect = lambda repo_id, path: (
            sha_main if "heads/main" in path
            else sha_feat if "heads/feature" in path
            else sha_tag if "tags/v1.0" in path
            else "ref: refs/heads/main" if path.endswith("HEAD")
            else None
        )

        out = io.StringIO()
        with patch("sys.stdout", out), patch.object(h, "_warn_if_tracked_refs_may_be_hidden") as warn, patch("git_remote_seafile.helper.write_advertised_refs") as record:
            h.cmd_list()

        output = out.getvalue()
        names = ["refs/heads/feature", "refs/heads/main", "refs/tags/v1.0"]
        self.assertEqual((sorted(warn.call_args.args[0]), sorted(record.call_args.args[2])), (names, names), "what a later fetch compares with is what git was told")
        self.assertIn(f"{sha_main} refs/heads/main", output)
        self.assertIn(f"{sha_feat} refs/heads/feature", output)
        self.assertIn(f"{sha_tag} refs/tags/v1.0", output)
        self.assertIn("@refs/heads/main HEAD", output)

    def test_cmd_list_ignores_a_head_target_that_would_inject_a_protocol_line(self):
        """A HEAD target carrying a newline must not become a second ref line.

        The symref line is written straight to git's stdout and git reads the
        listing one line at a time, so a HEAD file holding
        ``ref: refs/heads/main\\nrefs/heads/evil`` used to append an invented
        ref to the advert.  The target is validated like every other ref name
        now, and a malformed HEAD is skipped -- which leaves the remote with no
        default branch, exactly what an unparseable HEAD means.
        """
        h = make_helper()
        h.client = mock_client()
        h.repo_id = "repo1"
        h.repo_path = "/git-repo"
        h.library_name = "lib"
        h._refs_cache = {}
        h._repository_has_objects = MagicMock(return_value=False)

        sha_main = "a" * 40
        h.client.list_dir.side_effect = lambda repo_id, path: (
            [{"type": "file", "name": "main"}] if "heads" in path else []
        )
        h.client.get_file_text.side_effect = lambda repo_id, path: (
            sha_main if "heads/main" in path
            else "ref: refs/heads/main\nrefs/heads/evil" if path.endswith("HEAD")
            else None
        )

        out, err = io.StringIO(), io.StringIO()
        with patch("sys.stdout", out), patch("sys.stderr", err):
            h.cmd_list()

        output = out.getvalue()
        self.assertIn(f"{sha_main} refs/heads/main", output)
        self.assertNotIn("@", output, "no symref line may be emitted for a malformed HEAD")
        self.assertNotIn("evil", output, "the injected second line must not reach git")
        self.assertIn("malformed HEAD target", err.getvalue())

    def test_cmd_list_skips_invalid_sha(self):
        h = make_helper()
        h.client = mock_client()
        h.repo_id = "repo1"
        h.repo_path = "/git-repo"
        h.library_name = "lib"
        h._refs_cache = {}
        h._repository_has_objects = MagicMock(return_value=False)

        h.client.list_dir.side_effect = lambda repo_id, path: (
            [{"type": "file", "name": "main"}, {"type": "file", "name": "corrupt"}]
            if "heads" in path
            else []
        )
        valid_sha = "1" * 40
        h.client.get_file_text.side_effect = lambda repo_id, path: (
            valid_sha if "heads/main" in path
            else "<html>error</html>" if "heads/corrupt" in path
            else None
        )

        out = io.StringIO()
        err = io.StringIO()
        with patch("sys.stdout", out), patch("sys.stderr", err):
            h.cmd_list()

        self.assertIn(f"{valid_sha} refs/heads/main", out.getvalue())
        self.assertNotIn("corrupt", out.getvalue())
        self.assertIn("Warning: ignoring invalid SHA", err.getvalue())
        with patch("sys.stdout", out), patch("sys.stderr", err), patch("git_remote_seafile.helper.read_advertised_refs", return_value=["refs/heads/main", "refs/heads/corrupt"]), \
                self.assertRaisesRegex(SeafileAPIError, "the ref refs/heads/corrupt is listed but its content could not be read"):
            h.cmd_list()          # this clone fetched it before: a fetch --prune would delete it here

    def test_a_strict_listing_stops_at_a_ref_that_holds_no_object_id(self):
        """A caller that deletes from what it fetches must not be shown half a repository:
        the ref file holding HTML, or a torn write, is a branch whose objects look unused."""
        h = make_helper()
        h.client = mock_client()
        h.repo_id = "repo1"
        h.repo_path = "/git-repo"
        h.library_name = "lib"
        h._refs_cache = {}
        h._repository_has_objects = MagicMock(return_value=False)
        h.client.list_dir.side_effect = lambda repo_id, path: (
            [{"type": "file", "name": "main"}, {"type": "file", "name": "corrupt"}]
            if "heads" in path
            else []
        )
        h.client.get_file_text.side_effect = lambda repo_id, path: (
            "1" * 40 if "heads/main" in path else "<html>error</html>" if "heads/corrupt" in path else None
        )
        with patch.dict(os.environ, {"SEAFILE_STRICT_REFS": "1"}), \
                patch("sys.stdout", io.StringIO()), patch("sys.stderr", io.StringIO()), \
                patch("time.sleep"):
            with self.assertRaises(SeafileAPIError) as caught:
                h.cmd_list()
        self.assertIn("does not hold an object id", str(caught.exception))

    def test_cmd_list_for_push_allows_empty_refs_with_packs(self):
        h = make_helper()
        h.client = mock_client()
        h.repo_id = "repo1"
        h.repo_path = "/git-repo"
        h.library_name = "lib"
        h._refs_cache = {}
        h._repository_has_objects = MagicMock(return_value=True)
        h.client.list_dir.return_value = []
        h.client.get_file_text.return_value = None

        # Without for_push, raises SeafileAPIError
        with self.assertRaises(SeafileAPIError):
            h.cmd_list(for_push=False)

        # With for_push=True, succeeds and reports empty list
        out = io.StringIO()
        with patch("sys.stdout", out):
            h.cmd_list(for_push=True)
        self.assertEqual(out.getvalue(), "\n")





    def test_cmd_push_refuses_a_name_the_server_stores_differently(self):
        """An NFD branch and its NFC twin are two refs here, one file there.

        The server stores names NFC-normalised (measured on CE 13.0.28), so
        pushing the decomposed spelling silently overwrote the composed one's
        value (REVIEW.sonnet-5.5 A6, reproduced on the real server through the
        helper).  A quoted component and one over 255 UTF-8 bytes are refused
        for the same reason: the server keeps a different name than the one
        asked for.
        """
        from git_remote_seafile.helper import _destination_error

        composed = "caf" + chr(233)              # U+00E9 (precomposed)
        decomposed = "cafe" + chr(769)           # e + U+0301 (decomposed)
        self.assertNotEqual(composed, decomposed)
        why = _destination_error(f"refs/heads/{decomposed}")
        self.assertIsNotNone(why)
        self.assertIn("server stores differently", why)
        self.assertIn("Normalization Form C", why)
        # The composed spelling is fine, and so is the same name elsewhere in
        # the ref (only the component is judged).
        self.assertIsNone(_destination_error(f"refs/heads/{composed}"))
        self.assertIsNone(_destination_error(f"refs/heads/{composed}/{decomposed}-dir".replace(decomposed, composed)))
        # A quote and an over-long component are refused with the same shape.
        self.assertIn("server stores differently", _destination_error('refs/heads/a"b'))
        self.assertIn("server stores differently", _destination_error("refs/heads/" + "x" * 256))

    def test_cmd_push_refuses_a_shallow_repository(self):
        """A shallow push publishes a ref whose parents do not exist.

        `pack-objects` stops at the shallow boundary without complaint, so the
        remote would hold a ref that fails every clone with "Failed to traverse
        parents" (REVIEW.sonnet-5.5 A3, reproduced; a plain bare remote rejects
        the same push with "shallow update not allowed").
        """
        h = make_helper()
        h.client = mock_client()
        h.repo_id = "repo1"
        h.repo_path = "/git-repo"
        h._refs_cache = {}

        out = io.StringIO()
        with patch("git_remote_seafile.helper.is_shallow_repository", return_value=True), \
                patch("sys.stdout", out), patch("sys.stderr", new_callable=io.StringIO):
            h.cmd_push(["HEAD:refs/heads/main"])

        output = out.getvalue()
        self.assertIn("error refs/heads/main refusing to push from a shallow repository", output)
        self.assertTrue(output.endswith("\n\n"), "git waits for the empty line that ends the answers")
        self.assertIn("git fetch --unshallow", output)
        h.client.upload_file.assert_not_called()




    def test_a_push_whose_git_cannot_say_whether_the_clone_is_shallow_sends_nothing(self):
        """W568: "git could not say" was read as "not shallow"."""
        h = make_helper()
        h.client = mock_client()
        h.repo_id, h.repo_path, h._refs_cache = "repo1", "/git-repo", {}
        with patch("git_remote_seafile.helper.is_shallow_repository", git_util.is_shallow_repository), \
                patch("git_remote_seafile.git_util._repo_git", return_value=(b"", b"fatal: injected\n", 128)), \
                patch("sys.stdout", io.StringIO()) as out, patch("sys.stderr", new_callable=io.StringIO):
            h.cmd_push(["HEAD:refs/heads/main", "HEAD:refs/heads/b"])
        for ref in ("main", "b"):
            self.assertIn(f"error refs/heads/{ref} git could not say whether this clone is shallow: fatal: injected; ", out.getvalue())
        self.assertIn("nothing was pushed", out.getvalue())
        self.assertTrue(out.getvalue().endswith("\n\n"))
        h.client.upload_file.assert_not_called()

    def test_a_helper_that_never_saw_the_option_is_not_a_dry_run(self):
        """The flag defaults off.  If it did not, every push would be a preview."""
        h = make_helper()
        self.assertFalse(h.dry_run)




    def _with_lease(self, remote_sha, expected, local_sha="local_new"):
        h = make_helper()
        h.client = mock_client()
        h.repo_id = "repo1"
        h.repo_path = "/git-repo"
        h._refs_cache = {}
        h.client.get_file_text.return_value = remote_sha
        h.cas_expect = {"refs/heads/main": expected}
        return h




    def test_option_cas_is_accepted_and_recorded(self):
        h = make_helper()
        sha = "a" * 40
        out = io.StringIO()
        with patch("sys.stdin", io.StringIO(f"option cas refs/heads/main:{sha}\noption cas refs/heads/x:\n")), \
                patch("sys.stdout", out):
            h.run()
        self.assertEqual(out.getvalue().split(), ["ok", "ok"])
        self.assertEqual(h.cas_expect, {"refs/heads/main": sha, "refs/heads/x": ""})

    def test_a_quoted_cas_value_is_read(self):
        """Git C-quotes the value for a non-ASCII ref name."""
        h = make_helper()
        sha = "a" * 40
        out = io.StringIO()
        line = 'option cas "refs/heads/caf\\303\\251:%s"\n' % sha
        with patch("sys.stdin", io.StringIO(line)), patch("sys.stdout", out):
            h.run()
        self.assertEqual(out.getvalue(), "ok\n")
        self.assertEqual(h.cas_expect, {"refs/heads/café": sha})
        self.assertIsNone(h.unreadable_lease)

    def test_an_all_zero_lease_means_the_ref_must_not_exist(self):
        h = make_helper()
        out = io.StringIO()
        lines = f"option cas refs/heads/new:{'0' * 40}\noption cas refs/heads/long:{'0' * 64}\n"
        with patch("sys.stdin", io.StringIO(lines)), patch("sys.stdout", out):
            h.run()
        self.assertEqual(out.getvalue().split(), ["ok", "ok"])
        self.assertEqual(h.cas_expect, {"refs/heads/new": "", "refs/heads/long": ""})


    def test_a_push_after_an_unreadable_lease_is_refused(self):
        """Git ignores the reply to ``option cas``, so the push has to refuse."""
        for dry_run in (False, True):
            h = make_helper()
            h.client = mock_client()
            h.dry_run = dry_run
            out = io.StringIO()
            with patch("sys.stdin", io.StringIO('option cas "refs/heads/x\\q:"\n')), \
                    patch("sys.stdout", out):
                h.run()
            with patch("sys.stdout", out), patch.object(h, "_preflight_safety"):
                h.cmd_push([":refs/heads/x"])
            self.assertIn("error refs/heads/x", out.getvalue())
            self.assertIn("could not read the --force-with-lease value", out.getvalue())
            self.assertTrue(out.getvalue().endswith("\n\n"), "git waits for the empty line that ends the answers")
            h.client.delete_entry.assert_not_called()

    def test_force_if_includes_is_accepted(self):
        h = make_helper()
        out = io.StringIO()
        with patch("sys.stdin", io.StringIO("option force-if-includes true\n")), patch("sys.stdout", out):
            h.run()
        self.assertEqual(out.getvalue(), "ok\n")

    def test_a_malformed_cas_is_unsupported_not_guessed_at(self):
        h = make_helper()
        out = io.StringIO()
        with patch("sys.stdin", io.StringIO("option cas main\noption cas refs/heads/m:nothex\n")), \
                patch("sys.stdout", out):
            h.run()
        self.assertEqual(out.getvalue().split(), ["unsupported", "unsupported"])
        self.assertEqual(h.cas_expect, {})
















    # -- a ref is published only for packs proven to be on the remote ---------
    def _push_one(self, listing, **kw):
        """Push main with one 8-byte pack; *listing* answers the pack directory."""
        h = make_helper()
        h.client = mock_client()
        h.repo_id = "repo1"
        h.repo_path = "/git-repo"
        h._refs_cache = {}
        h.client.list_dir.side_effect = lambda rid, path: listing(h.client) if "objects/pack" in path else []
        h.client.get_file_text.return_value = None
        for key, value in kw.items():
            setattr(h.client, key, value)
        out, err = io.StringIO(), io.StringIO()
        with patch("sys.stdout", out), patch("sys.stderr", err), \
                patch("git_remote_seafile.helper.RemoteLock"), \
                patch("git_remote_seafile.helper.rev_parse", return_value="sha1"), \
                patch("git_remote_seafile.helper.is_ancestor", return_value=True), \
                patch("git_remote_seafile.helper.get_objects_to_push", return_value=["o"]), \
                patch("git_remote_seafile.helper.create_packfile",
                      return_value=("abc", b"12345678", b"IDX")):
            h.cmd_push(["refs/heads/main:refs/heads/main"])
        ref_writes = [c for c in h.client.upload_file.call_args_list if c.args[2] == "main"]
        return h, out.getvalue(), err.getvalue(), ref_writes




    # -- every ref is fenced, not just the first -------------------------------



    # -- a landed push is not reported rejected --------------------------------



    @patch("git_remote_seafile.helper.install_packfile")
    @patch("git_remote_seafile.helper.get_git_dir")
    def test_cmd_fetch(self, mock_get_git_dir, mock_install_pack):
        h = make_helper()
        h.client = mock_client()
        h.repo_id = "repo1"
        h.repo_path = "/git-repo"

        with tempfile.TemporaryDirectory() as td:
            local_git = Path(td) / ".git"
            (local_git / "objects" / "pack").mkdir(parents=True)
            mock_get_git_dir.return_value = local_git

            # Remote has pack-1.pack and pack-2.pack
            h.client.list_dir.return_value = [
                {"name": "pack-1.pack"},
                {"name": "pack-2.pack"},
            ]
            h.client.get_file_bytes.return_value = b"PACKBYTES"

            out = io.StringIO()
            with patch("sys.stdout", out):
                h.cmd_fetch(["fetch 123 refs/heads/main"])

            # Verify packfiles were downloaded and installed
            self.assertEqual(mock_install_pack.call_count, 2)

    def test_cmd_list_empty_repository(self):
        h = make_helper()
        h.client = mock_client()
        h.repo_id = "repo1"
        h.repo_path = "/empty-repo"
        h._refs_cache = {}

        # Completely empty repository on Seafile
        h.client.list_dir.return_value = []
        h.client.get_file_text.return_value = None

        out = io.StringIO()
        with patch("sys.stdout", out):
            h.cmd_list()

        output = out.getvalue()
        self.assertEqual(output.strip(), "")
        self.assertTrue(output.endswith("\n"))

    def _empty_remote_helper(self, head=None):
        h = make_helper()
        h.client = mock_client()
        h.repo_id = "repo1"
        h.repo_path = "/moved-repo"
        h._refs_cache = {}
        h.client.list_dir.return_value = []
        h.client.get_file_text.return_value = head
        return h

    def test_an_empty_remote_this_clone_tracks_branches_from_is_refused(self):
        """ROADMAP B1: no HEAD, no ref, no pack, and tracked branches = the path is gone."""
        h = self._empty_remote_helper()
        out = io.StringIO()
        with patch("git_remote_seafile.helper.remote_tracking_refs",
                   return_value=["refs/remotes/origin/main"]) as probe,                 patch("sys.stdout", out):
            with self.assertRaises(SeafileAPIError) as caught:
                h.cmd_list()
        probe.assert_called_once_with(h.remote_name)
        self.assertIn("refs/remotes/origin/main", str(caught.exception))
        self.assertIn("git remote set-url", str(caught.exception))
        self.assertEqual(out.getvalue(), "", "nothing may reach git before the refusal")

    def test_a_push_listing_a_head_or_an_untracked_remote_is_not_refused(self):
        tracked = ["refs/remotes/origin/main"]
        for label, head, for_push, refs in (
            ("for push", None, True, tracked),
            ("a HEAD is there", "ref: refs/heads/main", False, tracked),
            ("nothing tracked", None, False, []),
        ):
            with self.subTest(label):
                h = self._empty_remote_helper(head)
                with patch("git_remote_seafile.helper.remote_tracking_refs", return_value=refs),                         patch("sys.stdout", io.StringIO()):
                    h.cmd_list(for_push=for_push)












    def _format_race_helper(self, remote_refs):
        """A helper whose remote holds *remote_refs* (``{name: sha}``) under refs/heads."""
        h = make_helper()
        h.client = mock_client()
        h.repo_id = "repo1"
        h.repo_path = "/git-repo"
        h._refs_cache = {}
        h.client.list_dir.side_effect = lambda repo_id, path: (
            [{"type": "file", "name": n} for n in remote_refs] if path.endswith("refs/heads") else []
        )
        h.client.get_file_text.side_effect = lambda repo_id, path: remote_refs.get(path.rsplit("/", 1)[-1])
        return h









    def test_a_head_read_failure_is_raised_before_any_ref_line_is_written(self):
        h = make_helper()
        h.client = mock_client()
        h.repo_id = "repo1"
        h.repo_path = "/git-repo"
        h.client.get_file_text.side_effect = SeafileAPIError("HEAD read: HTTP 503")
        out = io.StringIO()
        with patch("git_remote_seafile.helper.iter_refs",
                   side_effect=lambda c, r, p, ns, **kw: iter([(f"{ns}/main", "a" * 40)] if ns == "refs/heads" else [])),              patch("sys.stdout", out), patch("sys.stderr", io.StringIO()):
            with self.assertRaises(SeafileAPIError):
                h.cmd_list()
        self.assertEqual(out.getvalue(), "", "git must not receive a partial advertisement")

    def test_listing_retries_once_when_a_refs_directory_vanishes_and_then_succeeds(self):
        h = make_helper()
        h.client = mock_client()
        h.client.get_file_text.return_value = None
        h.repo_id = "repo1"
        h.repo_path = "/git-repo"
        calls = {"n": 0}

        def flaky(c, r, p, ns, **kw):
            if ns == "refs/heads":
                calls["n"] += 1
                if calls["n"] == 1:
                    raise SeafileAPIError("/git-repo/refs/heads/feature was listed by its parent but is now missing")
                return iter([(f"{ns}/main", "a" * 40)])
            return iter([])

        out, err = io.StringIO(), io.StringIO()
        with patch("git_remote_seafile.helper.iter_refs", side_effect=flaky),                 patch("git_remote_seafile.helper.time.sleep"),                 patch("sys.stdout", out), patch("sys.stderr", err):
            h.cmd_list()
        self.assertIn(f"{'a' * 40} refs/heads/main", out.getvalue())
        self.assertIn("retrying once", err.getvalue())

    def test_listing_does_not_retry_an_error_a_second_try_cannot_change(self):
        # A library that does not exist is the same on the second listing; the
        # retry used to print "retrying once" and fail identically.
        h = make_helper()
        h.client = mock_client()
        h.repo_id = "repo1"
        h.repo_path = "/git-repo"
        calls = {"n": 0}

        def missing(c, r, p, ns, **kw):
            calls["n"] += 1
            raise SeafilePermanentError("Seafile library not found: 'nolib'.")

        err = io.StringIO()
        with patch("git_remote_seafile.helper.iter_refs", side_effect=missing), \
                patch("git_remote_seafile.helper.time.sleep"), \
                patch("sys.stdout", io.StringIO()), patch("sys.stderr", err):
            with self.assertRaises(SeafilePermanentError):
                h.cmd_list()
        self.assertEqual(calls["n"], 1)
        self.assertNotIn("retrying once", err.getvalue())

    def test_listing_fails_rather_than_advertise_part_of_the_repository(self):
        h = make_helper()
        h.client = mock_client()
        h.repo_id = "repo1"
        h.repo_path = "/git-repo"
        out = io.StringIO()
        with patch("git_remote_seafile.helper.iter_refs",
                   side_effect=SeafileAPIError("a refs directory is now missing")),                 patch("git_remote_seafile.helper.time.sleep"),                 patch("sys.stdout", out), patch("sys.stderr", io.StringIO()):
            with self.assertRaises(SeafileAPIError):
                h.cmd_list()
        self.assertEqual(out.getvalue(), "")


    def test_a_command_that_merely_starts_like_a_known_one_is_unsupported(self):
        h = make_helper()
        h.cmd_list = MagicMock()
        h.cmd_push = MagicMock()
        for line in ("listing", "pushed refs/heads/a:refs/heads/a", "fetching abc"):
            with patch("sys.stdin", io.StringIO(line + "\n")), \
                 patch("sys.stdout", io.StringIO()), patch("sys.stderr", io.StringIO()):
                with self.assertRaises(GitError):
                    h.run()
        h.cmd_list.assert_not_called()
        h.cmd_push.assert_not_called()

    def test_helper_run_protocol_loop(self):
        h = make_helper()
        h.cmd_capabilities = MagicMock()
        h.cmd_list = MagicMock()
        h.cmd_push = MagicMock()
        h.cmd_fetch = MagicMock()

        # Simulate git sending capabilities, list, push, fetch, unknown command, and EOF
        commands = (
            "capabilities\n"
            "list\n"
            "list for-push\n"
            "push refs/heads/main:refs/heads/main\n"
            "push refs/heads/dev:refs/heads/dev\n"
            "\n"
            "fetch sha1\n"
            "fetch sha2\n"
            "\n"
            "unknown-cmd\n"
        )
        # The unknown command ends the run loudly now:
        # the helper must not go on reading an undefined protocol state.
        with patch("sys.stdin", io.StringIO(commands)), patch("sys.stdout", io.StringIO()):
            with self.assertRaises(GitError):
                h.run()

        h.cmd_capabilities.assert_called_once()
        self.assertEqual(h.cmd_list.call_count, 2)
        h.cmd_list.assert_any_call(for_push=False)
        h.cmd_list.assert_any_call(for_push=True)
        h.cmd_push.assert_called_once_with([
            "refs/heads/main:refs/heads/main",
            "refs/heads/dev:refs/heads/dev"
        ])
        h.cmd_fetch.assert_called_once_with(["sha1", "sha2"])









class TestPushDestinationValidation(unittest.TestCase):
    """A push destination is validated, not assumed.

    The helper applied ``is_valid_ref_name`` to every ref it *listed* but never
    to the destination of a push, so only a prefix test stood in the way.  That
    test accepts ``refs/heads/`` -- and ``_full_path`` strips the trailing slash
    to ``refs/heads``, which is a *directory*, which ``delete_entry`` removes as
    happily as a file.  So ``git push origin :refs/heads/`` deleted every branch
    in the repository.
    """

    def _helper(self, refs_cache=None):
        h = make_helper()
        h.client = mock_client()
        h.repo_id = "repo1"
        h.repo_path = "/git-repo"
        h._refs_cache = dict(refs_cache or {})
        return h

    def _push(self, h, spec, lock=None):
        out = io.StringIO()
        # An empty repository in format 2 (no log, no refs, no objects); the destination is judged before anything is read or written.
        with patch("sys.stdout", out), patch("git_remote_seafile.remote2.read_log", return_value=None), \
                patch.object(type(h), "_repository_has_objects", return_value=False), \
                patch("git_remote_seafile.push2._ready_to_write", return_value=True):
            h.cmd_push([spec])
        return out.getvalue()

    def test_the_validator_agrees_with_git_on_the_boundary_names(self):
        from git_remote_seafile.helper import _destination_error

        for ok in ("refs/heads/main", "refs/heads/feature/auth", "refs/tags/v1.0"):
            with self.subTest(dst=ok):
                self.assertIsNone(_destination_error(ok))
        for bad in ("refs/heads/", "refs/heads/a/", "refs/tags/", "refs/heads",
                    "refs/notes/x", "HEAD", "refs/heads/a.lock", "refs/heads/.hidden"):
            with self.subTest(dst=bad):
                self.assertIsNotNone(_destination_error(bad))

    def test_a_destination_naming_a_namespace_is_refused(self):
        for dst in ("refs/heads/", "refs/heads/a/", "refs/tags/"):
            with self.subTest(dst=dst):
                h = self._helper()
                output = self._push(h, ":" + dst)
                self.assertIn("trailing component", output)
                h.client.delete_entry.assert_not_called()

    def test_a_destination_outside_the_namespaces_is_refused(self):
        h = self._helper()
        output = self._push(h, "refs/notes/x:refs/notes/x")
        self.assertIn("refusing to push outside", output)

    def test_a_destination_git_would_reject_is_refused(self):
        h = self._helper()
        output = self._push(h, "refs/heads/a..b:refs/heads/a..b")
        self.assertIn("git-check-ref-format", output)

    def test_deleting_a_ref_that_is_not_there_is_an_error(self):
        """Not a silent `ok` -- and never a blind directory removal."""
        h = self._helper({"refs/heads/gone": "stale-sha"})
        h.client.get_file_text.return_value = None

        output = self._push(h, ":refs/heads/gone")

        self.assertIn("remote ref does not exist", output)
        h.client.delete_entry.assert_not_called()
        # The cached SHA is only usable while the ref exists; a no-op delete
        # that reported `ok` left it behind as a push exclusion.
        self.assertIn("refs/heads/gone", h._refs_cache)



class TestFetchSafety(unittest.TestCase):
    """The guardrails must run on fetch/clone, not only on push (#13).

    ``git clone seafile://Documents/code/myproject`` run from inside the synced
    ``Documents/`` library used to sail through: the clone downloaded packfiles
    straight into the synced tree and started the churn/reflection cycle the
    guardrails exist to prevent.  Fetch is read-only against the *server*, but
    it writes a whole repository into the local directory, and that directory is
    what the collision check is about.

    These tests drive the real ``check_preflight_safety`` -- only the desktop
    client's repo.db discovery is stubbed -- so the path logic under test is the
    shipping code.
    """

    @staticmethod
    def _helper(library_name="Documents", repo_path="/code/myproject", repo_id="r1"):
        h = make_helper()
        h.client = mock_client()
        h.client.get_repo_id.return_value = repo_id
        h.repo_id = repo_id
        h.repo_path = repo_path
        h.library_name = library_name
        h._refs_cache = {}
        return h

    def test_fetch_runs_the_guardrails_in_fetch_mode(self):
        """cmd_fetch must consult the guardrails, and with push_mode=False."""
        seen = {}

        def fake_check(client, library, path, push_mode=True, **kwargs):
            seen["push_mode"] = push_mode
            seen["library"] = library
            seen["path"] = path
            return []

        h = self._helper()
        with patch(
            "git_remote_seafile.helper.check_preflight_safety", side_effect=fake_check
        ), patch(
            "git_remote_seafile.helper.get_git_dir",
            side_effect=RuntimeError("reached the fetch body"),
        ):
            with patch("sys.stderr", new_callable=io.StringIO):
                with self.assertRaises(RuntimeError):
                    h.cmd_fetch([f"{'a' * 40} refs/heads/main"])

        self.assertIs(
            seen["push_mode"], False,
            "a fetch must be checked in fetch mode -- the push-only reflection "
            "gate (Trap 2) would otherwise block legitimate fetches",
        )
        self.assertEqual(seen["library"], "Documents")
        self.assertEqual(seen["path"], "/code/myproject")

    def test_clone_inside_the_synced_library_is_blocked(self):
        """The reviewer's exact scenario: clone into the tree it warns about.

        ``git clone`` runs the helper with cwd = the parent of the directory
        being created, which is not a repository yet -- so git cannot name a
        work tree and the cwd fallback is what catches this.
        """
        h = self._helper()

        with tempfile.TemporaryDirectory() as tmpdir:
            doc_dir = Path(tmpdir) / "Documents"
            inside = doc_dir / "code" / "myproject"
            inside.mkdir(parents=True)

            libs = [
                {"repo_id": "r1", "name": "Documents", "worktree": doc_dir,
                 "server_url": "https://seafile.example.com"}
            ]

            original_cwd = os.getcwd()
            os.chdir(inside)
            try:
                with patch(
                    "git_remote_seafile.safety.discover_local_synced_libraries",
                    return_value=libs,
                ), patch(
                    "git_remote_seafile.safety.get_local_work_tree",
                    return_value=None,
                ), patch(
                    "git_remote_seafile.safety.get_trusted_git_config_bool",
                    return_value=False,
                ), patch(
                    "git_remote_seafile.helper.get_git_dir",
                    side_effect=AssertionError(
                        "the fetch body ran despite the Trap 1 collision"
                    ),
                ):
                    with patch("sys.stderr", new_callable=io.StringIO):
                        with self.assertRaises(SafetyError) as ctx:
                            h.cmd_fetch([f"{'a' * 40} refs/heads/main"])
            finally:
                os.chdir(original_cwd)

        self.assertIn("Trap 1", str(ctx.exception))

    def test_the_reflection_gate_still_blocks_a_push(self):
        """Fetch skips Trap 2; the identical push is still blocked by it.

        Without the paired push assertion this test would also pass if Trap 2
        had simply been broken for everyone.
        """
        h = self._helper(repo_path="/elsewhere/repo")

        with tempfile.TemporaryDirectory() as tmpdir:
            doc_dir = Path(tmpdir) / "Documents"
            doc_dir.mkdir()
            outside = Path(tmpdir) / "outside"
            outside.mkdir()

            libs = [
                {"repo_id": "r1", "name": "Documents", "worktree": doc_dir,
                 "server_url": "https://seafile.example.com"}
            ]

            with patch(
                "git_remote_seafile.safety.get_trusted_git_config_bool", return_value=False
            ), patch.dict(os.environ, {"SEAFILE_SKIP_SAFETY_CHECKS": ""}):
                # push: the un-ignored path in a synced library is blocked
                with self.assertRaises(SafetyError) as ctx:
                    check_preflight_safety(
                        h.client, "Documents", "/elsewhere/repo",
                        local_worktree=outside, push_mode=True, synced_libs=libs,
                    )
                self.assertIn("Trap 2", str(ctx.exception))

                # fetch: the same inputs must pass, and reach the fetch body
                # -- and the spy proves the guardrails actually ran, in fetch
                # mode, rather than never being consulted at all.
                modes_seen = []
                real_check = check_preflight_safety

                def spy(client, library, path, **kwargs):
                    modes_seen.append(kwargs.get("push_mode"))
                    return real_check(client, library, path, **kwargs)

                with patch(
                    "git_remote_seafile.helper.check_preflight_safety", side_effect=spy
                ), patch(
                    "git_remote_seafile.safety.discover_local_synced_libraries",
                    return_value=libs,
                ), patch(
                    "git_remote_seafile.helper.get_git_dir",
                    side_effect=RuntimeError("reached the fetch body"),
                ):
                    with patch("sys.stderr", new_callable=io.StringIO):
                        with self.assertRaises(RuntimeError):
                            h.cmd_fetch([f"{'a' * 40} refs/heads/main"])

                self.assertEqual(
                    modes_seen, [False],
                    "the fetch must be checked exactly once, in fetch mode",
                )


class TestFetchFailureIsLoud(unittest.TestCase):
    """A failed fetch must never look like a successful one.

    cmd_fetch caught every exception, wrote the protocol terminator and
    returned normally, so the helper exited 0.  Git then reported a successful
    fetch of nothing: `git clone` produced an *empty* repository and exited 0,
    and the user only found out later.  This is the fetch half of the same
    silent-success class as the refs-listing bug.
    """

    @staticmethod
    def _helper(client):
        h = make_helper()
        h.client = client
        h.repo_id = "repo1"
        h.repo_path = "/git-repo"
        return h

    def test_a_listing_error_propagates_and_emits_no_terminator(self):
        with tempfile.TemporaryDirectory() as td:
            local_git = Path(td) / ".git"
            (local_git / "objects" / "pack").mkdir(parents=True)

            client = mock_client()
            client.list_dir.side_effect = SeafileAPIError("HTTP 500 server error")
            h = self._helper(client)

            out = io.StringIO()
            with patch("git_remote_seafile.helper.get_git_dir", return_value=local_git):
                with patch("sys.stdout", out), patch("sys.stderr", new_callable=io.StringIO):
                    with self.assertRaises(SeafileAPIError):
                        h.cmd_fetch([f"{'a' * 40} refs/heads/main"])

            self.assertEqual(
                out.getvalue(), "",
                "a failed fetch must not write the success terminator -- that is "
                "what made git report an empty repository as a successful clone",
            )

    def test_an_advertised_pack_that_cannot_be_downloaded_is_an_error(self):
        # The pack is missing on the first attempt (the listing predates a
        # concurrent gc's removal), so the fetch re-lists once and retries;
        # this client's listing never changes, so the second attempt fails
        # too and the fetch dies with the remedy named.
        with tempfile.TemporaryDirectory() as td:
            local_git = Path(td) / ".git"
            (local_git / "objects" / "pack").mkdir(parents=True)

            client = mock_client()
            client.list_dir.return_value = [
                {"name": "pack-ffffffffffffffffffffffffffffffffffffffff.pack"},
            ]
            client.get_file_bytes.return_value = None  # 404 on the download link
            h = self._helper(client)

            with patch("git_remote_seafile.helper.get_git_dir", return_value=local_git):
                with patch("sys.stdout", new_callable=io.StringIO):
                    with patch("sys.stderr", new_callable=io.StringIO) as err:
                        with self.assertRaises(SeafileAPIError) as ctx:
                            h.cmd_fetch([f"{'a' * 40} refs/heads/main"])

            self.assertIn("pack-ffffffffffffffffffffffffffffffffffffffff.pack", str(ctx.exception))
            self.assertIn(
                "still missing after the remote pack directory",
                str(ctx.exception),
                "the failure must say the re-list-and-retry already happened",
            )
            self.assertEqual(client.list_dir.call_count, 2, "exactly one re-list")
            self.assertIn("Re-listing the remote pack directory", err.getvalue())

    def test_a_pack_vanished_mid_fetch_is_relistered_and_the_replacement_fetched(self):
        """T9: a concurrent gc removed the pack between our listing and the GET.

        The re-list drops the dead name and names the merged replacement, the
        replacement downloads, and the fetch succeeds where it used to need a
        human to re-run it.
        """
        with tempfile.TemporaryDirectory() as td:
            local_git = Path(td) / ".git"
            (local_git / "objects" / "pack").mkdir(parents=True)

            client = mock_client()
            client.list_dir.side_effect = [
                [{"name": "pack-old.pack"}],  # listed, then removed by the gc
                [{"name": "pack-new.pack"}],  # the merged replacement
            ]
            client.get_file_bytes.return_value = None  # any fallback sees a 404

            def fake_download(repo_id, path, dest, progress_callback=None, max_bytes=None):
                if path.endswith("pack-old.pack"):
                    return False  # 404: gone before we got to it
                Path(dest).write_bytes(b"PACKBYTES")
                return True

            client.download_file_to.side_effect = fake_download
            h = self._helper(client)

            out = io.StringIO()
            with patch("git_remote_seafile.helper.get_git_dir", return_value=local_git):
                with patch("git_remote_seafile.helper.install_packfile") as install:
                    with patch(
                        "git_remote_seafile.helper.RemoteHelper._objects_present",
                        return_value=True,
                    ):
                        with patch("sys.stdout", out), patch("sys.stderr", new_callable=io.StringIO) as err:
                            h.cmd_fetch([f"{'a' * 40} refs/heads/main"])

            self.assertEqual(out.getvalue(), "\n", "the retried fetch must succeed")
            self.assertIn("Re-listing the remote pack directory", err.getvalue())
            self.assertIn("gone when downloaded", err.getvalue())
            self.assertEqual(client.list_dir.call_count, 2, "exactly one re-list")
            self.assertEqual(install.call_count, 1, "only the replacement installs")
            self.assertEqual(install.call_args[0][0], "pack-new.pack")

    def test_a_retry_that_cannot_serve_the_requested_tips_fails_loudly(self):
        """After the re-list the tips are in no remote pack: the fetch fails.

        The retry must never turn a remote that has genuinely lost packs into
        a successful fetch of nothing -- the silent-success class this whole
        test class exists for.
        """
        with tempfile.TemporaryDirectory() as td:
            local_git = Path(td) / ".git"
            (local_git / "objects" / "pack").mkdir(parents=True)

            client = mock_client()
            client.list_dir.side_effect = [
                [{"name": "pack-old.pack"}],
                [{"name": "pack-new.pack"}],
            ]
            client.get_file_bytes.return_value = None

            def fake_download(repo_id, path, dest, progress_callback=None, max_bytes=None):
                if path.endswith("pack-old.pack"):
                    return False
                Path(dest).write_bytes(b"PACKBYTES")
                return True

            client.download_file_to.side_effect = fake_download
            h = self._helper(client)

            with patch("git_remote_seafile.helper.get_git_dir", return_value=local_git):
                with patch("git_remote_seafile.helper.install_packfile"):
                    with patch(
                        "git_remote_seafile.helper.RemoteHelper._objects_present",
                        return_value=False,
                    ):
                        with patch("sys.stdout", new_callable=io.StringIO):
                            with patch("sys.stderr", new_callable=io.StringIO):
                                with self.assertRaises(SeafileAPIError) as ctx:
                                    h.cmd_fetch([f"{'a' * 40} refs/heads/main"])

            self.assertIn("in no remote packfile", str(ctx.exception))

    def test_a_successful_fetch_still_emits_the_terminator(self):
        # The guard against false failure: a healthy fetch must stay quiet and
        # terminate the protocol normally.
        with tempfile.TemporaryDirectory() as td:
            local_git = Path(td) / ".git"
            (local_git / "objects" / "pack").mkdir(parents=True)

            client = mock_client()
            client.list_dir.return_value = [{"name": "pack-1.pack"}]
            client.get_file_bytes.return_value = b"PACKBYTES"
            h = self._helper(client)

            out = io.StringIO()
            with patch("git_remote_seafile.helper.get_git_dir", return_value=local_git):
                with patch("git_remote_seafile.helper.install_packfile") as install:
                    with patch("sys.stdout", out), patch("sys.stderr", new_callable=io.StringIO):
                        h.cmd_fetch([f"{'a' * 40} refs/heads/main"])

            install.assert_called_once()
            self.assertEqual(out.getvalue(), "\n")

    def test_invalid_pack_name_ignored_in_fetch(self):
        with tempfile.TemporaryDirectory() as td:
            local_git = Path(td) / ".git"
            (local_git / "objects" / "pack").mkdir(parents=True)

            client = mock_client()
            client.list_dir.return_value = [
                {"name": "../evil.pack"},
                {"name": "malformed.pack"},
            ]
            h = self._helper(client)

            with patch("git_remote_seafile.helper.get_git_dir", return_value=local_git):
                with patch("sys.stdout", new_callable=io.StringIO) as out, patch("sys.stderr", new_callable=io.StringIO) as err:
                    h.cmd_fetch([f"{'a' * 40} refs/heads/main"])

            self.assertEqual(out.getvalue(), "\n")
            self.assertIn("ignoring invalid remote packfile name", err.getvalue())
            client.get_file_bytes.assert_not_called()

    def test_malformed_ref_name_ignored_in_cmd_list(self):
        client = mock_client()
        client.list_dir.side_effect = lambda repo_id, path: [
            {"name": "main", "type": "file"},
            {"name": "bad..ref", "type": "file"},
            {"name": "bad space", "type": "file"},
        ] if "refs/heads" in path else []
        client.get_file_text.return_value = "0123456789012345678901234567890123456789"
        h = self._helper(client)

        out = io.StringIO()
        err = io.StringIO()
        with patch("sys.stdout", out), patch("sys.stderr", err):
            h.cmd_list()

        output = out.getvalue()
        self.assertIn("refs/heads/main", output)
        self.assertNotIn("bad..ref", output)
        self.assertNotIn("bad space", output)
        self.assertIn("ignoring malformed ref name", err.getvalue())

    def test_truncated_pack_download_fails_with_size_mismatch(self):
        with tempfile.TemporaryDirectory() as td:
            local_git = Path(td) / ".git"
            (local_git / "objects" / "pack").mkdir(parents=True)

            client = mock_client()
            client.list_dir.return_value = [{"name": "pack-1.pack", "size": 1024}]
            client.get_file_bytes.return_value = b"SHORT_BYTES"
            del client.download_file_to  # ensure fallback to get_file_bytes
            h = self._helper(client)

            with patch("git_remote_seafile.helper.get_git_dir", return_value=local_git):
                with patch("sys.stdout", new_callable=io.StringIO), patch("sys.stderr", new_callable=io.StringIO):
                    with self.assertRaises(SeafileAPIError) as ctx:
                        h.cmd_fetch([f"{'a' * 40} refs/heads/main"])

            self.assertIn("truncated", str(ctx.exception))
            self.assertIn("the stored file is damaged", str(ctx.exception))

    def test_streaming_pack_download_via_download_file_to(self):
        with tempfile.TemporaryDirectory() as td:
            local_git = Path(td) / ".git"
            (local_git / "objects" / "pack").mkdir(parents=True)

            client = mock_client()
            client.list_dir.return_value = [{"name": "pack-1.pack", "size": 10}]
            def fake_download_file_to(repo_id, path, dest, progress_callback=None, max_bytes=None):
                Path(dest).write_bytes(b"0123456789")
                return True
            client.download_file_to.side_effect = fake_download_file_to
            h = self._helper(client)

            out = io.StringIO()
            with patch("git_remote_seafile.helper.get_git_dir", return_value=local_git):
                with patch("git_remote_seafile.helper.install_packfile") as install:
                    with patch("sys.stdout", out), patch("sys.stderr", new_callable=io.StringIO):
                        h.cmd_fetch([f"{'a' * 40} refs/heads/main"])

            client.download_file_to.assert_called()
            install.assert_called_once()
            self.assertEqual(out.getvalue(), "\n")


class TestInstalledPackState(unittest.TestCase):
    """A9 — a local repack must not make the next fetch re-download everything.

    The skip that keeps a fetch from downloading every remote pack was keyed on
    the *local* pack filenames under ``objects/pack``.  A local ``git gc``
    repacks and renames them, so the names stopped matching while the objects
    were still present, and the whole remote was fetched again.
    """

    @staticmethod
    def _helper(client):
        h = make_helper()
        h.client = client
        h.repo_id = "repo1"
        h.repo_path = "/git-repo"
        return h

    @staticmethod
    def _client(pack_name="pack-1.pack", size=9):
        client = mock_client()
        client.list_dir.return_value = [{"name": pack_name, "size": size}]
        client.get_file_bytes.return_value = b"PACKBYTES"
        return client

    def _fetch(self, local_git, client, install_side_effect=None, spec=None):
        h = self._helper(client)
        with patch("git_remote_seafile.helper.get_git_dir", return_value=local_git):
            with patch("git_remote_seafile.helper.install_packfile") as install:
                if install_side_effect is not None:
                    install.side_effect = install_side_effect
                with patch("sys.stdout", new_callable=io.StringIO):
                    with patch("sys.stderr", new_callable=io.StringIO) as err:
                        h.cmd_fetch(spec if spec is not None else ["refs/heads/main"])
        self.said = err.getvalue()
        return install

    def _state(self, local_git):
        path = local_git / "seafile" / "repo1" / "packs.json"
        return json.loads(path.read_text(encoding="utf-8"))

    def test_a_fetch_records_what_it_installed(self):
        with tempfile.TemporaryDirectory() as td:
            local_git = Path(td) / ".git"
            (local_git / "objects" / "pack").mkdir(parents=True)

            self._fetch(local_git, self._client()).assert_called_once()
            self.assertEqual(self._state(local_git)["remotes"]["/git-repo"]["pack-1.pack"], 9)

    def test_a_repack_does_not_cause_a_second_download(self):
        with tempfile.TemporaryDirectory() as td:
            local_git = Path(td) / ".git"
            pack_dir = local_git / "objects" / "pack"
            pack_dir.mkdir(parents=True)

            def install_writes(name, pack, idx=None, **kwargs):
                (pack_dir / name).write_bytes(b"INSTALLED")

            self._fetch(
                local_git, self._client(), install_side_effect=install_writes
            ).assert_called_once()
            self.assertTrue((pack_dir / "pack-1.pack").exists())

            # A local `git gc`: the object store is repacked under new names, so
            # the pack this clone downloaded is no longer a file of that name.
            # The objects are still there, which is why a second fetch must not
            # download them again.
            (pack_dir / "pack-1.pack").unlink()
            (pack_dir / "pack-repacked.pack").write_bytes(b"REPACKED")

            self._fetch(
                local_git, self._client(), install_side_effect=install_writes
            ).assert_not_called()

    def test_a_destination_with_no_state_still_downloads(self):
        with tempfile.TemporaryDirectory() as td:
            local_git = Path(td) / ".git"
            (local_git / "objects" / "pack").mkdir(parents=True)

            self._fetch(local_git, self._client()).assert_called_once()

    def test_state_recorded_for_another_destination_is_not_used(self):
        """The same library holds a different set of packs per destination."""
        with tempfile.TemporaryDirectory() as td:
            local_git = Path(td) / ".git"
            (local_git / "objects" / "pack").mkdir(parents=True)
            state_dir = local_git / "seafile" / "repo1"
            state_dir.mkdir(parents=True)
            (state_dir / "packs.json").write_text(
                json.dumps({"version": 1, "remotes": {"/other": {"pack-1.pack": 9}}}),
                encoding="utf-8",
            )

            self._fetch(local_git, self._client()).assert_called_once()

    def test_a_truncated_state_file_costs_a_download_not_a_failure(self):
        """The one way this file could cause work to be skipped is reading a
        half-written one as valid, so a damaged file must read as 'nothing'."""
        with tempfile.TemporaryDirectory() as td:
            local_git = Path(td) / ".git"
            (local_git / "objects" / "pack").mkdir(parents=True)
            state_dir = local_git / "seafile" / "repo1"
            state_dir.mkdir(parents=True)
            (state_dir / "packs.json").write_text(
                '{"version": 1, "remotes": {"/git-repo": {"pack-1.pack": ',
                encoding="utf-8",
            )

            self._fetch(local_git, self._client()).assert_called_once()

    def test_an_unknown_state_version_is_ignored(self):
        with tempfile.TemporaryDirectory() as td:
            local_git = Path(td) / ".git"
            (local_git / "objects" / "pack").mkdir(parents=True)
            state_dir = local_git / "seafile" / "repo1"
            state_dir.mkdir(parents=True)
            (state_dir / "packs.json").write_text(
                json.dumps({"version": 99, "remotes": {"/git-repo": {"pack-1.pack": 9}}}),
                encoding="utf-8",
            )

            self._fetch(local_git, self._client()).assert_called_once()

    def test_a_pruned_pack_is_not_skipped_on_the_strength_of_the_state_file(self):
        """The recorded list is a hint, and a hint must not outrank evidence.

        The helper installs *every* remote pack, whatever git asked for, so a
        single-branch clone holds objects no local ref reaches -- and a later
        ``git gc --prune`` drops them legitimately.  The state file still says
        "fetched", so trusting it skips the one download that is needed and git
        dies with "did not send all necessary objects" and no explanation.
        """
        with tempfile.TemporaryDirectory() as td:
            local_git = Path(td) / ".git"
            (local_git / "objects" / "pack").mkdir(parents=True)
            state_dir = local_git / "seafile" / "repo1"
            state_dir.mkdir(parents=True)
            (state_dir / "packs.json").write_text(
                json.dumps({"version": 1, "remotes": {"/git-repo": {"pack-1.pack": 9}}}),
                encoding="utf-8",
            )
            sha = "a" * 40
            with patch("git_remote_seafile.helper.objects_may_be_incomplete", return_value=True):
                with patch("git_remote_seafile.helper.filter_existing_objects", return_value=[]):
                    install = self._fetch(local_git, self._client(), spec=[sha])

            install.assert_called_once()
            self.assertIn("Warning: packfiles recorded as already fetched do not provide every requested object", self.said)

    def test_a_healthy_object_store_still_honours_the_recorded_list(self):
        """The retry is a fallback, not the new default: when the objects are
        present the recorded list keeps its A9 saving."""
        with tempfile.TemporaryDirectory() as td:
            local_git = Path(td) / ".git"
            (local_git / "objects" / "pack").mkdir(parents=True)
            state_dir = local_git / "seafile" / "repo1"
            state_dir.mkdir(parents=True)
            (state_dir / "packs.json").write_text(
                json.dumps({"version": 1, "remotes": {"/git-repo": {"pack-1.pack": 9}}}),
                encoding="utf-8",
            )
            sha = "b" * 40
            with patch("git_remote_seafile.helper.tips_lack_history", return_value=False):
                with patch(
                    "git_remote_seafile.helper.filter_existing_objects", return_value=[sha]
                ):
                    install = self._fetch(local_git, self._client(), spec=[sha])

            install.assert_not_called()


class TestSmartPackFetchFiltering(unittest.TestCase):
    """Smart Pack Fetch Filtering (M-9):

    If all requested commit objects in fetch_specs are already present in
    the local object store, cmd_fetch terminates cleanly without downloading
    redundant remote packfiles.
    """

    @staticmethod
    def _helper(client):
        h = make_helper()
        h.client = client
        h.repo_id = "repo1"
        h.repo_path = "/git-repo"
        return h

    def test_fetch_skips_pack_download_when_all_objects_exist_locally(self):
        client = mock_client()
        h = self._helper(client)
        sha1 = "1111111111111111111111111111111111111111"
        sha2 = "2222222222222222222222222222222222222222"
        out = io.StringIO()

        # Pin the clone-completeness probes: they read the *ambient* repository,
        # and CI checks out with --depth 1, so leaving them real would make this
        # test assert different things locally and on CI.  The object-closure
        # probe (tips_are_locally_complete) is pinned for the same reason --
        # its own behaviour, including the interrupted-fetch wedge it exists to
        # catch, is tested against real git in
        # tests.test_git_util.TestTipsAreLocallyComplete.
        with patch("git_remote_seafile.helper.objects_may_be_incomplete", return_value=False), \
                patch("git_remote_seafile.helper.tips_are_locally_complete", return_value=True), \
                patch("git_remote_seafile.helper.filter_existing_objects", return_value=[sha1, sha2]):
            with patch("sys.stdout", out), patch("sys.stderr", new_callable=io.StringIO):
                h.cmd_fetch([f"{sha1} refs/heads/main", f"{sha2} refs/heads/feature"])

        self.assertEqual(out.getvalue(), "\n")
        # client.list_dir should NOT even be called because packs are bypassed
        client.list_dir.assert_not_called()

    def test_fetch_downloads_packs_when_objects_missing_locally(self):
        with tempfile.TemporaryDirectory() as td:
            local_git = Path(td) / ".git"
            (local_git / "objects" / "pack").mkdir(parents=True)

            client = mock_client()
            client.list_dir.return_value = [{"name": "pack-1.pack"}]
            client.get_file_bytes.return_value = b"PACKBYTES"
            h = self._helper(client)
            sha1 = "1111111111111111111111111111111111111111"
            sha2 = "2222222222222222222222222222222222222222"
            out = io.StringIO()

            # Only sha1 exists locally, sha2 is missing
            with patch("git_remote_seafile.helper.objects_may_be_incomplete", return_value=False), \
                    patch("git_remote_seafile.helper.filter_existing_objects", return_value=[sha1]):
                with patch("git_remote_seafile.helper.get_git_dir", return_value=local_git):
                    with patch("git_remote_seafile.helper.install_packfile") as install:
                        with patch("sys.stdout", out), patch("sys.stderr", new_callable=io.StringIO):
                            h.cmd_fetch([f"{sha1} refs/heads/main", f"{sha2} refs/heads/feature"])

            self.assertEqual(out.getvalue(), "\n")
            client.list_dir.assert_called_once()
            install.assert_called_once()

    def test_fetch_does_not_skip_when_the_clone_may_be_incomplete(self):
        """A shallow or partial clone must not take the tip-presence shortcut.

        The tip commit can be present while its trees and blobs are not, so
        skipping the download would leave `git checkout` reporting missing
        objects -- the exact case DESIGN 7.5 documents as the heuristic's
        limitation, now closed rather than merely described.
        """
        with tempfile.TemporaryDirectory() as td:
            local_git = Path(td) / ".git"
            (local_git / "objects" / "pack").mkdir(parents=True)

            client = mock_client()
            client.list_dir.return_value = [{"name": "pack-1.pack"}]
            client.get_file_bytes.return_value = b"PACKBYTES"
            h = self._helper(client)
            sha1 = "1111111111111111111111111111111111111111"
            sha2 = "2222222222222222222222222222222222222222"
            out = io.StringIO()

            # Both objects "exist", so the old heuristic would have skipped --
            # the guard is the only thing that can withhold the skip.
            with patch("git_remote_seafile.helper.objects_may_be_incomplete", return_value=True), \
                    patch("git_remote_seafile.helper.filter_existing_objects", return_value=[sha1, sha2]):
                with patch("git_remote_seafile.helper.get_git_dir", return_value=local_git):
                    with patch("git_remote_seafile.helper.install_packfile") as install:
                        with patch("sys.stdout", out), patch("sys.stderr", new_callable=io.StringIO):
                            h.cmd_fetch([f"{sha1} refs/heads/main", f"{sha2} refs/heads/feature"])

            client.list_dir.assert_called_once()
            install.assert_called_once()

    def test_fetch_does_not_skip_when_completeness_cannot_be_determined(self):
        """Fails safe: an unanswerable probe fetches rather than skips.

        The cost of a redundant download is bandwidth; the cost of a wrong skip
        is a checkout that cannot resolve its own objects.
        """
        with tempfile.TemporaryDirectory() as td:
            local_git = Path(td) / ".git"
            (local_git / "objects" / "pack").mkdir(parents=True)

            client = mock_client()
            client.list_dir.return_value = []
            h = self._helper(client)
            sha1 = "1111111111111111111111111111111111111111"
            out = io.StringIO()

            with patch("git_remote_seafile.helper.objects_may_be_incomplete", return_value=True), \
                    patch("git_remote_seafile.helper.filter_existing_objects", return_value=[sha1]):
                with patch("git_remote_seafile.helper.get_git_dir", return_value=local_git):
                    with patch("sys.stdout", out), patch("sys.stderr", new_callable=io.StringIO):
                        h.cmd_fetch([f"{sha1} refs/heads/main"])

            client.list_dir.assert_called_once()




def _remember_refs(client, refs):
    """Make a mocked client read back what is updated in *refs* (path -> value)."""
    client.get_file_text.side_effect = lambda repo_id, path: refs.get(path)
    client.update_file.side_effect = lambda repo_id, path, content, **kw: refs.__setitem__(path, content.decode().strip())


class _FakeRemote:
    """A Seafile-shaped remote for the push path: what you PUT is what you GET.

    The push reads a ref, writes it, then reads it *again* to detect a lost
    update, because Seafile exposes no atomic compare-and-swap.  A client whose
    ``get_file_text`` returns one fixed value cannot model that sequence -- the
    pre-write read and the post-write read have to be able to differ -- so the
    earlier push tests could not express it.  This keeps a path -> content map,
    and ``clobber`` lets a test inject a competing writer that lands
    immediately after ours.
    """

    def __init__(self, clobber: dict[str, str] | None = None):
        self.files: dict[str, str] = {}
        self.clobber = dict(clobber or {})

    def upload_file(self, repo_id, parent_dir, filename, content, **kwargs):
        path = f"{parent_dir}/{filename}"
        self.files[path] = content.decode("utf-8").strip()
        if path in self.clobber:
            self.files[path] = self.clobber[path]
        return True

    def get_file_text(self, repo_id, path):
        return self.files.get(path)

    def list_dir(self, repo_id, path):
        return []

    def list_dir_checked(self, repo_id, path, *, fresh=False):
        return None          # no log folder: a repository in format 1

    def refuse_folder(self, repo_id, path):
        return None          # this remote holds no folders

    def head_commit_id(self, repo_id):
        return "head1"

    def update_file(self, repo_id, path, content, **kwargs):
        parent, _, name = path.rpartition("/")
        self.upload_file(repo_id, parent, name, content, replace=True)






class ProtocolErrorDisciplineTests(unittest.TestCase):
    """Every ``error`` line the helper writes goes through ``_proto_error``.

    Git reads the helper's stdout one line at a time, so an exception message
    carrying a newline becomes a second, invented protocol line.  Six call sites
    used to open-code the flattening and the delete path wrote the raw exception,
    which made the property a convention rather than a guarantee.

    This is a source-level check on purpose: a runtime test can only cover the
    sites someone remembered to write a case for, and a *missed* site is exactly
    the failure being guarded against.
    """

    HELPER = (
        Path(__file__).resolve().parent.parent
        / "git_remote_seafile"
        / "helper.py"
    )

    @staticmethod
    def _is_stdout_write(node: ast.AST) -> bool:
        func = getattr(node, "func", None)
        return (
            isinstance(func, ast.Attribute)
            and func.attr == "write"
            and isinstance(func.value, ast.Attribute)
            and func.value.attr == "stdout"
            and isinstance(func.value.value, ast.Name)
            and func.value.value.id == "sys"
        )

    @staticmethod
    def _literal_prefix(node: ast.AST) -> str | None:
        """The leading constant of the first argument, for ``f"error {dst} ..."``."""
        args = getattr(node, "args", None)
        if not args:
            return None
        first = args[0]
        if isinstance(first, ast.Constant) and isinstance(first.value, str):
            return first.value
        if (
            isinstance(first, ast.JoinedStr)
            and first.values
            and isinstance(first.values[0], ast.Constant)
            and isinstance(first.values[0].value, str)
        ):
            return first.values[0].value
        return None

    def _error_writers(self) -> dict[str, list[int]]:
        """``{function name: [lines]}`` for every direct ``error ...`` write."""
        tree = ast.parse(self.HELPER.read_text(encoding="utf-8", errors="replace"))
        writers: dict[str, list[int]] = {}
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for sub in ast.walk(node):
                if not isinstance(sub, ast.Call) or not self._is_stdout_write(sub):
                    continue
                prefix = self._literal_prefix(sub)
                if prefix and prefix.startswith("error "):
                    writers.setdefault(node.name, []).append(sub.lineno)
        return writers

    def test_the_push_on_the_log_reports_every_refusal_through_proto_error(self):
        source = (self.HELPER.parent / "push2.py").read_text(encoding="utf-8")
        self.assertGreater(source.count("proto_error("), 6)
        self.assertNotIn('stdout.write(f"error', source)
        self.assertNotIn('stdout.write("error', source)

    def test_the_only_function_writing_error_lines_is_proto_error(self):
        writers = self._error_writers()
        self.assertIn(
            "_proto_error", writers,
            "expected _proto_error to be the writer of 'error' lines; found "
            f"{sorted(writers)}",
        )
        bypassing = {name: lines for name, lines in writers.items() if name != "_proto_error"}
        self.assertEqual(
            bypassing, {},
            "these functions write an 'error' line directly instead of going "
            f"through _proto_error: {bypassing}",
        )








if __name__ == "__main__":
    unittest.main()
