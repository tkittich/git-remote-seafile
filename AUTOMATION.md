# Automation, Schedulers and AI Agents

One page for anything that runs these tools without a human reading every line
first: cron, systemd timers, Task Scheduler, CI, backup scripts, and AI agents
acting for a user. Nothing here is new behaviour — every claim below is a
contract the tools already keep and their tests already enforce; this page only
assembles it in one place. For recovering after something breaks, the manual
for humans is [RUNBOOK.md](RUNBOOK.md); its §0 is two diagnostics that need
no preparation.

## The output contract (`git-remote-seafile` and `git seafile-snapshot`; `sfblob` has its own below)

stdout carries the command's result or report. stderr carries usage errors,
failures, and warnings. Exit codes:

| exit | meaning |
|:---:|:---|
| `0` | Done, or nothing to do. A `Warning:` may still have been printed. |
| `1` | The command ran and the answer is "no", or it failed. |
| `2` | The command line was wrong. |
| `3` | `git seafile-snapshot`, by default: a `restore` or `drill` that left a file or name out, or a `payload gc` that finds objects the newest snapshot needs missing. With `--exit-warnings`, also any run that completed but printed a `Warning:`. (`sfblob` has its own table, below.) |

Every message opens with a level word, and the level is the instruction:

| opens with | means | what automation should do |
|:---|:---|:---|
| `Error:` | fatal; the run stopped | capture the message verbatim and act on §[When something fails](#when-something-fails) below |
| `Warning:` | needs attention | surface it to the human; with `--exit-warnings` it is already exit `3` |
| `Notice:` | a default changed what this run does | log it |
| `Note:` | for information | log it |
| `Hint:` | advice that changes nothing | safe to drop |

Report commands print a greppable verdict and exit `1` when it is negative:
`doctor`'s `[FAIL]`. Match on the word as well as the exit code. These
strings are part of the tested contract; matching on them is stable.

**A silent run is not a stuck one.** At a terminal a command that waits for the server or for git and has printed nothing for 5 seconds says
`Note: still working: ...` and what it waits for (again after 15, 30 and 60 seconds, then once a minute). Into a pipe or a log it does not, so a job sees no line of it: a server that
stopped answering costs up to about two minutes before the `Error:`. Only the snapshot tool's long steps also write a line a minute into a log
(`still staging the tree ...`). Set a job's time limit above that; `git push -q` never prints it.

## `sfblob`

Every command takes `--json` and prints one document with `"schema": 1` and `"ok"`. Exit codes: `0` done, `1` refused or failed, `2` wrong command line, `3` the network (run the same command again), `4` part of a `get` or `undo` was not done. A `get` of a store that holds records written by a newer version exits `4` and says so. Details: [SFBLOB_GUIDE.md](SFBLOB_GUIDE.md) section 8.

## The snapshot run document: `--json`

With `--json`, `git seafile-snapshot` prints exactly one JSON line on stdout
and moves the human-readable text to stderr, so a driver can log one and show
the other. A wrong command line exits `2` and, under `--json`, still writes one document (status `failed`, the reason in `error`); and
an interrupted run still writes its document (status `failed`) rather than
dying with no output. The fields:

| field | |
|:---|:---|
| `schema` | `1` |
| `tool`, `version` | `git-seafile-snapshot` and the version a support question should quote |
| `mode` | `snapshot`, `status`, `restore`, `restore-drill` (the `drill` command), `maintain`, `payload-verify`, `payload-gc` |
| `status` | `ok`, `warnings`, or `failed` |
| `exit_code` | the process's exit status |
| `seconds` | wall time |
| `warnings` | every `Warning:` line the run printed |
| `error` | the last `Error:` line, or `null` |
| `result` | facts of the mode (below); keys are only ever added to, never removed |

`payload gc` adds `result.lost_refs` (`ref`, `id`), in a report too, when a branch or tag recorded by the last
delete run is deleted, moved or force-pushed: a delete run then fails until a person accepts each one, which is not a failed connection.

A real `status --json` document (from a local vault that had recorded
change records but never pushed):

```json
{"error": null, "exit_code": 0, "mode": "status",
 "result": {"status": {"changed": 0, "comparable": true, "deleted": 0,
   "kept_unpushed": null, "last_snapshot": "2026-10-31T22:04:50+07:00", "new": 0, "pushed": null,
   "tip": "757f42b37a79dcfad7f509043f5a3003e1a98cfc", "uncompared": 0,
   "unpushed": null, "unreadable": 0}},
 "schema": 1, "seconds": 0.3, "status": "ok",
 "tool": "git-seafile-snapshot", "version": "0.9.20", "warnings": []}
```

Recipes:

```bash
git seafile-snapshot --json --exit-warnings | jq -e '.status == "ok"'
git seafile-snapshot status --json      | jq -e '.result.status.pushed == true'
```

The `pushed` field is **three-valued**, and the distinction is the point:

| value | the report said | meaning |
|:---:|:---|:---|
| `true` | `pushed : yes` | the newest snapshot is the one this vault last pushed |
| `false` | `pushed : NO -- N snapshot(s) were taken after the last push` | a `--no-push` run, or a push that failed; `unpushed` carries the count |
| `null` | `pushed : not recorded` | this vault has not pushed since it began keeping the record, or nothing could be compared |

`null` never equals `true` in `jq`, so the recipe above alerts rather than
reading "no record" as "all clear" — the same reason every `result.status`
key is present with value `null` when the comparison is impossible, instead
of absent. For a vault whose schedule deliberately never pushes, check the
`changed`/`new` counts and the `last_snapshot` time instead.

One expectation to set for a **first** scheduled run: on a tree with
credential-shaped files (a `.env`, a key) the run prints one `Warning:` naming
them, so with `--exit-warnings` the first run exits `3`. The vault remembers
that it warned; later runs exit `0` unless the set of such files changes.
Treat a single exit `3` on a first run as "show the human the warnings once",
not as a broken job.

Two more things a scheduler can see. `--default-excludes` that keeps a `build`,
`dist` or `venv` directory because it may be source prints a `Note:` (not a
`Warning:`, so exit `0`), and every run that leaves something out lists it by
directory or glob. A restore onto Windows without `core.symlinks` prints a
`Warning:` for each link it could only write as a text file, so
`restore --exit-warnings` exits `3`. (From 0.12, `payload gc` takes nothing out of use by a clock: the log's own order
decides what is old, so there is no server-clock refusal.)

## An unattended run never asks a question

The first-run question about reproducible directories (`node_modules`,
virtualenvs, and `build`, `dist` or `venv` where git ignores everything in them — with sizes) is asked only at a terminal; when stdin or
stdout is not a tty, or the run is `--json`, `status` or `maintain`, it is
skipped and the run captures **everything**, then says what it noticed. An
agent therefore cannot hang on a prompt, and also cannot silently inherit the
exclude list: exclusions are set by the human, on the command line or in the
vault's remembered settings.

## What an agent may run without asking

| Run freely — read-only | Run on a schedule — mutating, additive | Ask the human first |
|:---|:---|:---|
| `status`, `payload verify`, `drill`; `payload gc` without `--payload-delete`; `sfblob ls` and `sfblob status` | a snapshot (push included); `--dry-run` (initialises a missing vault on disk); `git-remote-seafile doctor` (writes and removes one probe file on the server); `git-remote-seafile gc`; `set-head`; `sfblob put`; `restore --into` a **new, empty** directory | `payload gc --payload-delete` and any `--payload-keep` change; `--payload-accept-loss` and `--payload-accept-rewrite`; `--allow-synced`, `--allow-low-disk`, `--no-backup`; `git-remote-seafile upgrade` (it locks older versions out for good), `gc --full`, `repair`; `doctor --accept-rollback`, `--create-library` and `--set-history`; `sfblob free`, `delete`, `undo`, `status --repair`; restoring anywhere a human's files might already be |

The right column is not politeness, it is the shape of the commands: payload
retention and `sfblob free` take data away, `upgrade` cannot be undone, the `--payload-accept-*` options consent to a loss, and the `--allow-*` flags exist precisely to switch off a guard. Commands that would ask a question need `--yes` when there is no terminal: that answer is the human's, not the agent's.
Two guards make the middle column safe to automate: `restore` refuses a
non-empty destination ("restore destination is not empty"), so an agent cannot
overwrite an existing tree by accident, and `payload gc` without
`--payload-delete` only reports what retention would remove.

## Credentials without a terminal

Set `SEAFILE_SERVER` and `SEAFILE_TOKEN` in the environment, or write
`~/.git-seafile.json` (see [USER_GUIDE.md §6](USER_GUIDE.md#6-authentication--configuration)).
Verify non-interactively with `git-remote-seafile doctor` (which account on
which server; writes nothing) and `git-remote-seafile doctor <url>` (would this
push be allowed; it writes and deletes one small file to find out). Never put the token in a command line, a log, or output an
agent echoes — it is a password.

## When something fails

Every `Error:` message names the flag or the action that fixes the problem —
that is a tested convention, so a message that names no way forward is a bug
worth reporting. On failure, capture: the exact message, the exit code, the
output of `git-remote-seafile version`, and, for a snapshot run, the `--json`
document. With those four in hand, [RUNBOOK.md](RUNBOOK.md) §0's two
diagnostics cover the common failures; each of its sections is a recipe keyed
by the error you saw.
