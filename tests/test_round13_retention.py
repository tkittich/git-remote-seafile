"""The same decision at every request, source folder and placement (round 13)."""
from __future__ import annotations

import dataclasses
import hashlib
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_snapshot_payload import _PayloadFixture, snap  # noqa: E402
from test_gc2 import Gc2Case  # noqa: E402
from test_overlay_migrate import _Old  # noqa: E402
from test_upgrade2 import UpgradeCase, format1, run_git, commit_file, REPO  # noqa: E402

from git_remote_seafile import fence2, gc2, repolog, upgrade2  # noqa: E402
from git_remote_seafile.blob import cli_read, format_v1, pins, refs, overlay_ops  # noqa: E402
from git_remote_seafile.client import SeafileClient  # noqa: E402


class Rollback(Gc2Case):
    def test_two_batches_in_the_same_folder(self):
        args = self.client, self.rid, "/gc"
        earlier = dict(self.files)
        head = self.head()
        gc2.merge_small(*args, gc2.Report(), threshold=1, freeze_bytes=10**12)
        now = self.entry_time(self.head().seq) + 3 * gc2.DAY
        original = SeafileClient.batch_delete_files
        batches = []

        def restore(client, rid, folder, names):
            result = original(client, rid, folder, names)
            if not batches:
                self.files.clear()
                self.files.update(earlier)
            batches.append(names)
            return result

        with patch.object(gc2, "DELETE_BATCH", 1), patch.object(SeafileClient, "batch_delete_files", restore):
            with self.assertRaises(repolog.LogRolledBack):
                gc2.forget(*args, gc2.Report(), now=now)
        self.assertEqual(len(batches), 1)
        self.assertEqual(self.head().digest, head.digest)
        self.assertEqual(self.files, earlier)

    def test_a_restore_during_sweep_stops_the_next_orphan_delete(self):
        args = self.client, self.rid, "/gc"
        earlier = dict(self.files)
        repolog.commit(*args, lambda s: s, started_from=None)
        now = self.entry_time(1) + 100 * gc2.DAY
        for i in range(2):
            self.files[f"/gc/objects/pack2/pack-{'a'*40}-0-{i:08x}.pack"] = b"temp"
        restored = dict(self.files)
        restored.pop(repolog.entry_path("/gc", 1))
        calls = []
        original = SeafileClient.delete_file_checked

        def restore(client, rid, path):
            result = original(client, rid, path)
            if not calls:
                self.files.clear()
                self.files.update(restored)
            calls.append(path)
            return result

        with patch.object(SeafileClient, "delete_file_checked", restore):
            with self.assertRaises(repolog.LogRolledBack):
                gc2.sweep(*args, gc2.Report(), now=now)
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.files, restored)
        self.assertTrue(set(earlier) <= set(restored))


class DivergentValues(UpgradeCase):
    def test_a_missing_moved_root_cannot_be_retired(self):
        self.upgrade()
        args = self.client, self.rid, REPO
        commit_file(self.src, "late", "new\n", "late", self.env)
        run_git(["branch", "-f", "late", "HEAD"], self.src, self.env)
        tip = self.sha("late")
        format1.push(*args, self.src, self.env, ["refs/heads/late"])
        folder = upgrade2._rename_refs(*args)
        fence2.put_back(*args, None)
        read = self.client.list_dir_checked

        seen = []

        def missing(rid, path, *a, **kw):
            if path.rstrip("/").endswith("/" + folder):
                seen.append(folder)
                return None
            return read(rid, path, *a, **kw)

        with patch.object(self.client, "list_dir_checked", missing):
            with self.assertRaisesRegex(upgrade2.UpgradeError, "listed and could not be read"):
                upgrade2.upgrade(*args, say=lambda text: None, sleep=lambda sec: None)
        self.assertEqual(set(seen), {folder})
        self.assertNotIn(folder, self.head().state.taken_in)
        self.upgrade()
        self.assertIn(tip, self.head().state.refs.values())

    def check_annotations(self, late):
        args = self.client, self.rid, REPO
        if late:
            self.upgrade()
        # Force gc --full to repack rather than taking the all-reachable
        # shortcut. This obsolete annotation is absent from both source trees.
        run_git(["tag", "-a", "release", "-m", "obsolete", "main"], self.src, self.env)
        format1.push(*args, self.src, self.env, ["refs/tags/release"])
        tips = set()
        for message in ("one", "two"):
            run_git(["tag", "-f", "-a", "release", "-m", message, "main"], self.src, self.env)
            tips.add(self.sha("refs/tags/release"))
            format1.push(*args, self.src, self.env, ["refs/tags/release"])
            if message == "one":
                upgrade2._rename_refs(*args)
                fence2.put_back(*args, None)
        self.assertEqual(len(tips), 2)
        self.upgrade()
        refs = self.head().state.refs
        self.assertTrue(tips <= set(refs.values()), (tips, refs))
        self.upgrade()
        self.assertEqual(self.head().state.refs, refs)
        old = {pack.name for pack in self.head().state.packs}
        report = gc2.Report()
        gc2.full(*args, report)
        self.assertGreater(report.moved, 0, report.notes)
        self.assertFalse(old.intersection(pack.name for pack in self.head().state.packs))
        gc2.forget(*args, gc2.Report(), now=self.client.get_server_time() + 35 * gc2.DAY)
        self.assertFalse(any(f"{REPO}/objects/pack2/{name}" in self.files for name in old))
        self.assertEqual(self.head().state.refs, refs)
        from test_upgrade2 import URL
        mirror = self.work / ("annotations-" + self.tag)
        run_git(["clone", "--mirror", URL, str(mirror)], self.work, self.env)
        run_git(["fsck", "--full"], mirror, self.env)
        for name, oid in refs.items():
            if oid in tips:
                self.assertEqual(self.sha(name, mirror), oid)
                self.assertEqual(run_git(["cat-file", "-t", oid], mirror, self.env).stdout.strip(), "tag")

    def test_initial_conversion_preserves_two_annotations_on_one_commit(self):
        self.check_annotations(False)

    def test_late_conversion_preserves_two_annotations_on_one_commit(self):
        self.check_annotations(True)

    def test_lightweight_tags_are_not_fast_forwarded(self):
        from tempfile import TemporaryDirectory
        name = "refs/tags/version"
        tips = [self.sha("side"), self.sha("main")]
        with TemporaryDirectory() as td:
            walk = upgrade2.Walk(self.client, self.rid, Path(td), "sha1")
            walk.bare = self.src / ".git"
            for order in (tips, tips[::-1]):
                primary, side = upgrade2._merge_sources([{name: v} for v in order], walk)
                self.assertCountEqual([*primary.values(), *side.values()], tips)
                primary, side = upgrade2._merge_sources([{"refs/heads/main": v} for v in order], walk)
                self.assertEqual(primary, {"refs/heads/main": tips[1]})
                self.assertFalse(side)

    def test_branch_ancestry_cannot_peel_a_tag_object(self):
        from tempfile import TemporaryDirectory
        run_git(["tag", "-a", "note", "-m", "annotation", "main"], self.src, self.env)
        name = "refs/heads/topic"
        tips = [self.sha("main"), self.sha("note")]
        with TemporaryDirectory() as td:
            walk = upgrade2.Walk(self.client, self.rid, Path(td), "sha1")
            walk.bare = self.src / ".git"
            for order in (tips, tips[::-1]):
                primary, side = upgrade2._merge_sources([{name: v} for v in order], walk)
                self.assertCountEqual([*primary.values(), *side.values()], tips)

    def check_survey(self, late, hide_moved):
        args = self.client, self.rid, REPO
        if late:
            self.upgrade()
        tips = set()
        for label in ("first", "second"):
            run_git(["tag", "-fa", "same", "-m", label], self.src, self.env)
            tips.add(self.sha("refs/tags/same"))
            format1.push(*args, self.src, self.env, ["refs/tags/same"])
            if label == "first":
                first = upgrade2._rename_refs(*args)
                fence2.put_back(*args, None)
        move = upgrade2._rename_refs
        read = self.client.list_dir_checked
        hidden = []
        misses = []

        def after(*a, **kw):
            moved = move(*a, **kw)
            hidden.append(f"{REPO}/{moved if hide_moved else first}/tags")
            return moved

        def listing(rid, path="/", **kw):
            if path in hidden:
                misses.append(path)
                return []
            return read(rid, path, **kw)

        before = repolog.read_head(*args)
        with patch.object(upgrade2, "_rename_refs", after), patch.object(self.client, "list_dir_checked", listing):
            with self.assertRaisesRegex(upgrade2.UpgradeError, "survey read"):
                upgrade2.upgrade(*args, say=lambda t: None, no_backup=True, sleep=lambda _: None)
        self.assertTrue(misses)
        self.assertEqual(repolog.read_head(*args), before)
        self.upgrade()
        self.assertTrue(tips <= set(self.head().state.refs.values()))

    def test_initial_survey_remembers_the_folder_of_each_tag(self):
        self.check_survey(False, True)

    def test_late_survey_remembers_the_folder_of_each_tag(self):
        self.check_survey(True, False)

    def test_last_read_before_move(self):
        for late in (False, True):
            with self.subTest(late=late):
                self.check_last_read(late)

    def check_last_read(self, late):
        args = self.client, self.rid, REPO
        if late:
            format1.push(*args, self.src, self.env, ["refs/tags/v1"])
        before = repolog.read_head(*args)
        move = upgrade2._rename_refs
        read = self.client.list_dir_checked
        hidden = []
        arrived = "late" if late else "early"
        name = "refs/tags/" + arrived
        tip = self.sha("main")

        def race(*a, **kw):
            self.files[f"{REPO}/{name}"] = (tip + "\n").encode()
            folder = move(*a, **kw)
            hidden.append(f"{REPO}/{folder}/tags")
            return folder

        def listing(rid, path="/", **kw):
            entries = read(rid, path, **kw)
            if path in hidden:
                return [e for e in entries if e["name"] != arrived]
            return entries

        with patch.object(upgrade2, "_rename_refs", race), patch.object(self.client, "list_dir_checked", listing):
            with self.assertRaisesRegex(upgrade2.UpgradeError, "survey read"):
                upgrade2.upgrade(*args, say=lambda _: None, no_backup=True, sleep=lambda _: None)
        self.assertEqual(repolog.read_head(*args), before)
        self.upgrade()
        self.assertTrue(any(k.startswith(name) and v == tip for k, v in self.head().state.refs.items()))

    def test_shortening_never_uses_a_taken_ref_as_a_directory(self):
        for name in ("refs/" + "x" * 205, "refs/" + "x" * 210 + "/topic", "refs/" + "c" * 125):
            side = upgrade2._side_name(name, {name})
            self.assertFalse(side.startswith(name + "/"))
            self.assertLess(len(side.encode()), 128)
            run_git(["update-ref", side, self.sha("HEAD")], self.src, self.env)

    def test_nested_side_name(self):
        name = "refs/tags/" + "a" * 110 + "/" + "b" * 104
        side = upgrade2._side_name(name, set())
        run_git(["update-ref", side, self.sha("HEAD")], self.src, self.env)
        self.assertLess(len(side.encode()), len(name.encode()))
        self.assertTrue(side.startswith("refs/tags/"))
        self.assertNotEqual(side, upgrade2._side_name(name.replace("a" * 110, "c" * 110), set()))

    def test_side_names_fit_loose_refs_and_lock_files(self):
        for tag, prefix in (("a" * 245, None), ("c" * 180, None), ("\u0e01" * 82, None), ("a/" + "b" * 245, "refs/tags/a")):
            name = "refs/tags/" + tag
            taken = {prefix} if prefix else set()
            for _ in range(2):
                side = upgrade2._side_name(name, taken)
                self.assertTrue(side.startswith("refs/tags/"))
                self.assertNotIn(side, taken)
                self.assertLessEqual(len((side.split("/")[-1] + ".lock").encode()), 255)
                # The name's bytes, as this process can pass them: the C locale's encoding cannot hold the Thai letters.
                argument = side.encode("utf-8").decode(sys.getfilesystemencoding(), "surrogateescape")
                run_git(["update-ref", argument, self.sha("HEAD")], self.src, self.env)
                taken.add(side)

    def test_three_sources_with_the_same_name(self):
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as td:
            walk = upgrade2.Walk(self.client, self.rid, Path(td), "sha1")
            name = "refs/heads/topic"
            values = [self.sha("main"), self.sha("side"), self.sha("main^{tree}")]
            with patch.object(walk, "is_ancestor", return_value=False):
                primary, side = upgrade2._merge_sources([{name: v} for v in values + values], walk)
            self.assertCountEqual([*primary.values(), *side.values()], values)

    def test_two_old_writers_survive_a_retry(self):
        self.upgrade()
        args = self.client, self.rid, REPO
        tips = set()
        for side in ("left", "right"):
            run_git(["switch", "-c", side, "main"], self.src, self.env)
            commit_file(self.src, side, side + "\n", side, self.env)
            run_git(["branch", "-f", "late", "HEAD"], self.src, self.env)
            tips.add(self.sha("late"))
            format1.push(*args, self.src, self.env, ["refs/heads/late"])
            if side == "left":
                upgrade2._rename_refs(*args)
                fence2.put_back(*args, None)
        self.upgrade()
        state = self.head().state
        self.assertEqual(len(tips), 2)
        self.assertTrue(tips <= set(state.refs.values()), state.refs)
        self.upgrade()
        self.assertEqual(self.head().state.refs, state.refs)
        self.assertFalse(fence2.strays(*args, state.taken_in))


    def test_a_late_change_inside_a_moved_folder_stops_publication(self):
        real = repolog.commit

        def late(client, rid, repo, change, **kw):
            key = next(k for k in self.files if "/refs.pre2-" in k and k.endswith("/heads/main"))
            self.files[key] = (self.sha("side") + "\n").encode()
            return real(client, rid, repo, change, **kw)

        with patch.object(repolog, "commit", late):
            with self.assertRaisesRegex(upgrade2.UpgradeError, "changed during upgrade"):
                upgrade2.upgrade(self.client, self.rid, REPO, say=lambda text: None)
        self.assertIsNone(repolog.read_head(self.client, self.rid, REPO))

    def test_a_case_twin_does_not_alias_a_side_ref(self):
        taken = {"refs/heads/LATE-from-old-client"}
        new = upgrade2._side_name("refs/heads/late", taken)
        self.assertNotIn(new.casefold(), {n.casefold() for n in taken})


class StoreMigration(_Old):
    def pin(self):
        x = self.old_put("x.txt", b"local")
        pins.write(self.store, "keep", [refs.full(f"sha256:{x}")])
        return x

    def newer(self):
        data = format_v1.canon({"v": 9, "kind": "delete"})
        digest = hashlib.sha256(data).hexdigest()
        self.writer.write_named("deletes/0", f"0000000001-{digest}", data)
        self.assertTrue(self.writer.read_store().too_new)

    def test_future_already_migrated(self):
        self.pin()
        self.ok("upgrade")
        self.newer()
        before = dict(self.stub.files[self.rid])
        for flags in (("--dry-run",), ()):
            rc, out, err = self.sf("upgrade", "--forget-pins", *flags)
            self.assertNotEqual(rc, 0)
            self.assertIn("later format", out + err)
            self.assertEqual(self.stub.files[self.rid], before)

    def test_future_before_first_migration(self):
        self.pin()
        self.newer()
        before = dict(self.stub.files[self.rid])
        rc, out, err = self.sf("upgrade")
        self.assertNotEqual(rc, 0)
        self.assertIn("later format", out + err)
        self.assertEqual(self.stub.files[self.rid], before)

    def test_unreadable_delete_cannot_authorize_forgetting_a_pin(self):
        x = self.pin()
        self.ok("upgrade")
        name = next(path for path, v in self.writer.read_store().view_entries().items() if v[0] == x)
        self.ok("delete", name, "--yes")
        files = self.stub.files[self.rid]
        key = next(k for k in files if "/deletes/" in k and k.startswith(self.store.root + "/"))
        data = files[key]
        files[key] = data[:-1]
        self.stub.touch(self.rid, key)
        before = dict(files)
        for flags in (("--dry-run",), ()):
            with self.subTest(flags=flags):
                rc, out, err = self.sf("upgrade", "--forget-pins", *flags)
                self.assertIn("keep", pins.read_all(self.store))
                self.assertNotEqual(rc, 0)
                self.assertIn("incomplete", out + err)
                self.assertEqual(files, before)
        files[key] = data
        self.stub.touch(self.rid, key)
        self.assertIn("keep", pins.read_all(self.store))
        self.assertNotIn(name, self.writer.read_store().view_entries())

    def test_unreadable_layer_only_on_the_last_pin_check(self):
        self.pin()
        self.ok("upgrade")
        writer = type(self.writer)
        real = writer.read_proved
        reads = []

        def late(*args, **kw):
            reads.append(1)
            if len(reads) == 2:
                files = self.stub.files[self.rid]
                key = next(k for k in files if "/layers/" in k and k.startswith(self.store.root + "/"))
                files[key] = files[key][:-1]
                self.stub.touch(self.rid, key)
            return real(*args, **kw)

        with patch.object(writer, "read_proved", late):
            rc, out, err = self.sf("upgrade", "--forget-pins")
        self.assertGreaterEqual(len(reads), 2)
        self.assertIn("keep", pins.read_all(self.store))
        self.assertNotEqual(rc, 0)
        self.assertIn("incomplete", out + err)

    def test_a_readable_replica_can_prove_a_name(self):
        self.pin()
        self.ok("upgrade")
        files = self.stub.files[self.rid]
        key = next(k for k in files if "/layers/" in k and k.startswith(self.store.root + "/"))
        files[key + " (1)"] = files[key]
        files[key] = files[key][:-1]
        self.stub.touch(self.rid, key, key + " (1)")
        self.ok("upgrade", "--forget-pins")
        self.assertNotIn("keep", pins.read_all(self.store))

    def test_future_at_pin_removal(self):
        self.pin()
        self.ok("upgrade")
        real = overlay_ops.proved_read

        def later(*args, **kw):
            self.newer()
            return real(*args, **kw)

        with patch.object(overlay_ops, "proved_read", later):
            rc, out, err = self.sf("upgrade", "--forget-pins")
        self.assertNotEqual(rc, 0)
        self.assertIn("later format", out + err)
        self.assertIn("keep", pins.read_all(self.store))

    def stranded(self, suffix):
        self.old_put("other.txt", b"other")
        x = self.pin()
        key = f"{self.store.root}/blobs/{x[:2]}/{x}"
        files = self.stub.files[self.rid]
        files[key + suffix] = files.pop(key)
        self.stub.touch(self.rid, key + suffix, key)
        self.ok("upgrade", "--forget-pins")
        if key in files:          # brought back (W744): it has a name now, and the pin may go
            self.assertIn(x[:12], self.ok("ls", "migrated/keep", "--json"))
        else:
            self.assertIn("keep", pins.read_all(self.store))
        self.stub.clock += 90 * 86400
        self.sf("free")
        self.assertEqual(files.get(key, files.get(key + suffix)), b"local")

    def test_tombstone(self):
        self.stranded(".gc-0000aaaa00")

    def test_duplicate(self):
        self.stranded(".dup-0000aaaa-7")

    def test_numbered_tombstone(self):
        self.stranded(" (1).gc-0000aaaa00")

    def test_late_get_destination(self):
        f = self.write("docs/a", b"stored")
        self.ok("put", "docs/a")
        f.unlink()
        real = cli_read.names.ensure_contained

        def arrive(*args, **kw):
            if not f.exists():
                f.write_bytes(b"local")
            return real(*args, **kw)

        with patch.object(cli_read.names, "ensure_contained", side_effect=arrive):
            rc, out, err = self.sf("get", "docs/a")
        self.assertEqual(f.read_bytes(), b"local")
        self.assertNotEqual(rc, 0)
        self.ok("get", "docs/a", "--overwrite")
        self.assertEqual(f.read_bytes(), b"stored")

    def test_late_payload_destination(self):
        from git_remote_seafile.snapshot import payload_restore, payload_upload

        scratch = self.home / "temp"
        scratch.mkdir()
        dest = self.home / "work"
        data = b"remote"
        src = "/vault/payload2/fixture"
        self.stub.files[self.rid][src] = data
        item = {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
        digest = payload_upload._sha256_file

        def arrive(path):
            result = digest(path)
            dest.write_bytes(b"local")
            return result

        with patch.object(payload_upload, "_sha256_file", arrive):
            why = payload_restore._download_verified(self.store.client, self.rid, [src], dest, item, scratch)
        self.assertEqual(dest.read_bytes(), b"local")
        self.assertIn("could not place", why or "")

    def test_an_old_consistent_replica_cannot_forget_a_pin(self):
        x = self.pin()
        self.ok("upgrade")
        name = next(path for path, v in self.writer.read_store().view_entries().items() if v[0] == x)
        read = pins.files_of
        listing = SeafileClient.list_dir_listing
        stale = {}
        served = []

        def replica(client, rid, path, **kw):
            if path in stale:
                served.append(path)
                return stale[path]
            return listing(client, rid, path, **kw)

        def race(store, pin):
            result = read(store, pin)
            if not stale and sys._getframe(1).f_code.co_name == "_forget_pins":
                old = {store.root: store._listing(store.root)}
                for entry in old[store.root].entries:
                    if entry["type"] == "dir":
                        folder = store.root + "/" + entry["name"]
                        old[folder] = store._listing(folder)
                old.pop(store.root + "/pending")          # the replica is from before any pending record: a stale folder of them stops the run before the root is asked for
                old[store.root] = dataclasses.replace(old[store.root], entries=tuple(e for e in old[store.root].entries if e["name"] != "pending"))
                self.ok("delete", name, "--yes")
                stale.update(old)
            return result

        with patch.object(pins, "files_of", race), patch.object(SeafileClient, "list_dir_listing", replica):
            rc, out, err = self.sf("upgrade", "--forget-pins")
        self.assertIn(self.store.root, served, (rc, out, err, list(stale)))
        self.assertIn("keep", pins.read_all(self.store))
        self.assertNotEqual(rc, 0, out + err)
        self.assertNotIn(name, self.writer.read_store().view_entries())

    def test_a_missing_pin_folder_does_not_confirm_removal(self):
        from git_remote_seafile.blob.store import StoreError

        with self.assertRaisesRegex(StoreError, "could not confirm the contents"):
            pins.files_of(self.store, "missing")

    def test_an_empty_replica_cannot_confirm_removal(self):
        old = self.store._listing(self.store.root)
        self.pin()
        self.ok("upgrade")
        remove = pins.remove
        listing = SeafileClient.list_dir_listing
        removed = []
        served = []

        def forget(*a, **kw):
            answer = remove(*a, **kw)
            removed.append(answer)
            return answer

        def replica(client, rid, path, **kw):
            if removed and path == self.store.root:
                served.append(path)
                return old
            return listing(client, rid, path, **kw)

        with patch.object(pins, "remove", forget), patch.object(SeafileClient, "list_dir_listing", replica):
            rc, out, err = self.sf("upgrade", "--forget-pins")
        self.assertEqual(removed, [True])
        self.assertTrue(served)
        self.assertNotEqual(rc, 0, out + err)
        self.assertNotIn("forgot the 0.11 pin", out + err)
        self.assertIn("may already have been removed", out + err)
        self.assertNotIn("keep", pins.read_all(self.store))

    def test_pin_confirmation_preserves_transport_status(self):
        from git_remote_seafile.blob import cli_setup
        from git_remote_seafile.blob.store import StoreTransportError

        self.pin()
        self.ok("upgrade")
        real = cli_setup._pin_witness
        calls = []

        def interrupted(writer, view):
            calls.append(1)
            if len(calls) == 2:
                raise StoreTransportError("interrupted confirmation")
            return real(writer, view)

        with patch.object(cli_setup, "_pin_witness", interrupted):
            rc, out, err = self.sf("upgrade", "--forget-pins", "--json")
        self.assertEqual(len(calls), 2)
        self.assertEqual(rc, 3, out + err)
        self.assertNotIn("keep", pins.read_all(self.store))
        self.assertIn("may already have been removed", out)
        self.assertIn("interrupted confirmation", out)

    def test_an_unconfirmed_removal_does_not_report_success(self):
        self.pin()
        self.ok("upgrade")
        for answer in (False, True):
            with self.subTest(answer=answer), patch.object(pins, "remove", return_value=answer):
                rc, out, err = self.sf("upgrade", "--forget-pins")
                self.assertNotIn("forgot the 0.11 pin", out + err)
                self.assertNotEqual(rc, 0)
                self.assertIn("could not confirm removal", out + err)
                self.assertIn("keep", pins.read_all(self.store))

    def test_changed_pin_content_is_not_removed(self):
        self.pin()
        self.ok("upgrade")
        read = pins.files_of
        changed = []

        def replace(store, pin):
            result = read(store, pin)
            if not changed and sys._getframe(1).f_code.co_name == "_forget_pins":
                key = pins.pin_folder(store, pin) + "/" + next(iter(result))
                self.stub.files[self.rid][key] = ("sha256:" + "1" * 64 + "\n").encode()
                self.stub.touch(self.rid, key)
                changed.append(key)
            return result

        with patch.object(pins, "files_of", replace):
            rc, out, err = self.sf("upgrade", "--forget-pins")
        self.assertIn("changed during upgrade", out + err)
        self.assertNotEqual(rc, 0)
        self.assertTrue(changed)
        self.assertIn("keep", pins.read_all(self.store))

    def test_late_numbered_object_keeps_its_pin(self):
        from git_remote_seafile.blob import overlay_migrate
        self.pin()
        digest = "a" * 64
        pins.write(self.store, "keep", [refs.full("sha256:" + digest)])
        self.ok("upgrade")
        gone = overlay_migrate.really_gone
        arrived = []

        def restore(store, ref):
            verdict = gone(store, ref)
            if verdict and ref.hex == digest:
                store.client.upload_file(store.repo_id, store.blob_dir(digest), digest + " (1)", b"bytes", replace=False)
                arrived.append(digest)
            return verdict

        with patch.object(overlay_migrate, "really_gone", restore):
            rc, out, err = self.sf("upgrade", "--forget-pins")
        self.assertIn("appeared during upgrade", out + err)
        self.assertNotEqual(rc, 0)
        self.assertTrue(arrived)
        self.assertIn("keep", pins.read_all(self.store))

    def test_names_taken_back_between_the_proof_and_the_removal(self):
        """Opus review 2026-12-26: "forgot the pin: every file it kept has a name", exit 0, and no name was left."""
        self.pin()
        self.ok("upgrade")
        remove = pins.remove

        def restored_first(store, pin, **kwargs):
            names = [n for n in self.stub.files[self.rid] if "/layers/" in n]
            for name in names:
                del self.stub.files[self.rid][name]
            self.stub.touch(self.rid, *names)
            return remove(store, pin, **kwargs)

        with patch.object(pins, "remove", restored_first):
            rc, out, err = self.sf("upgrade", "--forget-pins")
        self.assertNotEqual(rc, 0, out + err)
        self.assertNotIn("forgot the 0.11 pin", out)
        self.assertIn("now has no name", err)

    def test_bytes_lost_between_the_proof_and_the_removal(self):
        x = self.pin()
        self.ok("upgrade")
        remove = pins.remove

        def lost_first(store, pin, **kwargs):
            for name in [n for n in self.stub.files[self.rid] if n.endswith("/" + x)]:
                del self.stub.files[self.rid][name]
                self.stub.touch(self.rid, name)
            return remove(store, pin, **kwargs)

        with patch.object(pins, "remove", lost_first):
            rc, out, err = self.sf("upgrade", "--forget-pins")
        self.assertNotEqual(rc, 0, out + err)
        self.assertIn("now has no stored bytes", err)

    def test_name_lost_during_pin_read(self):
        x = self.pin()
        self.ok("upgrade")
        name = next(path for path, v in self.writer.read_store().view_entries().items() if v[0] == x)
        read = pins.files_of
        deleted = []

        def race(store, pin):
            result = read(store, pin)
            if not deleted and sys._getframe(1).f_code.co_name == "_forget_pins":
                deleted.append(name)
                self.ok("delete", name, "--yes")
            return result

        with patch.object(pins, "files_of", race):
            rc, out, err = self.sf("upgrade", "--forget-pins")
        self.assertEqual(deleted, [name])
        self.assertIn("keep", pins.read_all(self.store))
        self.assertIn("the pin keep is kept", out + err)


class FetchedHistory(_PayloadFixture):
    def test_the_walk_must_cover_the_original_remote(self):
        rc, out, err = self.snapshot()
        self.assertEqual(rc, 0, out + err)
        head = self.head()
        branch = next(iter(head.state.refs))
        before = self.server_files()
        for tips in ({}, {branch: "a" * 40}, {**head.state.refs, "refs/tags/x": "a" * 40}):
            with self.subTest(tips=tips):
                # The starting and ending refs agree, but the actual walk saw a different revision.
                walk = snap.payload_gc_run._History({}, 1, 1, tips, [], 0)
                with patch.object(snap.payload_gc_run, "_hashes_in_history", return_value=walk):
                    rc, out, err = self.gc("--payload-delete")
                self.assertNotEqual(rc, 0, out + err)
                self.assertIn("history fetched for cleanup", err + out)
                self.assertEqual(self.server_files(), before)


class InterruptedCopy(unittest.TestCase):
    def test_a_failed_copy_does_not_unlink_a_replacement(self):
        import errno
        import os
        import shutil
        import tempfile
        from unittest.mock import Mock
        from git_remote_seafile.blob import store

        with tempfile.TemporaryDirectory() as td:
            source = Path(td) / "temp"
            source.write_bytes(b"ours")
            target = Path(td) / "target"

            def replace_then_fail(src, dst, size):
                dst.close()
                replacement = Path(td) / "theirs"
                replacement.write_bytes(b"theirs")
                os.replace(replacement, target)
                raise OSError(errno.ENOSPC, "full")

            with patch.object(store, "os", Mock(wraps=os)) as system, patch.object(shutil, "copyfileobj", replace_then_fail), \
                    patch.object(__import__("git_remote_seafile.fileplace", fromlist=["_rename_new"]), "_rename_new", return_value=None):
                system.name = "posix"
                system.link.side_effect = OSError(errno.EOPNOTSUPP, "no links")
                for k in ("O_WRONLY", "O_CREAT", "O_EXCL", "O_BINARY"):
                    setattr(system, k, getattr(os, k, 0))
                with self.assertRaises(OSError):
                    store.place_new(source, target)
            self.assertTrue(target.exists())
            self.assertEqual(target.read_bytes(), b"theirs")
