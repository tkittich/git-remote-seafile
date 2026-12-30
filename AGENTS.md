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
4. **Write the failure cases before the code**, for anything new that writes, moves or deletes, with or without a design page (a small addition the maintainer just said
   "yes" to counts). Walk every root class of `ROOT_CLASSES.md`, at least asking: **what else has this shape** (and is not ours)? **what changes between looking and
   acting** (a second machine, a late write)? **does every option reach the new path**? **how big can the input get** (names, refs, bytes, quota)? Each answer becomes a
   test written before the code it tests. A design page goes to its reviewer with that walk (`DESIGN_REVIEW_PROMPT.md` in the specs tree is the prompt);
   `python tools/check_specs.py` in the specs tree checks what was forgotten before.
5. **A fix is not "built"** until all four are true: it names its cause and its siblings; a test **fails without it** and the fix has a row in
   `tools/guard_mutations.py` (remove the guard, the test goes red); the reviewer's repro, if there was one, was run on the tip; the full run passed.
   **Review the fix as new code.** `python tools/contract_diff.py` prints who takes each new error or `None`: read every handler it marks as broader, and test the *command* above it, not only the
   function you changed (a test of the function alone locked in W471's half fix). Then sweep the commands it reaches: `python tests/failure_sweep.py -j 12 [--modes gone,lie] <scenario ...>`
   (after a change to files on the person's own disk: `--modes held,full`, and `held` on Windows too) and
   `python tests/two_writer_sweep.py -j 12 <part of a pair>`, on a clone of the tree, before the commit. After a change to what is stored, to a message about damage or to a folder that is
   made: `python tests/damage_sweep.py -j 12 [kind/command ...]` (every stored file and folder deleted or damaged, then every command; about 15 minutes in full).
   After a change to a message, a check at the start or what a stopped command leaves: `--modes killed,unsent,unheard` of the failure sweep (Linux) and `python tests/state_sweep.py -j 12 [kind/command ...]`.
   Every kind of search, which cause each one finds best, and what nobody has looked at yet is in `SEARCHES.md` of the specs: read it before a hunt, and bring it up to date the same day, as `ROOT_CLASSES.md`.
   **Before you write** a fix, list every caller of what you change and answer five questions, in the commit message or the find's row:
   **What worked before and can now stop or refuse** (a new error, a check now asked of a repository that never met it; run one such old repository: W517's first fix would have
   refused every upgrade with one unreadable file in an old commit)? **What else writes or deletes this** (every writer takes the rule, class S)?
   **What if it stops half way, or after the lock** (class X, N)? **What if the answer is "don't know"** (class D)? **Is this one writer of a kind, with siblings** (class O: fix the shared writer)?
6. **Before a commit:** `python tools/gates.py --changed`. A run over ten minutes goes in the background (`run_in_background`), never under a
   command time limit. Commit with the co-author trailer.
7. **Every find** (a bug, a race, a limit, a reviewer's finding, a surprise) goes into `EDGE_CASES.md` and `ROOT_CLASSES.md` the same day, unasked.
8. **Say what is not verified.** A message to the maintainer is short, plain, and names what was not run. Never report a thing as removed, built or fixed before the
   run that would show otherwise has finished.
9. **An error message that advises a command** has a test that is in that state and runs that command (an advice nobody ran sent people into a dead end, round 4 F6).
10. **A patch script that rewrites a file** opens it for writing only after it has read it, and the diff is looked at before the commit (a script once emptied a file).
11. **New upgrade or delete code is not done until someone else has tried to break it**: a fresh-eyes bug hunt (a subagent, or a reviewer) told to find what goes wrong,
    before the work is reported as finished, not at the release. For other code, after every ten or so fixes. The author's tests share the author's blind spots
    (the 2026-12-14 hunt found eight bugs in code whose tests were green); rounds 3 and 4 each found bugs in the fixes of the round before.

## What this is

`git-remote-seafile` is a Git remote helper that stores a repository in a Seafile
library (`seafile://<library>/<path>`), plus a **whole-tree snapshot tool**
(`git seafile-snapshot`) that is shipped in the same wheel and version. Python 3.10+,
no runtime dependency except `requests`, no dev dependencies.

**[ARCHITECTURE.md](ARCHITECTURE.md) is the map:** the parts, one line for every module, which function to use for a common job, and the rules several modules rely on.
Read its section 2 before you write a helper, and its section 3 before you change a function named there. After a change of modules or imports run `python tools/module_map.py --write`.

| Where | What |
| :--- | :--- |
| `git_remote_seafile/` | the package: the helper (`helper`, `push2`, `remote2`), the log (`repolog`, `lists2`), `gc2`, `repair2`, `upgrade2`, `doctor2`, `fence2`, the client (`client*`), LFS, safety guards |
| `git_remote_seafile/snapshot/` | the snapshot tool: a package of modules (`gitrun`, `stage`, `payload_*`, `restore_run`, `cli`, ...); the package namespace re-exports every name, **read-only** |
| `git_remote_seafile/blob/` | `sfblob`, the file store: the object store (`store`, `cache`, `refs`), the layer overlay (`overlay*`, `format_v1`), the commands (`cli_*`), placement of another account's files; spec in the specs tree (`SFBLOB_GUIDE.md` here, `BLOB_*`, `STORE.md` there) |
| `tools/seafile_snapshot.py` | hand-written wrapper that runs the snapshot package from a checkout |
| `tests/` | `unittest` suite; `e2e_harness.py` is an in-process Seafile stub |
| `PAYLOAD.md`, `SNAPSHOT.md`, `DESIGN.md` | specifications; the code is held to them |
| `USER_GUIDE.md`, `SNAPSHOT_GUIDE.md`, `UPGRADING.md` | the user-facing guides; `SNAPSHOT_GUIDE.md` is the old User Guide section 15 (a stub with a map stays there), `UPGRADING.md` holds the per-release "what may change" notes |
| `CHANGELOG.md`, `.github/release-notes/` | per-release notes (checked by tests) |
| `RUNBOOK.md` | the operations runbook: §0 is two diagnostics, then a recipe per failure mode |
| `ROADMAP.md` | §1 is the live backlog — review findings become its rows; §2 records what shipped, by release |
| `review-prompt.md` | the old prompt of the review rounds; the 0.12 rounds' prompts, reports and ledgers are in the specs tree, `reviews/0.12/` |

## How the work is done (moved here from PRINCIPLES.md, 2026-12-13)

- **The maintainer decides; the chief architect (the session) owns the design.** Reviewers (Opus, Gemini, DeepSeek) are consultants: every finding is triaged and verified
  before anything is built, and a reviewer's list is never executed as a to-do list.
- **Design first, then code:** design, class walk, review, model or measurement, then code, then a combined bug review and next-slice design (`DESIGN_REVIEW_PROMPT.md`, specs tree).
- **Walk every design against the root classes** (`ROOT_CLASSES.md`, every class) before review; **every find** goes into `EDGE_CASES.md` and `ROOT_CLASSES.md` **the same day**, unasked.
- **Few commands, few options, a default that is right for nearly everyone** (`PRINCIPLES.md`, goal 3). Before a new option or question, look for a default that makes it needless; where ease and safety conflict, safety wins and the message says what to do.
- **Fix the cause and its whole class**; **prove deletes**, do not only delete less; **measure before explaining**, verify by execution, and say plainly what was not reproduced.
  Say whether a vault is local or on the server.
- **Tests:** targeted tests while working; slow modules through `tools/run_tests_parallel.py -j 12` (12 or 24 workers only) in the gates copy at a committed tip; the full gates
  before a push. Real servers: Docker CE or Pro by default (one at a time); the real server only for speed, latency and big stores.
- **Git:** commit finished work; the maintainer pushes and tags (the session may `git push backup <branch>`, never `origin`); commits end with the Co-Authored-By line.
- **Do not repoint a console script, touch the real data, or start an unapproved long run.** Until the 0.12 tag the maintainer has approved the full runs, the mutation
  checks and the throwaway Docker drills (2026-12-13).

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

**`python tools/gates.py --linux`** (about half an hour; a Windows host with WSL) runs the whole suite on Linux, on the committed tip, in a clone it removes. Use it to reproduce a Linux failure, or for a change that is mostly about platform behaviour; before a push to a `ci/` branch the Windows suite is enough and CI does the Linux run (the maintainer, 2026-12-26). It found a real bug and two golden tables that only Windows had written, which CI then found a round later (1.5 hours each). Tests that skip for a missing tool are named in its summary (a skip reason of the form `no <tool> on this machine`). A golden table is written on one platform and read on all: `test_golden_platform_neutral` keeps host marks out of it, `test_config_defaults` makes every git setting the code names say what *unset* means, and `--linux` is what shows the rest.

**`python tools/gates.py --quick`** (about a minute) is the check for overlay work between commits: every lint and docs step, then only the overlay modules and the models (`QUICK_SUITE` in `tools/gates.py`). It does not replace the full suite before a push. A green run lists the *deep* tests it did not run (`PENDING_MODEL_DEEP=1`): run those before a release.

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

**Real upgrades** are a drill step (`tools/upgrade_drill.py`, step `upgrade_drill`): the released 0.10 and 0.11 programs fill a library on a throwaway server, this tree upgrades it and compares everything. Run it after any change to the upgrade code.

**Recovery advice** is a drill step too (`tools/recovery_drill.py`, step `recovery_drill`): each kind of stored file is deleted or damaged, the message is checked, and the file is restored as the web interface does it. Run it after changing a message that names the trash or the history, or anything that makes a folder in the library: **a folder made again hides the deleted one from the trash**.

**Server drills** (`python tools/drills.py --changed <last drilled commit>`; each edition's suite and probes run on a server each): only what the changes can reach, one race round, no large-listing tests (about 30 minutes or less).
`--full` adds three race rounds and the large-listing tests (about 40 minutes): for a release, or a change to the listing code. `--full --matrix` also upgrades from every release on
two more servers (about 85 minutes; twelve drivers at once, the most allowed). The mutation check
(`tools/mutations_overlay.py`) first runs the test file that caught a row last time; its first run on a machine is the slow one.

`tools/run_tests_parallel.py` gives every worker a machine without a git identity, as CI has it. When you run a test by hand, do the same
(`GIT_CONFIG_GLOBAL=<empty file> GIT_CONFIG_NOSYSTEM=1`): the first CI failures of a release have always been environmental.

## Rules that are enforced by tests (so you will hit them)

- **The map is held to the code** (`tests/test_architecture.py`): every module says in its docstring what it does, the index in `ARCHITECTURE.md` is what the code gives, a module that
  starts to use a shared rule is added to that rule, and imports between the parts and import cycles only become fewer.
- **What stops each root class** is in `tests/test_root_classes.py`: a new check is entered there, and the count of classes left to review only goes down.
- **No hand-made fake client for a write or a delete**: drive the real client against `e2e_harness.SeafileStub` (`tests/test_ratchets.py` counts the fakes; only down).
- **A git command that fails raises.** `run_git_checked(..., check=False)` and a direct git call in the snapshot tool are listed and only become fewer.
- **The pre-commit hook** (source `tools/hooks/pre-commit` in the specs tree) runs ruff and mypy on a code commit.

- **Deletes are listed and designed first.** Every server delete, rename and overwrite outside the blob store is a row of
  `tests/test_delete_inventory.py` with its pattern and verdict. A new one, small repairs included, needs a design review before the code.
- **The snapshot tool is a package** (`git_remote_seafile/snapshot/`, ordinary modules; until 0.11 it was one
  generated file built from parts, and that machinery is gone). A top-level name is defined in exactly one
  module; a module reaches another **through the module** (`gitrun.git(...)`, after `from . import gitrun`),
  never with `from .gitrun import git`, so a test that patches the defining module
  (`patch.object(snap.gitrun, "git")`) is seen by every caller. Patching the package namespace (`snap`) is
  refused with an error that names the module to patch. Anything evaluated at import (a default argument, a
  constant, a base class) comes from a module earlier in `snapshot.MODULES`; a module used only inside
  functions may be a later one, imported inside that function. `tests/test_snapshot_package.py` holds these.
  Where things are: the argument checks in `cli_checks.py`, embedded repositories in `embedded.py`, the
  first-run exclude prompt in `first_run.py`, modification times in `mtimes.py`, the placement report and the
  machine/link measurement in `placement.py`. Ruff and mypy check the modules like any others.
- A test class that defines `test_*` methods must not be subclassed.
- Notifications are `Warning:`/`Note:`/`Notice:`/`Hint:`/`Error:` in title case, byte
  counts are binary (`KiB`, not `KB`), and every new message is mentioned by a test
  (`tests/test_message_style.py`; see Conventions below).
- The version is declared once; docs, release notes and CHANGELOG must agree with
  it (`tests/test_version_consistency.py`, `tests/test_docs_consistency.py`).
- Docs make claims that guards check: a spec table row that names a test must name
  one that exists. Run `tools/verify_docs_guards.py` after editing `PAYLOAD.md`,
  `USER_GUIDE.md` or `ROADMAP.md`.

## Fix the cause, not the case

A bug fix is aimed at what made the bug possible, not only at the reported input. Before it counts as fixed: name the cause; search for other places the same cause acts and say what was
looked at; fix it there, so those are covered (a local patch needs a stated reason and a backlog entry); add a test on the real code path that has been **seen to fail** without the fix,
over every member of the class where there is one (every command, every client method); and say why the tests and gates missed it, closing that gap too.

Four rules from rounds 8 to 10, where **several finds were a mistake of the fix before it** (W148, W152, W191, W193, W194, R10-1 to R10-4):
1. **A fix is for the family.** When a bug is in one of several sibling sites (three matchers, two `put_ticket` paths, two copy loops), the fix starts by listing the siblings in the commit message and ends with one shared helper or one test per sibling. W194 fixed `upgrade` and left `_take_in`; R5-4d fixed `find_virtualenvs` and left `ambiguous_directories` thirteen lines above.
2. **A mutation check names what it deletes.** "The test fails without the fix" means: remove the *new logic* (not an adjacent line) and watch the new test go red. Do it with a one-line mutation of the new code, and say which in the commit.
3. **A message or decision that depends on several facts takes the facts, not a counter, and is tested over every combination.** `_lockout_note(own, refs_moved, backup)` replaced a three-valued `stage`, and `test_lockout_note.EveryCombinationOfWhatIsTrue` runs all eight.
4. **Run it where the reviewer will.** CI runs Linux, macOS and the C locale on a `ci/` branch; read it before commissioning a review. A golden table is written on one platform and read on all.

Two causes that have recurred in deletion code: **silence or absence read as evidence** (a failed or missing read taken as "nothing there"), and **"sent" trusted as "landed"** (a request
whose answer was lost may commit later). A proof orders itself after what was *observed*, never after what was sent.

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
- **A caller that picks a temporary upload name must restart on `UploadCorruptedError`.**
  The server's multipart parser can store a chunk one byte too long and answer `200`;
  the client notices after the chunk and cannot repair it, because the server keeps the
  partial by name. The blob store, payload and LFS delete the temporary and upload again
  under a new name (`UPLOAD_RESTARTS`). A new upload caller needs the same loop and a
  test with the `chunk_plus_one_at` fault of `tests/e2e_harness.py`.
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

**Never run anything that deletes or rewrites data (`payload gc --payload-delete`,
`--payload-keep`, library deletes) against a library that holds
real data**, even to test. Read-only commands (`payload verify`, report-only
`payload gc`, `restore` into a new directory) are fine.

## Edge cases, root classes and designs

- **Every find is written down the same day, unasked.** A bug, race, limitation, review finding or surprise from a test or a real run
  gets a row in `EDGE_CASES.md` (with the test that pins it, or "none" and why; a LIMIT row too) and a place in its class in
  `ROOT_CLASSES.md` in the specs tree, adding a class when none fits. A reviewer's finding counts; so does a design finding. Do not wait
  to be asked: this was missed during the format 2 design reviews (2026-12-11) and the maintainer had to ask.
- **Every design is checked against `ROOT_CLASSES.md` before a reviewer sees it.** Walk each class A to the last and write, in the
  design, how it answers that class and what it leaves (the table in `DESIGN_0.12_REDESIGN.md` section 3.10 is the model). A new section
  or a change to a reviewed section gets the walk again. Most of the findings of the first reviews of format 2 were repeats of a class
  already on that page.

## The day, the night and the release (2026-12-28, from why 0.12 took so long)

- **By day:** collect fixes, each its own commit with its targeted tests and `gates.py --changed`. Do not push, and do not run a slow check, after each one.
- **At the end of the day:** the whole Windows suite once, then one push of the tip to the `ci/<topic>` branch and to `ci/sweep-<topic>`. GitHub then runs the matrix, the sweeps, the guard tables, the soaks
  and the deep models overnight (`sweeps.yml`; on `main` by itself, every night after a change and every Sunday). Read the results first thing in the morning: a red night is the day's first work.
- **So a release week finds nothing new:** the release repeats these checks on one commit, it does not run any of them for the first time.
- **One big change per release**, its scope written down before the first line of code; an idea that comes up meanwhile goes to the next release. A restructure is a release of its own, without a change of behaviour.
- **A new command, state or stored file is in the sweeps on its first day** (`failure_sweep`, `two_writer_sweep`, `random_machines`, `damage_sweep`, `state_sweep`), before the code that uses it is called done.
- **A mistake seen a second time is made impossible, not fixed again:** a type, one shared function or a test that finds the next site too. First in line: a read of the server answers "there", "not there" or "cannot tell".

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
- **A guard of the blob store (or a fix a reviewer asked for) gets a row in `tools/guard_mutations.py`.**
  It removes each listed guard in turn, runs its test, and exits 1 for a survivor. Round 6 found that
  two reviewers could delete 8 of 12 and 5 of 24 guards with the suite staying green. Run it before a
  release candidate (a few minutes; POSIX-only rows say SKIPPED on Windows, so run those in Debian too).
- **Sweep before a release candidate, and after a batch that touched shared code.** Push the commit to a `ci/sweep-<topic>` branch: `.github/workflows/sweeps.yml` fails every request of every
  command, runs a second command or a library restore between each two requests, damages every stored file, and takes every guard out in turn, over some 70 runners (hours on one machine). On 2026-12-26 the sweeps, and a probe beside them, found W490 to W493
  in a tree whose 4,458 tests were green. A new command, state or damage gets a scenario or a pair there, and the judge must read the result back (a restore, a clone), never trust "ok".
- **Soak the file store before a release candidate.** `python tools/soak.py [days]` (the old `tools/soak_blob.py` drove commands 0.12
  removed) runs two machines and two accounts on one store through the real command paths against the stub, moving its clock a day
  at a time, and asserts after every step that no object a valid layer names is lost, nothing frees inside a wait, and every
  tombstone is accounted for. There are only a few users, too few to find these in use, so this test stands in for them.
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

- **Two checks for what a fix breaks** (2026-12-23). `python tools/behaviour_diff.py` plays `tests/scenarios.py` on the last review checkpoint and on the tree:
  every changed exit code is either listed with its reason in `tools/behaviour_accepted.json` or is a find. `tests/test_ways_out.py` asks that every damaged state
  can be left by following the printed advice. A new guard, refusal or damaged state gets a scenario there. Neither sees a silent loss that leaves every command
  exiting 0 (W313): that still needs a test that reads the bytes.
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
