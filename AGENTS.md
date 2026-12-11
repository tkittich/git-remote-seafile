# AGENTS.md

Guidance for coding agents (and a short orientation for people) working in this
repository. [CONTRIBUTING.md](CONTRIBUTING.md) is the authoritative developer guide;
this file is the part that is easy to get wrong.

## The short list (read this first, the rest is reference)

1. **Where you are.** Read `PLAN.md` in the specs tree (the one current plan) before anything else, and say which worktree and branch you are in.
   Work in small slices: one thing built, tested, committed, then the next.
2. **Never** push, tag or release unless asked; never run anything that deletes or rewrites data against a library with real data; never put a
   server address, account or token in the repository or a commit message.
3. **A delete, rename or overwrite on the server** is a row of `tests/test_delete_inventory.py` and has a reviewed design first. Prove it, or do not do it.
4. **A design** is walked through every root class of `ROOT_CLASSES.md` before a reviewer sees it (`DESIGN_REVIEW_PROMPT.md` in the specs tree is the
   prompt); `python tools/check_specs.py` in the specs tree checks what was forgotten before.
5. **A fix** names its cause and its siblings, and its guard test is seen to fail without the fix (`tools/mutate_check.py`, or by hand).
6. **Before a commit:** `python tools/gates.py --changed`. A run over ten minutes goes in the background (`run_in_background`), never under a
   command time limit. Commit with the co-author trailer.
7. **Every find** (a bug, a race, a limit, a reviewer's finding, a surprise) goes into `EDGE_CASES.md` and `ROOT_CLASSES.md` the same day, unasked.
8. **Say what is not verified.** A message to the maintainer is short, plain, and names what was not run.

## What this is

`git-remote-seafile` is a Git remote helper that stores a repository in a Seafile
library (`seafile://<library>/<path>`), plus a **whole-tree snapshot tool**
(`git seafile-snapshot`) that is shipped in the same wheel and version. Python 3.10+,
no runtime dependency except `requests`, no dev dependencies.

| Where | What |
| :--- | :--- |
| `git_remote_seafile/` | the package: helper, client, packs, gc, lock, LFS, safety guards |
| `git_remote_seafile/snapshot_tool.py` | **generated** — never edit it |
| `tools/_snapshot/NN_*.py` | the sources of the snapshot tool (one flat module, concatenated in name order) |
| `tools/seafile_snapshot.py` | hand-written wrapper that runs the generated module from a checkout |
| `tests/` | `unittest` suite; `e2e_harness.py` is an in-process Seafile stub |
| `PAYLOAD.md`, `SNAPSHOT.md`, `DESIGN.md` | specifications; the code is held to them |
| `USER_GUIDE.md`, `SNAPSHOT_GUIDE.md`, `UPGRADING.md` | the user-facing guides; `SNAPSHOT_GUIDE.md` is the old User Guide section 15 (a stub with a map stays there), `UPGRADING.md` holds the per-release "what may change" notes |
| `CHANGELOG.md`, `.github/release-notes/` | per-release notes (checked by tests) |
| `EDGE_CASES.md` | the catalogue of odd, rare and racy cases (server behaviour, refs, the lock, packs, LFS, the payload, commands, the machine) with the test that pins each; read the rows of your area before changing it, and add a row for every new case. `tests/test_edge_cases.py` checks that every test it names exists |
| `RUNBOOK.md` | the operations runbook: §0 is three diagnostics, then a recipe per failure mode |
| `ROADMAP.md` | §1 is the live backlog — review findings become its rows; §2 records what shipped, by release |
| `review-prompt.md`, `REVIEW.*.md`, `archive/` | the prompt every review round is run from; reports land in root as `REVIEW.<commit>.<model>.md` (the commit is the reviewed checkout's short hash), are triaged into ROADMAP §1, then move to `archive/` |

## Gates (the full suite green before a push; the targeted one before a commit)

```bash
python tools/gates.py    # build, ruff, mypy ×2, docs guards, suite — in order
```

That is the whole sequence: `tools/gates.py` runs the seven gates, echoes each
command, and stops at the first failure; `--list` prints the commands it runs,
and `-k <substring>` reaches the suite step only. Run it bare — through a pipe
(`| tail`) the exit status is the pipe's, and a red suite scrolled off the top
reads as green.

**Commit when `python tools/gates.py --changed` is green**: every step, with the
suite narrowed to the test modules the changed files reach (it says which; shared
code and unmapped files run everything, documents alone run no suite). Commits stay
local until the full suite has passed on them; a failure there gets a fix-up commit,
not a rewrite of history that is already somebody's review copy.

**The full suite runs before a push, not before each commit**, and from a worktree of
the commit, so work goes on in the checkout while it runs and no file changes under
it:

```bash
git worktree add --detach ../seafile-gates HEAD   # a copy of what is committed
python ../seafile-gates/tools/gates.py              # from there; remove it after
```

One full run covers every commit since the last push; it is not repeated "to be sure".
It takes about 13 minutes on the maintainer's machine. Ask the maintainer before any
full or repeated run: other sessions may be testing on the same machine, and the
worker count is `-j 0` (one per CPU, the default), 12 or 24, nothing else. A new
package module goes into `suite_for_changes`' map
(`test_every_package_module_is_mapped_or_shared` holds that).

**The other platforms are CI's.** Push the commits to a `ci/<topic>` branch first:
`ci.yml` runs the whole matrix (Ubuntu, Windows, macOS, every Python, min-deps,
coverage) on it, and `main` moves only to a commit that branch showed green, so a red
run never lands on `main`. That replaces the local Debian run before a push; keep that
for a change to environment handling (git config, locale, paths), where a local answer
is faster than a CI round trip.

Also worth one run per release: the suite with an empty git config
(`GIT_CONFIG_GLOBAL=<empty file> GIT_CONFIG_NOSYSTEM=1`), because CI runners have no
identity and the first CI failures of a release have always been environmental.

## Rules that are enforced by tests (so you will hit them)

- A snapshot-tool part may not exceed **700 lines** — the largest parts sit
  close to that limit, so move code out before adding to one. `python
  tools/build_snapshot.py --check` prints the live sizes against the limit
  (never write them here; they age). The argument checks live in
  `96_cli_checks.py`, embedded repositories in `71_embedded.py`, the first-run
  exclude prompt in `94_first_run.py`, modification times in `73_mtimes.py`,
  the placement report and the machine/link measurement in `81_placement.py`.
  A name used as a *default argument* is evaluated at import, so it must come
  from an earlier part (use `None` and resolve it inside the function). All
  imports live in `10_setup.py`; a top-level
  name is defined in exactly one part; nothing evaluated at import time may come
  from a later part.
- A test class that defines `test_*` methods must not be subclassed.
- Notifications are `Warning:`/`Note:`/`Notice:`/`Hint:`/`Error:` in title case, byte
  counts are binary (`KiB`, not `KB`), and every new message is mentioned by a test
  (`tests/test_message_style.py`; see Conventions below).
- The version is declared once; docs, release notes and CHANGELOG must agree with
  it (`tests/test_version_consistency.py`, `tests/test_docs_consistency.py`).
- Docs make claims that guards check: a spec table row that names a test must name
  one that exists. Run `tools/verify_docs_guards.py` after editing `PAYLOAD.md`,
  `USER_GUIDE.md` or `ROADMAP.md`.

## Things that have bitten before

- **POSIX vs Windows.** CI is ubuntu/windows/macos × Python 3.10–3.14. Windows-only
  assumptions fail on the others: file names over 255 bytes cannot exist on POSIX,
  a local path such as `/tmp/x.git` parses leniently as a `seafile://` library, and
  background `git gc --auto` can race with temp-directory removal. A Debian WSL
  distribution is the quickest way to reproduce (copy the tree there; run with a
  `.git` present, or `tests.test_git_util` errors for the wrong reason).
  Test assertions on file metadata (mtime, size, inode) are part of this: gate
  them on the platform or round them, never assert one platform's exact values.
- **A default is not a request.** Anything that comes from a default or from a
  remembered setting (payload mode, remote, excludes) must never turn a run that
  worked into an error; only flags typed on the command line are validated
  strictly.
- **The stub is more lenient than the server** (for example, a copy into a missing
  directory). Anything touching server semantics deserves a run against a real
  server; see below.
- **"404 means not there" is a CE fact, not a Seafile one.** Professional answers a
  file read or delete under a missing folder with 403 or a 500 page (issue 6). Any new
  "absent" decision runs against both: `GRS_STUB_PRO=1` makes the whole stub suite
  answer the Pro way, and the container workflow runs CE and Pro.
- **FAT and exFAT are not what NTFS or ext4 teach.** Measured, not assumed (SNAPSHOT.md section 5): Windows' drivers round an mtime up to an even second and report no change time; Linux renumbers inodes on a remount or a cache trim; links, colons, trailing dots and (on a default Debian mount) non-ASCII names are refused; a case-only rename is accepted and changes nothing. A restore destination is probed, not assumed (`destination_name_problem`). CONTRIBUTING.md ("Testing on FAT and exFAT") has the loop-device recipe.
- **Line endings are LF** (`.gitattributes`). Edit with tools that preserve them.
- **Shell quoting.** On Windows, heredocs through the Bash tool collapse
  backslashes (a `\n` in a script's string literal becomes a real newline, a
  `\\0` becomes NUL) and an apostrophe can end the heredoc early. Write edit
  scripts with the Write tool, to the Windows temp directory (Python's `/tmp`
  is not Git Bash's), and use the Edit tool for any string containing `\n`.
  `ruff` finds the damage; a NUL byte in a test file is a SyntaxError.
- **Check `git status` before `git add -A`.** A scratch file in the root
  (`empty`, `REVIEW.*.tmp`) is easy to commit.
- **A patch undone anywhere but on the patcher stays live.** A `patch(...)`
  whose `stop()` was skipped — or spent on the mock it returned — leaks into
  every later test and fails somewhere unrelated. Use `with patch(...)` or
  `addCleanup(patcher.stop)` so every exit path undoes it.
- **Two routes that agree can both be wrong.** The route-comparison classes compare
  `add` with `update-index`; a directory renamed by case, with a new file in it, was lost
  by both and passed. Also compare an incremental history with a fresh run on the final
  tree, and the tree with what is on disk.
- **`git add -A` does not take what you did not name.** Adding `tools tests` leaves the
  regenerated `git_remote_seafile/snapshot_tool.py` behind (a release check caught it);
  `python tools/build_snapshot.py --check` and `git status` before the commit.
- **Heredocs through the Bash tool eat backslashes and apostrophes** (see the trap
  above): write an edit script with the Write tool and run it, and read back any line that
  holds a backslash escape (`\n`).
- **A guard test must go red when its guard is deleted.** More than one test
  named after a guard kept passing after the guard was removed: it asserted
  the guard was *called*, not that the run was *refused*. Assert on the
  observable refusal (the message, the exit code, the file that must not
  exist), and once per guard, delete the guard and watch the test fail.
- **A test runs in whatever class receives it.** A method pasted into the
  wrong class runs under the wrong fixtures, or — pasted into a class that is
  then subclassed — twice. Put a new test in the class whose `setUp` it needs
  (the no-subclass rule above exists because `unittest` inherits tests).
- **`Path.write_text` translates newlines on Windows.** The platform default
  writes `\r\n` for `\n`, which corrupts any fixture the code hashes or
  byte-compares. Pass `newline="\n"` (or use `write_bytes`); this is the
  test-side face of the LF rule above.

## Real-server tests (opt-in)

`SEAFILE_TEST_LIBRARY=<scratch library> python -m unittest tests.test_realserver`
works under one unique `grs-*` top-level folder and deletes it. Do the same for any
ad-hoc smoke test: scratch work goes only in a scratch library, under a unique
`grs-*` folder, removed afterwards. Never print tokens.

Pass `SEAFILE_SERVER`/`SEAFILE_TOKEN` on the command that needs them, and never an
empty `SEAFILE_TOKEN`: it is ignored and the helper falls back to the desktop client's
account, which may be a real server. The suite passes both on to the helper processes it
starts and refuses to run unless they log in to the same server as the test itself. A
second account (`SEAFILE_TEST_SECOND_TOKEN`, `SEAFILE_TEST_SECOND_EMAIL`) enables the
folder-permission, group and race tests; the container workflow
(`.github/workflows/realserver.yml`, CE and Pro) creates one. Server addresses, accounts
and tokens never go into the repository or a commit message.

The deployment differs from the stub in ways that were measured, not assumed —
nginx answers 502 to a burst of concurrent writes, an upload onto a taken name
is renamed rather than refused, the listing endpoint ignores paging
parameters. CONTRIBUTING.md ("Testing against a real Seafile server") carries
the list; read it before trusting a stub-green change to server semantics.

**Never run anything that deletes or rewrites data (`--payload-gc --payload-delete`,
`--payload-keep`, `--reset-to-remote`, library deletes) against a library that holds
real data**, even to test. Read-only commands (`--payload-verify`, report-only
`--payload-gc`, `--restore` into a new directory) are fine.

## Edge cases, root classes and designs

- **Every find is written down the same day, unasked.** A bug, race, limitation, review finding or surprise from a test or a real run
  gets a row in `EDGE_CASES.md` (with the test that pins it, or "none" and why; a LIMIT row too) and a place in its class in
  `ROOT_CLASSES.md` in the specs tree, adding a class when none fits. A reviewer's finding counts; so does a design finding. Do not wait
  to be asked: this was missed during the format 2 design reviews (2026-12-11) and the maintainer had to ask.
- **Every design is checked against `ROOT_CLASSES.md` before a reviewer sees it.** Walk each class A to the last and write, in the
  design, how it answers that class and what it leaves (the table in `DESIGN_0.12_REDESIGN.md` section 3.10 is the model). A new section
  or a change to a reviewed section gets the walk again. Most of the findings of the first reviews of format 2 were repeats of a class
  already on that page.

## Review rounds

- **A triage that accepts a finding gives it a ROADMAP §1 row the same day**, or writes
  down why it will not be done. The v0.9.12 round accepted "an LFS upload is never read
  back"; it had no row, and it was found again five rounds later (ROADMAP Y3, Y21).
- **A fix names its siblings.** Before committing a fix, list the other paths of the same
  shape (the other `remember_*` calls, the other reads that answer "absent", the other
  places that fold names) and say in the commit message which were checked. The 0.9.22
  `--no-push` fix covered two of six settings, and the four it missed were the next
  round's finding (Y2).
- **A ROADMAP row for a fix names its sibling search before the row is closed.** Z39 moved the
  restore probe to bytes and left the listing beside it in `str` (found a round later, AA2), and Z45
  fixed the twin warning for one spelling of the pair. Write the `git grep` (or the test) that finds
  the other sites in the row itself.
- **Delete a guard, watch its test with `python tools/mutate_check.py <file> --old ... --new ...
  <tests>`**: it rebuilds the snapshot tool for a part, restores the file byte for byte, and says
  KILLED or SURVIVED. A survivor is reported, never hidden. `tools/mutate_sweep.py <part> --tests ...`
  generates the mutations of a whole part in isolated copies, in parallel, and lists the survivors
  (many are equivalent: read each). `--select` (needs `coverage`) runs a mutation only against the test
  classes that reach its line, but it was not faster when measured (67_hashing: 40 min of measuring, one
  slow class); `--jobs 24` helps on a big machine, and `.github/workflows/mutate.yml` runs a sweep on
  Linux. `.github/workflows/fuzz.yml` runs the differential properties
  (`tests/test_*_property.py`) with many seeds on macOS, Windows and Linux, by hand.
- **A fix that closes a shape gets a guard that does not need to know the sites.** Naming
  siblings by hand missed some three rounds running (X10 → Y2 → Z8; Y4 → Z2, Z3). Prefer a
  test that fails for the *next* site too: the vault config compared byte for byte after
  `--no-push`, every raw `get_file_text` read listed with its reason
  (`TestAStateFileTheFolderListsIsNeverAbsent`), the `--changed` map derived from the
  imports. The commit message names the search it ran for siblings (the `git grep`, or the
  test), so a reviewer can run it again.
- **A triage's feedback on the review prompt is a checklist, applied in the same session.**
  The triage (`REVIEW.TRIAGE-<commit>.md`, git-ignored, in the root until the tag) lists
  each prompt change as `- [ ]`, and the session that folds the fixes edits
  `review-prompt.md` and ticks them. `tools/release_check.py` warns while any triage in
  the root still has an open box; after the tag the triage moves to `archive/`.
- **A round starts on a commit, not on a green run.** Reviewers read the commit; the
  prompt names the CI run for it (`ci.yml` and `realserver.yml` at that commit) as the
  suite they need not repeat. Start the round as soon as the commit exists; a fix the
  full run then needs is a later commit, which the triage reads alongside the reports.
- **Compare against git and the disk, not only between the tool's own routes.** Both
  staging routes shared the respelling that dropped a sharp-s file (Y1), so the route
  comparison could not see it.

- **Stop rule.** A round is run per release, with the snapshot tool's parts split between reviewers
  (review-prompt.md, Part E, "Slices"). Stop commissioning rounds when two consecutive rounds find no
  LOSS and no CORRUPT; keep running the stub-level fault and round-trip tests instead
  (`tests/test_fault_injection.py`, `tests/test_roundtrip_property.py`).

## Git and releases

- The maintainer pushes and tags. Do not `git push`, tag, or create a release unless
  asked. Commit messages end with the co-author trailer your harness specifies.
- Make several small commits rather than one large one; each passes `gates.py --changed`,
  and the full suite passes on the last of them before the push.
- Release recipe is in CONTRIBUTING.md ("Tagging"): CHANGELOG `[x.y.z]`, release
  notes `.github/release-notes/vX.Y.Z.md`, version bump, gates, push, **wait for CI
  green on the pushed commit** (and both legs of `realserver.yml`),
  `python tools/release_check.py` (it asks GitHub for both), then tag and push the tag.
- Never edit a published tag's notes to hide a change; add a new release.

## Conventions

- **Keep `EDGE_CASES.md` current without being asked** (the maintainer's standing rule).
  A new bug, race or limitation, fixed or not, gets its row in the same session it is
  found, with the test that pins it (or `none` and why), including what a review finds.
  Its root class goes in `ROOT_CLASSES.md` where the specs are kept.
- **Failures are never silent** (the maintainer's permanent rule). Whatever goes wrong,
  or is asked for and not done, is said to the person: an error, or a `Warning:`/`Note:`
  when the run goes on. That includes a request the helper ignores (git ignores an
  `unsupported` reply to most options, so say so on stderr), a cleanup that failed and
  will block someone else, a check that could not be made, and every non-zero exit.
  A broad `except` that says nothing needs a reason why nobody needs to know, listed in
  `tests/test_quiet_failures.py`.
- Comments explain *why* (a measurement, an incident, a rejected alternative), not
  what. Match the surrounding density.
- User-visible text is part of the contract: messages name the flag that fixes the
  problem, and an error that cannot be acted on is a bug.
- **Message style** (enforced by `tests/test_message_style.py`): a notification opens
  with `Warning:` (needs attention), `Note:` (FYI), `Notice:` (a default changed what
  this run does) or `Hint:` (advice that changes nothing); a fatal error is `Error:`.
  Title case, never `WARNING:`/`tip:`/`error:`. Status lines (`placement:`, `progress:`,
  `tuned:`) are labels, not levels. Byte counts use `human_bytes` in the snapshot
  tool and `git_remote_seafile.units.format_bytes` in the package -- one function, two
  copies kept equal by a test -- and print KiB/MiB/GiB, never KB/MB/GB.
- **Adapt, do not tune** (DESIGN.md §3.5). A new worker count, batch size, timeout or
  threshold that depends on the disk, the link or the server is measured during the run,
  with the constant as a ceiling; a typed flag or environment variable wins over the
  measurement; the run says what it chose; and the controller is tested with made-up
  machines (fast, saturating, slow) and goes red when its rule is deleted. Nothing so far
  has been measured on a spinning disk or a slow link -- the development machine is NVMe --
  so a speed-up that is only proven here must be able to back out.
- **A long path list given to git is quadratic.** `git add --pathspec-from-file` matches
  every listed path against every index entry: 80,000 listed paths on an unchanged tree
  took 76 s, `git add .` 0.1 s. Hand git the paths that *changed* (`paths_to_stage`), never
  the whole tree, and measure an incremental run on a warm index -- the fresh-tree
  measurements that justified the parallel pre-write said nothing about it.
  `update-index` is the way round it for a long list, but it is not `add`: it refuses a
  directory, stops on a path that has gone, and cannot tell a nested repository from a
  file. SNAPSHOT.md section 5 ("Git's own costs") has the table; the routes are compared
  by `ExoticReplacementTests` and `SpecialFileAndNameTests`, and a change to either
  command's arguments must keep both green. `tools/measure_pathspec_cost.py` repeats the
  measurement.
- **A new message needs a test** that triggers it and quotes three words in a row of
  its text. `tests/untested_messages.txt` lists the older messages that have none; it
  may only shrink, and a new message is not added to it to get past the check.
- Before a release, run a real snapshot against a scratch tree and *read the whole
  output*. Reading one real run found the missing progress line, the `GB`/`GiB` mix
  and a credentials warning on a CA bundle; none of it showed in a green test run.
- A feature that can lose data needs a guard before it, a test that fails without
  the guard, and a line in the spec's failure model (PAYLOAD.md section 6).
