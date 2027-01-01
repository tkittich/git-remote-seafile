"""The entry point of ``git seafile-snapshot``: runs the command that was typed, and one snapshot from the checks to the push."""

from __future__ import annotations

from . import prewrite

import argparse
import os
import json
import socket
import subprocess
import sys
from datetime import datetime

from .. import utf8_mode
from ..report import local_failure, stderr_may_close
from ..url import with_url

from . import common
from . import gitrun
from . import vault_store
from . import profile
from . import lock
from . import branches
from . import stage
from . import embedded
from . import payload_guards
from . import mtimes
from . import payload_upload
from . import payload_cli
from . import payload_gc_run
from . import remote_ops
from . import placement
from . import status
from . import restore_run
from . import cli_args
from . import first_run
from . import guards
from . import cli_checks
from . import run_settings
from . import runreport


@stderr_may_close()
def main(argv: list[str] | None = None) -> int:
    if argv is None:          # a command of its own; ``git-remote-seafile`` has done it for its subcommand
        utf8_mode.restart_if_needed(refuse=True)
    # A path that is not UTF-8 reaches us as lone surrogates (see git()); the
    # default strict stdout would turn naming it into a UnicodeEncodeError.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(errors="backslashreplace")
            except (OSError, ValueError):
                pass
    gitrun.forget_config_reads()  # a caller may have changed config since the last run
    from .. import payload2
    payload2.reset()  # what a run knows of the repository's large files is read afresh
    raw = cli_checks.help_word_to_flag(sys.argv[1:] if argv is None else argv)
    if raw == ["--version"]:
        from .. import __version__
        print(f"git-remote-seafile {__version__}")
        return 0
    try:
        args = cli_args.parse_args(raw)
    except SystemExit as exc:
        # argparse answers a bad command line with exit 2 and a message on stderr; under --json
        # stdout is then exactly one document too, and it is the document a scheduler parses
        # (gemini-4-hydrogen-E5: it was empty).
        if exc.code == 2 and any(a == "--json" or (len(a) > 3 and "--json".startswith(a)) for a in raw):
            print(json.dumps({
                "schema": 1, "tool": "git-seafile-snapshot", "version": payload_guards.tool_version(), "mode": "snapshot",
                "status": "failed", "exit_code": runreport.EXIT_USAGE, "seconds": 0.0, "warnings": [],
                "error": "the command line was wrong (see stderr)", "result": {},
            }, sort_keys=True), flush=True)
        raise
    return runreport.run_reported(args, _run_pinned)


def _run_pinned(args: argparse.Namespace) -> int:
    """:func:`run_command`, and whatever this computer's own files refuse, before it and in it, told in words (W624)."""
    try:
        with gitrun.pinned_git_environment():
            return run_command(args)
    except OSError as exc:
        return _failed(common.SnapshotError(local_failure(exc)), args.remote or "")


def run_command(args: argparse.Namespace) -> int:
    payload_cli.END_OF_RUN_NOTES.clear()
    runreport.RUN_FACTS.pop("pushed", None)          # of this run, not of an earlier one in the same process
    stage.MATCHED.clear()
    # Set when the push landed but a check *behind* it failed: the run exits
    # non-zero without unwinding past the remember block.
    late_failure = False
    address = ""          # the repository, filled in where a message advises a command of the package (``url.with_url``)

    for flag in args.retired:          # said, never refused: a scheduled backup that still passes one must go on (a Note, so no exit 3 either)
        print(f"Note: {flag} was removed in 0.12 and does nothing: {cli_args.RETIRED_OPTIONS[flag][1]}. Take it out of the command line.", file=sys.stderr, flush=True)
    table = cli_args.option_table()
    for dest in sorted(args.given):
        flag = table.get(dest)
        if flag in cli_args.DEPRECATED_OPTIONS:
            print(
                f"Note: {flag} is deprecated and will be removed in 0.13: {cli_args.DEPRECATED_OPTIONS[flag][1]}.",
                file=sys.stderr, flush=True,
            )

    try:
        cli_checks.take_remembered_remote(args)
        address = args.remote or ""
        try:
            cli_checks.validate_args(args)
        except common.SnapshotError as exc:
            # A combination of flags that cannot be run is a wrong command line: exit 2, as
            # SNAPSHOT.md says (it was 1, and a scheduler reading 1 as "the run failed" paged
            # on a typo; gemini-4-hydrogen-E5).
            print(f"Error: {exc}", file=sys.stderr)
            return runreport.EXIT_USAGE
        payload_rc = payload_gc_run.payload_command(args)
        if payload_rc is not None:
            return payload_rc
        if args.restore_drill is not None:
            return restore_run.restore_drill_command(args)
        if args.restore:
            if not args.remote:
                raise common.SnapshotError("restore requires --remote <url>")
            if not args.into:
                raise common.SnapshotError("restore requires --into <directory>")
            into = vault_store.expand_path(args.into)
            # The snapshot guard protects where the tool *writes* a tree; a
            # restore writes one too, and a restored tree -- secrets included,
            # by design -- inside a synced library would be uploaded straight
            # back into its original library by the desktop client.
            guards.check_paths_are_unsynced(
                ("restore destination", into), allow_synced=args.allow_synced
            )
            restore_run.restore(
                args.remote,
                into,
                args.branch or args.remembered_branch or common.DEFAULT_BRANCH,
                args.ref,
                verify=args.verify,
                branch_explicit=bool(args.branch),
                allow_low_disk=args.allow_low_disk,
                only=args.only,
            )
            runreport.RUN_FACTS.update(into=str(into), ref=args.ref or args.branch or args.remembered_branch or common.DEFAULT_BRANCH)
            return runreport.EXIT_WARNINGS if runreport.RUN_FACTS.get("left_out") else 0          # something was left out: not a success, and not a failed restore

        if args.maintain and args.vault and not (args.source or args.source_positional):
            # Housekeeping works on the vault alone ("never touches the source tree"), so naming the vault is
            # enough: resolving a source from the current directory refused it from anywhere but the vault's
            # own source (review c305b0a gemini-S4-6).
            vault = vault_store.expand_path(args.vault)
            guards.check_paths_are_unsynced(("vault", vault), allow_synced=args.allow_synced)
            run_settings.refuse_another_repository(vault)
            return profile.maintain_vault(vault, full_repack=args.full_repack)

        source, vault, remote, code_remote, exclude, branch = (
            cli_checks.resolve_snapshot_settings(args, walk=bool(args.status or args.maintain))
        )
        address = remote or address

        # status shares the resolution ladder so it reports what the next run
        # would use, and stops before anything that writes: the vault, its
        # identity settings and the remembered values are read, never made.
        if args.status:
            return status.status_command(
                args, source, vault, remote, code_remote, exclude, branch
            )

        # Housekeeping diverges here on purpose: it must not push the code
        # repo, initialise identity settings or remember anything -- only read
        # and tidy the vault's own object store.
        if args.maintain:
            return profile.maintain_vault(vault, full_repack=args.full_repack)

        if args.dry_run and remote:
            print(f"dry run -- would push the vault to {remote}")

        begun = False

        def before_walk() -> None:
            """Once the command line is judged, and before the first walk over the source, which may refuse or be stopped: the vault, a new one too, knows what is to be left out (W703, W718)."""
            nonlocal begun
            if begun:
                return
            begun = True
            defaults = bool(getattr(args, "default_excludes_on", False))
            if not args.dry_run and not args.no_push and (exclude or defaults):
                vault_store.ensure_vault(vault, branch)
                run_settings.remember_new_excludes(vault, exclude, run_settings._read_local_config_map(vault), derived=None, default_excludes=defaults,
                                                   exclude_anchor=bool(getattr(args, "exclude_anchor_on", False)))
            cli_checks.add_default_excludes(args, source, exclude)

        branches.refuse_a_confusing_name(vault / ".git", branch)
        size_typed = args.payload_min_size is not None and not args.no_payload
        args.payload_min_size, payload_default = payload_cli.resolve_payload_value(
            args.payload_min_size, vault, remote=remote, no_push=args.no_push,
            no_payload=args.no_payload,
        )
        payload_ratio = payload_cli.resolve_payload_ratio(args.payload_auto_ratio, vault)
        payload_survey = payload_upload.new_survey()
        payload_min, payload_candidates, payload_rule = payload_cli.plan_payload(
            args.payload_min_size, remote, source, exclude,
            ratio=payload_ratio, ratio_typed=args.payload_auto_ratio is not None,
            survey=payload_survey, size_typed=size_typed, before_walk=before_walk,
        )
        tuning_kind = placement.tuning_mode(
            args.payload_auto_ratio, vault, dry_run=args.dry_run,
            auto_rule=payload_rule == "auto" and bool(payload_min), remote=remote,
            has_history=(vault / ".git").exists()
            and branches.current_tip(vault / ".git", source, branch) is not None,
        )
        payload_tuning = (
            placement.tune_payload_ratio(remote or "", source, payload_survey, forced=tuning_kind == "forced")
            if tuning_kind else None
        )
        if payload_tuning:
            print(payload_tuning["message"], flush=True)
            if payload_tuning.get("ratio") is not None and payload_tuning["ratio"] != payload_ratio:
                payload_ratio = payload_tuning["ratio"]
                band = {rel: seen for _size, seen, rel in payload_survey["mid"]}
                payload_survey = payload_upload.new_survey()
                payload_min, payload_candidates, payload_rule = payload_cli.plan_payload(
                    args.payload_min_size, remote, source, exclude,
                    ratio=payload_ratio, ratio_typed=args.payload_auto_ratio is not None,
                    survey=payload_survey, sampled=band, size_typed=size_typed,
                )
        before_walk()          # without large-file mode nothing has walked yet
        payload_cli.warn_payload_options_without_payload(args, payload_min)
        payload_skip = frozenset(payload_candidates)
        git_dir = vault_store.ensure_vault(vault, branch)
        # One read of the vault's config serves identity, byte-exactness and
        # the remembered settings below: none of them writes a key another one
        # compares against, so the map cannot go stale between the three.
        vault_config = run_settings._read_local_config_map(vault)
        run_settings.say_excludes_forgotten(exclude, vault_config, derived=getattr(args, "derived_excludes", None))
        if payload_tuning and payload_tuning.get("upload"):
            # Just measured, not yet remembered (that waits for a complete run).
            vault_config["snapshot.uplink"] = [str(payload_tuning["upload"])]
            vault_config["snapshot.uplink1"] = [str(payload_tuning["single"])]
        if payload_rule == "auto" and payload_min and (payload_candidates or payload_survey["mid"]):
            for line in placement.placement_lines(
                payload_survey, payload_candidates, payload_ratio, source, vault_config
            ):
                print(line, flush=True)
        rebuild_index = bool(args.rebuild_index or args.rehash)
        if not args.dry_run:
            # A preview writes nothing -- not even the byte-exactness config
            # and the inherited identity.  Those writes were safe-looking but
            # a "pure preview" that pins identity and attributes is mutating
            # state a later real run will commit under, without disclosure
            # Reads are harmless and still happen, so a dry run reports the
            # same settings a real run would apply.
            vault_store.ensure_identity(vault, source, vault_config=vault_config)
            if rebuild_index:
                with lock.VaultLock(git_dir):
                    vault_store.drop_index(git_dir)
            vault_store.ensure_byte_exact(vault, git_dir, vault_config=vault_config)
            vault_store.ensure_case_rule(vault, git_dir, source, vault_config, exclude)
            vault_store.say_if_modes_are_lost(vault_config)
            if args.no_object_compression:
                profile.apply_large_payload_profile(vault, git_dir)
            else:
                profile.choose_profile(vault, git_dir, source, exclude, vault_config,
                               write=not args.no_push, skip=payload_skip or None)
        else:
            # The identity *check* still runs on a preview (failing early
            # beats a commit-tree traceback), read-only: a dry run writes nothing
            vault_store.ensure_identity(vault, source, vault_config=vault_config,
                            write_identity=False)
            # The one thing a preview does write: it stages, and a later run takes what it staged as it is, converted line endings and LFS pointers included (W369).
            vault_store.ensure_byte_exact(vault, git_dir, vault_config=vault_config)
            vault_store.note_case_rule_unapplied(vault, source, vault_config, exclude)
            if not args.no_object_compression:
                profile.choose_profile(vault, git_dir, source, exclude, vault_config, write=False,
                               skip=payload_skip or None)
        # Free what a killed earlier run left behind first, under the vault
        # lock: it can be tens of GiB, and the free-space check that follows is
        # only honest once it is gone.
        if not args.dry_run:
            with lock.VaultLock(git_dir):
                profile.sweep_temp_packs(git_dir)
                vault_store.rebuild_index_if_asked_or_due(vault, git_dir, source, vault_config, asked=rebuild_index)
        # Before a byte is staged: a tree the volume cannot hold must be refused
        # now, not discovered when the disk fills (a dry run stages too).
        staging_expect = profile.check_free_space(
            git_dir, vault, source, exclude, vault_config,
            allow_low_disk=args.allow_low_disk, skip=payload_skip or None,
        )
        # The hostname is in the default message because a shared vault is a
        # single chain of snapshots from several machines, and the commit author
        # is the same person on all of them -- so without this, `git log` cannot
        # say which machine saw which tree.  The offset is there because those
        # machines need not share a timezone.
        message = args.message or (
            f"snapshot {datetime.now().astimezone().isoformat(timespec='seconds')} "
            f"on {socket.gethostname()}"
        )

        payload_cli.refuse_flagless_payload_vault(git_dir, source, branch, payload_min)
        remote_tip: str | None = None
        with lock.VaultLock(git_dir):
            if not args.dry_run:
                run_settings.refuse_excludes_added_since(vault, args.excludes_known, exclude, derived=getattr(args, "derived_excludes", None),
                                                         default_excludes=bool(getattr(args, "default_excludes_on", False)))
            # The code push happens here -- identity is settled and no other
            # run holds the vault -- rather than first thing: every check that
            # can refuse this run has already had its say, so a refused run no
            # longer leaves the code pushed and the run reported failed.
            if code_remote:
                if args.dry_run:
                    print(
                        f"dry run -- would push the source repo to "
                        f"'{code_remote}'"
                    )
                else:
                    print(f"pushing source repo to '{code_remote}' ...")
                    proc = gitrun._run(
                        ["git", "-C", str(source), "push", code_remote],
                        env={k: v for k, v in gitrun._CALLER_ENVIRONMENT.items() if k not in gitrun._REPO_ENV_VARS},
                        text=True,
                        encoding="utf-8",
                        errors="surrogateescape",
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                    )
                    sys.stdout.write(proc.stdout)
                    if proc.returncode != 0:
                        # The backup goes on: it is what holds the commits this push could not
                        # send (a colleague pushed first; no upstream; a detached HEAD).
                        print(f"Warning: pushing the source repo to '{code_remote}' failed "
                              f"(rc={proc.returncode}); the snapshot is taken all the same\n",
                              file=sys.stderr, flush=True)
                        late_failure = True

            # Decide the base *after* consulting the remote, so a second machine
            # appends to the shared chain rather than building an unrelated one.
            joining = False
            if remote:
                remote_tip = branches.fetch_remote_tip(git_dir, source, remote, branch)
                if remote_tip is None and remote_ops.recorded_pushed_tip(git_dir, source, branch, remote):
                    print(f"Warning: this vault pushed branch '{branch}' to this remote before and the remote no longer has it (deleted there?); this run creates it again",
                          file=sys.stderr, flush=True)
                joining = remote_tip is not None and branches.current_tip(git_dir, source, branch) is None
                base = branches.reconcile_with_remote(
                    git_dir,
                    source,
                    branch,
                    remote_tip,
                    move=not args.dry_run,
                )
            else:
                base = branches.current_tip(git_dir, source, branch)

            if payload_default and base:
                adopted = payload_cli.adopt_remote_rule(
                    git_dir, source, base, remote, exclude,
                    payload_min=payload_min, payload_rule=payload_rule,
                    payload_ratio=payload_ratio, payload_candidates=payload_candidates,
                    ratio_remembered=payload_cli.vault_remembers_ratio(vault),
                    ratio_typed=args.payload_auto_ratio is not None,
                    size_typed=size_typed,
                    payload_min_size=args.payload_min_size,
                )
                if adopted is not None:
                    (payload_min, payload_candidates, payload_rule, payload_ratio,
                     args.payload_min_size, args.payload_auto_ratio, payload_default) = adopted
                    payload_skip = frozenset(payload_candidates)

            # A dry run stops one step before the branch move, so it does not
            # need the commit either -- and building one would need an
            # identity the preview has deliberately not written (the dry run
            # writes nothing).  CI runners have
            # no global identity, which is why passing locally did not mean
            # passing there.  write-tree alone answers every question a
            # preview prints (file count, size, diffstat, secrets, gitlinks).
            manifest, payload_todo = payload_cli.run_payload_step(
                git_dir, source, base, remote, payload_min, payload_candidates,
                dry_run=args.dry_run, rule=payload_rule,
                ratio=payload_ratio,
                ratio_remembered=payload_cli.vault_remembers_ratio(vault),
                ratio_typed=args.payload_auto_ratio is not None,
                rehash=bool(args.payload_rehash or args.rehash), from_default=payload_default,
                skip_changing=args.payload_skip_changing,
            )
            embedded_report: list[tuple[str, int]] = []
            tree, commit, excluded = stage.build_snapshot(
                git_dir, source, base, exclude, message,
                make_commit=not args.dry_run,
                skip_paths=payload_skip or None, manifest=manifest,
                is_large=payload_upload.large_by_rule(source, payload_min, payload_rule == "auto", payload_ratio) if payload_min else None,
                embedded_report=embedded_report,
                staging_bytes=staging_expect, skip_changing=args.payload_skip_changing,
                record_mtimes=mtimes.resolve_record_mtimes(
                    args, vault, remote=remote, no_push=args.no_push,
                    parent_has_record=mtimes.parent_has_mtimes(git_dir, source, base),
                ),
            )
            stage.warn_unmatched(getattr(args, "typed_excludes", []))
            count, size = stage.describe_tree(git_dir, source, tree)
            print(f"source : {source}")
            print(f"vault  : {vault}")
            print(f"branch : {branch}")
            print(f"files  : {count} ({remote_ops.human_bytes(size)})")
            runreport.RUN_FACTS.update(
                source=str(source), vault=str(vault), branch=branch, files=count, bytes=size,
                dry_run=bool(args.dry_run), base=base, remote=remote,
                payload_objects_to_upload=payload_todo[0] if manifest is not None else 0,
            )
            print(f"base   : {base[:12] if base else '(first snapshot)'}")
            if joining and base and remote:
                branches.warn_if_foreign_chain(git_dir, source, base, tree, remote, branch)
            if manifest is not None:
                print(payload_cli.payload_summary(
                    manifest, payload_todo, args.dry_run,
                    remote=remote, from_default=payload_default,
                ))
            if excluded:
                print(stage.excluded_summary(excluded, exclude))
                if note := embedded.deeper_exclude_note(excluded, exclude):
                    print(note)

            stage.suggest_excludes(git_dir, source, excluded, remember=not getattr(args, "dry_run", False))

            if embedded_report:
                folders = embedded.not_repositories(source, embedded_report)
                if folders:
                    sys.stderr.write("Warning: " + ", ".join(f"{path}/.git".lstrip("/") for path, _count in folders[:5]) + (" and more" if len(folders) > 5 else "")
                                     + " is named .git and is no repository, and git never stores anything under a name like that: it, and what is in it, is NOT in the snapshot. "
                                     "Rename it, or keep those files elsewhere.\n")
                    sys.stderr.flush()
                shown = [item for item in embedded_report if item not in folders]
                if shown:
                    print(embedded.embedded_note(shown))

            outside = prewrite.links_leaving_the_source(git_dir, source)
            if outside:
                print(f"\nNote: {len(outside)} link(s) point at a file or folder outside the source. The link is "
                      "stored, what it points at is NOT:\n  " + "\n  ".join(outside[:10])
                      + (f"\n  ... and {len(outside) - 10} more" if len(outside) > 10 else "")
                      + "\nSnapshot what they point at on its own, or move it inside the source.", flush=True)

            gitlinks = stage.find_gitlinks(git_dir, source, tree)
            if gitlinks:
                print(
                    "\nWarning: these paths are embedded git repositories.  Only "
                    "their commit id is\nrecorded, NOT their contents, so a "
                    "restore will produce a broken directory:"
                )
                for path in gitlinks:
                    print(f"  {path}")
                print(
                    "  Back them up separately, or make them submodules with a "
                    "remote that survives."
                )

            secrets = stage.find_secrets(
                stage.index_paths(git_dir, source)
                + [item["path"] for item in (manifest or {}).get("files", [])]
            )
            if args.refuse_secrets:
                first_run.refuse_secrets(secrets)
            first_run.warn_about_secrets(git_dir, source, secrets, remember=not args.dry_run, local=args.no_push)

            # A real run's ``None`` commit *is* the "tree unchanged" signal:
            # build_snapshot returns one when there is nothing new to record.  A
            # dry run never makes a commit, so there ``None`` says nothing and
            # the tree is compared with the base's instead -- otherwise a first
            # snapshot of 8 GiB was reported as "no changes since the last
            # snapshot".
            if args.dry_run:
                if base:
                    base_tree = gitrun.git(
                        git_dir, source, ["rev-parse", base + "^{tree}"], cwd=source
                    ).stdout.strip()
                    changed = tree != base_tree
                else:
                    changed = True
            else:
                changed = commit is not None
            if base and changed and not os.listdir(source):          # a drive or share that is not connected leaves its empty folder; the run goes on: it may be meant, and the earlier snapshots stay
                print(f"Warning: {source} is empty, so this snapshot records every file as deleted. If a drive or a share belongs there, connect it and run this again; "
                      "the earlier snapshots still hold the files", file=sys.stderr, flush=True)
            if not changed:
                print("no changes since the last snapshot")
            elif base:
                stat = remote_ops.diff_stat(git_dir, source, base, tree)
                if stat:
                    print(stat)

            if args.dry_run:
                if not changed:
                    print("\ndry run -- nothing to commit, nothing pushed")
                elif commit is None:
                    print(
                        "\ndry run -- branch not moved, nothing pushed "
                        "(a real run would record this tree)"
                    )
                else:
                    print(
                        f"\ndry run -- branch not moved, nothing pushed "
                        f"(would be {commit[:12]})"
                    )
                return 0

            if commit is None:
                print("\nnothing to commit; branch left where it is")
            else:
                branches.set_branch(git_dir, source, branch, commit, base)
                runreport.RUN_FACTS["commit"] = commit
                print(f"\nmoved refs/heads/{branch} -> {commit[:12]}")

            if not remote and not args.no_push:
                print(run_settings.no_remote_warning(source), file=sys.stderr, flush=True)
            elif not remote:
                # ``--no-push`` is what kept this snapshot local, whatever remote the vault
                # remembers (review 134c8af, fable-G4.1).
                print("--no-push: snapshot kept locally")
            elif commit is None and base == remote_tip:
                if not args.dry_run:
                    remote_ops.require_whole(remote)
                print("the remote already has this snapshot; nothing to push")
                payload_upload.list_repaired_copies(strict=True)
                payload_upload.end_of_push(address)
                if base and not args.dry_run:
                    remote_ops.remember_pushed_tip(git_dir, source, branch, base, remote or "")
            else:
                profile.auto_incremental_repack(git_dir, source)
                # `commit or base`: when the tree is unchanged but this machine
                # holds snapshots the remote has never seen (taken offline),
                # there is no *new* commit to send -- the existing branch is the
                # thing to push, and `base` is where it points.
                pushed = payload_upload.verify_payload_before_push(
                    git_dir, source, remote, remote_tip, commit or base or "",
                    manifest,
                )
                try:
                    remote_ops.push_snapshot(
                        git_dir,
                        source,
                        remote,
                        branch,
                        commit or base or "",
                        tree,
                        base,
                        message,
                    )
                finally:
                    payload_upload.end_of_push(address)
                runreport.RUN_FACTS["pushed"] = True
                if manifest is not None or pushed:
                    try:
                        payload_upload.verify_payload_after_push(
                            source, remote, manifest, pushed,
                        )
                    except common.SnapshotError as exc:
                        # The push has landed; this check looks *behind* it, so
                        # failing the run here used to skip the remember block
                        # below -- the vault then forgot its payload setting
                        # and the next bare run was refused by R10's guard for
                        # a decision this run had already made.  The snapshot
                        # is on the server either way: say it as a warning,
                        # remember everything, and still exit non-zero.
                        # A blank line ends the warning for the ``--json`` reader: the note
                        # below was read as the rest of it.
                        print(f"Warning: {with_url(str(exc), address)}\n", file=sys.stderr, flush=True)
                        payload_cli.END_OF_RUN_NOTES.append(
                            "the snapshot was pushed, but a payload object it names could not "
                            "be re-verified afterwards; run payload verify and take a new "
                            "snapshot if it names a missing object"
                        )
                        late_failure = True

        if remote and not args.no_push and not remote_ops.push_kept_branches(git_dir, source, remote, branch):
            late_failure = True

        # Remember only a run that got all the way through, so the first
        # successful run leaves the next one with nothing to type -- and a typo'd
        # --remote that failed to push does not become the vault's remote for
        # every scheduled run after it.  A preview never gets here.
        # A local-only run (--no-push) changes no remembered setting: --no-payload there
        # used to write 0, and the next scheduled push staged the large files into git.
        # All of them: a --no-push --exclude narrowed the next scheduled run (glm-5.3 G1.1).
        frozen = args.dry_run or args.no_push
        if not args.dry_run:          # changes no setting a later run acts on, so a --no-push run writes it too
            stage.note_unmatched(vault, getattr(args, "typed_excludes", []))
        payload_cli.remember_payload_value(vault, args.payload_min_size, dry_run=frozen)
        payload_cli.remember_payload_ratio(vault, args.payload_auto_ratio, dry_run=frozen)
        placement.remember_tuning(vault, payload_tuning, dry_run=frozen)
        mtimes.remember_record_mtimes(vault, args, dry_run=frozen)
        if not args.no_push:
            run_settings.remember_settings(
                vault,
                source,
                remote=remote,
                code_remote=code_remote,
                exclude=exclude,
                branch=branch,
                vault_config=vault_config,
                derived=getattr(args, "derived_excludes", None),
                default_excludes=bool(getattr(args, "default_excludes_on", False)),
                exclude_anchor=bool(getattr(args, "exclude_anchor_on", False)),
            )
        elif not args.dry_run:
            run_settings.remember_source_only(vault, source, vault_config)
        # Last, after everything the run must keep: the report is optional, and
        # an interrupt during it must not lose the settings this run earned.
        if manifest is not None and remote and not args.dry_run:
            payload_cli.maybe_report_payload_gc(git_dir, vault, remote)
        for note in payload_cli.END_OF_RUN_NOTES:
            if not args.json:           # under --json stdout is already the error stream
                print(note, flush=True)
            print(note, file=sys.stderr, flush=True)
        if remote and not args.dry_run and not args.no_push:
            profile.tidy(git_dir, source)
        if late_failure:
            # The document's ``error`` was null on a run that exited 1 (gemini-4-hydrogen-E5).
            print("Error: the snapshot was taken, but something else in this run failed (see the warnings above)", file=sys.stderr, flush=True)
        return 1 if late_failure else 0

    except common.package_errors() as exc:          # from a call nobody turned into a SnapshotError: what the server or the log refused is said, and never a traceback (W552)
        return _failed(exc, address)


def _failed(exc: Exception, address: str) -> int:
    """Say *exc* as the end of the run, and what holds all the same: a snapshot that was pushed before it must not look like one that failed."""
    stored = " (The snapshot itself was pushed before this; the settings of this run may not have been remembered.)" if runreport.RUN_FACTS.get("pushed") else ""
    print(f"Error: {with_url(str(exc) or type(exc).__name__, address)}{stored}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
