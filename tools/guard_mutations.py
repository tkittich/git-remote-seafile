"""Remove each guard in the table below, one at a time, and run the test that is meant to catch it: it must go RED.

    python tools/guard_mutations.py            # every entry (a few minutes)
    python tools/guard_mutations.py 3 14       # only those numbered

Two reviewers independently deleted guards of the blob store (round 6: 8 of 12 and 5 of 24) and the suite stayed green; this
table is how that is kept from coming back.  Add a row for every guard a test is written for (``tools/mutate_check.py`` does one
hand-picked mutation; this one keeps the list).  A row whose pattern no longer matches exactly once is STALE and fails the run: fix the row when the code moves.  A row may
carry flags after its test: ``posix`` / ``nt`` (the guard only runs on that platform; elsewhere it prints SKIPPED and does not
fail: run it where it can), ``error_ok`` (the mutation makes the code raise and the test notices; reviewed).  A red
that is only an *error* fails the run unless the row says ``error_ok``; one that never ends, unless it says ``hangs``.  Exit status 1 for a survivor, a stale row or an
unreviewed error.  The working tree
is restored after every row, also on Ctrl-C; do not edit files while it runs.
"""
import os
import subprocess
import sys

T = "tests.test_blob_round6b."
B = "git_remote_seafile/blob/"
M = [
    (B + "store.py", "self._prove_temporary(directory, temp, ref, size)", "pass", T + "ReadBackProofTests.test_a_failed_read_back_raises_and_nothing_gets_the_name"),
    (B + "store.py", "os.O_WRONLY | os.O_CREAT | os.O_EXCL", "os.O_WRONLY | os.O_CREAT", T + "FetchTests.test_without_hard_links_a_name_taken_in_the_window_is_not_replaced", "posix", "error_ok"),
    (B + "store.py", 'stage = destination.with_name(f".sfblob-part-{os.urandom(8).hex()}")', 'stage = destination.with_name(f"{destination.name}.sfblob-part-{os.urandom(8).hex()}")', T + "FetchTests.test_the_staging_name_does_not_depend_on_the_file_name", "error_ok"),
    (B + "store.py", "        self._refuse_vault_neighbours()\n", "", T + "RootRefusalTests"),
    (B + "store.py", "while True:          # up to and including the library root, which is the empty path", "while parent:", T + "RootRefusalTests.test_a_store_beside_a_vault_at_the_library_root_is_refused"),
    (B + "pins.py", "        if not found:", "        if False:", T + "PinTests.test_an_empty_pin_file_is_an_error_not_a_pin_of_nothing"),
    (B + "pins.py", '    if name == "ls":', "    if False:", T + "PinTests.test_ls_is_not_a_pin_name"),
    (B + "cache.py", "            elif not _names_the_open_file(fd, path):\n                return 0", "            elif False:\n                return 0", T + "CacheTests.test_a_lock_file_that_is_no_longer_the_one_opened_is_not_unlinked", "posix"),
    (B + "cache.py", 'if os.name == "nt" and stat.S_ISREG(_lstat_mode(final)):', "if final.exists():", T + "CacheTests.test_admit_never_chmods_what_a_link_at_the_name_points_to", "posix"),
    (B + "cache.py", "if grace > 0 and now - atime < grace:", "if now - atime < GRACE_SECONDS:", T + "CacheTests.test_an_explicit_size_evicts_what_was_just_handed_out"),
    (B + "store.py", "            if not keep:\n                part.unlink(missing_ok=True)\n            # A kept partial", "            if True:\n                part.unlink(missing_ok=True)\n            # A kept partial", T + "FetchTests.test_a_kept_partial_survives_three_dropped_transfers"),
    (B + "store.py", 'part = Path(tempfile.gettempdir()) / f"sfblob-cat-', 'part = self.cache.partial_dir() / f"sfblob-cat-', T + "FetchTests.test_cat_stages_outside_the_cache_and_cleans_up_on_ctrl_c", "error_ok"),
    (B + "store.py", 'with open(source, "rb") as src, open(stage, "xb") as dst:', 'with open(source, "rb") as src, open(destination, "xb") as dst:', T + "FetchTests.test_a_failed_get_to_leaves_no_half_file_and_the_rerun_works"),
    (B + "store.py", "            pins.check_name(pin)          # a bad name is refused", "            pass          # a bad name is refused", T + "PutGuardTests.test_a_pin_name_is_checked_before_the_marker_is_written"),
    (B + "store.py", "else self._listed_size(ref, fresh=bool(pin))", "else self._listed_size(ref)", T + "PutGuardTests.test_a_pinned_put_asks_the_server_not_a_listing_it_remembers"),
    (B + "store.py", "if self._listed_size(ref, fresh=True) != size:", "if False:", T + "PutGuardTests.test_the_listing_after_the_upload_must_show_the_size"),
    (B + "store.py", 'if e.get("type") != "dir"]      # a folder named like an object is not one', "]", T + "PutGuardTests.test_a_short_reference_does_not_match_a_folder_named_like_an_object"),
    (B + "pins.py", "    if back != body:", "    if False:", T + "PinTests.test_a_pin_must_read_back_as_written"),
    (B + "pins.py", "        if data is None:", "        if False:", T + "PinTests.test_a_pin_file_that_cannot_be_read_stops_the_read", "error_ok"),
    (B + "gcreport.py", "elif _OBJECT.fullmatch(name) and name.startswith(fan_name):", "elif _OBJECT.fullmatch(name):", T + "GcReportTests.test_the_report_names_what_is_not_the_stores"),
    (B + "gcreport.py", "len({r.hex for r in wanted})", "len(wanted)", T + "GcReportTests.test_a_reference_named_twice_is_one_object_of_the_pin"),
    ("git_remote_seafile/gitcred.py", "if not token or _BAD.search(token):", "if not token:", T + "SmallFixTests.test_a_token_with_a_line_feed_is_never_handed_to_git"),
    ("git_remote_seafile/snapshot/restore_only.py", ' or re.match(r"^[A-Za-z]:", path)', "", T + "SmallFixTests.test_a_drive_letter_behind_dot_slash_is_refused"),
    ("git_remote_seafile/client.py", "if not asked_git and self._credentials_from_git", "if self._credentials_from_git", T + "SmallFixTests.test_git_is_asked_for_a_credential_once_when_the_config_asks_for_it"),
    # round 7 (Opus)
    (B + "store.py", 'then="nothing was stored, run again")\n        except BaseException:\n            self._drop(directory, temp)', 'then="nothing was stored, run again")\n        except BaseException:\n            pass', T + "RoundSevenTests.test_a_read_that_failed_proves_nothing_and_deletes_nothing"),
    (B + "store.py", 'if unknown.get("incompat"):', "if False:", T + "RoundSevenTests.test_an_unknown_incompat_feature_refuses_everything"),
    (B + "store.py", "        self.check_root(create=True)\n        self.require_writable()", "        self.check_root(create=True)", T + "RoundSevenTests.test_an_unknown_ro_compat_feature_lets_a_store_be_read_but_not_written"),
    (B + "store.py", "        self.check_root(create=False)          # a full reference skips", "        pass          # a full reference skips", T + "RoundSevenTests.test_an_unknown_incompat_feature_refuses_everything"),
    (B + "pins.py", "if isinstance(listed, int) and not isinstance(listed, bool) and listed != len(data):", "if False:", T + "RoundSevenTests.test_a_pin_body_shorter_than_the_listing_says_is_refused"),
    (B + "record.py", 'if text.startswith("\\ufeff"):', "if False:", T + "RecordRoundSevenTests.test_a_path_cannot_start_with_a_byte_order_mark"),
    (B + "record.py", "if len(fields) > 3:", "if False:", T + "RecordRoundSevenTests.test_a_line_with_more_fields_says_a_newer_version_may_have_written_it"),
    (B + "gcreport.py", "if name in _NEWER_ROOT:", "if False:", T + "RoundSevenTests.test_the_report_keeps_a_newer_versions_entries_apart_from_foreign_ones"),
    # round 7, from Gemini, DeepSeek and Qwen
    (B + "store.py", "        # one byte long is a CR, which is JSON whitespace and reads fine; anything that does not parse fails here.\n        self._read_marker()", "        # one byte long is a CR, which is JSON whitespace and reads fine; anything that does not parse fails here.\n        pass", T + "PutGuardTests.test_a_marker_that_is_not_a_marker_when_read_back_is_refused"),
    (B + "store.py", "        # one byte long is a CR, which is JSON whitespace and reads fine; anything that does not parse fails here.\n        self._read_marker()", "        if self.client.get_file_bytes(self.repo_id, f\"{self.root}/{MARKER}\") != body:\n            raise StoreError(\"did not read back\")", T + "PutGuardTests.test_two_first_puts_both_succeed_and_the_winners_marker_stays", "error_ok"),
    (B + "store.py", "            self._refuse_unfit_root(entries, names)          # what the real put would refuse", "            pass          # what the real put would refuse", T + "DryRunRefusalTests"),
    (B + "store.py", "            if not place_new(stage, destination):\n                raise DestinationExists(f\"{destination} already exists; get does not overwrite\")", "            os.replace(stage, destination)", T + "FetchTests.test_get_to_that_loses_a_race_for_the_name_keeps_the_other_file", "error_ok"),
    (B + "gcreport.py", "or not _FANOUT.fullmatch(fan_name):", "or len(fan_name) != 2:", T + "ReportAndPinRoundSevenTests.test_the_markers_copy_a_pin_comment_and_a_wrong_fanout_name"),
    (B + "gcreport.py", "elif _TEMPORARY.fullmatch(name) and name.startswith(fan_name):", "elif _TEMPORARY.fullmatch(name):", T + "ReportAndPinRoundSevenTests.test_the_markers_copy_a_pin_comment_and_a_wrong_fanout_name"),
    (B + "gcreport.py", '_MARKER_COPY = re.compile(r" \\((\\d+|SFConflict [^)]*)\\)" + re.escape(MARKER) + "|" + ', '_MARKER_COPY = re.compile(r"(?!)" + "|" + ', T + "ReportAndPinRoundSevenTests.test_the_markers_copy_a_pin_comment_and_a_wrong_fanout_name"),
    (B + "pins.py", 'enumerate(text.split("\\n"), 1)', "enumerate(text.splitlines(), 1)", T + "ReportAndPinRoundSevenTests.test_a_pin_file_may_carry_comment_lines_and_u2028_is_not_a_line_break", "error_ok"),
    (B + "pins.py", ' or line.lstrip().startswith("#")', "", T + "ReportAndPinRoundSevenTests.test_a_pin_file_may_carry_comment_lines_and_u2028_is_not_a_line_break", "error_ok"),
    ("git_remote_seafile/client.py", "        if resp.status_code in (301, 302):", "        if False:", T + "RenameRedirectTests.test_a_301_names_the_landing_in_its_location_and_is_not_followed"),
    ("tools/gates.py", '                modules.update(_blob_tests(root))\n                modules.update({"test_entry_points", "test_docs_consistency"})', '                modules.update({"test_entry_points", "test_docs_consistency"})', T + "GatesMappingTests"),
    ("git_remote_seafile/client.py", "                if not unchanged:\n                    file_resp.close()", "                if False:\n                    file_resp.close()", "tests.test_client_resume.ResumeTests.test_a_partial_that_changes_while_the_request_runs_is_not_appended_to"),
    # round 8 (Opus)
    (B + "store.py", "            if not isinstance(value, list) or not all(isinstance(name, str) for name in value):", "            if False:", T + "RoundSevenTests.test_a_feature_value_that_is_not_a_list_of_names_refuses_the_store"),
    (B + "store.py", "            self.check_root(create=False)          # reads the marker: a store this version may not write is refused here too\n            self.require_writable()", "            pass", T + "RoundSevenTests.test_a_dry_run_into_a_read_only_store_is_refused"),
    ("tools/gates.py", "            if reached & _blob_imports(root):\n                modules.update(_blob_tests(root))", "            pass", T + "GatesMappingTests"),
    # round 8, batch 2 (DeepSeek, Gemini)
    ("git_remote_seafile/client.py", " or folder != asked:", ":", T + "LandingNameTests.test_a_landing_that_is_not_a_plain_name_is_refused"),
    ("git_remote_seafile/client.py", "where = unquote(next(", "where = (next(", T + "LandingNameTests.test_a_plus_in_a_name_stays_a_plus"),
    (B + "store.py", "        if not self._marker_checked:\n            self.check_root(create=False)          # the marker's feature lists", "        if False:\n            self.check_root(create=False)          # the marker's feature lists", T + "RoundSevenTests.test_the_pins_api_on_a_fresh_store_object_still_honours_the_marker"),
    # folded in from 0.11.1: status, --subset, pin --from-record, exit code 3
    # round 9: the short read-back is a failed read, a dropped connection during it is exit 3
    (B + "store.py", "        if seen.size < size:", "        if False:", "tests.test_blob_round6b.ReadBackProofTests.test_a_body_that_ended_early_proves_nothing_and_stores_nothing"),
    (B + "store.py", 'raise _failure(f"could not read {what} back to prove it', 'raise StoreError(f"could not read {what} back to prove it', "tests.test_blob_round6b.ReadBackProofTests.test_a_dropped_connection_during_the_read_back_is_a_transport_failure_that_stores_nothing", "error_ok"),
    # structured --json failures
    # the 0.12 overlay has its own table, run the same way: tools/mutations_overlay.py
    # D1a and D1b: a vault's payload, read-only
    # 0.12 release reviews (Opus, Gemini): the data-loss findings and the guards a mutation removed unnoticed
    ('git_remote_seafile/repolog.py', '        if started_from is not None:\n            check_not_rolled_back(', '        if False:\n            check_not_rolled_back(', 'tests.test_release_review_0_12.RestoreUnderPushTests.test_a_push_in_flight_across_a_library_restore_names_a_pack_the_restore_removed'),
    ('git_remote_seafile/gc2.py', '    if lists is None:          # the head changed when the floor rose', '    if False:          # the head changed when the floor rose', 'tests.test_release_review_0_12.SweepAfterTheFloorRoseTests', 'error_ok'),
    ('git_remote_seafile/repolog.py', 'if name not in old and match and int(match.group(1)) < parent.floor:', 'if False:', 'tests.test_release_review_0_12.FloorGateTests'),
    ('git_remote_seafile/gc2.py', 'if parent.refs != state.refs or parent.broken != state.broken:', 'if False:', 'tests.test_release_review_0_12.FullGcVersusZeroPackPush'),
    ('git_remote_seafile/push2.py', 'if any(u.local for u in applied) and not _tips_still_reachable(self.exclude, base):', 'if self.packs and not _tips_still_reachable(self.exclude, base):', 'tests.test_release_review_0_12.NoPackPushRace'),
    ('git_remote_seafile/gc2.py', 'tips = sorted(t for t in set(state.refs.values()) if t in everything)', 'tips = sorted(set(sound.values()))', 'tests.test_release_review_0_12.BrokenRefTests.test_gc_full_moves_a_broken_refs_surviving_objects_into_removed_and_forget_deletes_them'),
    ('git_remote_seafile/fence2.py', 'if not is_marker(name):          # two first pushers', 'if False:          # two first pushers', 'tests.test_release_review_0_12.FenceCopyTests.test_a_numbered_copy_of_the_marker_refuses_every_later_push'),
    ('git_remote_seafile/gc2.py', '    while times and low > 0 and not any(', '    while False and not any(', 'tests.test_gc2.SweepTests.test_the_floor_rises_when_more_than_a_window_of_entries_were_written_in_90_days'),
    ('git_remote_seafile/gc2.py', 'if guard <= int(match.group(1)) < head.state.floor and _delete(client, repo_id, f"{base}/objects/pack2', 'if guard <= int(match.group(1)) <= head.state.floor and _delete(client, repo_id, f"{base}/objects/pack2', 'tests.test_release_review_0_12.SurvivingMutationTests.test_a_pack_that_started_at_the_floor_is_kept_and_one_below_it_is_swept'),
    ('git_remote_seafile/repair2.py', 'if not bad and not incomplete and state.broken:', 'if False:', 'tests.test_release_review_0_12.RepairClearsBrokenTests'),
    ('git_remote_seafile/gc2.py', '    if at and clocks.machine - at < age:', '    if False:', 'tests.test_release_review_0_12.SurvivingMutationTests.test_one_clock_that_says_old_enough_is_not_enough'),
    # round 4 (2026-12-13): the fixes of that round, each with the test that must notice its removal
    ('git_remote_seafile/upgrade2.py', 'sorted({v for n, v in {**refs, **side}.items() if n not in broken})', 'sorted(set({**refs, **side}.values()))', 'tests.test_upgrade2.DeadEndTests.test_a_vault_with_a_broken_branch_upgrades', 'error_ok'),
    ('git_remote_seafile/repolog.py', '    return aside[0] if aside else None', "    return aside[0] if aside else 'objects/pack2/x'", 'tests.test_upgrade2.DeadEndTests.test_a_first_push_whose_entry_was_damaged_is_followed_by_the_next_push'),
    ('git_remote_seafile/upgrade2.py', '    if head is not None and head.seq >= 0:          # a log with no readable entry', '    if head is not None:          # a log with no readable entry', 'tests.test_upgrade2.DeadEndTests.test_a_damaged_first_entry_is_finished_by_upgrading_again'),
    ('git_remote_seafile/lists2.py', 'for i in range(0, len(ordered), MAX_NAMES_PER_LIST)]', 'for i in range(0, len(ordered), 10**9)]', 'tests.test_upgrade2.DeadEndTests.test_a_vault_with_more_names_than_one_list_file_holds_upgrades'),
    ('git_remote_seafile/blob/cli_read.py', "        if not args.output:          # nobody's file can be told apart", "        if False:          # nobody's file can be told apart", 'tests.test_sfblob_placement.ThePlacement.test_a_get_that_cannot_tell_who_it_is_writes_nothing_without_o'),
    ('git_remote_seafile/blob/placement.py', ' or _SHORT_NAME.fullmatch(c.rstrip(". ")) for c in parts)', ' for c in parts)', 'tests.test_sfblob_placement.TheRuleFailsClosed.test_a_windows_short_name_is_risky'),
    ('git_remote_seafile/blob/cli_status.py', ' or (type(body.get("v")) is int and body["v"] == fmt.V)', '', 'tests.test_round3_format.RepairDeletesOnlyWhatIsNotARecord.test_garbage_is_garbage_and_a_record_of_a_later_version_is_not'),
    ('git_remote_seafile/gc2.py', '    if folders:          # a folder is deleted whole', '    if True:          # a folder is deleted whole', 'tests.test_gc2.ForgetIsNotGuessing.test_an_account_that_may_not_see_everything_deletes_no_staging_folder'),
    ('git_remote_seafile/gc2.py', '    live_lists = {i.name for i in state.indexes} | {r.name for r in state.retired} | ({state.seen.name} if state.seen else set())', '    live_lists = {i.name for i in state.indexes} | {r.name for r in state.retired}', 'tests.test_gc2.ForgetIsNotGuessing.test_the_sweep_never_deletes_the_list_the_head_names_as_what_the_last_cleanup_saw'),
    ('git_remote_seafile/upgrade2.py', '    if not allow_low_disk:          # the walk downloads', '    if False:          # the walk downloads', 'tests.test_upgrade2.TakeInGuards.test_the_disk_is_asked_before_the_lock_even_with_no_new_pack'),
    ('git_remote_seafile/push2.py', '    if head is not None and head.state.write > repolog.WRITE_SUPPORTED:          # refused here', '    if False:          # refused here', 'tests.test_newer_is_read_only.ANewerRepository.test_reading_works_and_every_writing_command_refuses_without_writing'),
    ('git_remote_seafile/blob/overlay_ops.py', '    if st.too_new:                             # a record of a later format: the store is only read', '    if False:                             # a record of a later format: the store is only read', 'tests.test_newer_is_read_only.ANewerStore.test_every_writing_command_refuses_without_writing_and_reading_works'),
    ('git_remote_seafile/blob/cli_read.py', '    if st.too_new:\n        p.note("Warning: this store holds records written by a newer version', '    if False:\n        p.note("Warning: this store holds records written by a newer version', 'tests.test_newer_is_read_only.ANewerStore.test_every_writing_command_refuses_without_writing_and_reading_works'),
    ('git_remote_seafile/push2.py', '        clash = _clashing_ref(dst, held) if remote is None else None', '        clash = _clashing_ref(dst, refs) if remote is None else None', 'tests.test_nested_refs.NestedRefs.test_two_names_of_one_push_that_cannot_both_be_there', 'error_ok'),
    ('git_remote_seafile/repolog.py', '        if nested:\n            raise LogError(', '        if False:\n            raise LogError(', 'tests.test_nested_refs.NestedRefs.test_no_writer_can_record_it'),
    ('git_remote_seafile/snapshot/payload_gc_run.py', '    if unknown_record:          # "not known"', '    if False:          # "not known"', 'tests.test_snapshot_payload.PayloadRetentionTests.test_a_record_that_was_set_aside_is_not_taken_for_nothing_seen'),
    ('git_remote_seafile/snapshot/payload_gc_run.py', 'parent.seen != state.seen or ', '', 'tests.test_snapshot_payload.PayloadRetentionTests.test_a_cleanup_stops_when_another_one_recorded_what_it_saw_meanwhile'),
    ('git_remote_seafile/lists2.py', '        if not HEX_SHA_RE.fullmatch(sha) or not is_valid_ref_name(ref):', '        if False:', 'tests.test_snapshot_payload.PayloadRetentionTests.test_a_record_line_that_is_not_a_commit_and_a_ref_is_an_error'),
    ('git_remote_seafile/repair2.py', '            return replace(parent, packs=kept + tuple(new_packs),', '            return repolog.State(packs=kept + tuple(new_packs), refs=parent.refs,', 'tests.test_round3_format.EveryWriterCarriesEveryField.test_only_the_first_entry_of_a_log_is_built_field_by_field'),
    ('git_remote_seafile/lfs.py', '        if refusal:\n            self._send_json', '        if False:\n            self._send_json', 'tests.test_newer_is_read_only.ANewerRepository.test_the_lfs_agent_uploads_nothing_into_it'),
    ('git_remote_seafile/upgrade2.py', '        if seen_tips:\n            seen = lists2.write_seen(', '        if False:\n            seen = lists2.write_seen(', 'tests.test_upgrade2.TheRecordOfTheLastCleanupComesAlong.test_the_tips_move_into_the_head'),
    ('git_remote_seafile/snapshot/payload_upload.py', '    if todo:\n        _require_writable(client, rid, base)', '    if todo:\n        pass', 'tests.test_newer_is_read_only.ANewerRepository.test_the_large_files_of_a_snapshot_are_not_uploaded_into_it'),
    ('git_remote_seafile/payload2.py', 'for value in values[0].strip().split(","):', 'for value in values[0].strip().split(",")[:1]:', 'tests.test_snapshot_payload.PayloadRetentionTests.test_a_run_with_more_uploads_than_one_index_holds_hands_over_all_of_them'),
    ('git_remote_seafile/snapshot/payload_gc_run.py', '        if state.seen:\n            old_indexes.append(', '        if False:\n            old_indexes.append(', 'tests.test_snapshot_payload.PayloadRetentionTests.test_the_record_a_cleanup_replaces_goes_on_a_list_to_be_deleted'),
    ('git_remote_seafile/doctor2.py', '        if aside:\n', '        if False:\n', 'tests.test_upgrade2.DeadEndTests.test_doctor_names_the_command_that_finishes_a_stopped_upgrade_and_it_does'),
    ('git_remote_seafile/upgrade2.py', '    except ListedButUnreadableError:\n        return {}, True\n', '    except ZeroDivisionError:\n        return {}, True\n', 'tests.test_upgrade2.TheRecordOfTheLastCleanupComesAlong.test_a_record_that_downloads_empty_does_not_stop_the_upgrade_half_way'),
    ('git_remote_seafile/upgrade2.py', '    return (tips, False) if len(tips) == len(data) else ({}, True)', '    return tips, False', 'tests.test_upgrade2.TheRecordOfTheLastCleanupComesAlong.test_a_record_with_a_line_that_is_no_ref_is_not_partly_taken'),
    ('git_remote_seafile/upgrade2.py', '            return "/".join(parts[:i - 1] + ["-".join(parts[i - 1:])])', '            return "/".join(parts[:2] + ["-".join(parts[2:])])', 'tests.test_nested_refs.NestedRefs.test_a_name_an_old_client_wrote_inside_a_ref_of_the_log_gets_a_name_beside_it', 'hangs'),
    ('git_remote_seafile/backup.py', '    if after != before:\n', '    if False:\n', 'tests.test_upgrade2.TheWayBack.test_a_copy_that_does_not_match_stops_before_the_original_is_touched'),
    ('git_remote_seafile/upgrade2.py', '    if short_quota:          # before the lock: a copy refused half way leaves the repository half converted\n', '    if False:\n', 'tests.test_upgrade2.TheWayBack.test_a_quota_too_small_for_the_copy_stops_before_anything'),
    ('git_remote_seafile/upgrade2.py', '        if not no_backup:          # after the lock', '        if False:          # after the lock', 'tests.test_upgrade2.TheWayBack.test_the_copy_is_the_repository_as_it_was_and_is_named_before_anything_changes'),
    ('git_remote_seafile/blob/cli_setup.py', '    elif not backup.existing(store.client, store.repo_id, store.root):\n', '    elif False:\n', 'tests.test_overlay_migrate.TheWayBackOfAStore.test_the_store_is_copied_before_old_versions_are_locked_out'),
    ("git_remote_seafile/upgrade2.py", "    if not walk.incomplete(wanted):\n        return {}, {}", "    if True:\n        return {}, {}", "tests.test_upgrade2.SetAsideByAnOldCleanup"),
    ("git_remote_seafile/upgrade2.py", "    busy = _just_pushed(client, repo_id, base)", "    busy = None", "tests.test_upgrade_all.TheSmallAids.test_a_push_just_made_is_mentioned_before_anybody_is_locked_out"),
    ("git_remote_seafile/gc2.py", "server if client.server_time_measured else float(\"-inf\")", "server", "tests.test_no_server_clock", "error_ok"),
    ("git_remote_seafile/upgrade_all.py", "if not _is_copy(name) and name != \".git-lock.d\")", "if name != \".git-lock.d\")", "tests.test_upgrade_all.WholeLibrary.test_the_search_finds_repositories_and_stores_and_nothing_else"),
    ("git_remote_seafile/upgrade_all.py", "        except Exception as exc:          # noqa: BLE001 - said, counted, and the next one still runs", "        except ZeroDivisionError as exc:", "tests.test_upgrade_all.WhatGoesWrongInTheMiddle.test_one_that_stops_half_way_is_named_and_the_next_still_runs", "error_ok"),
    ("git_remote_seafile/upgrade_all.py", "            if bad:\n", "            if False:\n", "tests.test_upgrade_all.WhatGoesWrongInTheMiddle.test_a_converted_repository_that_does_not_check_is_reported"),
    ("git_remote_seafile/upgrade_all.py", "            if not dry_run:\n                raise upgrade2.UpgradeError(\"not started: \" + short)", "            if False:\n                raise upgrade2.UpgradeError(\"not started: \" + short)", "tests.test_upgrade_all.WhatGoesWrongInTheMiddle.test_too_little_quota_for_the_copies_starts_nothing"),
    ("git_remote_seafile/upgrade2.py", "    reason = git_folder(client, repo_id, base)\n    if reason:", "    reason = None\n    if reason:", "tests.test_upgrade_unhappy.AGitFolderCopiedIntoTheLibrary.test_a_single_upgrade_refuses_it_too"),
    ("git_remote_seafile/upgrade2.py", "        try:\n            not_overtaken()\n        except _AlreadyUpgraded:\n            return", "        try:\n            pass\n        except _AlreadyUpgraded:\n            return", "tests.test_upgrade_unhappy.ASecondMachine.test_it_makes_no_copy_of_what_the_first_already_converted"),
    ("git_remote_seafile/upgrade_all.py", "                if folder != start.rstrip(\"/\"):", "                if True:", "tests.test_upgrade_unhappy.TheLibraryItselfAsARepository"),
    ("git_remote_seafile/blob/cli_setup.py", "            if store.locked_now():", "            if False:", "tests.test_upgrade_unhappy.TwoMachinesAtAStore", "error_ok"),
    ("git_remote_seafile/repolog.py", "            if again == data:\n                raise\n", "            if True:\n                raise\n", "tests.test_repolog.OneBadDownloadTests"),
    ("git_remote_seafile/repolog.py", "        if stored is not None and stored != data:", "        if False:", "tests.test_repolog.OneBadDownloadTests.test_a_read_back_damaged_once_is_still_our_own_entry"),
    ("git_remote_seafile/repolog.py", "        except TooLarge as exc:", "        except ZeroDivisionError as exc:", "tests.test_repolog.OneBadDownloadTests.test_an_entry_too_large_once_inflated_is_a_newer_one_and_never_passed_over"),
    ("git_remote_seafile/upgrade2.py", "                if fence2.take_lock_file(client, repo_id, base) is not None:\n                    return", "                if True:\n                    return", "tests.test_upgrade_unhappy.TheSingleLockFile.test_a_live_one_is_waited_for"),
    ("git_remote_seafile/fence2.py", "        if not client.server_time_measured or client.get_server_time() < ends:", "        if False:", "tests.test_fence2.SingleLockFileTests.test_a_live_lock_of_an_old_version_is_left_alone_by_a_push"),
    ("git_remote_seafile/upgrade2.py", "skip=(fence2.TICKET_FOLDER, fence2.LOCK_FILE), say=say", "skip=(fence2.TICKET_FOLDER,), say=say", "tests.test_upgrade_unhappy.TheSingleLockFile.test_it_is_taken_and_the_copy_from_before_has_none", "error_ok"),
    ('git_remote_seafile/push2.py', '    for what in fence2.put_back(helper.client, helper.repo_id, helper.repo_path):          # before any refusal', '    for what in (fence2.put_back(helper.client, helper.repo_id, helper.repo_path) if head is None else []):          # before any refusal', 'tests.test_fence2.TheFenceIsWrittenBackBeforeAnyRefusal.test_a_push_refused_for_an_old_write_still_writes_them'),
    ("git_remote_seafile/upgrade2.py", "must say it too\n    if stuck:\n        raise", "must say it too\n    if False:\n        raise", "tests.test_upgrade_unhappy.TheSingleLockFile.test_a_dry_run_says_what_the_run_would_stop_on"),
    ("git_remote_seafile/fence2.py", "        if data == LOCK_BODY:\n            return False", "        if len(data or b\"\") == len(LOCK_BODY):\n            return False", "tests.test_fence2.TheFenceIsWrittenBackBeforeAnyRefusal.test_a_lock_of_the_same_length_as_the_fence_is_not_taken_for_it"),
    ("git_remote_seafile/snapshot/remote_ops.py", "if payload_upload._unchanged(work_tree, i[\"path\"], i[\"size\"], i[\"mtime_ns\"])]}", "]}", "tests.test_snapshot_payload.KeptBranchTests.test_a_large_file_that_is_nowhere_is_recorded_lost_and_the_branch_still_goes"),
    ("git_remote_seafile/snapshot/payload_upload.py", "            if _list_where_it_is(client, rid, base, sha, size, scratch):", "            if False:", "tests.test_snapshot_payload.KeptBranchTests.test_a_large_file_the_source_lost_comes_from_the_upload_the_failed_push_left"),
    ("git_remote_seafile/repolog.py", "            if stored != data and stored != first:", "            if False:", "tests.test_repolog.OurOwnEntryReadBackTests", "error_ok"),
    ("git_remote_seafile/repolog.py", "        if head.state.log_base > seq:", "        if False:", "tests.test_round7_review.WhatFreezesWithTheRelease.test_an_entry_pruned_by_a_later_version_is_called_pruned_not_put_back"),
    ("git_remote_seafile/repolog.py", "                if newer:\n                    return default\n                raise", "                raise", "tests.test_round7_review.WhatFreezesWithTheRelease.test_a_later_writers_new_shape_of_a_writers_field_is_still_read", "error_ok"),
    ("git_remote_seafile/repolog.py", "        if newer:\n            raise NewerFormat(f\"log entry {seq} holds a shape", "        if False:\n            raise NewerFormat(f\"log entry {seq} holds a shape", "tests.test_round7_review.WhatFreezesWithTheRelease.test_a_later_writers_new_shape_of_a_readers_field_is_newer_not_damaged", "error_ok"),
    ("git_remote_seafile/repolog.py", "    below = reader.newest_at_or_below(seq - 1, max(state.log_base, shards[0] * SHARD_SIZE))", "    below = reader.newest_at_or_below(seq - 1)", "tests.test_round7_review.WhatFreezesWithTheRelease.test_a_damaged_entry_at_the_base_does_not_send_the_reader_into_pruned_folders", "error_ok"),
    ("git_remote_seafile/git_util.py", "[\"rev-list\", \"--objects\", \"--quiet\", \"--stdin\"], input_bytes=(\"\\n\".join(candidates) + \"\\n\").encode(\"ascii\"))", "[\"rev-list\", \"--objects\", \"--quiet\", *candidates])", "tests.test_round7_review.SizeAndQuiet.test_many_tips_are_not_put_on_a_command_line", "error_ok"),
    ("git_remote_seafile/gc2.py", "        report.note(f\"{path} could not be deleted", "        (lambda *a: None)(f\"{path} could not be deleted", "tests.test_round7_review.SizeAndQuiet.test_a_delete_that_fails_is_said"),
    ("git_remote_seafile/blob/cli_read.py", "if place is not None and place.foreign and not args.output and placement.risky(stored) and not any(p.startswith(stored + \"/\") for p in view):", "if False:", "tests.test_sfblob_placement.ThePlacement.test_a_shared_store_makes_no_risky_empty_folder_by_itself"),
    ("git_remote_seafile/client_files.py", "            _client()._start_cooldown(wait)\n", "", "tests.test_round7_review.BigMovesAndThrottles.test_a_429_on_a_copy_makes_every_thread_wait"),
    ("git_remote_seafile/client_files.py", '        raise self._not_done(f"delete {clean_path}", resp if resp_dir.status_code == 404 and resp.status_code != 404 else resp_dir)', "        return", "tests.test_client_contract.ADeleteTheServerDidNotMake.test_of_a_name_raises_with_the_status"),
    ("git_remote_seafile/client_files.py", '            raise self._not_done(f"delete {len(names)} file(s) of {parent_dir}", resp)', "            return", "tests.test_client_contract.ADeleteTheServerDidNotMake.test_of_a_batch_raises_with_the_status"),
    ("git_remote_seafile/git_util.py", "run_git([\"rev-list\", \"--objects\", \"--stdin\"], input_bytes=(\"\\n\".join(wanted) + \"\\n\").encode(\"utf-8\"))", "run_git([\"rev-list\", \"--objects\", *wanted])", "tests.test_round7_review.TheHuntOnTheseFixes.test_a_push_puts_no_ref_value_on_a_command_line", "error_ok"),
    ("git_remote_seafile/servertest.py", "            if exc.http_status not in (403, 409, 412):", "            if False:", "tests.test_round7_review.TheHuntOnTheseFixes.test_only_a_refusal_status_is_a_refusal"),
    ("git_remote_seafile/backup.py", "    n = 1 + max((", "    n = 1 + 0 * max((", "tests.test_round7_review.TheHuntOnTheseFixes.test_a_copy_takes_the_number_after_the_highest_and_only_its_own_names_count"),
    ("git_remote_seafile/client_files.py", "        except SeafileAPIError as exc:\n            first = first or exc", "        except SeafileAPIError:\n            raise", "tests.test_round7_review.TheHuntOnTheseFixes.test_every_batch_of_a_move_is_tried_though_one_fails"),
    ("git_remote_seafile/git_util.py", 'check = kwargs.pop("check", True)', 'check = kwargs.pop("check", False)', "tests.test_git_failures.AFailedListingInGc.test_does_not_replace_the_packs"),
    ('git_remote_seafile/snapshot/gitrun.py', '    except (FileNotFoundError, NotADirectoryError):\n        return 0', '    except OSError:\n        return 0', 'tests.test_snapshot_git_questions.LookingForARepository.test_a_folder_that_cannot_be_looked_at_counts_as_one'),
    ('git_remote_seafile/snapshot/gitrun.py', 'if os.name != "nt" and folder.stat().st_dev != device', 'if folder.stat().st_dev != device', 'tests.test_snapshot_git_questions.LookingForARepository.test_a_disk_boundary_ends_the_search_where_git_sees_one', 'nt'),
    ('git_remote_seafile/snapshot/gitrun.py', 'if str(dot) not in _STALE_POINTERS_SAID:', 'if False:', 'tests.test_snapshot_git_questions.LookingForARepository.test_a_stale_pointer_is_said_once'),
    ('git_remote_seafile/snapshot/payload_gc_run.py', 'refs = [ref for ref in refs if ref not in behind]', 'pass', 'tests.test_snapshot_history_guard.TestIncompleteHistory.test_a_vault_that_is_only_behind_the_remote_does_not_say_what_the_newest_snapshot_needs'),
    ('git_remote_seafile/cli.py', 'if not told.succeeded:', 'if False:', 'tests.test_repair2.Repair2Tests.test_a_clone_that_lacks_the_objects_says_which_refs_stay_broken'),
    ('git_remote_seafile/client.py', 'if not self._says_what_it_stored(up_resp):', 'if False:', 'tests.test_upload_body_length.AgainstTheServersRuleTests.test_a_200_that_names_no_stored_file_is_not_a_success'),
    ('git_remote_seafile/blob/names.py', '        except (OSError, ValueError) as exc:\n            raise NamesError(f"the list of roots', '        except (OSError, ValueError) as exc:\n            return {}\n            raise NamesError(f"the list of roots', 'tests.test_quiet_failures.StateFilesThatCannotBeReadAreNotEmpty.test_a_damaged_list_of_roots'),
    ('git_remote_seafile/git_util.py', 'if rev_code != 0 and b"not a git repository" in rev_err.lower():', 'if rev_code != 0:', 'tests.test_left_out.OutsideACloneThereIsNothingToPrune.test_real_git_outside_a_repo_returns_empty_and_broken_or_unowned_repo_raises'),
    ('git_remote_seafile/snapshot/gitrun.py', '        path = Path(os.path.abspath(path))\n', '', 'tests.test_snapshot_git_questions.LookingForARepository.test_a_relative_path_inside_a_repo_subdir_finds_the_repo'),
    ('git_remote_seafile/snapshot/gitrun.py', 'if target and stat.S_ISREG', 'if stat.S_ISREG', 'tests.test_snapshot_git_questions.LookingForARepository.test_an_empty_gitdir_pointer_beside_a_head_file_is_not_a_repo'),
    ('git_remote_seafile/snapshot/stage.py', 'if not gitrun.repository_at(source):', 'if not (source / ".git").exists():', 'tests.test_snapshot_git_questions.ARepositoryGitRefusesToRead.test_a_subdir_of_a_git_repo_protects_its_committed_files'),
    ('git_remote_seafile/snapshot/mtimes.py', 'raise TypeError("files is not a mapping")', 'return 0, 0', 'tests.test_left_out.ABrokenRecordOfFileTimesIsSaid.test_non_mapping_files_in_mtimes_warns_and_unwritable_mtimes_setting_raises'),
    ('git_remote_seafile/helper.py', 'if discovered_refs and not for_push and not any(', 'if False and not any(', 'tests.test_left_out.AVanishedHeadsFolderWithTagsFailsBeforeWritingStdout'),
    ('git_remote_seafile/client_files.py', 'resp if resp_dir.status_code == 404 and resp.status_code != 404 else resp_dir)', 'resp_dir)', 'tests.test_client_contract.ADeleteTheServerDidNotMake.test_of_a_name_raises_with_the_status'),
    ('git_remote_seafile/snapshot/stage.py', ' + embedded.embedded_tracked_paths_walk(source)))', '))', 'tests.test_snapshot_git_questions.ARepositoryGitRefusesToRead.test_a_subfolder_source_protects_what_a_repository_deeper_inside_committed'),
    ('git_remote_seafile/payload2.py', 'except lists2.DamagedList as exc:', 'except ValueError as exc:', 'tests.test_snapshot_payload.ARetiredListThatIsNotThere.test_a_missing_list_does_not_stop_the_restore_of_files_that_are_all_there'),
    ('git_remote_seafile/snapshot/payload_upload.py', 'if why is not None and unread:', 'if False:', 'tests.test_snapshot_payload.ARetiredListThatIsNotThere.test_a_list_that_cannot_be_asked_for_records_nothing_as_lost'),
    ('git_remote_seafile/blob/cli_setup.py', 'if refused and why == "nothing is due":', 'if False:', 'tests.test_overlay_cli.ARefusedDeleteIsNotNothingDue'),
    ('git_remote_seafile/blob/overlay_hk.py', 'report.refused_deletes += 1\n                report.notes.append(f"a closed run', 'report.notes.append(f"a closed run', 'tests.test_overlay_gc3b.ARefusedDeleteInFree'),
    ('git_remote_seafile/blob/overlay_session.py', '    except (OSError, ValueError) as exc:\n        raise Refusal("config"', '    except (OSError, ValueError) as exc:\n        return {"v": 1, "stores": {}}\n        raise Refusal("config"', 'tests.test_quiet_failures.StateFilesThatCannotBeReadAreNotEmpty.test_a_damaged_list_of_stores'),
    ('git_remote_seafile/blob/names.py', '        raise NamesError(f"{path} cannot be read ({exc.strerror}), so the root', '        return None\n        raise NamesError(f"{path} cannot be read ({exc.strerror}), so the root', 'tests.test_quiet_failures.StateFilesThatCannotBeReadAreNotEmpty.test_a_root_marker_that_cannot_be_read'),
    ('git_remote_seafile/blob/overlay_session.py', 'if not getattr(store, "marker", None):', 'if getattr(store, "marker", None) is None:', 'tests.test_overlay_cli.NothingAskedForIsDropped.test_every_verb_keys_the_record_cache_by_the_stores_own_id'),
    ('git_remote_seafile/blob/cli_put.py', 'if _excluded(patterns, os.path.basename(real), top, plan.matched):', 'if False:', 'tests.test_overlay_cli.NothingAskedForIsDropped.test_exclude_also_covers_a_file_named_on_the_command_line'),
    ('git_remote_seafile/blob/cli_put.py', 'for w in (*writer.notes, *result.notes):', 'for w in writer.notes:', 'tests.test_overlay_cli.NothingAskedForIsDropped.test_what_a_put_collected_about_itself_is_said'),
    ('git_remote_seafile/blob/cli_common.py', 'self.notes.append(text)', 'pass', 'tests.test_overlay_cli.NothingAskedForIsDropped.test_the_json_document_holds_what_a_person_would_be_told'),
    ('git_remote_seafile/blob/cli_setup.py', 'if not all(_really_gone(store, r) for r in gone.values()):', 'if False:', 'tests.test_overlay_migrate.TheWayFrom011.test_a_pin_is_kept_when_the_listing_did_not_show_what_it_names'),
    ("git_remote_seafile/snapshot/stage.py", "    hits = [pattern for pattern in patterns if exclude_matches(path, pattern)]", "    hits = [next((p for p in patterns if exclude_matches(path, p)), None)]\n    hits = [p for p in hits if p is not None]", "tests.test_snapshot_tool.AnExcludeThatDidNothingTests"),
    ("git_remote_seafile/snapshot/cli.py", "            stage.warn_unmatched(getattr(args, \"typed_excludes\", []))\n", "", "tests.test_snapshot_tool.AnExcludeThatDidNothingTests"),
    ("git_remote_seafile/snapshot/cli.py", "    stage.MATCHED.clear()\n", "", "tests.test_snapshot_tool.AnExcludeThatDidNothingTests"),
    ("git_remote_seafile/blob/cli_put.py", "        if pattern not in plan.matched:", "        if False:", "tests.test_overlay_cli.NothingAskedForIsDropped"),
    ("git_remote_seafile/snapshot/cli.py", "        payload_cli.warn_payload_options_without_payload(args, payload_min)\n", "", "tests.test_snapshot_tool.APayloadOptionThatDidNothingTests"),
    ("git_remote_seafile/cli.py", "            if extra is not None:", "            if False:", "tests.test_cli.TestAWordTheCommandDoesNotTakeIsRefused"),
    ("git_remote_seafile/gc2.py", "        remove_tree(tmp)\n\n\ndef full(", "        pass\n\n\ndef full(", "tests.test_gc2.MergeTests.test_a_merge_leaves_no_downloaded_pack_in_the_temporary_folder"),
    ('git_remote_seafile/blob/overlay_put.py', '        if listing is None and listed:', '        if False:', 'tests.test_overlay_cli.WhatCannotBeReadIsNotEmpty'),
    ('git_remote_seafile/blob/overlay_put.py', '        if not files:          # nothing at all', '        if False:          # nothing at all', 'tests.test_overlay_cli.WhatCannotBeReadIsNotEmpty'),
    ('git_remote_seafile/blob/store.py', '            raise NotFresh(f"{path} was listed a moment ago', '            return []\n            raise NotFresh(f"{path} was listed a moment ago', 'tests.test_overlay_cli.WhatCannotBeReadIsNotEmpty'),
    ('git_remote_seafile/blob/store.py', 'raise _failure(f"{self.root}/{MARKER} could not be read: {exc}; run it again", exc) from None', 'raise StoreError("remove the marker") from None', 'tests.test_overlay_cli.WhatCannotBeReadIsNotEmpty'),
    ('git_remote_seafile/blob/recover.py', '            sys.stderr.write(f"Note: the library\'s trash could not be searched', '            str(f"Note: the library\'s trash could not be searched', 'tests.test_overlay_cli.WhatCannotBeReadIsNotEmpty'),
    ('git_remote_seafile/blob/cli_status.py', '"runs_unread": runs_unread,', '"runs_unread": False,', 'tests.test_overlay_cli.WhatCannotBeReadIsNotEmpty'),
    ('git_remote_seafile/upgrade2.py', '    if base and client.list_dir_checked(repo_id, base, fresh=True) is None:', '    if False:', 'tests.test_cli_format2.AMistypedPathIsNotNothingToUpgrade'),
    ('git_remote_seafile/client_dirs.py', '        refuse_a_file_in_the_way(held, base, wanted)', '        pass', 'tests.test_client_contract.AFileIsNotTheFolderOfItsName'),
    ('git_remote_seafile/gitcred.py', '    if code is None:          # git did not answer', '    if False:          # git did not answer', 'tests.test_gitcred.RoundTripTests.test_a_check_that_timed_out_does_not_say_erased'),
    ('git_remote_seafile/settings_report.py', '        if raw is not None:\n            rows.append', '        if False:\n            rows.append', 'tests.test_settings_report'),
    ('git_remote_seafile/push2.py', '    elif head is not None:\n        found = fence2.strays', '    elif False:\n        found = fence2.strays', 'tests.test_fence2.StrayTests.test_a_dry_run_refuses_what_the_push_would_and_writes_nothing'),
    ('git_remote_seafile/push2.py', '    if bool(getattr(helper, "atomic", False)) and refused:\n        _fail_all', '    if False:\n        _fail_all', 'tests.test_push2.CreateAndUpdateTests.test_an_atomic_dry_run_with_one_ref_refused_answers_no_ok', 'error_ok'),
    ('git_remote_seafile/repair2.py', '            if data is None and is_listed_file(', '            if False and is_listed_file(', 'tests.test_repair2.Repair2Tests.test_a_list_that_is_listed_and_does_not_download_is_not_damage'),
    ('git_remote_seafile/repair2.py', '            say(f"a retired list could not be read ({exc})', '            str(f"a retired list could not be read ({exc})', 'tests.test_repair2.Repair2Tests.test_a_retired_list_that_cannot_be_read_is_said'),
    ('git_remote_seafile/remote2.py', '            raise repolog.PartlyDone(', '            return text\n            raise repolog.PartlyDone(', 'tests.test_helper_log.RefusalTests.test_a_month_that_could_not_be_restarted_fails_the_command'),
    ('git_remote_seafile/remote2.py', '        if repository_at(Path.cwd()):', '        if False:', 'tests.test_helper_log.RefusalTests.test_a_repository_git_will_not_read_does_not_switch_the_rollback_check_off'),
    ('git_remote_seafile/blob/overlay_cli.py', '        _refuse_what_would_be_ignored(args)\n', '', 'tests.test_overlay_cli.WhatCannotTakeEffectIsRefused'),
    ('git_remote_seafile/blob/cli_setup.py', '        if args.name not in m.roots.load():', '        if False:', 'tests.test_overlay_cli.WhatCannotTakeEffectIsRefused'),
    ('git_remote_seafile/blob/cli_setup.py', '            if args.store and args.store != n:', '            if False:', 'tests.test_overlay_cli.WhatCannotTakeEffectIsRefused'),
    ('git_remote_seafile/blob/cli_status.py', '            if doc["too_new"]:          # "verified N objects"', '            if False:          # "verified N objects"', 'tests.test_overlay_cli.WhatCannotTakeEffectIsRefused'),
    ('git_remote_seafile/upgrade_all.py', 'bad = ["it has no log after the upgrade"] if checked is None else', 'bad = [] if checked is None else', 'tests.test_upgrade_all.WhatGoesWrongInTheMiddle.test_a_converted_repository_with_no_log_is_not_checked_and_fine'),
    ('git_remote_seafile/snapshot/stage.py', "{'Warning' if new else 'Note'}", "{'Warning'}", 'tests.test_snapshot_tool.AnExcludeThatDidNothingTests'),
    ('git_remote_seafile/remote2.py', '            if os.environ.get("GIT_DIR"):', '            if True:', 'tests.test_helper_log.RefusalTests.test_a_folder_git_will_not_trust_does_not_stop_a_command_that_is_not_about_it', 'error_ok'),
    ('git_remote_seafile/snapshot/cli.py', '            stage.note_unmatched(vault, getattr(args, "typed_excludes", []))\n', '            pass\n', 'tests.test_snapshot_tool.AnExcludeThatDidNothingTests'),
    ('git_remote_seafile/snapshot/lock.py', '            return "_".join(started.split()) or None', '            return started or None', 'tests.test_snapshot_tool.TheStartTimeMacOsPrints', 'error_ok'),
    ('git_remote_seafile/snapshot/lock.py', ', env={**os.environ, "LC_ALL": "C", "TZ": "UTC0"})', ')', 'tests.test_snapshot_tool.TheStartTimeMacOsPrints', 'error_ok'),
    ('git_remote_seafile/blob/overlay_cli.py', '            p.note(f"Warning: this machine cannot check whether the library was reverted: {why}")', '            pass', 'tests.test_overlay_cli.TheRevertGuardThatCannotWork'),
    ('git_remote_seafile/blob/metacache.py', '            self.db = None\n            self.blind = _DAMAGED\n            self._rebuild()', '            self.db = None\n            self._rebuild()', 'tests.test_overlay_cli.TheRevertGuardThatCannotWork'),
    ('git_remote_seafile/blob/metacache.py', '            raise CacheUnusable(f"this machine could not forget the layers it has seen: {self.blind', '            return\n            raise CacheUnusable(f"this machine could not forget the layers it has seen: {self.blind', 'tests.test_overlay_cli.TheRevertGuardThatCannotWork'),
    ('git_remote_seafile/helper.py', '        src, _colon, dst = clean_spec.rpartition(":")', '        src, _colon, dst = clean_spec.partition(":")', 'tests.test_git_protocol_capture.ASourceThatHoldsAColon'),
    ('git_remote_seafile/url.py', '        if parsed.fragment or parsed.query or parsed.params:', '        if False:', 'tests.test_url.TheExplicitFormKeepsWhatTheBareFormKeeps'),
    ('git_remote_seafile/upgrade2.py', '    if packs and not (seen_refs or seen_side):', '    if False:', 'tests.test_upgrade_unhappy.PacksAndNoRefs'),
    ('git_remote_seafile/repair2.py', '    if broken_retired:          # first:', '    if False:          # first:', 'tests.test_repair2.Repair2Tests.test_a_retired_list_that_is_gone_stops_gc_until_repair_sets_it_aside'),
    ('git_remote_seafile/git_util.py', '    return text.split("\\n")[:-1] if text.endswith("\\n") else text.split("\\n")', '    return text.splitlines()', 'tests.test_git_util.TestLinesOfGitOutput'),
    ('git_remote_seafile/gc2.py', '        match = _START.search(numbering.original_of(name) or name)', '        match = _START.search(name)', 'tests.test_gc2.SweepTests.test_a_numbered_copy_a_retried_upload_left_is_swept_by_the_rule_of_the_upload_it_copies'),
    ('git_remote_seafile/upgrade_all.py', 'folders & {"refs", "log"} or any(n.startswith("refs.pre2-") for n in folders)', 'folders & {"refs", "log"}', 'tests.test_upgrade_all.WholeLibrary.test_a_repository_whose_upgrade_stopped_after_the_refs_were_moved_is_found'),
    ('git_remote_seafile/fence2.py', '        if name != "heads" and not (numbering.is_numbered_copy("heads", name) and not _names(client, repo_id, f"{base}/refs/{name}")):', '        if name != "heads":', 'tests.test_fence2.StrayTests.test_an_empty_numbered_copy_of_the_heads_folder_is_clutter_and_a_filled_one_is_not'),
    ('git_remote_seafile/snapshot/cli_checks.py', '            if held is None:\n                return False\n', '            if True:\n                return False\n', 'tests.test_snapshot_tool.BareRunTests.test_default_excludes_keep_a_virtualenv_shaped_folder_that_holds_committed_files'),
    ('git_remote_seafile/snapshot/first_run.py', '    if _holds_a_repository(source / rel, time.monotonic() + _MEASURE_SECONDS):', '    if False:', 'tests.test_snapshot_tool.BareRunTests.test_default_excludes_keep_a_build_folder_that_is_its_own_repository'),
    ('git_remote_seafile/snapshot/stage.py', '        if left:          # a nested repository an exclude covers', '        if False:          # a nested repository an exclude covers', 'tests.test_snapshot_tool.BareRunTests.test_a_nested_repository_an_exclude_covers_is_named'),
    ('git_remote_seafile/remote2.py', '    if not for_push and is_valid_ref_name(state.head)', '    if is_valid_ref_name(state.head)', 'tests.test_push2.GitFlagsTheHelperHasToAnswer.test_a_mirror_push_is_repeatable_and_exits_0'),
    ('git_remote_seafile/helper.py', '                elif opt == "pushcert" and val == "if-asked":', '                elif opt == "pushcert" and val == "never-matches":', 'tests.test_push2.GitFlagsTheHelperHasToAnswer.test_push_gpgsign_if_asked_is_answered'),
    ('git_remote_seafile/snapshot/lock.py', '    return shutil.which(name) or f"/usr/sbin/{name}"', '    return shutil.which(name) or name', 'tests.test_snapshot_tool.TheMacOsCommandsOfAScheduledRun'),
    ('git_remote_seafile/snapshot/payload_manifest.py', '            mount_output = _darwin_mount_output()', '            mount_output = _darwin_mount_output.__wrapped__()', 'tests.test_snapshot_tool.TheMacOsCommandsOfAScheduledRun'),
    ('git_remote_seafile/snapshot/lock.py', '            except OSError:          # a file that exists and cannot be read may be', '            except FileNotFoundError:          # a file that exists and cannot be read may be', 'tests.test_snapshot_tool.AnUnreadableLockIsNotAnEmptyOne', 'error_ok'),
    ('git_remote_seafile/repolog.py', '            parse_canonical(lines[0])          # an entry this version could have written', '            pass          # an entry this version could have written', 'tests.test_round3_format.TheFormatsAreReadInTheOneSpellingTheyAreWritten'),
    ('git_remote_seafile/repolog.py', '    value = json.loads(text, object_pairs_hook=unique, parse_float=no_number, parse_constant=no_number)', '    value = json.loads(text, object_pairs_hook=unique)', 'tests.test_round3_format.TheFormatsAreReadInTheOneSpellingTheyAreWritten'),
    ('git_remote_seafile/gc2.py', '        if guard <= int(match.group(1)) < head.state.floor and _delete(client, repo_id, f"{base}/objects/pack2/{name}", report):', '        if int(match.group(1)) < head.state.floor and _delete(client, repo_id, f"{base}/objects/pack2/{name}", report):', 'tests.test_gc2.MergeTests.test_what_a_set_aside_retired_list_may_have_named_is_not_swept_at_once'),
    ('git_remote_seafile/repolog.py', '        if any(not keys <= set(item) <= keys | optional for item in items):', '        if False:', 'tests.test_round3_format.TheFreezeOfTheReaders.test_a_key_inside_a_record_is_as_new_as_one_at_the_top'),
    ('git_remote_seafile/upgrade2.py', '    stuck = fence2.old_locks(client, repo_id, base).problem          # before the ticket', '    stuck = None          # before the ticket', 'tests.test_upgrade_unhappy.ACorruptOldTicket.test_the_dry_run_and_the_real_run_refuse_before_the_ticket'),
    ('git_remote_seafile/upgrade2.py', '            _take_in_preflight(client, repo_id, base, allow_low_disk)          # everything the take-in refuses', '            pass          # everything the take-in refuses', 'tests.test_upgrade_unhappy.ACorruptOldTicket.test_the_take_in_of_an_older_write_is_refused_by_its_dry_run_too'),
    ('git_remote_seafile/repolog.py', 'if r.at or r.since == seq else {})', 'if r.at else {})', 'tests.test_round3_format.TheExtensionKeyAndTheRetiredTime.test_a_retired_record_is_stamped_when_added_and_keeps_its_time_after', 'error_ok'),
    ('git_remote_seafile/repolog.py', '        if isinstance(holder, dict) and EXTENSION in holder and not isinstance(holder[EXTENSION], dict):', '        if False:', 'tests.test_round3_format.TheExtensionKeyAndTheRetiredTime.test_x_that_is_not_an_object_is_damage_and_an_unknown_key_is_still_newer'),
    ('git_remote_seafile/snapshot/embedded.py', '        dirnames[:] = [name for name in dirnames if name != ".git"]', '        dirnames[:] = [name for name in dirnames if name not in (".git", "node_modules")]', 'tests.test_snapshot_tool.BareRunTests.test_default_excludes_keep_a_repository_that_lives_inside_node_modules'),
    ('git_remote_seafile/snapshot/first_run.py', '    if gitrun.repository_at(source):', '    if (source / ".git").exists():', 'tests.test_snapshot_tool.BareRunTests.test_a_source_that_is_a_folder_of_a_repository_keeps_its_build_folder'),
    ('git_remote_seafile/blob/cli_setup.py', ' or numbering.original_of(str(entry.get("name", ""))) == ref.hex for entry in listed)', ' for entry in listed)', 'tests.test_overlay_migrate.TheWayFrom011.test_an_object_held_as_a_numbered_copy_is_not_really_gone'),
    ('git_remote_seafile/repolog.py', '        if isinstance(wrote, int) and not isinstance(wrote, bool) and wrote <= WRITE_SUPPORTED:', '        if not compressed and isinstance(wrote, int) and not isinstance(wrote, bool) and wrote <= WRITE_SUPPORTED:', 'tests.test_round3_format.TheExtensionKeyAndTheRetiredTime.test_an_entry_stored_gzip_compressed_must_be_in_the_canonical_spelling_too'),
    ('git_remote_seafile/lists2.py', '                body = repolog.parse_canonical(repolog.inflate(data, MAX_LIST_BYTES))', '                body = __import__("json").loads(repolog.inflate(data, MAX_LIST_BYTES))', 'tests.test_round3_format.AGzipEntryAndListAreReadByThisVersion.test_a_gzipped_list_is_read_against_the_hash_of_its_stored_bytes_and_a_non_text_name_is_refused'),
    ('git_remote_seafile/repolog.py', 'packs=tuple(Pack(p["name"], p["size"], p["sha256"], _kept(p)) for p in body["packs"]),', 'packs=tuple(Pack(p["name"], p["size"], p["sha256"]) for p in body["packs"]),', 'tests.test_round3_format.TheExtensionKeyAndTheRetiredTime.test_x_is_read_and_ignored_in_the_entry_and_in_every_record'),
    ('git_remote_seafile/snapshot/cli_checks.py', '            held = next((path for path in tracked if stage.exclude_matches(path, pattern)), None)', '            held = None', 'tests.test_snapshot_tool.DefaultExcludesNeverDropWhatGitHolds'),
    ('git_remote_seafile/snapshot/embedded.py', '            found.extend(_from_the_root(rel, _tracked_of_nested(Path(dirpath), rel)))', '            pass', 'tests.test_snapshot_tool.DefaultExcludesNeverDropWhatGitHolds'),
    ('git_remote_seafile/push2.py', "    return sorted({v for n, v in base.refs.items() if v and n not in base.broken})", "    return sorted({v for n, v in base.refs.items() if v})", 'tests.test_push2.ThePayloadParentsSkipBrokenRefs'),
    ('git_remote_seafile/freshcopy.py', '            client.copy_entries(repo_id, source, listed[i:i + BATCH], stage)', '            raise SeafileAPIError("x")', 'tests.test_round3_format.AnAdoptCopyThatFailsPartlyKeepsWhatArrived'),
    ('git_remote_seafile/lfs_setup.py', '_set(f"{AGENT}.direction", own_direction or "both"),', '_set(f"{AGENT}.direction", "both"),', 'tests.test_lfs_setup.TestLfsSetup.test_a_direction_set_by_hand_is_kept_as_the_path_is'),
    ('git_remote_seafile/blob/cli_setup.py', '    if len(failed) > before:', '    if False:', 'tests.test_overlay_migrate.TheMigration.test_a_naming_pass_after_the_lock_that_failed_is_said_and_name_all_finishes_it'),
    ('git_remote_seafile/snapshot/stage.py', '    return str(pattern), isinstance(pattern, prewrite.AnchoredExclude)', '    return str(pattern), False', 'tests.test_snapshot_tool.AnExcludeThatDidNothingTests.test_an_anchored_pattern_that_matched_does_not_hide_the_plain_one_that_did_not'),
    ('git_remote_seafile/git_util.py', '["config", *([scope] if scope else []), "--type=bool", "--get", key]', '["config", *([scope] if scope else []), "--get", key]', 'tests.test_git_util.TestGitUtilWithRealGit.test_git_config_helpers'),
    ('git_remote_seafile/snapshot/status.py', '    if tip is None and _ref_is_there(git_dir, branch):', '    if False:', 'tests.test_snapshot_tool.AStatusOfADamagedBranch'),
    ('git_remote_seafile/blob/putlog.py', '        if problems is not None:\n            problems.append', '        if False:\n            problems.append', 'tests.test_overlay_migrate.TheMigration.test_a_put_log_that_cannot_be_read_is_said_not_taken_for_no_names'),
    ('git_remote_seafile/repolog.py', '        if gone:', '        if False:', 'tests.test_round3_format.ACommitNamesOnlyPacksTheServerHolds'),
    ('git_remote_seafile/snapshot/stage.py', '    label = "Warning" if set(found) - before else "Note"', '    label = "Warning"', 'tests.test_snapshot_tool.AStandingJobIsQuietTheSecondTime.test_the_second_run_exits_0_and_warns_of_nothing'),
    ('git_remote_seafile/snapshot/runreport.py', 'rc = exc.code if isinstance(exc.code, int) else EXIT_FAILED', 'rc = EXIT_FAILED', 'tests.test_snapshot_runreport.TheDocumentSaysWhatTheProcessExitsWith.test_a_terminated_run_writes_the_code_the_process_exits_with'),
    ('git_remote_seafile/repair2.py', 'PARTIAL if still else FIXED', 'FIXED if still else FIXED', 'tests.test_repair2.Repair2Tests.test_a_clone_that_lacks_the_objects_says_which_refs_stay_broken'),
    ('git_remote_seafile/repair2.py', '(WOULD_FIX if dry_run else FIXED) if index_note else CLEAN', '(FIXED if dry_run else FIXED) if index_note else CLEAN', 'tests.test_command_outcomes.Outcomes.test_repair_with_a_retired_list_gone_dry_run'),
    ('git_remote_seafile/snapshot/runreport.py', 'sys.stderr.write("Error: interrupted by a signal\\n")', 'sys.stdout.write("Error: interrupted by a signal\\n")', 'tests.test_message_inventory.TheMessageInventory.test_every_message_site_is_what_the_table_says'),
    ('git_remote_seafile/cli.py', '            report.warn(text)\n        elif level == "ok":', '            report.note(text)\n        elif level == "ok":', 'tests.test_message_inventory.TheMessageInventory.test_every_message_site_is_what_the_table_says'),
    ('git_remote_seafile/helper.py', 'sys.stderr.write(f"Note: seafile:// remotes do not support this; {text}.\\n")', 'sys.stdout.write(f"Note: seafile:// remotes do not support this; {text}.\\n")', 'tests.test_protocol_purity.TheProtocolChannels.test_the_remote_helper_says_only_protocol_on_stdout_even_when_it_has_notes_to_make'),
    ('git_remote_seafile/cli.py', '    if done.notes:          # partial failures', '    if False:          # partial failures', 'tests.test_command_outcomes.Outcomes.test_gc_with_a_retired_list_gone'),
    ('git_remote_seafile/snapshot/runreport.py', 'if rc == EXIT_OK and warnings and args.exit_warnings:', 'if False and warnings and args.exit_warnings:', 'tests.test_snapshot_outcomes.SnapshotOutcomes.test_snapshot_with_a_warning_and_exit_warnings'),
    ('git_remote_seafile/cli.py', '        report.no()          # every repository that was not converted', '        pass          # every repository that was not converted', 'tests.test_command_outcomes.Outcomes.test_upgrade_all_with_a_repository_it_cannot_judge'),
    ('git_remote_seafile/report.py', 'self.warnings.append(line[:WARNING_LIMIT])\n            self._raise(Outcome.WARNED)', 'self.warnings.append(line[:WARNING_LIMIT])', 'tests.test_report.TheExitCode.test_a_warning_is_counted_only_when_asked'),
    ('git_remote_seafile/report.py', 'self.errors.append(line)\n            self._raise(Outcome.FAILED)', 'self.errors.append(line)', 'tests.test_report.TheExitCode.test_an_error_fails_with_or_without_the_option'),
    ('git_remote_seafile/report.py', 'if not ok:', 'if False:', 'tests.test_report.TheExitCode.test_a_verdict_that_is_not_ok_makes_the_answer_no'),
    ('git_remote_seafile/report.py', 'self._write("say", text)', 'self._once(text, False) and self._write("say", text)', 'tests.test_report.WhatIsWritten.test_plain_lines_are_never_deduplicated'),
    ('git_remote_seafile/report.py', '        if repeat:', '        if False:', 'tests.test_report.WhatIsWritten.test_a_sentence_is_said_once_unless_the_caller_says_it_repeats'),
    ('git_remote_seafile/report.py', '        stream.flush()', '        pass', 'tests.test_report.WhatIsWritten.test_every_line_is_flushed_at_once'),
    ('git_remote_seafile/report.py', 'if outcome in (Outcome.NO, Outcome.FAILED):', 'if outcome in (Outcome.FAILED,):', 'tests.test_report.TheExitCode.test_a_partial_failure_is_a_note_that_makes_the_answer_no'),
    ('git_remote_seafile/report.py', 'if outcome is Outcome.LEFT_OUT:', 'if False:', 'tests.test_report.TheExitCode.test_left_out_is_three_whatever_the_option'),
    ('git_remote_seafile/report.py', '        return self.signal_code', '        return 1', 'tests.test_report.TheExitCode.test_a_signal_carries_its_code'),
    ('git_remote_seafile/report.py', '                    self._open.add(source)', '                    self._open.add(source); return', 'tests.test_report.ChildLines.test_a_child_warning_is_counted_and_passed_through'),
    ('git_remote_seafile/report.py', '            if self._once(f"Note: {text}", repeat):', '            if True:', 'tests.test_report.WhatIsWritten.test_a_sentence_is_said_once_unless_the_caller_says_it_repeats'),
    ('tests/test_quiet_failures.py', 'func.value.id in ("report", "out"):', 'func.value.id in ("nobody",):', 'tests.test_quiet_failures.ASuccessThatOnlyNotesIsQuiet.test_a_note_or_a_plain_line_on_the_report_does_not_count'),
    ('git_remote_seafile/cli.py', '        report.verdict(msg, ok=False)\n        return report.finish()', '        report.verdict(msg, ok=True)\n        return report.finish()', 'tests.test_command_outcomes.Outcomes.test_doctor_of_a_library_that_is_not_there'),
    ('git_remote_seafile/cli.py', '        report.verdict(text, ok=False)\n            failed = True', '        report.verdict(text, ok=True)\n            failed = True', 'tests.test_command_outcomes.Outcomes.test_doctor_with_a_pack_gone'),
    ('git_remote_seafile/cli.py', '    if not history_done:', '    if False:', 'tests.test_command_outcomes.Outcomes.test_doctor_with_a_history_the_server_refuses'),
    ('git_remote_seafile/cli.py', '            report.say("Nothing was changed.")\n            report.no()', '            report.say("Nothing was changed.")', 'tests.test_command_endings.UpgradeEndings.test_a_no_to_the_question_changes_nothing_and_is_a_no'),
    ('git_remote_seafile/cli.py', '    for text in bad:\n        report.verdict(text, ok=False)', '    for text in bad:\n        report.verdict(text, ok=True)', 'tests.test_command_endings.UpgradeEndings.test_a_look_afterwards_that_finds_a_fault_is_a_no_and_says_which'),
    ('git_remote_seafile/cli.py', '            return report.usage(Usage(f"--set-history needs', '            return report.error(f"--set-history needs', 'tests.test_command_outcomes.Outcomes.test_doctor_with_a_bad_history_number', 'error_ok'),
    ('git_remote_seafile/cli.py', '    return report.usage(Usage(message))', '    return 1', 'tests.test_command_outcomes.Outcomes.test_gc_with_two_words'),
    ('git_remote_seafile/cli.py', '    report.error(message, prefix=False)', '    report.error(message, prefix=True)', 'tests.test_command_outcomes.Outcomes.test_lfs_transfer_with_a_url_split_in_two'),
    ('git_remote_seafile/cli.py', 'Usage("", _COMMAND_TABLE[command][0])', 'Usage("x", _COMMAND_TABLE[command][0])', 'tests.test_command_outcomes.Outcomes.test_gc_with_no_url'),
    ('git_remote_seafile/cli.py', 'CommandReport(routes={"note": "err"})', 'CommandReport(routes={})', 'tests.test_command_endings.DesktopUrl.test_the_top_folder_of_a_library_says_what_the_url_means_on_stderr'),
    ('git_remote_seafile/cli.py', '    report.say(f"git-remote-seafile {__version__}")', '    report.note(f"git-remote-seafile {__version__}")', 'tests.test_command_outcomes.Outcomes.test_version'),
    ('git_remote_seafile/lfs_setup.py', 'report.error("lfs-setup configures the repository you are in', 'report.warn("lfs-setup configures the repository you are in', 'tests.test_command_outcomes.Outcomes.test_lfs_setup_outside_a_repository'),
    ('git_remote_seafile/login.py', '        report.error(\n            "login asks for your password', '        report.warn(\n            "login asks for your password', 'tests.test_command_outcomes.Outcomes.test_login_with_no_terminal'),
    ('git_remote_seafile/lfs_setup.py', 'report.warn(\n            "git-remote-seafile is not on your PATH', 'report.note(\n            "git-remote-seafile is not on your PATH', 'tests.test_message_inventory.TheMessageInventory.test_every_message_site_is_what_the_table_says'),
    ('git_remote_seafile/report.py', '                self._open_error.add(source)\n', '                pass\n', 'tests.test_snapshot_runreport.JsonTests.test_a_wrapped_error_keeps_its_paths_in_the_document'),
    ('git_remote_seafile/report.py', '            if source in self._open_error:', '            if False:', 'tests.test_snapshot_runreport.JsonTests.test_a_wrapped_error_keeps_its_paths_in_the_document'),
    ('git_remote_seafile/snapshot/runreport.py', '            self._report.observe(line, source=self._source)', '            pass', 'tests.test_snapshot_runreport.ExitCodeTests.test_exit_warnings_turns_a_completed_run_with_a_warning_into_three'),
    ('git_remote_seafile/gc2.py', 'folder_path = f"{base}/{payload2.TEMP_FOLDER}"', 'folder_path = base or "/"', 'tests.test_round3_format.TemporariesLiveInTheirOwnFolder.test_what_is_below_the_floor_in_the_folder_goes_and_nothing_else_anywhere'),
    ('git_remote_seafile/repolog.py', '        if present.get(pack.name) != pack.size:', '        if present.get(pack.name) != pack.size or f"{pack.name[:-5]}.idx" not in present:', 'tests.test_upgrade_unhappy.APackWithoutItsIndex.test_it_upgrades_and_the_pack_is_read', 'error_ok'),
    ('git_remote_seafile/fence2.py', '    path = f"{base}/{LOCK_FILE}"\n    if LOCK_FILE not in _names(client, repo_id, base or "/"):\n        return OldLocks(wait=wait)', '    if wait > 0:\n        return OldLocks(wait=wait)\n    path = f"{base}/{LOCK_FILE}"\n    if LOCK_FILE not in _names(client, repo_id, base or "/"):\n        return OldLocks(wait=wait)', 'tests.test_upgrade_unhappy.AHeldTicketDoesNotHideTheLockFile.test_both_are_judged_before_our_ticket'),
    ('git_remote_seafile/repolog.py', '**({"at": now if r.since == seq else r.at} if', '**({"at": r.at or now} if', 'tests.test_round3_format.WhatTheFrozenFieldsMean.test_at_is_stamped_again_when_since_is_restarted'),
    ('git_remote_seafile/repolog.py', 'for item in body["retired"] if write <= WRITE_SUPPORTED else ():', 'for item in body["retired"]:', 'tests.test_round3_format.WhatTheFrozenFieldsMean.test_a_newer_writers_time_is_not_damage', 'error_ok'),
    ('git_remote_seafile/repolog.py', '        return Listed(value["name"], value["sha256"], _kept(value))', '        return Listed(value["name"], value["sha256"])', 'tests.test_round3_format.WhatTheFrozenFieldsMean.test_seen_takes_x_and_an_unknown_key_in_it_is_newer_not_damaged'),
    ('git_remote_seafile/lists2.py', ' or not isinstance(body.get(repolog.EXTENSION, {}), dict):', ':', 'tests.test_round3_format.WhatTheFrozenFieldsMean.test_a_list_whose_x_is_not_an_object_is_damaged'),
    ('git_remote_seafile/snapshot/cli_checks.py', '            if held is None and embedded.CANNOT_TELL in tracked:          # cannot tell what', '            if False:          # cannot tell what', 'tests.test_snapshot_tool.WarningAndTipTests.test_when_the_repositories_could_not_be_looked_through_a_virtualenv_is_kept_and_nothing_is_offered'),
    ('git_remote_seafile/snapshot/first_run.py', '    if embedded.CANNOT_TELL in tracked:', '    if False:', 'tests.test_snapshot_tool.WarningAndTipTests.test_when_the_repositories_could_not_be_looked_through_a_virtualenv_is_kept_and_nothing_is_offered'),
    ('git_remote_seafile/gc2.py', '        except (repolog.NewerFormat, repolog.LogRolledBack):\n            raise          # a newer', '        except OSError:\n            raise          # a newer', 'tests.test_repair2.Repair2Tests.test_a_merge_that_meets_a_newer_repository_stops_and_says_it'),
    ('git_remote_seafile/gc2.py', '    if guard:          # a leak', '    if False:          # a leak', 'tests.test_repair2.Repair2Tests.test_a_retired_list_that_is_gone_stops_gc_until_repair_sets_it_aside'),
    ('git_remote_seafile/report.py', '            self._gone.append(stream)\n            _discard(stream)', '            raise', 'tests.test_report.TheReaderThatLeft.test_a_closed_pipe_does_not_stop_the_command', 'error_ok'),
    ('git_remote_seafile/snapshot/runreport.py', '    sys.stderr = _LineTap(real_err, report, "err")', '    sys.stderr = _LineTap(real_err, report)', 'tests.test_snapshot_runreport.TheDocumentSaysWhatTheProcessExitsWith.test_the_two_streams_do_not_continue_each_others_headlines'),
    ('git_remote_seafile/report.py', "            self._close_headlines(self._routes[level])          # a line of the command's own", "            pass          # a line of the command's own", 'tests.test_report.EachStreamItsOwnHeadline.test_the_command_saying_a_line_ends_what_a_child_started'),
    ('git_remote_seafile/snapshot/runreport.py', '        if exc.code in (None, 0):', '        if False:', 'tests.test_snapshot_runreport.TheDocumentSaysWhatTheProcessExitsWith.test_leaving_cleanly_is_not_a_failure'),
    ('git_remote_seafile/cli.py', '    report.say(f"git-remote-seafile {__version__}")', '    print(f"git-remote-seafile {__version__}")', 'tests.test_report_ratchet.MigratedCommandsEndThroughTheReport.test_no_literal_exit_code_no_print_no_write'),
    # round 11 (Opus, 0bff15d) and round 11b: each fix has a row that removes it
    ("git_remote_seafile/client.py", "if not replace and not ex.never_sent and self._landed_after_lost_answer(", "if False and self._landed_after_lost_answer(", "tests.test_upload_lost_answer.LostAnswer.test_a_reset_after_the_server_applied_it_is_not_sent_again", "error_ok"),
    ("git_remote_seafile/client.py", "                if not replace and self._landed_after_lost_answer(repo_id, clean_parent, filename, expected_size):", "                if False:", "tests.test_upload_lost_answer.LostAnswer.test_a_502_after_the_server_applied_it_is_not_sent_again", "error_ok"),
    ("git_remote_seafile/fence2.py", "    return leaf == MARKER_NAME or numbering.is_numbered_copy(MARKER_NAME, leaf)", "    return leaf == MARKER_NAME", "tests.test_fence_marker.IsMarker.test_the_marker_a_numbered_copy_and_a_path_to_either"),
    ("git_remote_seafile/cli.py", '    if state != "old":', "    if True:", "tests.test_doctor_old_format.DoctorOnAnOldRepository.test_an_old_repository_is_told_to_upgrade_and_the_advice_works"),
    ("git_remote_seafile/snapshot/remote_ops.py", ' and not getattr(proc, "stderr_echoed", False)', "", "tests.test_snapshot_tool.PushRaceTests.test_a_refused_push_says_so_once_and_does_not_blame_a_race"),
    ("git_remote_seafile/upgrade2.py", "    full = quota_short(client, to_copy)", "    full = None", "tests.test_upgrade2.TakeInGuards.test_the_quota_is_asked_before_the_lock_like_the_upgrade_does"),
    ("git_remote_seafile/upgrade2.py", "            if any(p.name not in now for p in head.state.packs):", "            if False:", "tests.test_upgrade2.TakeInGuards.test_a_gc_that_takes_a_pack_out_of_the_log_while_the_take_in_walks_stops_it_before_it_writes"),
    ("git_remote_seafile/snapshot/payload_restore.py", "            if not resumed:", "            if False:", "tests.test_snapshot_payload.PayloadBasicsTests.test_an_object_every_copy_of_which_is_wrong_is_read_once_not_four_times"),
    ("git_remote_seafile/snapshot/payload_restore.py", "    whole = not (left_out or not_on_disk or changed or diff is None or skipped)", "    whole = not (left_out or skipped)", "tests.test_snapshot_capture.ResumedRestoreTests.test_a_continued_restore_says_what_differs_and_does_not_call_itself_complete"),
    ("git_remote_seafile/snapshot/cli_checks.py", "            foreign = first_run.not_part_of_a_virtualenv(source, venv)", "            foreign = []", "tests.test_default_excludes_round10.APlanted.test_a_project_folder_that_python_m_venv_was_run_in_is_kept"),
    ("git_remote_seafile/snapshot/cli_checks.py", "            if pattern in files:", "            if False:", "tests.test_default_excludes_round10.APlanted.test_a_file_called_like_a_default_exclude_is_kept"),
    ("git_remote_seafile/snapshot/gitrun.py", "        if unopened and not short and", "        if False and not short and", "tests.test_snapshot_tool.StaleGitLockHintTests.test_a_file_git_cannot_open_names_itself_and_the_way_out"),
    ("git_remote_seafile/units.py", '    return datetime.fromisoformat(text[:-1] + "+00:00" if text[-1:] in ("Z", "z") else text)', "    return datetime.fromisoformat(text)", "tests.test_iso_time.ParseIsoTime.test_z_is_utc_and_offsets_and_plain_forms_still_read", "error_ok"),
    ("git_remote_seafile/report.py", '            line = text if text.startswith(("Error:", "Warning:", "Note:", "Notice:", "Hint:")) else f"Error: {text}"', "            line = text if not prefix else f\"Error: {text}\"", "tests.test_report.WhatIsWritten.test_an_error_always_opens_with_the_word_whatever_prefix_says"),
    ("git_remote_seafile/upgrade2.py", "        if is_numbered_copy(name):\n            # Said as what it is", "        if False:\n            # Said as what it is", "tests.test_upgrade2.UpgradeTests.test_a_numbered_copy_of_a_ref_file_is_refused_as_what_it_is_before_anything_is_written"),
    ("git_remote_seafile/repair2.py", 'f"{payload2.FOLDER}/{prefix}/{name}" not in retired_now', 'name.rsplit("/", 1)[-1] not in {n.rsplit("/", 1)[-1] for n in retired_now}', "tests.test_repair2.Repair2Tests.test_an_object_the_upgrade_took_in_is_listed_again_though_the_old_copy_has_the_same_last_part"),
    ("git_remote_seafile/scratch.py", "if (object_format or detect_object_format(pack_names)) == \"sha256\":", "if detect_object_format(pack_names) == \"sha256\":", "tests.test_sha256_maintenance.Sha256Maintenance.test_small_packs_are_merged_and_the_clone_still_works"),
    ('git_remote_seafile/upgrade2.py', '        try:\n            moved = _rename_refs(client, repo_id, base, facts)', '        facts.refs_moved = True\n        try:\n            moved = _rename_refs(client, repo_id, base, facts)', 'tests.test_upgrade2.TheRenameOfRefs.test_a_refused_rename_does_not_tell_the_person_that_the_branches_moved'),
    ('git_remote_seafile/upgrade2.py', '            not_overtaken(also=moved)', '            pass', 'tests.test_upgrade2.TheRenameOfRefs.test_a_rename_that_landed_inside_another_machines_window_is_not_called_a_repository_without_branches', 'error_ok'),
    ('git_remote_seafile/upgrade2.py', 'if listed is None and rel:', 'if False:', 'tests.test_upgrade2.TheRenameOfRefs.test_a_listing_that_answers_not_found_once_does_not_drop_the_tags'),
    ('git_remote_seafile/upgrade2.py', '        if missing:          # a listing that answered', '        if False:          # a listing that answered', 'tests.test_upgrade2.TheRenameOfRefs.test_a_read_after_the_rename_that_holds_less_than_the_survey_read_is_not_written'),
    ('git_remote_seafile/push2.py', '        if kind != "commit":', '        if False:', 'tests.test_push_non_commit.BranchesArePointedAtCommits.test_a_tree_a_blob_and_a_tag_object_are_refused_as_branches_and_a_mirror_clone_still_works'),
    ('git_remote_seafile/repolog.py', '        if not newer:\n            _check_types(seq, body)', '        if not newer:\n            pass', 'tests.test_entry_types.EveryFieldHasItsType.test_what_is_not_the_type_is_damage'),
    ('git_remote_seafile/repolog.py', '        _refuse_a_folder_at(client, repo_id, folder, name, seq)\n', '', 'tests.test_entry_types.AFolderAtTheNextEntrysName.test_the_cause_is_said_and_the_advice_is_not_to_run_it_again', 'error_ok'),
    ('git_remote_seafile/remote2.py', '    if head is None:\n        sign = _a_log_was_here(client, repo_id, repo_path)', '    if False:\n        sign = _a_log_was_here(client, repo_id, repo_path)', 'tests.test_log_gone.TheLogFolderIsGone.test_an_upgraded_repository_without_its_log_is_not_a_new_one', 'error_ok'),
    ('git_remote_seafile/helper.py', '        if self.atomic and len(kept) != len(push_specs):', '        if False:', 'tests.test_push_non_commit.BranchesArePointedAtCommits.test_an_atomic_push_with_one_name_the_helper_refuses_writes_no_ref'),
    ('git_remote_seafile/lists2.py', '        later = _later_format(data)', '        later = None', 'tests.test_entry_types.ALaterListInAnotherSpelling.test_it_is_newer_not_damaged', 'error_ok'),
    ('git_remote_seafile/url.py', '    shown = segment.rsplit("@", 1)[-1]', '    shown = segment', 'tests.test_url_mask.NoPasswordInAMessage.test_the_parse_errors_do_not_echo_it'),
    ('git_remote_seafile/client.py', '                if up_resp.status_code == 429 and throttled < 3:', '                if False:', 'tests.test_client.TestClientAPI.test_a_throttled_upload_post_is_waited_out_and_sent_again_even_with_one_attempt'),
    ('git_remote_seafile/repolog.py', '        if refused is not None:', '        if False:', 'tests.test_entry_types.AnEntryTheServerRefused.test_a_refusal_is_said_as_a_refusal', 'error_ok'),
]

only = sys.argv[1:]
problems: list[str] = []
for n, (path, old, new, test, *flags) in enumerate(M):
    if only and str(n) not in only:
        continue
    if not os.path.exists(path):
        print(n, "STALE: the file is gone (remove the row)", path)
        problems.append(f"{n} stale")
        continue
    src = open(path, encoding="utf-8", newline="").read()
    raw = src.replace("\r\n", "\n")
    if raw.count(old) == 0 and os.path.basename(path) == "client.py":          # client.py was split into parts (client_credentials, client_files, ...): follow the guard
        moved = [os.path.join(os.path.dirname(path), f) for f in sorted(os.listdir(os.path.dirname(path))) if f.startswith("client_") and f.endswith(".py")]
        homes = [m for m in moved if open(m, encoding="utf-8", newline="").read().replace("\r\n", "\n").count(old) == 1]
        if len(homes) == 1:
            path = homes[0]
            src = open(path, encoding="utf-8", newline="").read()
            raw = src.replace("\r\n", "\n")
            print(n, "moved to", path)
    if raw.count(old) != 1:
        print(n, "STALE: the pattern matches", raw.count(old), "times, need 1:", old[:60])
        problems.append(f"{n} stale")
        continue
    try:
        open(path, "w", encoding="utf-8", newline="").write(raw.replace(old, new))
        try:
            r = subprocess.run([sys.executable, "-m", "unittest", test], capture_output=True, text=True, timeout=60 if "hangs" in flags else 300)
        except subprocess.TimeoutExpired:          # without the guard the code loops for ever (a row that says so), or something else is stuck
            print(n, "RED (hang, reviewed)" if "hangs" in flags else "TIMEOUT: the guard may not be what failed", test.split(".")[-1][:70])
            if "hangs" not in flags:
                problems.append(f"{n} timeout")
            continue
        tail = [l for l in (r.stderr or "").splitlines() if l.startswith(("OK", "FAILED"))]
        red = r.returncode != 0
        errored = red and bool(tail) and "errors=" in tail[0] and "failures=" not in tail[0]
        other_platform = ("posix" in flags and os.name == "nt") or ("nt" in flags and os.name != "nt")
        if red and not errored:
            label = "RED"
        elif red:
            # The mutation made the code raise where the test is not looking: only a row that says so (error_ok) counts.
            label = "RED (error, reviewed)" if "error_ok" in flags else "ERROR: the guard may not be what failed"
            if "error_ok" not in flags:
                problems.append(f"{n} error")
        elif other_platform or ("skipped" in (tail[0] if tail else "")):
            label = "SKIPPED (another platform)" if other_platform else "SKIPPED"
        else:
            label = "GREEN <-- survived"
            problems.append(f"{n} survived")
        print(n, label, test.split(".")[-1][:70], tail[:1])
    finally:
        open(path, "w", encoding="utf-8", newline="").write(src)
print("problems:", problems or "none")
sys.exit(1 if problems else 0)
