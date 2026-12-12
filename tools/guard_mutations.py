"""Remove each guard in the table below, one at a time, and run the test that is meant to catch it: it must go RED.

    python tools/guard_mutations.py            # every entry (a few minutes)
    python tools/guard_mutations.py 3 14       # only those numbered

Two reviewers independently deleted guards of the blob store (round 6: 8 of 12 and 5 of 24) and the suite stayed green; this
table is how that is kept from coming back.  Add a row for every guard a test is written for (``tools/mutate_check.py`` does one
hand-picked mutation; this one keeps the list).  A row whose pattern no longer matches exactly once is STALE and fails the run: fix the row when the code moves.  A row may
carry flags after its test: ``posix`` / ``nt`` (the guard only runs on that platform; elsewhere it prints SKIPPED and does not
fail: run it where it can), ``error_ok`` (the mutation makes the code raise and the test notices; reviewed), ``retired``.  A red
that is only an *error* fails the run unless the row says ``error_ok``.  Exit status 1 for a survivor, a stale row or an
unreviewed error.  The working tree
is restored after every row, also on Ctrl-C; do not edit files while it runs.
"""
import os
import subprocess
import sys

T = "tests.test_blob_round6b."
B = "git_remote_seafile/blob/"
M = [
    (B + "cli.py", 'plain_http = str(client.server_url or "").lower().startswith("http://")', 'plain_http = bool(server) and str(server).lower().startswith("http://")', T + "ReadBackProofTests.test_a_short_url_over_http_turns_the_proof_on"),
    (B + "store.py", "self._prove_temporary(directory, temp, ref, size)", "pass", T + "ReadBackProofTests.test_a_failed_read_back_raises_and_nothing_gets_the_name"),
    (B + "tree.py", "    if clashing and _folds_case(dest, dry_run):", "    if False:", T + "TreeGuardTests.test_paths_that_differ_only_in_case_are_refused_on_a_volume_that_folds_case"),
    (B + "tree.py", "or bool(getattr(st, \"st_file_attributes\", 0) & 0x400)", "or False", T + "TreeGuardTests.test_a_junction_counts_as_a_link"),
    (B + "store.py", "os.O_WRONLY | os.O_CREAT | os.O_EXCL", "os.O_WRONLY | os.O_CREAT", T + "TreeGuardTests.test_without_hard_links_a_name_taken_in_the_window_is_not_replaced", "posix"),
    (B + "store.py", 'stage = destination.with_name(f".sfblob-part-{os.urandom(8).hex()}")', 'stage = destination.with_name(f"{destination.name}.sfblob-part-{os.urandom(8).hex()}")', T + "TreeGuardTests.test_the_staging_name_does_not_depend_on_the_file_name"),
    (B + "tree.py", "os.walk(directory, followlinks=False, onerror=unreadable)", "os.walk(directory, followlinks=False)", T + "TreeGuardTests.test_a_folder_that_cannot_be_read_is_a_problem_not_a_silent_gap"),
    (B + "tree.py", "    if pin:\n        from . import pins\n        pins.check_name(pin)\n", "", T + "TreeGuardTests.test_a_bad_pin_name_is_refused_before_the_marker_is_written"),
    (B + "store.py", "        self._refuse_vault_neighbours()\n", "", T + "RootRefusalTests"),
    (B + "store.py", "while True:          # up to and including the library root, which is the empty path", "while parent:", T + "RootRefusalTests.test_a_store_beside_a_vault_at_the_library_root_is_refused"),
    (B + "pins.py", "            if not found:", "            if False:", T + "PinTests.test_an_empty_pin_file_is_an_error_not_a_pin_of_nothing"),
    (B + "pins.py", '    if name == "ls":', "    if False:", T + "PinTests.test_ls_is_not_a_pin_name"),
    (B + "cache.py", "            elif not _names_the_open_file(fd, path):\n                return 0", "            elif False:\n                return 0", T + "CacheTests.test_a_lock_file_that_is_no_longer_the_one_opened_is_not_unlinked", "posix"),
    (B + "cache.py", 'if os.name == "nt" and stat.S_ISREG(_lstat_mode(final)):', "if final.exists():", T + "CacheTests.test_admit_never_chmods_what_a_link_at_the_name_points_to", "posix"),
    (B + "cache.py", "if now - atime < grace:", "if now - atime < GRACE_SECONDS:", T + "CacheTests.test_an_explicit_size_evicts_what_was_just_handed_out"),
    (B + "store.py", "            if not keep:\n                part.unlink(missing_ok=True)\n            # A kept partial", "            if True:\n                part.unlink(missing_ok=True)\n            # A kept partial", T + "FetchTests.test_a_kept_partial_survives_three_dropped_transfers"),
    (B + "store.py", 'part = Path(tempfile.gettempdir()) / f"sfblob-cat-', 'part = self.cache.partial_dir() / f"sfblob-cat-', T + "FetchTests.test_cat_stages_outside_the_cache_and_cleans_up_on_ctrl_c", "error_ok"),
    (B + "store.py", 'with open(source, "rb") as src, open(stage, "xb") as dst:', 'with open(source, "rb") as src, open(destination, "xb") as dst:', T + "FetchTests.test_a_failed_get_to_leaves_no_half_file_and_the_rerun_works"),
    (B + "store.py", "", "", "", "retired"),          # was the byte-equal marker read-back: superseded by rows 48 to 50
    (B + "store.py", "", "", "", "retired"),          # was the root's own vault check in would_put: it is `_refuse_unfit_root` now (row 50)
    (B + "store.py", "            pins.check_name(pin)          # a bad name is refused", "            pass          # a bad name is refused", T + "PutGuardTests.test_a_pin_name_is_checked_before_the_marker_is_written"),
    (B + "store.py", "have = self._listed_size(ref, fresh=bool(pin))", "have = self._listed_size(ref)", T + "PutGuardTests.test_a_pinned_put_asks_the_server_not_a_listing_it_remembers"),
    (B + "store.py", "if self._listed_size(ref, fresh=True) != size:", "if False:", T + "PutGuardTests.test_the_listing_after_the_upload_must_show_the_size"),
    (B + "store.py", 'if e.get("type") != "dir"]      # a folder named like an object is not one', "]", T + "PutGuardTests.test_a_short_reference_does_not_match_a_folder_named_like_an_object"),
    (B + "pins.py", "    if back != body:", "    if False:", T + "PinTests.test_a_pin_must_read_back_as_written"),
    (B + "pins.py", "            if data is None:", "            if False:", T + "PinTests.test_a_pin_file_that_cannot_be_read_stops_the_read", "error_ok"),
    (B + "tree.py", "        return _sha256_file(target) == entry.ref.hex", "        return True", T + "TreeGuardTests.test_a_path_holding_other_bytes_of_the_same_size_is_not_in_place"),
    (B + "gcreport.py", "elif _OBJECT.fullmatch(name) and name.startswith(fan_name):", "elif _OBJECT.fullmatch(name):", T + "GcReportTests.test_the_report_names_what_is_not_the_stores"),
    (B + "gcreport.py", "len({r.hex for r in wanted})", "len(wanted)", T + "GcReportTests.test_a_reference_named_twice_is_one_object_of_the_pin"),
    (B + "cli.py", "if not wanted and not args.record:", "if not wanted:", T + "CommandGuardTests.test_an_empty_record_verifies_nothing_and_not_the_whole_store"),
    (B + "cli.py", "    if args.clear and args.size:", "    if False:", T + "CommandGuardTests.test_clear_and_size_together_are_a_usage_error"),
    (B + "cli.py", "        if args.refs:\n            if args.refs[0] not in held:", "        if False:\n            if args.refs[0] not in held:", T + "CommandGuardTests.test_pin_ls_names_one_pin_or_all_and_refuses_extra_words"),
    (B + "cli.py", "    if args.command in NOT_YET:", "    if False:", T + "CommandGuardTests.test_a_command_not_built_yet_says_so_even_after_a_global_flag", "error_ok"),
    (B + "cli.py", 'risk = base.client.hidden_history_risk(base.repo_id, noun="pins")', "risk = None", T + "CommandGuardTests.test_the_pro_warning_reaches_standard_error_in_gc"),
    ("git_remote_seafile/gitcred.py", "if not token or _BAD.search(token):", "if not token:", T + "SmallFixTests.test_a_token_with_a_line_feed_is_never_handed_to_git"),
    ("git_remote_seafile/snapshot/restore_only.py", ' or re.match(r"^[A-Za-z]:", path)', "", T + "SmallFixTests.test_a_drive_letter_behind_dot_slash_is_refused"),
    ("git_remote_seafile/client.py", "if not asked_git and self._credentials_from_git", "if self._credentials_from_git", T + "SmallFixTests.test_git_is_asked_for_a_credential_once_when_the_config_asks_for_it"),
    # round 7 (Opus)
    (B + "store.py", 'then="nothing was stored, run again")\n        except BaseException:\n            self._drop(directory, temp)', 'then="nothing was stored, run again")\n        except BaseException:\n            pass', T + "RoundSevenTests.test_a_read_that_failed_proves_nothing_and_deletes_nothing"),
    (B + "store.py", 'if unknown.get("incompat"):', "if False:", T + "RoundSevenTests.test_an_unknown_incompat_feature_refuses_everything"),
    (B + "store.py", "        self.check_root(create=True)\n        self.require_writable()", "        self.check_root(create=True)", T + "RoundSevenTests.test_an_unknown_ro_compat_feature_lets_a_store_be_read_but_not_written"),
    (B + "store.py", "        self.check_root(create=False)          # a full reference skips", "        pass          # a full reference skips", T + "RoundSevenTests.test_an_unknown_incompat_feature_refuses_everything"),
    (B + "pins.py", "if isinstance(listed, int) and not isinstance(listed, bool) and listed != len(data):", "if False:", T + "RoundSevenTests.test_a_pin_body_shorter_than_the_listing_says_is_refused"),
    (B + "tree.py", "        if not listings.has(target.parent, target.name):", "        if False:", T + "CaseSpellingTests.test_a_file_found_under_another_spelling_is_not_in_place", "nt"),
    (B + "record.py", 'if text.startswith("\\ufeff"):', "if False:", T + "RecordRoundSevenTests.test_a_path_cannot_start_with_a_byte_order_mark"),
    (B + "record.py", "if len(fields) > 3:", "if False:", T + "RecordRoundSevenTests.test_a_line_with_more_fields_says_a_newer_version_may_have_written_it"),
    (B + "gcreport.py", "if name in _NEWER_ROOT:", "if False:", T + "RoundSevenTests.test_the_report_keeps_a_newer_versions_entries_apart_from_foreign_ones"),
    # round 7, from Gemini, DeepSeek and Qwen
    (B + "store.py", "        # one byte long is a CR, which is JSON whitespace and reads fine; anything that does not parse fails here.\n        self._read_marker()", "        # one byte long is a CR, which is JSON whitespace and reads fine; anything that does not parse fails here.\n        pass", T + "PutGuardTests.test_a_marker_that_is_not_a_marker_when_read_back_is_refused"),
    (B + "store.py", "        # one byte long is a CR, which is JSON whitespace and reads fine; anything that does not parse fails here.\n        self._read_marker()", "        if self.client.get_file_bytes(self.repo_id, f\"{self.root}/{MARKER}\") != body:\n            raise StoreError(\"did not read back\")", T + "PutGuardTests.test_two_first_puts_both_succeed_and_the_winners_marker_stays", "error_ok"),
    (B + "store.py", "            self._refuse_unfit_root(entries, names)          # what the real put would refuse", "            pass          # what the real put would refuse", T + "DryRunRefusalTests"),
    (B + "tree.py", "    if dry_run or not dest.is_dir():", "    if not dest.is_dir():", T + "TreeRoundSevenTests.test_a_dry_run_writes_no_probe_file"),
    (B + "tree.py", "        return True          # cannot tell", "        return False          # cannot tell", T + "TreeRoundSevenTests.test_a_probe_that_cannot_be_made_counts_the_names_as_colliding"),
    (B + "tree.py", "        if entry.path in folders:", "        if False:", T + "TreeRoundSevenTests.test_a_file_and_a_folder_of_the_same_name_in_one_record_are_refused_everywhere"),
    (B + "tree.py", '            if any("/".join(parts[:n]) in folder_clashes for n in range(1, len(parts))):', "            if False:", T + "TreeRoundSevenTests.test_a_folder_and_a_file_that_differ_only_in_case_are_refused_where_case_folds"),
    (B + "store.py", "            if not place_new(stage, destination):\n                raise DestinationExists(f\"{destination} already exists; get does not overwrite\")", "            os.replace(stage, destination)", T + "TreeRoundSevenTests.test_get_to_that_loses_a_race_for_the_name_keeps_the_other_file"),
    (B + "gcreport.py", "or not _FANOUT.fullmatch(fan_name):", "or len(fan_name) != 2:", T + "ReportAndPinRoundSevenTests.test_the_markers_copy_a_pin_comment_and_a_wrong_fanout_name"),
    (B + "gcreport.py", "elif _TEMPORARY.fullmatch(name) and name.startswith(fan_name):", "elif _TEMPORARY.fullmatch(name):", T + "ReportAndPinRoundSevenTests.test_the_markers_copy_a_pin_comment_and_a_wrong_fanout_name"),
    (B + "gcreport.py", '_MARKER_COPY = re.compile(r" \\((\\d+|SFConflict [^)]*)\\)" + re.escape(MARKER) + "|" + ', '_MARKER_COPY = re.compile(r"(?!)" + "|" + ', T + "ReportAndPinRoundSevenTests.test_the_markers_copy_a_pin_comment_and_a_wrong_fanout_name"),
    (B + "pins.py", 'enumerate(text.split("\\n"), 1)', "enumerate(text.splitlines(), 1)", T + "ReportAndPinRoundSevenTests.test_a_pin_file_may_carry_comment_lines_and_u2028_is_not_a_line_break", "error_ok"),
    (B + "pins.py", ' or line.lstrip().startswith("#")', "", T + "ReportAndPinRoundSevenTests.test_a_pin_file_may_carry_comment_lines_and_u2028_is_not_a_line_break", "error_ok"),
    ("git_remote_seafile/client_files.py", "timeout=self.timeout, allow_redirects=False", "timeout=self.timeout", T + "RenameRedirectTests.test_a_301_names_the_landing_in_its_location_and_is_not_followed", "retired"),          # two identical lines after the client split; row 60 removes the check that reads the redirect
    ("git_remote_seafile/client.py", "        if resp.status_code in (301, 302):", "        if False:", T + "RenameRedirectTests.test_a_301_names_the_landing_in_its_location_and_is_not_followed"),
    (B + "cli.py", "        exit_code = 1          # the store is not what its pins say", "        exit_code = 0          # the store is not what its pins say", "tests.test_blob_cli.CommandTests.test_gc_warns_about_a_pinned_object_that_is_not_in_the_store"),
    ("tools/gates.py", '                modules.update(_blob_tests(root))\n                modules.update({"test_entry_points", "test_docs_consistency"})', '                modules.update({"test_entry_points", "test_docs_consistency"})', T + "GatesMappingTests"),
    ("git_remote_seafile/client.py", "                if not unchanged:\n                    file_resp.close()", "                if False:\n                    file_resp.close()", "tests.test_client_resume.ResumeTests.test_a_partial_that_changes_while_the_request_runs_is_not_appended_to"),
    # round 8 (Opus)
    (B + "store.py", "            if not isinstance(value, list) or not all(isinstance(name, str) for name in value):", "            if False:", T + "RoundSevenTests.test_a_feature_value_that_is_not_a_list_of_names_refuses_the_store"),
    (B + "store.py", "            self.check_root(create=False)          # reads the marker: a store this version may not write is refused here too\n            self.require_writable()", "            pass", T + "RoundSevenTests.test_a_dry_run_into_a_read_only_store_is_refused"),
    (B + "tree.py", 'stages = [p for p in files if p.name.startswith(".sfblob-part-")]', "stages = []", T + "StageFileTests"),
    ("tools/gates.py", "            if reached & _blob_imports(root):\n                modules.update(_blob_tests(root))", "            pass", T + "GatesMappingTests"),
    # round 8, batch 2 (DeepSeek, Gemini)
    ("git_remote_seafile/client.py", " or folder != asked:", ":", T + "LandingNameTests.test_a_landing_that_is_not_a_plain_name_is_refused"),
    ("git_remote_seafile/client.py", "where = unquote(next(", "where = (next(", T + "LandingNameTests.test_a_plus_in_a_name_stays_a_plus"),
    (B + "store.py", "        if not self._marker_checked:\n            self.check_root(create=False)          # the marker's feature lists", "        if False:\n            self.check_root(create=False)          # the marker's feature lists", T + "RoundSevenTests.test_the_pins_api_on_a_fresh_store_object_still_honours_the_marker"),
    (B + "tree.py", "        if names is None:\n            names = {unicodedata.normalize", "        if True:\n            names = {unicodedata.normalize", T + "RestoreCostTests.test_a_restore_copies_each_file_once_and_lists_each_folder_once"),
    (B + "cli.py", '"missing_list": [', '"missing_x": [', "tests.test_blob_cli.CommandTests.test_gc_json_names_the_missing_objects", "error_ok"),
    # folded in from 0.11.1: status, --subset, pin --from-record, exit code 3
    (B + "cli.py", 'failed("network", 3, f"the server or the network failed ({exc}); run it again"', 'failed("network", 1, f"the server or the network failed ({exc}); run it again"', "tests.test_blob_round6b.CommandGuardTests.test_a_connection_error_that_escapes_a_command_exits_3_too"),
    (B + "cli.py", 'failed("network", 3, f"{exc} (the server or the network failed: run it again)"', 'failed("network", 1, f"{exc} (the server or the network failed: run it again)"', "tests.test_blob_round6b.CommandGuardTests.test_a_dropped_connection_exits_3_and_a_fact_about_the_store_exits_1"),
    # round 9: the short read-back is a failed read, a dropped connection during it is exit 3
    (B + "store.py", "        if seen.size < size:", "        if False:", "tests.test_blob_round6b.ReadBackProofTests.test_a_body_that_ended_early_proves_nothing_and_stores_nothing"),
    (B + "store.py", 'raise _failure(f"could not read {what} back to prove it', 'raise StoreError(f"could not read {what} back to prove it', "tests.test_blob_round6b.ReadBackProofTests.test_a_dropped_connection_during_the_read_back_is_a_transport_failure_that_stores_nothing", "error_ok"),
    (B + "cli.py", 'cloned = subprocess.run(["git", "clone", "--bare", "--quiet", "--", url,', 'cloned = subprocess.run(["git", "clone", "--bare", "--quiet", url,', "tests.test_blob_payload_view.PayloadRecordTests.test_git_is_given_the_address_after_a_double_dash_and_not_the_callers_git_dir"),
    (B + "cli.py", "wanted = [(r, s) for r, s in wanted if int(r.hex[:2], 16) % parts == part - 1]", "pass", "tests.test_blob_round6b.CommandGuardTests.test_verify_subset_partitions_the_objects_by_fan_out_folder"),
    (B + "cli.py", "    if args.from_record:\n        from . import record", "    if False:\n        from . import record", "tests.test_blob_round6b.CommandGuardTests.test_pin_from_record_pins_every_object_the_record_names", "error_ok"),
    (B + "cli.py", "    return 1 if report.missing else 0", "    return 0", "tests.test_blob_round6b.CommandGuardTests.test_status_exits_1_and_names_the_fix_when_a_pinned_object_is_gone"),
    # structured --json failures
    (B + "cli.py", "        if getattr(args, \"json\", False):\n            sys.stdout.write(json.dumps({\"ok\": False,", "        if False:\n            sys.stdout.write(json.dumps({\"ok\": False,", "tests.test_blob_round6b.CommandGuardTests.test_json_failures_are_one_document_with_a_code_and_whether_to_retry", "error_ok"),
    (B + "cli.py", 'failed: run it again)", retryable=True)', 'failed: run it again)", retryable=False)', "tests.test_blob_round6b.CommandGuardTests.test_json_failures_are_one_document_with_a_code_and_whether_to_retry"),
    # the 0.12 overlay has its own table, run the same way: tools/mutations_overlay.py
    # D1a and D1b: a vault's payload, read-only
    (B + "payload_view.py", '        raise StoreError(READ_ONLY.format(what="put"))\n\n    def would_put', '        return None\n\n    def would_put', "tests.test_blob_payload_view.PayloadViewTests.test_nothing_can_be_written_and_nothing_was"),
    (B + "payload_view.py", "        pass          # never the store's layout rules", "        client.store_layout = True", "tests.test_blob_payload_view.PayloadViewTests.test_the_client_is_never_told_it_is_a_stores_layout"),
    (B + "payload_view.py", '    OBJECTS = "payload/objects"', '    OBJECTS = "blobs"', "tests.test_blob_payload_view.PayloadViewTests.test_the_read_verbs_work_on_a_vaults_payload_objects"),
    (B + "payload_view.py", 'if not any(e.get("name") == "payload"', 'if False and not any(e.get("name") == "payload"', "tests.test_blob_payload_view.PayloadViewTests.test_a_folder_with_no_payload_is_not_a_vault"),
    (B + "cli.py", "    if _PAYLOAD_VAULT and args.command in _NEEDS_A_STORE:", "    if False:", "tests.test_blob_payload_view.PayloadVaultCommandTests.test_the_commands_that_write_are_refused_with_a_usage_error"),
    (B + "cli.py", "    if other:\n        _err(f\"Note: {other} other file(s)", "    if False:\n        _err(f\"Note: {other} other file(s)", "tests.test_blob_payload_view.PayloadRecordTests.test_payload_record_writes_the_record_says_what_it_leaves_out_and_get_from_restores_it"),
    # 0.12 release reviews (Opus, Gemini): the data-loss findings and the guards a mutation removed unnoticed
    ('git_remote_seafile/repolog.py', '        if started_from is not None:\n            check_not_rolled_back(', '        if False:\n            check_not_rolled_back(', 'tests.test_release_review_0_12.RestoreUnderPushTests.test_a_push_in_flight_across_a_library_restore_names_a_pack_the_restore_removed'),
    ('git_remote_seafile/gc2.py', '    lists = _listed_names(client, repo_id, base, head.state)\n    if lists is None:', '    lists = _listed_names(client, repo_id, base, head.state) or {}\n    if False:', 'tests.test_release_review_0_12.SweepAfterTheFloorRoseTests'),
    ('git_remote_seafile/repolog.py', 'if name not in old and match and int(match.group(1)) < parent.floor:', 'if False:', 'tests.test_release_review_0_12.FloorGateTests'),
    ('git_remote_seafile/gc2.py', 'if parent.refs != state.refs or parent.broken != state.broken:', 'if False:', 'tests.test_release_review_0_12.FullGcVersusZeroPackPush'),
    ('git_remote_seafile/push2.py', 'if any(u.local for u in applied) and not _tips_still_reachable(self.exclude, base):', 'if self.packs and not _tips_still_reachable(self.exclude, base):', 'tests.test_release_review_0_12.NoPackPushRace'),
    ('git_remote_seafile/gc2.py', 'tips = sorted(t for t in set(state.refs.values()) if t in everything)', 'tips = sorted(set(sound.values()))', 'tests.test_release_review_0_12.BrokenRefTests.test_gc_full_moves_a_broken_refs_surviving_objects_into_removed_and_forget_deletes_them'),
    ('git_remote_seafile/fence2.py', 'and not numbering.is_numbered_copy(MARKER_NAME, name):', 'and True:', 'tests.test_release_review_0_12.FenceCopyTests.test_a_numbered_copy_of_the_marker_refuses_every_later_push'),
    ('git_remote_seafile/upgrade2.py', '    for source in sources:\n        _refs_of(source)', '    for source in sources:\n        pass', 'tests.test_release_review_0_12.UpgradeStrayFileTests'),
    ('git_remote_seafile/gc2.py', '    while low > 0 and not any(', '    while False and not any(', 'tests.test_gc2.SweepTests.test_the_floor_rises_when_more_than_a_window_of_entries_were_written_in_90_days'),
    ('git_remote_seafile/gc2.py', 'if int(match.group(1)) < head.state.floor and _delete(', 'if int(match.group(1)) <= head.state.floor and _delete(', 'tests.test_release_review_0_12.SurvivingMutationTests.test_a_pack_that_started_at_the_floor_is_kept_and_one_below_it_is_swept'),
    ('git_remote_seafile/repair2.py', 'if not bad and not incomplete and state.broken:', 'if False:', 'tests.test_release_review_0_12.RepairClearsBrokenTests'),
    ('git_remote_seafile/repolog.py', '    if missing:\n        raise LogDamaged(f"log entry {min(missing)} is missing from {repo_path}")', '    if False:\n        raise LogDamaged(f"log entry {min(missing)} is missing from {repo_path}")', 'tests.test_release_review_0_12.SurvivingMutationTests.test_a_gap_in_the_newest_shard_is_damage'),
    ('git_remote_seafile/gc2.py', 'elif abs(found - self.date) > self.TOLERANCE:', 'elif False:', 'tests.test_release_review_0_12.SurvivingMutationTests.test_a_server_clock_far_from_the_listed_times_deletes_nothing'),
]

only = sys.argv[1:]
problems: list[str] = []
for n, (path, old, new, test, *flags) in enumerate(M):
    if only and str(n) not in only:
        continue
    if "retired" in flags:
        print(n, "RETIRED (superseded)")
        continue
    if not os.path.exists(path):
        print(n, "RETIRED (the file is gone: removed in 0.12)", path)         # the guard's code no longer exists, so there is nothing to remove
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
        r = subprocess.run([sys.executable, "-m", "unittest", test], capture_output=True, text=True, timeout=300)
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
