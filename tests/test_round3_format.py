"""Round 3 of the 0.12 review (ISSUES_0.12, reviews/0.12/round3-*): what a 0.12 binary does with a repository a later version wrote.  The format freezes at release, so these are
pinned now: a later version's new value is a newer format and not damage (F2), a 0.12 writer or deleter refuses before it acts (F1), a log may one day start above 0 (F5), a list
name is only ever the shape writers make.  Run with ``unittest``, not pytest."""

from __future__ import annotations

import hashlib
import json
import pathlib
import sys
import unittest
from types import SimpleNamespace

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from e2e_harness import SeafileStub  # noqa: E402

from git_remote_seafile import lists2, gc2, repolog  # noqa: E402
from git_remote_seafile.client import SeafileClient  # noqa: E402
from tests.cooldown import faked_sleep

REPO = "/repo"


def _entry(seq: int, state: "repolog.State", parent: str = "", **change: object) -> bytes:
    """The bytes of an entry as a later version might write them: *change* replaces or adds fields of the body, and the checksum is made again."""
    body = json.loads(repolog.encode(seq, parent, state, "n" * 32).split(b"\n")[0])
    body.update(change)
    line = json.dumps(body, sort_keys=True, separators=(",", ":")).encode("ascii")
    return line + b"\n" + hashlib.sha256(line).hexdigest().encode("ascii") + b"\n"


class _Log(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.stub = SeafileStub().start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.stub.stop()

    def setUp(self) -> None:
        self.stub.reset()
        self.client = SeafileClient(server_url=self.stub.base_url, token="e2e-token")
        self.rid = self.client.get_repo_id("testlib")

    def put(self, seq: int, data: bytes) -> None:
        folder, _, name = repolog.entry_path(REPO, seq).rpartition("/")
        self.client.mkdir_p(self.rid, folder)
        self.client.upload_file(self.rid, folder, name, data, replace=False)


class ANewerWriterIsNotDamage(_Log):
    def test_a_new_value_in_an_entry_that_asks_for_a_newer_writer_is_a_newer_format(self):
        state = repolog.State(refs={"refs/heads/main": "a" * 40})
        self.put(0, _entry(0, state, write=2, retired=[{"name": "x-1-abcd0123", "sha256": "f" * 64, "kind": "a-kind-0-12-does-not-know", "since": 1}]))
        head = repolog.read_head(self.client, self.rid, REPO)
        self.assertEqual(head.state.refs, {"refs/heads/main": "a" * 40}, "a reader still reads what a fetch needs")
        self.assertEqual(head.state.write, 2)

    def test_a_value_a_reader_needs_that_it_does_not_know_is_a_newer_format_and_not_damage(self):
        self.put(0, _entry(0, repolog.State(), write=2, object_format="sha512"))
        with self.assertRaises(repolog.NewerFormat):
            repolog.read_head(self.client, self.rid, REPO)

    def test_the_same_value_in_an_entry_of_this_version_is_damage(self):
        self.put(0, _entry(0, repolog.State(), retired=[{"name": "x-1-abcd0123", "sha256": "f" * 64, "kind": "nonsense", "since": 1}]))
        with self.assertRaises(repolog.LogDamaged):
            repolog.read_head(self.client, self.rid, REPO)

    def test_a_later_form_of_the_cleanup_record_is_no_damage_to_a_reader(self):
        self.put(0, _entry(0, repolog.State(), write=2, seen=["a", "new", "shape"]))
        self.assertIsNone(repolog.read_head(self.client, self.rid, REPO).state.seen)


class EveryWriterRefusesANewerRepository(_Log):
    def setUp(self) -> None:
        super().setUp()
        self.put(0, _entry(0, repolog.State(), write=2))

    def test_the_writer_head_refuses_and_the_plain_head_reads(self):
        self.assertEqual(repolog.read_head(self.client, self.rid, REPO).state.write, 2)
        with self.assertRaises(repolog.NewerFormat):
            repolog.writer_head(self.client, self.rid, REPO)

    def test_gc_sweep_and_forget_delete_nothing_in_it(self):
        self.client.mkdir_p(self.rid, f"{REPO}/payload2/ab")
        self.client.upload_file(self.rid, f"{REPO}/payload2/ab", "ab" + "0" * 62 + "-9-abcd0123", b"x", replace=False)
        report = gc2.Report()
        for step in (gc2.sweep, gc2.forget):
            with self.assertRaises(repolog.NewerFormat):
                step(self.client, self.rid, REPO, report)
        self.assertIn(f"{REPO}/payload2/ab/" + "ab" + "0" * 62 + "-9-abcd0123", {f"{REPO}/payload2/ab/{e['name']}" for e in self.client.list_dir(self.rid, f"{REPO}/payload2/ab")})


class TheLogMayStartAboveZeroOneDay(_Log):
    def test_a_log_whose_first_folders_are_gone_reads_when_the_head_names_its_base(self):
        base = repolog.SHARD_SIZE
        state = repolog.State(refs={"refs/heads/main": "a" * 40})
        first = _entry(base, state, parent="", write=2, log_base=base)
        self.put(base, first)
        head = repolog.read_head(self.client, self.rid, REPO)
        self.assertEqual((head.seq, head.state.log_base), (base, base))

    def test_a_missing_first_folder_without_a_base_is_still_damage(self):
        self.put(repolog.SHARD_SIZE, _entry(repolog.SHARD_SIZE, repolog.State()))
        with self.assertRaises(repolog.LogDamaged):
            repolog.read_head(self.client, self.rid, REPO)

    def test_a_clone_that_remembers_an_entry_that_is_gone_is_told_to_accept_the_rollback(self):
        base = repolog.SHARD_SIZE
        self.put(base, _entry(base, repolog.State(), parent="", write=2, log_base=base))
        head = repolog.read_head(self.client, self.rid, REPO)
        with self.assertRaises(repolog.LogRolledBack):
            repolog.check_not_rolled_back(self.client, self.rid, REPO, head, (3, "a" * 64))


class AListNameIsTheShapeWritersMake(unittest.TestCase):
    def test_a_server_numbered_copy_is_not_a_list_name(self):
        good = repolog.State(indexes=(repolog.Listed("index-3-0123abcd", "e" * 64),))
        repolog.encode(0, "", good, "n" * 32)
        bad = repolog.State(indexes=(repolog.Listed("index-3-0123abcd (1)", "e" * 64),))
        with self.assertRaises(ValueError):
            repolog._check("", bad)


class AnUndoesOwnExpiresDecidesNothing(unittest.TestCase):
    """Round 3, R3-PROOF 6: a skewed or hostile undo with ``expires`` 0 must not make ``free`` refuse for good (the deadline is the server's: the delete's listed time plus its wait)."""

    def test_an_undo_that_says_it_expired_at_zero_does_not_wedge_the_verdict(self):
        from git_remote_seafile.blob import format_v1 as fmt
        from git_remote_seafile.blob import overlay as ov
        tree = {"": {"mtime_ns": 0, "entries": [["x", "f", 1, 0, 0, "a" * 64]]}}
        layer = {"v": 1, "kind": "layer", "seq": 1, "parents": [], "expires": 10**6, "machine": "m", "complete": [], "links": {"skipped": [], "followed": []}, "tree": tree}
        lp, ld, lid = fmt.encode("layer", layer)
        origin = {"v": 1, "kind": "setting", "nonce": "1" * 16, "seq": 0, "name": "origin", "value": "abcd", "machine": "m"}
        op, od, _ = fmt.encode("setting", origin)
        delete = {"v": 1, "kind": "delete", "nonce": "2" * 16, "seq": 2, "wait": 5, "machine": "m", "path": "x", "layer": None}
        dp, dd, did = fmt.encode("delete", delete)
        undo = {"v": 1, "kind": "undo", "nonce": "3" * 16, "seq": 3, "expires": 0, "machine": "m", "cancels": did, "paths": "all"}
        up, ud, _ = fmt.encode("undo", undo)
        store = ov.load([(op, 10, od), (lp, 20, ld), (dp, 30, dd), (up, 31, ud)])
        self.assertEqual(store.verdict(None)[0], "free")
        self.assertTrue(lid)


class AnEmptyLogWithAnOldLayoutBesideItIsNotAnEmptyRepository(_Log):
    """Round 3, F4: an upgrade whose first entry was stored damaged left a log with nothing readable and the old layout moved aside; a reader must not show that as empty."""

    def test_void_only_with_a_moved_aside_refs_folder_is_named_not_empty(self):
        self.put(0, b"not an entry\n")
        head = repolog.read_head(self.client, self.rid, REPO)
        self.assertEqual(head.seq, -1)
        self.assertIsNone(repolog.void_with_material(self.client, self.rid, REPO))
        self.client.mkdir_p(self.rid, f"{REPO}/refs.pre2-abcd0123/heads")
        self.client.upload_file(self.rid, f"{REPO}/refs.pre2-abcd0123/heads", "main", b"a" * 40, replace=False)
        self.assertEqual(repolog.void_with_material(self.client, self.rid, REPO), "refs.pre2-abcd0123")

    def test_a_damaged_first_entry_is_not_a_blank_upgrade_target(self):
        self.put(0, b"not an entry\\n")
        with self.assertRaisesRegex(repolog.LogDamaged, "unreadable final log"):
            repolog.commit(self.client, self.rid, REPO, lambda parent: repolog.State(refs={"refs/heads/main": "a" * 40}), started_from=None)
        self.assertEqual(repolog.read_head(self.client, self.rid, REPO).top, 0)


class RepairDeletesOnlyWhatIsNotARecord(unittest.TestCase):
    """Round 3, F3: ``sfblob status --repair`` never deletes a record that parses and names a kind, even one this version cannot decode."""

    def test_garbage_is_garbage_and_a_record_of_a_later_version_is_not(self):
        import gzip
        from git_remote_seafile.blob import cli_status
        later = json.dumps({"v": 2, "kind": "layer", "tree": {"": {"entries": [["x", "a-new-kind-of-entry"]]}}}).encode()
        self.assertFalse(cli_status._is_garbage(gzip.compress(later, mtime=0)))
        self.assertFalse(cli_status._is_garbage(later))
        self.assertTrue(cli_status._is_garbage(b"\x1f\x8b\x08 truncated"))
        self.assertTrue(cli_status._is_garbage(b"not json at all"))
        self.assertTrue(cli_status._is_garbage(b"[1, 2]"))
        self.assertTrue(cli_status._is_garbage(b'{"v":1,"kind":"layer"}'), "of this format and not valid in it: damage, or planted (round 4, F8)")


class TheCanonicalGrammarOnThePage(unittest.TestCase):
    """Round 8 (Opus F3): ``FORMAT_2_BYTES.md`` states the spelling; this holds the writer to the sentence, character by character."""

    def test_the_escapes_the_page_names(self):
        from git_remote_seafile import repolog
        self.assertEqual(repolog.canonical_json("\x7f/\u00e9\U0001F600\b\x01\"\\\t"), '"\\u007f/\\u00e9\\ud83d\\ude00\\b\\u0001\\"\\\\\\t"')

    def test_keys_are_in_code_point_order_not_utf16_order(self):
        from git_remote_seafile import repolog
        text = repolog.canonical_json({"\U0001F600": 1, "\uffff": 2})          # U+1F600 > U+FFFF: last by code point (JavaScript's UTF-16 order puts it first)
        self.assertLess(text.index("uffff"), text.index("ud83d"))

    def test_the_forms_the_page_forbids_are_refused_by_the_reader(self):
        from git_remote_seafile import repolog
        for bad in (b'{"a":"\\u00E9"}', b'{"a":"\\u000a"}', b'{"a":"\x7f"}', b'{"a":"\\/"}', b'{"a": 1}', b'{"a":-0}', b'{"a":1.0}'):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                repolog.parse_canonical(bad)


class ACommitNamesOnlyPacksTheServerHolds(_Log):
    """Round 8 (Opus 6.5; class S): the one gate for every writer, so that none has to remember to list the packs again before its entry."""

    def test_an_entry_naming_a_pack_that_is_not_there_is_refused_and_one_that_is_there_is_written(self):
        pack = repolog.Pack("pack-aa-0-aaaaaaaa.pack", 3, "a" * 64)
        with self.assertRaises(repolog.LogError) as caught:
            repolog.commit(self.client, self.rid, REPO, lambda state: repolog.State(refs={"refs/heads/main": "a" * 40}, packs=(pack,)), started_from=None)
        self.assertIn("pack-aa-0-aaaaaaaa.pack", str(caught.exception))
        self.assertIsNone(repolog.read_head(self.client, self.rid, REPO), "refused before the write; the look after it comes too late for a reader")
        self.client.mkdir_p(self.rid, f"{REPO}/objects/pack2")
        for ext in (".pack", ".idx"):
            self.client.upload_file(self.rid, f"{REPO}/objects/pack2", f"pack-aa-0-aaaaaaaa{ext}", b"abc", replace=False)
        won = repolog.commit(self.client, self.rid, REPO, lambda state: repolog.State(refs={"refs/heads/main": "a" * 40}, packs=(pack,)), started_from=None)
        self.assertEqual(won.state.packs, (pack,))


class AnAdoptCopyThatFailsPartlyKeepsWhatArrived(_Log):
    """Round 8 (R5-6a): one refused batch ended the whole folder's copy and counted every file skipped, though other batches had landed."""

    def test_the_files_that_arrived_are_taken_and_the_others_are_counted(self):
        from unittest import mock
        from git_remote_seafile import payload2
        from git_remote_seafile.client import SeafileAPIError
        old = f"{REPO}/payload/objects/ab"
        self.client.mkdir_p(self.rid, old)
        names = {f"{'ab' + '0' * 61}{i}": 3 for i in range(3)}
        for n in names:
            self.client.upload_file(self.rid, old, n, b"abc", replace=False)
        real = self.client.copy_entries

        def one_fails(repo_id, src, wanted, dst):
            real(repo_id, src, [n for n in wanted if not n.endswith("2")], dst)
            raise SeafileAPIError("refused")
        with mock.patch.object(self.client, "copy_entries", side_effect=one_fails):
            adopted, skipped = payload2.copy_under_new_names(self.client, self.rid, REPO, f"{REPO}/payload/objects", {"ab": names}, 5)
        self.assertEqual((len(adopted), skipped), (2, 1))


class TemporariesLiveInTheirOwnFolder(_Log):
    """W184 (round 9, Opus): at a repository that is the library's root, a ``tmp-<n>-*`` of the person's own was deleted by ``gc``."""

    def temporaries(self, base: str) -> str:
        return f"{base}/grs-tmp"

    def put(self, folder: str, name: str) -> None:
        self.client.mkdir_p(self.rid, folder or "/")
        self.client.upload_file(self.rid, folder or "/", name, b"y", replace=False)

    def test_what_is_below_the_floor_in_the_folder_goes_and_nothing_else_anywhere(self):
        for base in (REPO, ""):
            with self.subTest(base=base or "library root"):
                temporaries = self.temporaries(base)
                for name in ("2-a.b_c", "2-a.b_c (1)", "5-at-the-floor", "9-later", "notanumber", "tmp-1-x"):
                    self.put(temporaries, name)
                self.client.mkdir_p(self.rid, f"{temporaries}/3-folder")
                self.put(f"{temporaries}/3-folder", "x")
                for name in ("tmp-1-experiments.txt", "tmp-3-notes.txt", "payload2-adopt-1-abcd0123"):
                    self.put(base, name)
                self.client.mkdir_p(self.rid, f"{base}/tmp-2-backup")
                self.put(f"{base}/tmp-2-backup", "results.csv")
                files = self.stub.files[self.rid]
                before = {k for k in files if "grs-tmp" not in k}
                report = gc2.Report()
                gc2._sweep_temporaries(self.client, self.rid, base, SimpleNamespace(floor=5, broken=()), report, before=lambda: None)
                self.assertEqual({k for k in files if "grs-tmp" not in k}, before, "nothing outside the folder is touched")
                left = sorted(str(e["name"]) for e in self.client.list_dir(self.rid, temporaries, fresh=True))
                self.assertEqual(left, ["5-at-the-floor", "9-later", "notanumber", "tmp-1-x"])
                self.assertEqual(report.swept, 3)          # the numbered copy too

    def test_no_temporary_folder_is_nothing_to_do(self):
        report = gc2.Report()
        gc2._sweep_temporaries(self.client, self.rid, REPO, SimpleNamespace(floor=5, broken=()), report, before=lambda: None)
        self.assertEqual((report.swept, report.notes), (0, None))


class TheExtensionKeyAndTheRetiredTime(unittest.TestCase):
    """Round 8 (Opus 8.1, 8.3): ``x`` is ignored wherever it stands, and a retired record carries the time it was added."""

    @staticmethod
    def entry(mutate=lambda body: None, retired=()):
        import hashlib
        import json
        from git_remote_seafile import repolog
        state = repolog.State(packs=(repolog.Pack("pack-aa-0-aaaaaaaa.pack", 1, "a" * 64),), retired=retired)
        body = json.loads(repolog.encode(5, "0" * 64, state, "n" * 16).split(b"\n")[0])
        mutate(body)
        raw = repolog.canonical_json(body).encode("ascii")
        return raw + b"\n" + hashlib.sha256(raw).hexdigest().encode("ascii") + b"\n"

    def test_x_is_read_and_ignored_in_the_entry_and_in_every_record(self):
        from git_remote_seafile import repolog

        def add(body):
            body["x"] = {"note": [1]}
            body["packs"][0]["x"] = {"a": 1}
            body["retired"][0]["x"] = {}
        keep = (repolog.Retired("replaced-1-aaaaaaaa", "b" * 64, "replaced", 4),)
        _digest, _parent, state = repolog._decode(self.entry(add, keep), 5)
        self.assertEqual(state.packs[0].name, "pack-aa-0-aaaaaaaa.pack")
        self.assertEqual(state.retired[0].name, "replaced-1-aaaaaaaa")
        self.assertEqual((state.x, state.packs[0].x, state.retired[0].x), ('{"note":[1]}', '{"a":1}', "{}"))
        again = repolog._decode(repolog.encode(6, _digest, state, "m" * 16), 6)[2]          # a rewrite by this version carries every one of them forward
        self.assertEqual((again.x, again.packs[0].x, again.retired[0].x), (state.x, state.packs[0].x, state.retired[0].x))

    def test_an_entry_stored_gzip_compressed_must_be_in_the_canonical_spelling_too(self):
        import gzip
        import hashlib
        from git_remote_seafile import repolog
        good = self.entry()
        body = good.split(b"\n")[0]
        for line in (body, body.replace(b'"seq":5', b'"seq": 5')):
            framed = line + b"\n" + hashlib.sha256(line).hexdigest().encode() + b"\n"
            packed = gzip.compress(framed, mtime=0)
            if line is body:
                repolog._decode(packed, 5)
            else:
                with self.assertRaises(repolog.NewerFormat if False else repolog.LogDamaged):
                    repolog._decode(packed, 5)

    def test_x_that_is_not_an_object_is_damage_and_an_unknown_key_is_still_newer(self):
        from git_remote_seafile import repolog
        with self.assertRaises(repolog.LogDamaged):
            repolog._decode(self.entry(lambda body: body.__setitem__("x", 1)), 5)
        with self.assertRaises(repolog.LogDamaged):
            repolog._decode(self.entry(lambda body: body["packs"][0].__setitem__("x", [])), 5)
        with self.assertRaises(repolog.NewerFormat):
            repolog._decode(self.entry(lambda body: body["packs"][0].__setitem__("y", {})), 5)

    def test_a_retired_record_is_stamped_when_added_and_keeps_its_time_after(self):
        import json
        from git_remote_seafile import repolog
        added = repolog.Retired("replaced-1-aaaaaaaa", "b" * 64, "replaced", 5)
        older = repolog.Retired("replaced-0-bbbbbbbb", "c" * 64, "removed", 2)
        body = json.loads(repolog.encode(5, "0" * 64, repolog.State(retired=(added, older)), "n" * 16).split(b"\n")[0])
        self.assertGreater(body["retired"][0]["at"], 0)
        self.assertNotIn("at", body["retired"][1], "a record with no recorded time does not get this entry's")
        stamped = repolog.Retired("replaced-2-cccccccc", "d" * 64, "replaced", 2, 1234)
        body = json.loads(repolog.encode(6, "0" * 64, repolog.State(retired=(stamped,)), "n" * 16).split(b"\n")[0])
        self.assertEqual(body["retired"][0]["at"], 1234)
        state = repolog._decode(self.entry(retired=(stamped,)), 5)[2]
        self.assertEqual(state.retired[0].at, 1234)
        with self.assertRaises(repolog.LogDamaged):
            repolog._decode(self.entry(lambda b: b["retired"][0].__setitem__("at", -1), (stamped,)), 5)


class WhatTheFrozenFieldsMean(_Log):
    """Round 9 (Opus F4, F5, F6): fields that cannot change after 0.12.0."""

    def test_at_is_stamped_again_when_since_is_restarted(self):
        from dataclasses import replace
        old = repolog.Retired("retired-1-aaaaaaaa", "a" * 64, "removed", 3, 1000)
        state = repolog.State(retired=(replace(old, since=9),))
        body = __import__("json").loads(repolog.encode(9, "0" * 64, state, "n" * 16).split(b"\n")[0])
        self.assertGreater(body["retired"][0]["at"], 1000, "a list whose clock restarts is not a month old")
        self.assertEqual(__import__("json").loads(repolog.encode(9, "0" * 64, repolog.State(retired=(old,)), "n" * 16).split(b"\n")[0])["retired"][0]["at"], 1000, "one that is not restarted keeps its time")

    def test_a_newer_writers_time_is_not_damage(self):
        entry = TheExtensionKeyAndTheRetiredTime.entry(lambda b: (b.__setitem__("write", 2), b["retired"][0].__setitem__("at", "1.5")), (repolog.Retired("retired-1-aaaaaaaa", "a" * 64, "removed", 3),))
        state = repolog._decode(entry, 5)[2]
        self.assertEqual(state.write, 2)

    def test_seen_takes_x_and_an_unknown_key_in_it_is_newer_not_damaged(self):
        seen = repolog.Listed("seen-1-aaaaaaaa", "a" * 64, '{"a":1}')
        state = repolog.State(seen=seen)
        data = repolog.encode(5, "0" * 64, state, "n" * 16)
        self.assertEqual(repolog._decode(data, 5)[2].seen, seen)
        with self.assertRaises(repolog.NewerFormat):
            repolog._decode(TheExtensionKeyAndTheRetiredTime.entry(lambda b: b.__setitem__("seen", {"name": "seen-1-aaaaaaaa", "sha256": "a" * 64, "new": 1})), 5)
        with self.assertRaises(repolog.LogDamaged):
            repolog._decode(TheExtensionKeyAndTheRetiredTime.entry(lambda b: b.__setitem__("seen", {"name": "seen-1-aaaaaaaa", "sha256": "a" * 64, "x": 1})), 5)

    def test_a_list_whose_x_is_not_an_object_is_damaged(self):
        import hashlib
        data = repolog.canonical_json({"format": 2, "names": [], "x": 1}).encode("ascii")
        self.client.mkdir_p(self.rid, f"{REPO}/lists2")
        self.client.upload_file(self.rid, f"{REPO}/lists2", "removed-1-aaaaaaaa", data, replace=False)
        with self.assertRaises(lists2.DamagedList):
            lists2.read_body(self.client, self.rid, REPO, "removed-1-aaaaaaaa", hashlib.sha256(data).hexdigest())

    def test_a_list_of_a_later_format_is_a_newer_repository_not_a_damaged_list(self):
        """``repair`` sets a damaged list aside; a newer one must be left for the newer version (round 10, R10-6)."""
        for later in (3, 9):
            with self.subTest(format=later):
                data = repolog.canonical_json({"format": later, "names": []}).encode("ascii")
                self.client.mkdir_p(self.rid, f"{REPO}/lists2")
                self.client.upload_file(self.rid, f"{REPO}/lists2", f"removed-{later}-aaaaaaaa", data, replace=False)
                with self.assertRaises(repolog.NewerFormat):
                    lists2.read_body(self.client, self.rid, REPO, f"removed-{later}-aaaaaaaa", hashlib.sha256(data).hexdigest())

    def test_a_format_that_is_not_a_whole_number_above_two_is_damage(self):
        for odd in ("3", True, 1, 2.5, None):
            with self.subTest(format=odd):
                data = repolog.canonical_json({"format": odd, "names": []}).encode("ascii")
                name = f"removed-{abs(hash(repr(odd))) % 1000}-bbbbbbbb"
                self.client.mkdir_p(self.rid, f"{REPO}/lists2")
                self.client.upload_file(self.rid, f"{REPO}/lists2", name, data, replace=False)
                with self.assertRaises(lists2.DamagedList):
                    lists2.read_body(self.client, self.rid, REPO, name, hashlib.sha256(data).hexdigest())


class ALaterFormatOfARetiredListDoesNotStopARestore(unittest.TestCase):
    """Round 10 review, F2: ``retired_names_for`` never raises (it is a search for a second chance); a list of a newer format is said and kept unread."""

    def test_the_search_says_it_and_goes_on(self):
        import types
        from unittest import mock
        from git_remote_seafile import payload2
        data = repolog.canonical_json({"format": 3, "names": ["payload2/ab/" + "ab" * 32 + "-1-abcd0123"]}).encode("ascii")

        class Client:
            def get_file_bytes(self, *args, **kwargs):
                return data

        name = "removed-3-abcd0123"
        session = object.__new__(payload2.Session)
        session.client, session.repo_id, session.repo_path = Client(), "r", "/x"
        session.head = types.SimpleNamespace(state=types.SimpleNamespace(retired=(repolog.Retired(name, hashlib.sha256(data).hexdigest(), "removed", 3, 0),)))
        session._retired_cache, session.unread = {}, {}
        with mock.patch("sys.stderr"):
            self.assertEqual(session.retired_names_for("ab" * 32), [])
        self.assertIn(name, session.unread, "a caller must not take 'not found' for an answer")


class AVaultOfAnySizeCanBeIndexed(_Log):
    def test_the_names_are_split_over_as_many_index_files_as_the_limit_needs(self):
        from unittest.mock import patch
        from git_remote_seafile import payload2
        names = [f"{i:02x}" + "0" * 62 + "-5-abcd0123" for i in range(5)]
        with patch.object(payload2, "MAX_NAMES_PER_INDEX", 2):
            listed = payload2.write_indexes(self.client, self.rid, REPO, 5, names)
        self.assertEqual(len(listed), 3)
        got = payload2.read_listing(self.client, self.rid, REPO, tuple(listed))
        self.assertEqual(sum(len(v) for v in got.names.values()), 5)
        self.assertEqual(payload2.write_indexes(self.client, self.rid, REPO, 5, []), [])


class DeletesGoAFolderAtATime(_Log):
    """Round 3, C5/B(a): one request and one library commit for up to 100 names of a folder, and a folder that has a pack's name is never sent."""

    def test_250_files_and_a_folder_are_three_requests_and_the_folder_stays(self):
        from unittest.mock import patch
        files = self.stub.files.setdefault(self.rid, {})
        for i in range(250):
            files[f"/x/pack2/f{i}"] = b"x"
        files["/x/pack2/adir/keep"] = b"y"
        calls: "list[tuple[str, int]]" = []
        real_batch = self.client.batch_delete_files

        def spy_batch(repo, folder, names):
            calls.append((folder, len(names)))
            self.assertNotIn("adir", names)
            return real_batch(repo, folder, names)

        report = gc2.Report()
        with patch.object(self.client, "batch_delete_files", side_effect=spy_batch):
            sent = gc2._delete_batches(self.client, self.rid, {"/x/pack2": [f"f{i}" for i in range(250)] + ["adir"]}, report, before=lambda: None)
        self.assertEqual((sent, [n for _f, n in calls]), (250, [100, 100, 50]))
        self.assertIn("/x/pack2/adir/keep", self.stub.files[self.rid])

    def test_a_folder_that_cannot_be_listed_is_said_and_nothing_in_it_is_sent(self):
        from unittest.mock import patch
        from git_remote_seafile.client import SeafileAPIError

        report = gc2.Report()
        with patch.object(self.client, "list_dir", side_effect=SeafileAPIError("502")), \
             patch.object(self.client, "batch_delete_files", side_effect=AssertionError("must not be called")):
            self.assertEqual(gc2._delete_batches(self.client, self.rid, {"/x": ["a"]}, report, before=lambda: None), 0)
        self.assertTrue(report.notes)


class AGzipEntryAndListAreReadByThisVersion(_Log):
    """Round 3, G1: a later version may store an entry or a list compressed; a reader of this version, frozen at release, inflates it (within the limits) and still checks the hash."""

    def test_a_gzipped_entry_reads_and_a_bomb_does_not(self):
        import gzip
        plain = _entry(0, repolog.State(refs={"refs/heads/main": "a" * 40}))
        self.put(0, gzip.compress(plain, mtime=0))
        self.assertEqual(repolog.read_head(self.client, self.rid, REPO).state.refs, {"refs/heads/main": "a" * 40})
        with self.assertRaises(ValueError):
            repolog.inflate(gzip.compress(b"0" * 10_000, mtime=0), 1_000)

    def test_a_gzipped_list_is_read_against_the_hash_of_its_stored_bytes_and_a_non_text_name_is_refused(self):
        import gzip
        from git_remote_seafile import lists2
        from git_remote_seafile.client import SeafileAPIError
        good = gzip.compress(repolog.canonical_json({"format": 2, "names": ["a-1-abcd0123"]}).encode(), mtime=0)
        self.client.mkdir_p(self.rid, f"{REPO}/lists2")
        self.client.upload_file(self.rid, f"{REPO}/lists2", "removed-1-abcd0123", good, replace=False)
        self.assertEqual(lists2.read_list(self.client, self.rid, REPO, "removed-1-abcd0123", hashlib.sha256(good).hexdigest()), ["a-1-abcd0123"])
        spaced = gzip.compress(json.dumps({"format": 2, "names": ["a-1-abcd0123"]}).encode(), mtime=0)          # inside gzip too, one spelling only
        self.client.upload_file(self.rid, f"{REPO}/lists2", "removed-3-abcd0123", spaced, replace=False)
        with self.assertRaises(SeafileAPIError):
            lists2.read_list(self.client, self.rid, REPO, "removed-3-abcd0123", hashlib.sha256(spaced).hexdigest())
        bad = json.dumps({"format": 2, "names": [1, 2]}).encode()
        self.client.upload_file(self.rid, f"{REPO}/lists2", "removed-2-abcd0123", bad, replace=False)
        with self.assertRaises(SeafileAPIError):
            lists2.read_list(self.client, self.rid, REPO, "removed-2-abcd0123", hashlib.sha256(bad).hexdigest())


class TheFormatsAreReadInTheOneSpellingTheyAreWritten(unittest.TestCase):
    """Second-reader review (W168): the implementation took a duplicate key, ``0.0`` for ``0``, spaces and raw UTF-8, so a strict second reader would have read a different repository."""

    def test_only_the_writers_spelling_is_read(self):
        from git_remote_seafile import repolog

        good = repolog.canonical_json({"b": [1, 2], "a": {"x": "\u00e9"}}).encode("ascii")
        self.assertEqual(repolog.parse_canonical(good), {"a": {"x": "\u00e9"}, "b": [1, 2]})
        for bad in (b'{"a":1,"a":2}', b'{"a":0.0}', b'{"a":NaN}', b'{"a":1e0}', b'{"a": 1}', "{\"a\":\"\u00e9\"}".encode("utf-8"), b'{"b":1,"a":2}', b'{"a":1}\n', b'\xef\xbb\xbf{"a":1}'):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                repolog.parse_canonical(bad)

    def test_an_entry_in_another_spelling_is_a_damaged_one_even_when_its_checksum_holds(self):
        import hashlib
        from git_remote_seafile import repolog

        entry = repolog.encode(0, "", repolog.State(), "n" * 16)
        body = entry.split(b"\n")[0]
        spaced = json.dumps(json.loads(body), sort_keys=True).encode("ascii")          # same content, the default spacing
        forged = spaced + b"\n" + hashlib.sha256(spaced).hexdigest().encode("ascii") + b"\n"
        repolog._decode(entry, 0)
        with self.assertRaises(repolog.LogDamaged):
            repolog._decode(forged, 0)


class TheFreezeOfTheReaders(unittest.TestCase):
    """Round 8 (R5-2a, R5-2b, R5-2c): what a later version writes is newer, never damaged, however it is spelled or sized."""

    @staticmethod
    def framed(body: bytes) -> bytes:
        import hashlib
        return body + b"\n" + hashlib.sha256(body).hexdigest().encode("ascii") + b"\n"

    def test_an_entry_of_another_format_is_newer_whatever_its_spelling(self):
        from git_remote_seafile import repolog

        for body in (b'{"format": 3, "seq": 0}', b'{"format":3,"seq":0,"x":0.5}', '{"format":3,"name":"\u00e9"}'.encode("utf-8")):
            with self.subTest(body=body), self.assertRaises(repolog.NewerFormat):
                repolog._decode(self.framed(body), 0)

    def test_a_key_inside_a_record_is_as_new_as_one_at_the_top(self):
        import json
        from git_remote_seafile import repolog

        entry = repolog.encode(0, "", repolog.State(packs=(repolog.Pack("pack-aa-0-aaaaaaaa.pack", 1, "a" * 64),)), "n" * 16).split(b"\n")[0]
        body = json.loads(entry)
        body["packs"][0]["extra"] = 1
        spelled = repolog.canonical_json(body).encode("ascii")
        with self.assertRaises(repolog.NewerFormat):
            repolog._decode(self.framed(spelled), 0)

    def test_a_compressed_list_larger_than_this_version_reads_is_newer_not_damaged(self):
        import gzip
        from unittest import mock
        from git_remote_seafile import lists2, repolog

        data = gzip.compress(repolog.canonical_json({"format": 2, "names": ["a" * 40] * 50}).encode("ascii"), mtime=0)

        class Client:
            def get_file_bytes(self, *args, **kwargs):
                return data

        import hashlib
        with mock.patch.object(lists2, "MAX_LIST_BYTES", 100), self.assertRaises(repolog.NewerFormat):
            lists2.read_body(Client(), "r", "/x", "index-1-abcd0123", hashlib.sha256(data).hexdigest())


class AnUndoMayLeaveExpiresOut(unittest.TestCase):
    def test_a_record_without_the_writers_expires_is_valid_and_a_wrong_one_is_not(self):
        from git_remote_seafile.blob import format_v1 as fmt
        base = {"v": 1, "kind": "undo", "nonce": "3" * 16, "seq": 3, "machine": "m", "cancels": "a" * 64, "paths": "all"}
        fmt.encode("undo", dict(base))
        fmt.encode("undo", {**base, "expires": 5})
        with self.assertRaises(fmt.FormatError):
            fmt.encode("undo", {**base, "expires": "soon"})


class ATrottleIsWaitedOutByEveryThread(unittest.TestCase):
    """Round 3, B(i): a 429 that tells one thread to wait makes every thread of the process wait, not each learn it alone."""

    def test_the_cooldown_one_thread_starts_holds_the_others_and_is_capped(self):
        import threading
        import time
        from unittest.mock import patch
        from git_remote_seafile import client as client_mod
        with patch.object(client_mod, "_COOLDOWN_UNTIL", 0.0):
            client_mod._start_cooldown(1000.0)                                 # a server that asks for a long wait: capped
            self.assertLessEqual(client_mod._COOLDOWN_UNTIL - time.monotonic(), client_mod.RETRY_AFTER_CAP_SECONDS + 0.5)
            with faked_sleep(lambda _seconds: setattr(client_mod, "_COOLDOWN_UNTIL", 0.0)) as slept:
                threads = [threading.Thread(target=client_mod._wait_cooldown) for _ in range(3)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()
        self.assertTrue(slept, "a thread that finds a cooldown running waits")
        self.assertTrue(all(s <= client_mod.RETRY_AFTER_CAP_SECONDS for s in slept))


    def test_a_429_answer_starts_the_cooldown_the_other_threads_wait_for(self):
        from unittest.mock import MagicMock, patch

        from git_remote_seafile import client as client_mod
        adapter = client_mod.SeafileClient(server_url="https://example.invalid", token="t").session.get_adapter("https://example.invalid")
        answers = [MagicMock(status_code=429, headers={"Retry-After": "7"}), MagicMock(status_code=200, headers={})]
        started: "list[float]" = []
        with patch.object(adapter, "patient", True), patch.object(adapter, "_raw_send", lambda request, *a, **k: answers.pop(0)), \
                patch.object(client_mod, "_start_cooldown", started.append), patch.object(client_mod, "_wait_cooldown", lambda: None):
            self.assertEqual(adapter.send(MagicMock(method="GET", url="https://example.invalid/x")).status_code, 200)
        self.assertEqual(started, [7.0])


class AListingWithoutASizeIsAnError(unittest.TestCase):
    """Round 3: a size the server did not give is not 0."""

    def test_no_size_is_refused_and_a_size_is_read(self):
        from git_remote_seafile import upgrade2
        self.assertEqual(upgrade2._listed_size({"name": "a", "size": 0}), 0)
        for entry in ({"name": "a"}, {"name": "a", "size": None}, {"name": "a", "size": "5"}, {"name": "a", "size": True}, {"name": "a", "size": -1}):
            with self.assertRaises(upgrade2.UpgradeError):
                upgrade2._listed_size(entry)

    def test_the_sizes_of_a_listing_are_its_files_and_none_without_one(self):
        from git_remote_seafile import listing
        from git_remote_seafile.client import ListedButUnreadableError
        self.assertEqual(listing.file_sizes([{"name": "a", "size": 5, "type": "file"}, {"name": "d", "type": "dir"}, {"name": "e", "size": 0}]), {"a": 5, "e": 0})
        with self.assertRaisesRegex(ListedButUnreadableError, "without a size"):
            listing.file_sizes([{"name": "a", "size": 5}, {"name": "b"}])
        self.assertEqual(listing.file_sizes([{"name": "a", "size": 5}, {"name": "b"}], {"a"}), {"a": 5}, "an odd file nobody asked about stops nothing")

    def test_a_pack_listed_without_a_size_is_not_said_to_be_gone(self):
        from git_remote_seafile import repolog
        from git_remote_seafile.client import ListedButUnreadableError
        pack = repolog.Pack("pack-x.pack", 5, "0" * 64)

        class Listing:
            def list_dir(self, *args, **kwargs):
                return [{"name": pack.name, "type": "file"}]

        with self.assertRaises(ListedButUnreadableError):
            repolog._new_packs_not_there(Listing(), "r", "/x", None, repolog.State(packs=(pack,)))


class ARepairedCopyIsListedOnTheLogTheRunBeganFrom(_Log):
    def test_a_library_put_back_after_the_session_read_it_is_not_written_on(self):
        from git_remote_seafile import payload2
        state = repolog.State(refs={"refs/heads/main": "a" * 40})
        self.put(0, _entry(0, state))
        session = payload2.Session(self.client, self.rid, REPO)
        folder, _, name = repolog.entry_path(REPO, 0).rpartition("/")
        self.client.delete_entry(self.rid, f"{folder}/{name}")
        self.put(0, repolog.encode(0, "", state, "f" * 32))          # another entry 0: put back and written on
        session.fresh["ab" * 32] = f"{'ab' * 32}-1-deadbeef"
        session.replaced.add("ab" * 32)
        with self.assertRaises(repolog.LogRolledBack):
            session.list_replacements()


class EveryWriterCarriesEveryField(unittest.TestCase):
    """Round 5: ``repair`` and the take-in built a new state from the fields they knew and dropped ``log_base``: a writer changes a copy of its parent, never builds one anew."""

    def test_only_the_first_entry_of_a_log_is_built_field_by_field(self):
        import ast
        package = pathlib.Path(__file__).resolve().parents[1] / "git_remote_seafile"
        built: "dict[str, int]" = {}
        for path in package.rglob("*.py"):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.Call) and getattr(node.func, "attr", getattr(node.func, "id", "")) == "State" and getattr(getattr(node.func, "value", None), "id", "repolog") == "repolog":
                    built[path.name] = built.get(path.name, 0) + 1
        self.assertEqual(built, {"push2.py": 1, "repolog.py": 2, "upgrade2.py": 1}, "a new one is for a repository with no log, or the entry as it is read; change a parent with replace()")


class ARepairedCopyNotYetListedIsListedEvenWhenAnotherAlreadyIs(_Log):
    def test_one_of_two_index_files_in_the_head_does_not_mean_both(self):
        from git_remote_seafile import payload2
        state = repolog.State(refs={"refs/heads/main": "a" * 40})
        self.put(0, _entry(0, state))
        session = payload2.Session(self.client, self.rid, REPO)
        first = payload2.write_index(self.client, self.rid, REPO, 1, [f"{'ab' * 32}-1-deadbeef"])
        second = payload2.write_index(self.client, self.rid, REPO, 1, [f"{'cd' * 32}-1-deadbeef"])
        repolog.commit(self.client, self.rid, REPO, lambda s: repolog.State(**{**s.__dict__, "indexes": (first,)}), started_from=None)
        session.indexes, session.replaced = (first, second), {"cd" * 32}
        self.assertTrue(session.list_replacements())
        self.assertIn(second, repolog.read_head(self.client, self.rid, REPO).state.indexes)


if __name__ == "__main__":
    unittest.main()
